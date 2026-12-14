"""L3 - permission-aware policy RAG (ChromaDB + local Ollama embeddings).

Population (at API start-up, and again in the background until it succeeds):
* Policy markdown files in ``data/policies`` (front matter: doc_id, audience, title) are
  sanitised (hidden HTML comments / tags stripped - control 10) and split by ``##`` section.
* Each chunk id is ``<doc_id>:<content hash>``, so an edited section gets a new id and is
  re-embedded, and chunks that no longer exist on disk are deleted from the index.
* Chunks are embedded with Ollama ``nomic-embed-text`` through ``app.llm_router.embed``.
  The embedding model name is stored on the collection; if it changes, the index is rebuilt
  (vectors from different models are not comparable).
* If Ollama/Chroma are unavailable, retrieval falls back to a keyword scorer over the same
  chunks with the same ReBAC filter, and a background thread retries the vector index every
  ``RAG_RETRY_S`` seconds until Ollama is up.

Retrieval is permission-aware (control 9): ReBAC first works out which doc ids the principal
may read, and the Chroma query is filtered to those ids, so unauthorised chunks are never
even returned.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import llm_router
from app.guardrails.middleware import DocumentSanitizer, ReBAC, policy_doc_rebac, principal_subject

logger = logging.getLogger(__name__)

COLLECTION = "retail_policies"
_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
_TOKEN = re.compile(r"[a-z0-9$]+")
_STOP = frozenset("the a an and or of to is are be my me i it for in on can do does what how when with your you this that".split())


@dataclass(frozen=True)
class Chunk:
    id: str
    doc_id: str
    audience: str
    title: str
    section: str
    text: str

    @property
    def citation(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", self.section.lower()).strip("-")
        return f"{self.doc_id}.md#{slug}"


def _chunk_id(doc_id: str, audience: str, text: str, taken: set[str]) -> str:
    digest = hashlib.sha256(f"{audience}\n{text}".encode("utf-8")).hexdigest()[:16]
    cid, n = f"{doc_id}:{digest}", 1
    while cid in taken:  # identical sections in one doc
        n += 1
        cid = f"{doc_id}:{digest}-{n}"
    taken.add(cid)
    return cid


def load_chunks(policies_dir: str | Path) -> list[Chunk]:
    sanitizer = DocumentSanitizer()
    chunks: list[Chunk] = []
    taken: set[str] = set()
    for path in sorted(Path(policies_dir).glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        meta: dict[str, str] = {}
        m = _FRONT.match(raw)
        if m:
            for line in m.group(1).splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            raw = raw[m.end():]
        doc_id = meta.get("doc_id", path.stem)
        audience = meta.get("audience", "internal")  # default-deny: unlabeled docs are internal
        title = meta.get("title", doc_id)
        for part in re.split(r"\n(?=## )", raw):
            lines = part.strip().splitlines()
            if not lines:
                continue
            heading = lines[0].lstrip("#").strip() if lines[0].startswith("#") else title
            body = sanitizer.sanitize("\n".join(lines[1:]) if lines[0].startswith("#") else part)
            if not body:
                continue
            text = f"{heading}. {body}"
            chunks.append(Chunk(_chunk_id(doc_id, audience, text, taken), doc_id, audience, title, heading, text))
    return chunks


def _keyword_scores(query: str, chunks: list[Chunk]) -> list[tuple[float, Chunk]]:
    q = {t for t in _TOKEN.findall(query.lower()) if t not in _STOP}
    scored = []
    for c in chunks:
        words = _TOKEN.findall(c.text.lower())
        if not words:
            continue
        hits = sum(1 for w in words if w in q) + 2 * sum(1 for t in q if t in c.section.lower())
        if hits:
            scored.append((hits / (len(words) ** 0.5), c))
    return sorted(scored, key=lambda x: -x[0])


@dataclass(frozen=True)
class IndexReport:
    model: str
    embedded: int
    deleted: int
    rebuilt: bool


class PolicyRetriever:
    def __init__(
        self, policies_dir: str | Path, chroma_dir: str | Path | None = None, mode: str = "chroma",
        *, retry_in_background: bool = True,
    ) -> None:
        self.chunks = load_chunks(policies_dir)
        self._by_id = {c.id: c for c in self.chunks}
        docs = {c.doc_id: {"doc_id": c.doc_id, "audience": c.audience} for c in self.chunks}
        self._doc_meta = list(docs.values())
        self._chroma_dir = Path(chroma_dir) if chroma_dir is not None else None
        self._collection = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.backend = "keyword"
        self.last_index: IndexReport | None = None
        if mode == "chroma" and self._chroma_dir is not None:
            if not self.try_vector_index() and retry_in_background:
                threading.Thread(target=self._retry_loop, name="rag-index-retry", daemon=True).start()

    # ---------------------------------------------------------------- indexing
    def try_vector_index(self) -> bool:
        """Build / sync the Chroma index. Returns True when the vector backend is active."""
        with self._lock:
            if self._collection is not None:
                return True
            try:
                self._collection, self.last_index = self._sync_index()
                self.backend = "chroma"
                logger.info("Policy RAG on ChromaDB (model %s: %d embedded, %d deleted, rebuilt=%s)",
                            self.last_index.model, self.last_index.embedded, self.last_index.deleted, self.last_index.rebuilt)
                return True
            except Exception as exc:  # noqa: BLE001 - degrade to keyword search, never fail the request
                logger.warning("ChromaDB/embeddings unavailable (%s); using keyword retrieval", type(exc).__name__)
                return False

    def _sync_index(self):
        import chromadb

        model = llm_router.embed_model_name()
        client = chromadb.PersistentClient(path=str(self._chroma_dir), settings=chromadb.Settings(anonymized_telemetry=False))
        meta = {"hnsw:space": "cosine", "embed_model": model}
        col = client.get_or_create_collection(COLLECTION, metadata=meta)
        rebuilt = False
        if (col.metadata or {}).get("embed_model") != model:
            # vectors from another model (or an index built before this check) are not comparable
            client.delete_collection(COLLECTION)
            col = client.create_collection(COLLECTION, metadata=meta)
            rebuilt = True
        existing = set(col.get(include=[])["ids"]) if col.count() else set()
        stale = sorted(existing - set(self._by_id))
        if stale:
            col.delete(ids=stale)
        missing = [c for c in self.chunks if c.id not in existing]
        if missing:
            vectors = llm_router.embed([c.text for c in missing])
            col.upsert(
                ids=[c.id for c in missing],
                embeddings=vectors,
                documents=[c.text for c in missing],
                metadatas=[{"doc_id": c.doc_id, "audience": c.audience, "section": c.section} for c in missing],
            )
        return col, IndexReport(model=model, embedded=len(missing), deleted=len(stale), rebuilt=rebuilt)

    def _retry_loop(self) -> None:
        interval = float(os.getenv("RAG_RETRY_S", "30"))
        while not self._stop.wait(interval):
            if self.try_vector_index():
                return

    def close(self) -> None:
        self._stop.set()

    # ---------------------------------------------------------------- retrieval
    def allowed_doc_ids(self, user_id: str, role: str) -> list[str]:
        rebac: ReBAC = policy_doc_rebac(self._doc_meta)
        subject = principal_subject(user_id, role, rebac)
        return [o.removeprefix("doc:") for o in rebac.readable(subject, (f"doc:{d['doc_id']}" for d in self._doc_meta))]

    def retrieve(self, query: str, *, user_id: str, role: str, k: int = 3) -> list[Chunk]:
        allowed = self.allowed_doc_ids(user_id, role)
        if not allowed:
            return []
        col = self._collection
        if col is not None:
            try:
                vec = llm_router.embed([query])[0]
                res = col.query(query_embeddings=[vec], n_results=k, where={"doc_id": {"$in": allowed}})
                found = [self._by_id[i] for i in res["ids"][0] if i in self._by_id]
                # defence in depth: re-check permission on every returned chunk
                return [c for c in found if c.doc_id in allowed]
            except Exception as exc:  # noqa: BLE001
                logger.warning("Vector query failed (%s); keyword fallback", type(exc).__name__)
        pool = [c for c in self.chunks if c.doc_id in allowed]
        return [c for _, c in _keyword_scores(query, pool)[:k]]

    def as_documents(self, chunks: list[Chunk]) -> list[dict[str, Any]]:
        return [{"id": c.citation, "text": c.text} for c in chunks]
