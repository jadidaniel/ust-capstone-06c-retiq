"""L3 - permission-aware policy RAG (ChromaDB + local Ollama embeddings).

* Policy markdown files in ``data/policies`` (front matter: doc_id, audience, title) are
  sanitised (hidden HTML comments / tags stripped - control 10) and split by ``##`` section.
* Chunks are embedded with Ollama ``nomic-embed-text`` through ``app.llm_router.embed``
  and stored in a persistent ChromaDB collection.
* Retrieval is permission-aware (control 9): ReBAC first works out which doc ids the
  principal may read, and the Chroma query is filtered to those ids, so unauthorised
  chunks are never even returned.
* If Ollama/Chroma are unavailable, the same chunks are searched with a keyword scorer -
  same ReBAC filter - so the app keeps working offline.
"""

from __future__ import annotations

import logging
import re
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


def load_chunks(policies_dir: str | Path) -> list[Chunk]:
    sanitizer = DocumentSanitizer()
    chunks: list[Chunk] = []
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
        for i, part in enumerate(re.split(r"\n(?=## )", raw)):
            lines = part.strip().splitlines()
            if not lines:
                continue
            heading = lines[0].lstrip("#").strip() if lines[0].startswith("#") else title
            body = sanitizer.sanitize("\n".join(lines[1:]) if lines[0].startswith("#") else part)
            if not body:
                continue
            chunks.append(Chunk(f"{doc_id}:{i}", doc_id, audience, title, heading, f"{heading}. {body}"))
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


class PolicyRetriever:
    def __init__(self, policies_dir: str | Path, chroma_dir: str | Path | None = None, mode: str = "chroma") -> None:
        self.chunks = load_chunks(policies_dir)
        self._by_id = {c.id: c for c in self.chunks}
        docs = {c.doc_id: {"doc_id": c.doc_id, "audience": c.audience} for c in self.chunks}
        self._doc_meta = list(docs.values())
        self._collection = None
        self.backend = "keyword"
        if mode == "chroma" and chroma_dir is not None:
            self._init_chroma(Path(chroma_dir))

    def _init_chroma(self, chroma_dir: Path) -> None:
        try:
            import chromadb

            client = chromadb.PersistentClient(path=str(chroma_dir), settings=chromadb.Settings(anonymized_telemetry=False))
            col = client.get_or_create_collection(COLLECTION, metadata={"hnsw:space": "cosine"})
            existing = set(col.get(include=[])["ids"]) if col.count() else set()
            missing = [c for c in self.chunks if c.id not in existing]
            if missing:
                vectors = llm_router.embed([c.text for c in missing])
                col.upsert(
                    ids=[c.id for c in missing],
                    embeddings=vectors,
                    documents=[c.text for c in missing],
                    metadatas=[{"doc_id": c.doc_id, "audience": c.audience, "section": c.section} for c in missing],
                )
            self._collection = col
            self.backend = "chroma"
        except Exception as exc:  # noqa: BLE001 - degrade to keyword search, never fail the request
            logger.warning("ChromaDB/embeddings unavailable (%s); using keyword retrieval", type(exc).__name__)

    def allowed_doc_ids(self, user_id: str, role: str) -> list[str]:
        rebac: ReBAC = policy_doc_rebac(self._doc_meta)
        subject = principal_subject(user_id, role, rebac)
        return [o.removeprefix("doc:") for o in rebac.readable(subject, (f"doc:{d['doc_id']}" for d in self._doc_meta))]

    def retrieve(self, query: str, *, user_id: str, role: str, k: int = 3) -> list[Chunk]:
        allowed = self.allowed_doc_ids(user_id, role)
        if not allowed:
            return []
        if self._collection is not None:
            try:
                vec = llm_router.embed([query])[0]
                res = self._collection.query(query_embeddings=[vec], n_results=k, where={"doc_id": {"$in": allowed}})
                found = [self._by_id[i] for i in res["ids"][0] if i in self._by_id]
                # defence in depth: re-check permission on every returned chunk
                return [c for c in found if c.doc_id in allowed]
            except Exception as exc:  # noqa: BLE001
                logger.warning("Vector query failed (%s); keyword fallback", type(exc).__name__)
        pool = [c for c in self.chunks if c.doc_id in allowed]
        return [c for _, c in _keyword_scores(query, pool)[:k]]

    def as_documents(self, chunks: list[Chunk]) -> list[dict[str, Any]]:
        return [{"id": c.citation, "text": c.text} for c in chunks]
