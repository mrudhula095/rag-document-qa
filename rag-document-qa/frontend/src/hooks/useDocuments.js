import { useState, useEffect, useCallback } from "react";
import {
  fetchDocuments,
  uploadDocument,
  deleteDocument,
  fetchDocumentStatus,
} from "../utils/api";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const POLL_EVERY_MS = 2000;
const MAX_WAIT_MS = 45 * 60 * 1000;
const MAX_POLL_FAILURES = 5;

export function useDocuments() {
  const [documents, setDocuments] = useState([]);
  const [loading, setLoading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState({});

  const loadDocuments = useCallback(async () => {
    try {
      const docs = await fetchDocuments();
      setDocuments(docs);
    } catch (err) {
      console.error("Failed to load documents:", err);
    }
  }, []);

  useEffect(() => { loadDocuments(); }, [loadDocuments]);

  const clearProgress = useCallback((fileKey) => {
    setUploadProgress((p) => {
      const next = { ...p };
      delete next[fileKey];
      return next;
    });
  }, []);

  // Wait until the server finishes indexing. Progress runs 10 -> 99 here,
  // after the file upload itself has used 0 -> 10.
  const waitUntilReady = useCallback(async (docId, fileKey) => {
    const started = Date.now();
    let failures = 0;
    while (Date.now() - started < MAX_WAIT_MS) {
      await sleep(POLL_EVERY_MS);
      let status;
      try {
        status = await fetchDocumentStatus(docId);
        failures = 0;
      } catch (err) {
        failures += 1;
        if (failures >= MAX_POLL_FAILURES) {
          throw new Error("Lost connection to the server while indexing the document");
        }
        continue;
      }
      if (status.status === "ready") return status;
      if (status.status === "error") {
        throw new Error(status.error || "Indexing failed");
      }
      const fraction =
        status.total_pages > 0 ? Math.min(status.pages_done / status.total_pages, 1) : 0.5;
      const pct = 10 + Math.round(fraction * 89);
      setUploadProgress((p) => ({ ...p, [fileKey]: pct }));
    }
    throw new Error("Indexing took too long");
  }, []);

  const upload = useCallback(async (files) => {
    const results = [];
    for (const file of files) {
      const fileKey = file.name;
      setUploadProgress((p) => ({ ...p, [fileKey]: 0 }));
      try {
        const data = await uploadDocument(file, (pct) => {
          setUploadProgress((p) => ({ ...p, [fileKey]: Math.round(pct * 0.1) }));
        });
        const finished = await waitUntilReady(data.document.doc_id, fileKey);
        results.push(finished);
        clearProgress(fileKey);
      } catch (err) {
        clearProgress(fileKey);
        throw err;
      }
    }
    await loadDocuments();
    return results;
  }, [loadDocuments, waitUntilReady, clearProgress]);

  const remove = useCallback(async (docId) => {
    await deleteDocument(docId);
    setDocuments((d) => d.filter((doc) => doc.doc_id !== docId));
  }, []);

  return { documents, loading, uploadProgress, upload, remove, reload: loadDocuments };
}