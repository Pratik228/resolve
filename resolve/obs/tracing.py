"""OpenTelemetry traces for each ticket: one instrumentation, any OTLP backend (Jaeger locally, Langfuse Cloud).

    OTEL_EXPORTER=off (default) | console | otlp | langfuse | otlp,langfuse

Why plain OpenTelemetry instead of a vendor SDK: the spans are vendor-neutral, so Jaeger and Langfuse receive the
same trace and changing vendors is configuration, not a rewrite. Langfuse reads OTLP natively and maps the
``langfuse.*`` attributes set below onto its data model (observation type, input/output, model, usage, session).
Docs: https://langfuse.com/integrations/native/opentelemetry#property-mapping

Trace shape (one trace per graph run; a resume after human approval is a second trace in the same session):

    resolve-ticket                      agent       input: redacted ticket   output: status, reply, decision
      redact-pii                        guardrail
      scan-injection                    guardrail
      classify-ticket                   generation  (chain when the model missed and rules decided)
      plan-tools                        chain
      retrieve-context                  retriever
      lookup-account                    tool
      decide-payout                     guardrail   deterministic policy engine: every dollar amount comes from here
      draft-reply                       generation  (chain for the template fallback)
      validate-reply                    guardrail
      await-approval / finalize-ticket / escalate-ticket

Names are verb-first and stable (Langfuse evaluators, dashboards and saved views key on them), never the model
name: the model is an attribute. Session = ticket id, user = customer id, so the approval round-trip shows up as
one session. PII: raw text and the pii_map never leave the process; customer name/email are dropped from tool
output, and every exported string is passed through the regex redactor again as a safety net.
"""
from __future__ import annotations

import atexit
import base64
import contextvars
import json
import os
import time
from typing import Any

from resolve.guards.pii import EMAIL

_tracer = None
_provider = None
_ready = False
_root: contextvars.ContextVar = contextvars.ContextVar("resolve_root_span", default=None)
_trace_attrs: contextvars.ContextVar = contextvars.ContextVar("resolve_trace_attrs", default=None)
_secrets: contextvars.ContextVar = contextvars.ContextVar("resolve_trace_secrets", default=())

# The graph node that owns each step: code, model or person. Mirrors the trace page colours.
OWNER = {"classify": "model", "draft": "model", "approval": "person"}

# node -> (observation name, Langfuse observation type)
NODES = {
    "redact": ("redact-pii", "guardrail"),
    "injection_scan": ("scan-injection", "guardrail"),
    "classify": ("classify-ticket", "chain"),
    "plan": ("plan-tools", "chain"),
    "retrieve": ("retrieve-context", "retriever"),
    "tools": ("lookup-account", "tool"),
    "policy_gate": ("decide-payout", "guardrail"),
    "draft": ("draft-reply", "chain"),
    "validate": ("validate-reply", "guardrail"),
    "approval": ("await-approval", "span"),
    "finalize": ("finalize-ticket", "tool"),
    "escalate": ("escalate-ticket", "span"),
}
_DROP_KEYS = {"name", "email"}


def _langfuse_exporter():
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    from resolve.config import get_settings

    st = get_settings()
    if not (st.langfuse_public_key and st.langfuse_secret_key):
        print("OTEL_EXPORTER=langfuse but LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY are not set; skipping")
        return None
    host = (os.environ.get("LANGFUSE_BASE_URL") or st.langfuse_host).rstrip("/")
    auth = base64.b64encode(f"{st.langfuse_public_key}:{st.langfuse_secret_key}".encode()).decode()
    # ingestion-version 4: shows up in real time instead of after up to 10 minutes (Langfuse v4 data model)
    return OTLPSpanExporter(endpoint=f"{host}/api/public/otel/v1/traces",
                            headers={"Authorization": f"Basic {auth}", "x-langfuse-ingestion-version": "4"})


def _init():
    global _tracer, _provider, _ready
    _ready = True
    modes = {m.strip().lower() for m in os.environ.get("OTEL_EXPORTER", "off").split(",")} - {"", "off"}
    if not modes:
        return
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor
    except ImportError:
        return
    provider = TracerProvider(resource=Resource.create({"service.name": "resolve", "service.version": "0.3"}))
    if "console" in modes:
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    if "otlp" in modes:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318").rstrip("/")
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces")))
    if "langfuse" in modes and (exp := _langfuse_exporter()) is not None:
        provider.add_span_processor(BatchSpanProcessor(exp))
    trace.set_tracer_provider(provider)
    _provider = provider
    _tracer = trace.get_tracer("resolve.graph")
    atexit.register(flush)  # short-lived scripts (evals, CLI) exit before the batch processor's next tick


def tracer():
    if not _ready:
        _init()
    return _tracer


def flush() -> None:
    if _provider is not None:
        _provider.force_flush(timeout_millis=10_000)


# ----------------------------------------------------------------------------------------------- helpers


def _known_pii(state: dict) -> tuple[str, ...]:
    """The exact PII values this ticket is known to contain: what the redactor found, plus the customer's name and
    email from the ledger lookup."""
    vals = set((state.get("pii_map") or {}).values())
    cust = (state.get("tool_results") or {}).get("get_customer") or {}
    vals |= {str(cust[k]) for k in _DROP_KEYS if cust.get(k)}
    return tuple(sorted((v for v in vals if len(v) >= 3), key=len, reverse=True))


def _mask(value: Any) -> Any:
    """Drop identity fields, replace this ticket's known PII values, and mask any email. Defence in depth: the
    graph already works on redacted text, but an exporter is the easiest place to leak PII to a third party.
    Deliberately not the phone/card regexes: they also match ISO dates and IDs, which would wreck the trace."""
    if isinstance(value, dict):
        return {k: _mask(v) for k, v in value.items() if k not in _DROP_KEYS}
    if isinstance(value, (list, tuple)):
        return [_mask(v) for v in value]
    if isinstance(value, str):
        for secret in _secrets.get():
            value = value.replace(secret, "[REDACTED]")
        return EMAIL.sub("[EMAIL]", value)
    return value


def _json(value: Any) -> str:
    return json.dumps(_mask(value), default=str, ensure_ascii=False)


def _environment() -> str:
    env = os.environ.get("RESOLVE_ENV") or os.environ.get("LANGFUSE_TRACING_ENVIRONMENT") or "development"
    return env.strip().lower()


def _chat(system: str, user: Any) -> list[dict]:
    return [{"role": "system", "content": system},
            {"role": "user", "content": user if isinstance(user, str) else json.dumps(user, default=str)}]


def _io_for(node: str, payload: dict, state: dict) -> tuple[str, Any, Any, dict]:
    """(observation type, input, output, extra attributes) for one finished node: what a reviewer needs to see
    to understand the decision taken at that step, and nothing that identifies the customer."""
    from resolve.llm.prompts import DRAFT_SYSTEM, TRIAGE_SYSTEM

    obs_type = NODES.get(node, (node, "span"))[1]
    ticket = state.get("redacted_text") or ""
    extra: dict[str, Any] = {}
    if node == "redact":
        return obs_type, None, {"redacted_text": ticket, "entities": sorted((state.get("pii_map") or {}).keys())}, extra
    if node == "injection_scan":
        return obs_type, ticket, {"flags": state.get("injection_flags") or []}, extra
    if node == "classify":
        llm = payload.get("llm") if isinstance(payload.get("llm"), dict) else None
        final = {k: payload.get(k) for k in ("category", "urgency")}
        extra["langfuse.observation.metadata.rules_category"] = str((payload.get("rules") or {}).get("category"))
        if llm:
            out = {k: v for k, v in llm.items() if k not in {"model", "source", "usage"}}
            extra |= _generation_attrs(llm.get("model"), llm.get("source"), llm.get("usage"))
            extra["langfuse.observation.metadata.final_category"] = str(final["category"])
            return "generation", _chat(TRIAGE_SYSTEM, {"ticket": ticket}), out, extra
        extra["langfuse.observation.metadata.llm"] = str(payload.get("llm") or "off")
        return obs_type, ticket, {**final, "decided_by": "rules"}, extra
    if node == "plan":
        return obs_type, (state.get("classification") or {}), {"tools": state.get("plan") or []}, extra
    if node == "retrieve":
        docs = [{"doc_id": c.get("doc_id"), "chunk_id": c.get("chunk_id"), "title": c.get("title"),
                 "text": (c.get("text") or "")[:400]} for c in state.get("retrieved") or []]
        extra["langfuse.observation.metadata.rewrite_mode"] = str(payload.get("rewrite_mode"))
        return obs_type, {"query": payload.get("query_original"), "rewritten": payload.get("query_rewritten")}, docs, extra
    if node == "tools":
        # Not gen_ai.tool.name: Langfuse uses it as the observation name, which must stay stable across tickets.
        extra["langfuse.observation.metadata.tools"] = ",".join(state.get("plan") or [])
        return obs_type, {"tools": state.get("plan") or [], "customer_id": state.get("customer_id")}, state.get("tool_results") or {}, extra
    if node == "policy_gate":
        action = state.get("proposed_action")
        extra["langfuse.observation.metadata.decision_type"] = (action or {}).get("type") or "none"
        return obs_type, {"category": (state.get("classification") or {}).get("category")}, action or {"decision": "nothing owed"}, extra
    if node == "draft":
        d = state.get("draft") or {}
        if payload.get("source") in {"replay", "live", "capture"}:
            from resolve.graph.nodes.draft import draft_context

            extra |= _generation_attrs(payload.get("model"), payload.get("source"), payload.get("usage"))
            return "generation", _chat(DRAFT_SYSTEM, draft_context(state)), \
                {"role": "assistant", "content": d.get("text"), "cited_doc_ids": d.get("cited_doc_ids")}, extra
        extra["langfuse.observation.metadata.source"] = "template"
        return obs_type, {"decision": state.get("proposed_action")}, d.get("text"), extra
    if node == "validate":
        v = payload
        ok = all(v.get(k) for k in ("grounded", "policy_ok", "pii_ok", "injection_ok"))
        if not ok:
            extra["langfuse.observation.level"] = "WARNING"
            extra["langfuse.observation.status_message"] = "; ".join(map(str, v.get("reasons") or []))[:500]
        return obs_type, (state.get("draft") or {}).get("text"), v, extra
    if node == "approval":
        return obs_type, state.get("proposed_action"), {"decision": state.get("approval_decision"), "status": state.get("status")}, extra
    if node in {"finalize", "escalate"}:
        return obs_type, payload, {"status": state.get("status"), "reply": state.get("reply")}, extra
    return obs_type, None, payload, extra


def _generation_attrs(model: Any, source: Any, usage: Any) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "langfuse.observation.model.name": str(model or ""),
        "gen_ai.request.model": str(model or ""),
        "gen_ai.provider.name": "anthropic",
        "gen_ai.operation.name": "chat",
        # replay = recorded output served for $0; live = Anthropic API call; capture = replay + queue misses
        "langfuse.observation.metadata.llm_source": str(source or ""),
    }
    if isinstance(usage, dict) and usage:
        attrs["langfuse.observation.usage_details"] = json.dumps(usage)
    return attrs


# ----------------------------------------------------------------------------------------------- spans


class ticket_span:
    """Root observation for one graph run (or one resume after human approval)."""

    def __init__(self, state: dict, operation: str = "invoke_agent"):
        self.state, self.operation, self.span, self.token, self.attrs_token = state, operation, None, None, None

    def __enter__(self):
        t = tracer()
        if t is None:
            return self
        from resolve.config import get_settings

        mode = get_settings().resolve_llm.strip().lower()
        # Trace-level attributes go on EVERY span (Langfuse filters per observation, not just per trace).
        shared = {
            "langfuse.session.id": self.state.get("ticket_id") or "",
            "langfuse.user.id": self.state.get("customer_id") or "anonymous",
            "langfuse.environment": _environment(),
            "langfuse.trace.name": "resolve-ticket",
            "langfuse.trace.tags": [f"llm:{mode}", self.operation.replace("_agent", "")]
            + ([f"eval:{tm['eval']}"] if (tm := self.state.get("trace_metadata") or {}).get("eval") else []),
            "langfuse.trace.metadata.llm_mode": mode,
            "langfuse.release": os.environ.get("GIT_SHA", "dev"),
        }
        for k, v in (self.state.get("trace_metadata") or {}).items():
            shared[f"langfuse.trace.metadata.{k}"] = str(v)
        self.span = t.start_span(
            "resolve-ticket",
            attributes={
                **shared,
                "langfuse.observation.type": "agent",
                "gen_ai.operation.name": self.operation,
                "gen_ai.agent.name": "resolve",
                "gen_ai.conversation.id": self.state.get("ticket_id") or "",
            },
        )
        ctx = self.span.get_span_context()
        self.state["trace_id"] = format(ctx.trace_id, "032x")
        self.token = _root.set(self.span)
        self.attrs_token = _trace_attrs.set(shared)
        return self

    def __exit__(self, *exc):
        if self.span is None:
            return False
        s = self.state
        _secrets.set(_known_pii(s))
        action = s.get("proposed_action") or {}
        category = (s.get("classification") or {}).get("category")
        self.span.set_attribute("langfuse.observation.input", _json(s.get("redacted_text") or ""))
        self.span.set_attribute("langfuse.observation.output", _json(
            {"status": s.get("status"), "reply": s.get("reply"), "decision": action or None}))
        meta = {"status": s.get("status"), "category": category, "decision_type": action.get("type") or "none",
                "amount_usd": action.get("amount_usd") or 0, "needs_approval": bool(action.get("needs_approval")),
                "steps": s.get("step_count"), "cost_usd": round(float(s.get("cost_usd") or 0), 6)}
        for k, v in meta.items():
            self.span.set_attribute(f"langfuse.observation.metadata.{k}", str(v))
        # Filterable at trace level: the outcome a reviewer slices dashboards by.
        self.span.set_attribute("langfuse.trace.metadata.status", str(s.get("status")))
        self.span.set_attribute("langfuse.trace.metadata.category", str(category))
        self.span.set_attribute("resolve.decision.amount_usd", float(action.get("amount_usd") or 0))
        self.span.end()
        _root.reset(self.token)
        _trace_attrs.reset(self.attrs_token)
        return False


def node_span(node: str, event: str, payload: dict[str, Any], duration_ms: float, state: dict) -> None:
    """Record a finished node as a child observation, back-dated to its measured start."""
    t = tracer()
    root = _root.get()
    if t is None or root is None:
        return
    from opentelemetry import trace

    end_ns = time.time_ns()
    start_ns = end_ns - int(duration_ms * 1e6)
    _secrets.set(_known_pii(state))
    obs_type, inp, out, extra = _io_for(node, payload, state)
    attrs: dict[str, Any] = {
        **(_trace_attrs.get() or {}),
        "langfuse.observation.type": obs_type,
        "langfuse.observation.metadata.owner": OWNER.get(node, "code"),
        "langfuse.observation.metadata.event": event,
        "langfuse.observation.metadata.step": str(state.get("step_count")),
        "resolve.node": node,
        **extra,
    }
    if inp is not None:
        attrs["langfuse.observation.input"] = _json(inp)
    if out is not None:
        attrs["langfuse.observation.output"] = _json(out)
    if node == "draft":
        attrs["langfuse.observation.metadata.attempt"] = str(int(state.get("retries") or 0) + 1)
    span = t.start_span(NODES.get(node, (node, ""))[0], context=trace.set_span_in_context(root),
                        start_time=start_ns, attributes=attrs)
    span.end(end_time=end_ns)
