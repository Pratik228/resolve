"""Eval scores must be no-ops without Langfuse, typed correctly, and idempotent per trace + name."""
import resolve.obs.scores as scores


def test_noop_when_langfuse_disabled(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER", "off")
    scores._buffer.clear()
    scores.score("a" * 32, "escalation_correct", True)
    assert scores._buffer == []


def test_types_and_stable_ids(monkeypatch):
    monkeypatch.setattr(scores, "enabled", lambda: True)
    monkeypatch.setattr(scores, "_registered", True)
    scores._buffer.clear()
    scores.score("t1", "escalation_correct", False, "gold=True")
    scores.score("t1", "escalation_outcome", "fn")
    scores.score("t1", "retrieval_recall_at_4", 0.5)
    scores.score("t1", "escalation_correct", True)  # re-score: same id, so Langfuse updates instead of duplicating
    b = scores._buffer
    assert [x["dataType"] for x in b] == ["BOOLEAN", "CATEGORICAL", "NUMERIC", "BOOLEAN"]
    assert b[0]["value"] == 0.0 and b[1]["value"] == "fn" and b[0]["comment"] == "gold=True"
    assert b[0]["id"] == b[3]["id"] != b[1]["id"]
    scores._buffer.clear()
