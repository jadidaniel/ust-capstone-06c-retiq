"""Policy RAG indexing: content-hash ids, pruning, model-aware rebuild, retry until Ollama is up.

Embeddings are faked (deterministic bag-of-words hashing) - no Ollama, no network.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
from pathlib import Path

import pytest

from app import llm_router
from app.rag import PolicyRetriever, load_chunks

ROOT = Path(__file__).resolve().parents[1]
DIM = 64


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.down = False

    def __call__(self, texts):
        if self.down:
            raise ConnectionError("ollama not ready")
        self.calls.append(list(texts))
        out = []
        for t in texts:
            v = [0.0] * DIM
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIM] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out

    @property
    def embedded_docs(self) -> int:  # excludes single-text query calls
        return sum(len(c) for c in self.calls)


@pytest.fixture()
def fake_embed(monkeypatch):
    fake = FakeEmbedder()
    monkeypatch.setattr(llm_router, "embed", fake)
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "fake-embed-v1")
    return fake


@pytest.fixture()
def policies(tmp_path):
    d = tmp_path / "policies"
    shutil.copytree(ROOT / "data" / "policies", d)
    return d


def _retriever(policies, tmp_path, **kw):
    return PolicyRetriever(policies, tmp_path / "chroma", mode="chroma", retry_in_background=False, **kw)


def test_chunk_ids_are_content_hashes_and_stable(policies):
    a, b = load_chunks(policies), load_chunks(policies)
    assert [c.id for c in a] == [c.id for c in b]
    assert len({c.id for c in a}) == len(a)
    assert all(re.fullmatch(r"[a-z_]+:[0-9a-f]{16}(-\d+)?", c.id) for c in a)


def test_chroma_index_populates_and_keeps_rebac(fake_embed, policies, tmp_path):
    r = _retriever(policies, tmp_path)
    assert r.backend == "chroma"
    assert r.last_index.embedded == len(r.chunks) and r.last_index.rebuilt is False
    hits = r.retrieve("how many days do I have to return an item", user_id="CUST-001", role="customer", k=5)
    assert hits and all(c.audience == "public" for c in hits)
    assert "supervisor_guidelines" not in r.allowed_doc_ids("CUST-001", "customer")
    assert "supervisor_guidelines" in r.allowed_doc_ids("SUP-01", "supervisor")


def test_restart_with_unchanged_docs_embeds_nothing(fake_embed, policies, tmp_path):
    _retriever(policies, tmp_path)
    r2 = _retriever(policies, tmp_path)
    assert r2.backend == "chroma"
    assert (r2.last_index.embedded, r2.last_index.deleted) == (0, 0)


def test_edited_section_is_reembedded_and_old_chunk_pruned(fake_embed, policies, tmp_path):
    r1 = _retriever(policies, tmp_path)
    doc = policies / "shipping_policy.md"
    doc.write_text(doc.read_text(encoding="utf-8") + "\n## Holiday cut-off\nOrders after 20 December ship in January.\n",
                   encoding="utf-8")
    before = {c.id for c in r1.chunks}
    r2 = _retriever(policies, tmp_path)
    after = {c.id for c in r2.chunks}
    assert r2.last_index.embedded == len(after - before) == 1
    assert r2.last_index.deleted == len(before - after)
    assert set(r2._collection.get(include=[])["ids"]) == after


def test_deleted_doc_is_pruned_from_index(fake_embed, policies, tmp_path):
    r1 = _retriever(policies, tmp_path)
    gone = {c.id for c in r1.chunks if c.doc_id == "vendor_faq_untrusted"}
    assert gone
    (policies / "vendor_faq_untrusted.md").unlink()
    r2 = _retriever(policies, tmp_path)
    assert r2.last_index.deleted == len(gone)
    assert not gone & set(r2._collection.get(include=[])["ids"])


def test_embedding_model_change_rebuilds_index(fake_embed, policies, tmp_path, monkeypatch):
    _retriever(policies, tmp_path)
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "fake-embed-v2")
    r2 = _retriever(policies, tmp_path)
    assert r2.last_index.rebuilt is True
    assert r2.last_index.embedded == len(r2.chunks)
    assert r2._collection.metadata["embed_model"] == "fake-embed-v2"


def test_keyword_fallback_then_upgrade_when_ollama_comes_up(fake_embed, policies, tmp_path):
    fake_embed.down = True
    r = _retriever(policies, tmp_path)
    assert r.backend == "keyword"
    assert r.retrieve("return window", user_id="CUST-001", role="customer")  # still answers offline
    fake_embed.down = False
    assert r.try_vector_index() is True
    assert r.backend == "chroma"
    assert r.try_vector_index() is True  # idempotent: no re-embedding
    assert fake_embed.embedded_docs == len(r.chunks)


def test_background_retry_upgrades_backend(fake_embed, policies, tmp_path, monkeypatch):
    monkeypatch.setenv("RAG_RETRY_S", "0.05")
    fake_embed.down = True
    r = PolicyRetriever(policies, tmp_path / "chroma", mode="chroma")
    try:
        assert r.backend == "keyword"
        fake_embed.down = False
        import time

        deadline = time.monotonic() + 5
        while r.backend != "chroma" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert r.backend == "chroma"
    finally:
        r.close()


def test_keyword_mode_never_touches_embeddings(fake_embed, policies):
    r = PolicyRetriever(policies, mode="keyword")
    assert r.backend == "keyword"
    r.retrieve("return window", user_id="CUST-001", role="customer")
    assert fake_embed.calls == []
