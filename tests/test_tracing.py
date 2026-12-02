"""The trace exporter must never ship PII, and observation names must stay stable (Langfuse keys on them)."""
import json

import pytest

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

import resolve.obs.tracing as tracing  # noqa: E402
from resolve.db.seed import reset_ledger  # noqa: E402
from resolve.graph.runner import run_ticket  # noqa: E402

STABLE = {"resolve-ticket", "redact-pii", "scan-injection", "classify-ticket", "plan-tools", "retrieve-context",
          "lookup-account", "decide-payout", "draft-reply", "validate-reply", "await-approval", "finalize-ticket",
          "escalate-ticket"}


@pytest.fixture
def spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_ready", True)
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer("test"))
    return exporter


def test_no_pii_in_exported_spans_and_names_are_stable(spans):
    reset_ledger("cus_014")
    state = run_ticket("Charged twice this month, refund me. I'm at noah.private@gmail.com or +1 415 555 0199.",
                       "cus_014", auto_approve=True)
    finished = spans.get_finished_spans()
    blob = json.dumps([dict(s.attributes) for s in finished])
    assert {s.name for s in finished} <= STABLE
    assert "noah.private@gmail.com" not in blob and "415 555 0199" not in blob
    customer = state["tool_results"]["get_customer"]
    assert customer["email"] not in blob and customer["name"] not in blob  # ledger identity is dropped too
    assert "[EMAIL_1]" in blob  # the placeholder survives, so the trace stays readable
    root = next(s for s in finished if s.name == "resolve-ticket")
    assert root.attributes["langfuse.observation.type"] == "agent"
    assert root.attributes["langfuse.session.id"] == state["ticket_id"]
    assert state["trace_id"] == format(root.context.trace_id, "032x")
