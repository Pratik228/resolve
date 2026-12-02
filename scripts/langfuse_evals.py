"""Run the golden suite and the escalation set with tracing on, and attach eval scores to each trace.

    make langfuse-evals     # OTEL_EXPORTER=langfuse RESOLVE_ENV=eval RESOLVE_LLM=replay

In Langfuse: Tracing -> filter environment=eval, tag eval:escalation (or eval:golden), then add the
score columns (escalation_correct, action_correct, faithful, ...) and sort by them to find failures.
"""
from evals import escalation
from evals.harness import ensure_data, load_golden, run_case
from resolve.obs import scores
from resolve.obs.tracing import flush as flush_traces

if not scores.enabled():
    raise SystemExit("set OTEL_EXPORTER=langfuse and LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY")
ensure_data()
rows = [run_case(c, auto_approve=True) for c in load_golden()]
flush_traces()
print(f"golden: {len(rows)} traces, action_ok {sum(bool(r['action_ok']) for r in rows)}/{len(rows)}", scores.flush())
s = escalation.run()  # traces + scores of its own
print(f"escalation: merged acc {s['merged']['accuracy']}, llm acc {s['llm']['accuracy']}")
