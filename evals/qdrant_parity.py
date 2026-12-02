"""Qdrant vs in-memory parity: same vectors, same filter, so the rankings must match exactly.

    make qdrant-parity        # needs `docker compose up -d qdrant` (bound to 127.0.0.1)

A backend swap should be a non-event for quality. This proves it instead of assuming it: for every golden
ticket, compare the dense top-20 and the final hybrid top-4 docs, and time both. Writes
evals/results/qdrant_parity.json.
"""
from __future__ import annotations

import statistics
import time

from evals.harness import load_golden
from evals.meta import write_results
from resolve.config import get_settings
from resolve.retrieval.hybrid import HybridIndex, QdrantDense
from resolve.retrieval.ingest import ingest


def main() -> dict:
    mem: HybridIndex = ingest()
    assert mem._qdrant is None, "run with RETRIEVAL_BACKEND=memory (the default); the script builds the Qdrant side"
    qd = QdrantDense(mem.embedder.name, mem._docs, mem._vectors)
    allowed = mem._filter("active")
    queries = [c["ticket"] for c in load_golden()]
    dense_same = hybrid_same = 0
    t_mem, t_qd, diffs = [], [], []
    for q in queries:
        vec = mem.embedder.embed_query(q)
        t0 = time.perf_counter()
        a = mem._dense_ranks(q, allowed)
        t_mem.append(time.perf_counter() - t0)
        t0 = time.perf_counter()
        b = qd.ranks(vec, "active", len(allowed))
        t_qd.append(time.perf_counter() - t0)
        dense_same += a[:20] == b[:20]
        mem_top = [h["doc_id"] for h in mem.search(q, k=4)]
        mem._qdrant = qd
        qd_top = [h["doc_id"] for h in mem.search(q, k=4)]
        mem._qdrant = None
        hybrid_same += mem_top == qd_top
        if a[:20] != b[:20] or mem_top != qd_top:
            diffs.append({"query": q[:100], "memory_top4": mem_top, "qdrant_top4": qd_top})
    n = len(queries)
    ms = lambda xs: round(statistics.median(xs) * 1000, 3)  # noqa: E731
    out = {
        "collection": qd.collection, "points": len(mem._docs), "embedder": mem.embedder.name, "queries": n,
        "dense_top20_identical": f"{dense_same}/{n}", "hybrid_top4_identical": f"{hybrid_same}/{n}",
        "median_dense_ms": {"memory": ms(t_mem), "qdrant": ms(t_qd)}, "diffs": diffs,
    }
    write_results(get_settings().evals_dir / "results" / "qdrant_parity.json", out, n=n, retrieval_config="qdrant_parity")
    return out


if __name__ == "__main__":
    r = main()
    print({k: v for k, v in r.items() if k != "diffs"})
    for d in r["diffs"]:
        print(" ", d)
