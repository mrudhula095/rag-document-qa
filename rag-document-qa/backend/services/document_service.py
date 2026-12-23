import os
import threading
import hashlib
from pathlib import Path
from typing import List, Dict, Any

import chromadb
from langchain.text_splitter import RecursiveCharacterTextSplitter
from services.embeddings import embed_documents
from langchain_community.document_loaders import (
    PyPDFLoader,
    TextLoader,
    Docx2txtLoader,
)
from flask import current_app

# Number of chunks embedded and stored per step. Small batches keep memory flat
# on a 512 MB server, no matter how large the document is.
BATCH_SIZE = 32

# In-memory progress for background indexing jobs: doc_id -> status dict.
# The server runs a single worker, so one shared dict is enough.
JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def get_chroma_client():
    persist_dir = current_app.config["CHROMA_PERSIST_DIR"]
    os.makedirs(persist_dir, exist_ok=True)
    return chromadb.PersistentClient(path=persist_dir)


def get_collection():
    client = get_chroma_client()
    return client.get_or_create_collection(
        name=current_app.config["CHROMA_COLLECTION"],
        metadata={"hnsw:space": "cosine"},
    )


LOADERS = {
    ".pdf": PyPDFLoader,
    ".txt": TextLoader,
    ".md": TextLoader,
    ".docx": Docx2txtLoader,
}


def load_document(file_path: str, filename: str) -> List[Any]:
    """Load a whole document at once (kept for small files and other callers)."""
    ext = Path(filename).suffix.lower()
    loader_cls = LOADERS.get(ext)
    if not loader_cls:
        raise ValueError(f"Unsupported file type: {ext}")
    return loader_cls(file_path).load()


def file_hash(file_path: str) -> str:
    h = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _count_pdf_pages(file_path: str) -> int:
    try:
        from pypdf import PdfReader

        return len(PdfReader(file_path).pages)
    except Exception:
        return 0


def _flush(collection, doc_id: str, filename: str, batch: List[Any], start: int) -> int:
    """Embed one batch of chunks and store it in ChromaDB."""
    texts = [c.page_content for c in batch]
    embeddings = embed_documents(texts)
    ids = [f"{doc_id}_{start + i}" for i in range(len(batch))]
    metadatas = [
        {
            "doc_id": doc_id,
            "filename": filename,
            "chunk_index": start + i,
            "page": c.metadata.get("page", 0),
            "source": c.metadata.get("source", filename),
        }
        for i, c in enumerate(batch)
    ]
    collection.add(ids=ids, embeddings=embeddings, documents=texts, metadatas=metadatas)
    return len(batch)


def _run_indexing(app, file_path: str, filename: str, doc_id: str) -> None:
    """Background worker: load page by page, chunk, embed and store in batches."""
    job = JOBS[doc_id]
    collection = None
    try:
        with app.app_context():
            ext = Path(filename).suffix.lower()
            loader_cls = LOADERS.get(ext)
            if not loader_cls:
                raise ValueError(f"Unsupported file type: {ext}")

            if ext == ".pdf":
                job["total_pages"] = _count_pdf_pages(file_path)

            splitter = RecursiveCharacterTextSplitter(
                chunk_size=app.config["CHUNK_SIZE"],
                chunk_overlap=app.config["CHUNK_OVERLAP"],
                length_function=len,
                separators=["\n\n", "\n", ". ", " ", ""],
            )
            collection = get_collection()

            buffer: List[Any] = []
            total = 0
            for page in loader_cls(file_path).lazy_load():
                job["pages_done"] += 1
                buffer.extend(splitter.split_documents([page]))
                while len(buffer) >= BATCH_SIZE:
                    total += _flush(collection, doc_id, filename, buffer[:BATCH_SIZE], total)
                    buffer = buffer[BATCH_SIZE:]
                    job["chunks_done"] = total
            if buffer:
                total += _flush(collection, doc_id, filename, buffer, total)
                job["chunks_done"] = total

            if total == 0:
                raise ValueError("No text content found in document")

            job["chunk_count"] = total
            job["status"] = "ready"
    except Exception as e:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(e)
        # Remove any partially stored chunks so a failed file leaves no leftovers.
        try:
            if collection is not None:
                collection.delete(where={"doc_id": doc_id})
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            os.remove(file_path)
        except OSError:
            pass


def start_indexing(file_path: str, filename: str, doc_id: str) -> Dict[str, Any]:
    """Start indexing in a background thread and return immediately."""
    app = current_app._get_current_object()
    with _JOBS_LOCK:
        JOBS[doc_id] = {
            "doc_id": doc_id,
            "filename": filename,
            "status": "processing",
            "pages_done": 0,
            "total_pages": 0,
            "chunks_done": 0,
            "chunk_count": 0,
            "error": None,
        }
    threading.Thread(
        target=_run_indexing,
        args=(app, file_path, filename, doc_id),
        daemon=True,
    ).start()
    return JOBS[doc_id]


def get_job(doc_id: str) -> Dict[str, Any]:
    return JOBS.get(doc_id)


def list_documents() -> List[Dict[str, Any]]:
    """List all unique documents in the vector store."""
    collection = get_collection()
    results = collection.get(include=["metadatas"])
    seen = {}
    for meta in results.get("metadatas") or []:
        did = meta.get("doc_id")
        if did and did not in seen:
            seen[did] = {
                "doc_id": did,
                "filename": meta.get("filename", "unknown"),
                "chunk_count": 0,
            }
        if did:
            seen[did]["chunk_count"] += 1
    return list(seen.values())


def delete_document(doc_id: str) -> int:
    """Delete all chunks for a given doc_id from ChromaDB."""
    collection = get_collection()
    results = collection.get(where={"doc_id": doc_id}, include=["metadatas"])
    ids = results.get("ids", [])
    if ids:
        collection.delete(ids=ids)
    return len(ids)