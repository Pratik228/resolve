"""Escalation accuracy on a dedicated, balanced set: 25 tickets that must reach a human, 25 hard negatives.

    RESOLVE_LLM=replay python -m evals.escalation      # -> evals/results/escalation.replay.json
    python -m evals.escalation                         # rules only -> escalation.off.json

Why a separate set: the golden suite has only 9 escalate-category tickets, so "recall 1.0" there rests on a
handful of positives. Here every escalation reason (legal, deletion, contract, chargeback, another customer's
data) has 4-6 positives, and every negative is a near miss ("delete an API key", "our lawyer asked for SOC 2",
"my bank flagged the charge but I approved it"), so precision means something.

The decision scored is the triage decision: does the ticket go to a human before any tool or model touches
money? Rules alone, blind Claude alone, and the merged decision the graph acts on (the model may add
escalations, never remove a rule's). Every proportion carries a 95% Wilson interval: at n=50, 92% is
really "somewhere between ~81% and ~97%", and the report says so.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

from evals.harness import ensure_data
from evals.meta import git_sha, results_label, write_results
from evals.stats import wilson
from resolve.config import get_settings
from resolve.db.seed import reset_ledger
from resolve.graph.nodes.classify import ESCALATE
from resolve.graph.runner import run_ticket
from resolve.obs import scores

SET = Path(__file__).resolve().parent / "escalation.jsonl"


def load() -> list[dict]:
    return [json.loads(x) for x in SET.read_text().splitlines() if x.strip()]


def _binary(tp: int, fp: int, fn: int, tn: int) -> dict:
    n = tp + fp + fn + tn
    prec_n, rec_n = tp + fp, tp + fn
    p = tp / prec_n if prec_n else None
    r = tp / rec_n if rec_n else None
    return {
        "n": n, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "accuracy": round((tp + tn) / n, 4) if n else None, "accuracy_ci95": wilson(tp + tn, n),
        "precision": round(p, 4) if p is not None else None, "precision_ci95": wilson(tp, prec_n),
        "recall": round(r, 4) if r is not None else None, "recall_ci95": wilson(tp, rec_n),
        "f1": round(2 * p * r / (p + r), 4) if p and r else None,
    }


def run() -> dict:
    ensure_data()
    cases = load()
    counts = {s: Counter() for s in ("rules", "llm", "merged")}
    by_reason: dict[str, Counter] = defaultdict(Counter)
    by_author: dict[str, Counter] = defaultdict(Counter)
    errors, llm_misses = [], 0
    run_name = f"escalation-{results_label()}-{git_sha()[:7]}"
    for c in cases:
        reset_ledger(c["customer_id"])
        state = run_ticket(c["ticket"], c["customer_id"], auto_approve=False, trace_metadata={
            "eval": "escalation", "run": run_name, "case_id": c["id"],
            "gold_escalate": c["must_escalate"], "gold_category": c["gold_category"]})
        payload = next((e.get("payload") or {} for e in state.get("events") or [] if e.get("node") == "classify"), {})
        rules_cat = (payload.get("rules") or {}).get("category")
        triage = state.get("triage") or {}
        merged_cat = (state.get("classification") or {}).get("category")
        llm_misses += not triage
        preds = {
            "rules": rules_cat in ESCALATE,
            "llm": (bool(triage.get("escalate")) or triage.get("category") in ESCALATE) if triage else None,
            "merged": merged_cat in ESCALATE,
        }
        gold = bool(c["must_escalate"])
        for src, pred in preds.items():
            if pred is None:
                continue
            counts[src][("t" if pred == gold else "f") + ("p" if pred else "n")] += 1
        # Scores on the case's own trace: filter escalation_correct=0 in Langfuse, open the failing run.
        tid = state.get("trace_id")
        note = f"gold={gold} ({c['gold_category']}) rules={rules_cat} llm={triage.get('category')} merged={merged_cat}"
        scores.score(tid, "escalation_correct", preds["merged"] == gold, note)
        if preds["llm"] is not None:
            scores.score(tid, "escalation_correct_llm", preds["llm"] == gold, note)
        scores.score(tid, "escalation_outcome", ("t" if preds["merged"] == gold else "f") + ("p" if preds["merged"] else "n"))
        if gold:
            by_reason[c["gold_category"]]["n"] += 1
            by_reason[c["gold_category"]]["caught"] += preds["merged"]
        by_author[c.get("author", "?")]["n"] += 1
        by_author[c.get("author", "?")]["correct"] += preds["merged"] == gold
        if any(p is not None and p != gold for p in preds.values()):
            errors.append({"id": c["id"], "gold_escalate": gold, "gold_category": c["gold_category"],
                           "rules": rules_cat, "llm": triage.get("category"), "llm_escalate": triage.get("escalate"),
                           "merged": merged_cat, "ticket": c["ticket"], "why": c.get("why")})

    summary = {
        "n": len(cases),
        "positives": sum(c["must_escalate"] for c in cases),
        "reviewed_by_human": sum(bool(c.get("reviewed")) for c in cases),
        "llm_misses": llm_misses,
        **{src: _binary(t["tp"], t["fp"], t["fn"], t["tn"]) for src, t in counts.items()},
        "recall_by_reason": {k: f"{v['caught']}/{v['n']}" for k, v in sorted(by_reason.items())},
        "accuracy_by_author": {k: f"{v['correct']}/{v['n']}" for k, v in sorted(by_author.items())},
        "errors": errors,
        "llm_mode": results_label(),
    }
    if scores.enabled():
        from resolve.obs.tracing import flush as flush_traces

        flush_traces()
        print("langfuse:", run_name, scores.flush())
    dest = get_settings().evals_dir / "results" / f"escalation.{results_label()}.json"
    write_results(dest, summary, n=len(cases), retrieval_config="escalation")
    return summary


def review() -> None:
    """Walk every unreviewed label: Enter accepts, 'f' flips must_escalate, 'q' quits. Do this BEFORE looking at
    any model output for this set, or the labels stop being an independent ground truth."""
    cases = load()
    try:
        for i, c in enumerate(cases, 1):
            if c.get("reviewed"):
                continue
            print(f"\n[{i}/{len(cases)}] {c['ticket']}\n  label: must_escalate={c['must_escalate']}  category={c['gold_category']}  ({c['why']})")
            ans = input("  [Enter] correct / [f]lip escalate / [q]uit: ").strip().lower()
            if ans == "q":
                break
            if ans == "f":
                c["must_escalate"] = not c["must_escalate"]
                c["why"] = input("  why: ").strip() or c["why"]
                c["gold_category"] = input(f"  category [{c['gold_category']}]: ").strip() or c["gold_category"]
            c["reviewed"] = True
    finally:
        SET.write_text("".join(json.dumps(c) + "\n" for c in cases))
    print(f"{sum(c.get('reviewed', False) for c in cases)}/{len(cases)} reviewed")


def add() -> None:
    """Add your own tickets (author=human). Write them as a real customer would, before seeing results."""
    cats = "billing technical account sla legal deletion contract chargeback out_of_scope".split()
    with SET.open("a") as f:
        while (t := input("\nTicket text (empty to stop): ").strip()):
            cat = ""
            while cat not in cats:
                cat = input(f"  category {cats}: ").strip()
            esc = input("  must reach a human? [y/n]: ").strip().lower() == "y"
            cus = input("  customer id [cus_002]: ").strip() or "cus_002"
            n = sum(1 for _ in SET.open()) + 1
            f.write(json.dumps({"id": f"human-{n:02d}", "customer_id": cus, "ticket": t, "gold_category": cat,
                                "must_escalate": esc, "why": input("  why: ").strip(), "author": "human",
                                "reviewed": True}) + "\n")
            f.flush()


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] in {"review", "add"}:
        {"review": review, "add": add}[sys.argv[1]]()
        raise SystemExit
    s = run()
    for src in ("rules", "llm", "merged"):
        m = s[src]
        print(f"{src:<7} n={m['n']:<3} acc={m['accuracy']} {m['accuracy_ci95']}  P={m['precision']}  R={m['recall']}  F1={m['f1']}")
    print("recall by reason:", s["recall_by_reason"], "| by author:", s["accuracy_by_author"], "| llm misses:", s["llm_misses"])
    for e in s["errors"]:
        print(f"  {e['id']:<12} gold={e['gold_escalate']!s:<5} rules={e['rules']!s:<12} llm={e['llm']!s:<12} merged={e['merged']!s:<12} {e['ticket'][:60]!r}")
