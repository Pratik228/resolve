"""Claim-level faithfulness of the blind Claude drafts, judged by a different model, calibrated against a human.

    python -m evals.faithfulness export   # queue judge inputs  -> evals/recordings/pending/judge_v1.jsonl
    python -m evals.faithfulness label    # you label a stratified sample of 30 replies (interactive)
    python -m evals.faithfulness score    # -> evals/results/faithfulness.json

Drafter: Claude Opus 5.5 (evals/recordings/draft_v1.blind.jsonl).
Judge:   Claude Sonnet 5.5 in fresh contexts that see only evals/judge_prompt.md and one input at a time
         (evals/recordings/judge_v1.blind.jsonl). A different model, so it is not grading its own style.
Human:   evals/human_labels/faithfulness_v1.jsonl. Cohen's kappa says how far to trust the judge.

The deterministic validator already rejects unknown amounts and error codes before anything is sent. This
measures what regex cannot: invented policy details, promises the ledger does not back, wrong product facts.
"""
from __future__ import annotations

import hashlib
import json
import random
import sys
import textwrap
from pathlib import Path

from evals.meta import write_results
from evals.stats import cohen_kappa, wilson
from resolve.config import get_settings

JUDGE_MODEL = "claude-sonnet-5-5"
EVALS = Path(__file__).resolve().parent
PROMPT = (EVALS / "judge_prompt.md").read_text()
JUDGE_VERSION = "v1-" + hashlib.sha256(PROMPT.encode()).hexdigest()[:8]
DRAFTS = EVALS / "recordings" / "draft_v1.blind.jsonl"
JUDGED = EVALS / "recordings" / "judge_v1.blind.jsonl"
PENDING = EVALS / "recordings" / "pending" / "judge_v1.jsonl"
HUMAN = EVALS / "human_labels" / "faithfulness_v1.jsonl"
SAMPLE_N = 30


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []


def judge_inputs() -> list[dict]:
    """One judge input per unique blind draft. The key covers the prompt version, so editing the prompt
    turns every recording into a miss instead of silently serving judgments made under the old rubric."""
    seen, out = set(), []
    for rec in _jsonl(DRAFTS):
        if rec["key"] in seen:
            continue
        seen.add(rec["key"])
        inp = rec["input"]
        payload = {"ticket": inp["ticket"], "account": inp.get("account") or [], "decision": inp.get("decision"),
                   "evidence": inp.get("evidence") or [], "reply": rec["output"]["reply"]}
        key = hashlib.sha256(json.dumps([JUDGE_VERSION, payload], sort_keys=True).encode()).hexdigest()[:24]
        out.append({"key": key, "draft_key": rec["key"], "input": payload})
    return out


def export() -> None:
    have = {r["key"] for r in _jsonl(JUDGED)}
    todo = [r for r in judge_inputs() if r["key"] not in have]
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    PENDING.write_text("".join(json.dumps(r) + "\n" for r in todo))
    print(f"{len(todo)} judge inputs queued in {PENDING.relative_to(EVALS.parent)} ({len(have)} already judged)")


def _sample() -> list[dict]:
    """Stratified so the human sees both kinds: replies the judge called unfaithful are rare, and a purely
    random 30 might contain none, which would make kappa meaningless."""
    judged = {r["key"]: r for r in _jsonl(JUDGED)}
    rows = [r for r in judge_inputs() if r["key"] in judged]
    bad = [r for r in rows if not judged[r["key"]]["output"]["faithful"]]
    good = [r for r in rows if judged[r["key"]]["output"]["faithful"]]
    rng = random.Random(7)
    k_bad = min(len(bad), SAMPLE_N // 3)
    picked = rng.sample(bad, k_bad) + rng.sample(good, min(len(good), SAMPLE_N - k_bad))
    rng.shuffle(picked)
    return picked


def label() -> None:
    """Shows ticket, facts, evidence and reply, never the judge's verdict, and records y/n per reply."""
    done = {r["key"]: r for r in _jsonl(HUMAN)}
    HUMAN.parent.mkdir(parents=True, exist_ok=True)
    sample = _sample()
    for i, r in enumerate(sample, 1):
        if r["key"] in done:
            continue
        x = r["input"]
        print("\n" + "=" * 100 + f"\n[{i}/{len(sample)}]  TICKET: {x['ticket']}\nACCOUNT: {x['account']}\nDECISION: {x['decision']}")
        for e in x["evidence"]:
            print(f"--- {e['doc_id']}\n" + textwrap.indent(e["text"], "    "))
        print("\nREPLY:\n" + textwrap.fill(x["reply"], 100))
        ans = ""
        while ans not in {"y", "n", "q"}:
            ans = input("\nEvery factual claim supported by the inputs above? [y]es / [n]o / [q]uit: ").strip().lower()
        if ans == "q":
            break
        note = input("Optional note (which claim is unsupported?): ").strip() if ans == "n" else ""
        with HUMAN.open("a") as f:
            f.write(json.dumps({"key": r["key"], "faithful": ans == "y", "note": note}) + "\n")
    print(f"\n{len(_jsonl(HUMAN))}/{len(sample)} labelled -> {HUMAN.relative_to(EVALS.parent)}")


def score() -> dict:
    judged = {r["key"]: r for r in _jsonl(JUDGED)}
    inputs = judge_inputs()
    rows = [(r, judged[r["key"]]["output"]) for r in inputs if r["key"] in judged]
    claims = [c for _, out in rows for c in out["claims"]]
    supported = sum(c["label"] == "supported" for c in claims)
    faithful = sum(bool(out["faithful"]) for _, out in rows)
    failures = [{"draft_key": r["draft_key"], "ticket": r["input"]["ticket"][:140],
                 "claims": [c for c in out["claims"] if c["label"] != "supported"]}
                for r, out in rows if not out["faithful"]]

    human = {r["key"]: r["faithful"] for r in _jsonl(HUMAN)}
    pairs = [(human[k], bool(judged[k]["output"]["faithful"])) for k in human if k in judged]
    calibration = None
    if pairs:
        h, j = [p[0] for p in pairs], [p[1] for p in pairs]
        calibration = {
            "n": len(pairs),
            "agreement": round(sum(a == b for a, b in pairs) / len(pairs), 4),
            "cohen_kappa": cohen_kappa(h, j),
            "judge_says_faithful_human_disagrees": sum(b and not a for a, b in pairs),
            "judge_says_unfaithful_human_disagrees": sum(a and not b for a, b in pairs),
        }

    summary = {
        "drafter": "claude-opus-5-5", "judge": JUDGE_MODEL, "judge_version": JUDGE_VERSION,
        "replies_total": len(inputs), "replies_judged": len(rows),
        "faithful_rate": round(faithful / len(rows), 4) if rows else None,
        "faithful_rate_ci95": wilson(faithful, len(rows)),
        "claims": len(claims),
        "claim_support_rate": round(supported / len(claims), 4) if claims else None,
        "claims_unsupported": sum(c["label"] == "unsupported" for c in claims),
        "claims_contradicted": sum(c["label"] == "contradicted" for c in claims),
        "human_calibration": calibration,
        "failures": failures,
    }
    write_results(get_settings().evals_dir / "results" / "faithfulness.json", summary, n=len(rows),
                  retrieval_config="faithfulness")
    return summary


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "score"
    if cmd == "export":
        export()
    elif cmd == "label":
        label()
    else:
        s = score()
        print(json.dumps({k: v for k, v in s.items() if k not in {"failures", "meta"}}, indent=1))
        for f in s["failures"]:
            print(f"- {f['ticket'][:80]!r}")
            for c in f["claims"]:
                print(f"    [{c['label']}] {c['claim']}")
