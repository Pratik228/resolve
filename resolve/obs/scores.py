"""Eval scores -> Langfuse, attached to the exact trace the eval case produced.

Traces show WHAT the agent did; scores say WHETHER it was right. With both in Langfuse you can filter
"escalation_correct = 0" and open the failing trace in one click, instead of reading eval JSON.

Only active when OTEL_EXPORTER includes "langfuse" (same switch as tracing) and keys are set.
Scores go in batches to POST /api/public/scores (body is a JSON array). Each score id is derived from
trace id + score name, so re-posting the same score updates it instead of duplicating it (idempotency key).
A trace does not need to exist yet: Langfuse links the score when the trace arrives.
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import os

_buffer: list[dict] = []
_registered = False


def enabled() -> bool:
    from resolve.config import get_settings

    st = get_settings()
    modes = {m.strip().lower() for m in os.environ.get("OTEL_EXPORTER", "off").split(",")}
    return "langfuse" in modes and bool(st.langfuse_public_key and st.langfuse_secret_key)


def score(trace_id: str | None, name: str, value: float | bool | str, comment: str | None = None,
          data_type: str | None = None) -> None:
    """Queue one trace-level score. bool -> BOOLEAN (1/0), str -> CATEGORICAL, number -> NUMERIC."""
    global _registered
    if not trace_id or not enabled():
        return
    if data_type is None:
        data_type = "BOOLEAN" if isinstance(value, bool) else "CATEGORICAL" if isinstance(value, str) else "NUMERIC"
    body = {
        "id": hashlib.sha256(f"{trace_id}:{name}".encode()).hexdigest()[:32],
        "traceId": trace_id,
        "name": name,
        "dataType": data_type,
        "value": float(value) if not isinstance(value, str) else value,
        "environment": os.environ.get("RESOLVE_ENV", "development"),
    }
    if comment:
        body["comment"] = comment[:500]
    _buffer.append(body)
    if not _registered:
        atexit.register(flush)
        _registered = True


def flush() -> dict:
    """Send queued scores. Returns {"sent": n, "status": [...]}; never raises (evals must not fail on telemetry)."""
    import httpx

    from resolve.config import get_settings

    if not _buffer:
        return {"sent": 0, "status": []}
    st = get_settings()
    host = (os.environ.get("LANGFUSE_BASE_URL") or st.langfuse_host).rstrip("/")
    auth = base64.b64encode(f"{st.langfuse_public_key}:{st.langfuse_secret_key}".encode()).decode()
    sent, statuses = 0, []
    while _buffer:
        batch = _buffer[:100]
        try:
            r = httpx.post(f"{host}/api/public/scores", json=batch, timeout=20,
                           headers={"Authorization": f"Basic {auth}"})
            statuses.append(r.status_code)
            if r.status_code == 207:  # partial: report, do not retry (docs: never auto-retry a 207)
                print("langfuse scores: partial accept", r.text[:300])
        except httpx.HTTPError as e:
            statuses.append(str(e)[:80])
        sent += len(batch)
        del _buffer[:100]
    return {"sent": sent, "status": statuses}
