"""RETRIEVAL_BACKEND=qdrant must rank exactly like the in-memory index (embedded Qdrant, no server needed)."""
import pytest

pytest.importorskip("qdrant_client")

from resolve.config import get_settings  # noqa: E402
from resolve.retrieval.hybrid import QdrantDense  # noqa: E402
from resolve.retrieval.ingest import ingest  # noqa: E402

QUERIES = ["I was charged twice this month", "error NW-4031 on webhook delivery", "SLA credit for the July outage",
           "how do I rotate my API key", "delete my account and all data"]


def test_qdrant_dense_matches_memory(monkeypatch):
    monkeypatch.setattr(get_settings(), "qdrant_url", ":memory:")
    mem = ingest()
    qd = QdrantDense(mem.embedder.name, mem._docs, mem._vectors)
    allowed = mem._filter("active")
    assert len(allowed) < len(mem._docs)  # the status filter actually removes something
    for q in QUERIES:
        assert qd.ranks(mem.embedder.embed_query(q), "active", len(allowed)) == mem._dense_ranks(q, allowed)
