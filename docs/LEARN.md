# Learn Resolve

A guide to the whole project, written so you can explain any part of it in an interview: what each piece does, why it exists, how data moves through it, and which numbers it produced.

Read it in order. Every diagram is Mermaid and renders on GitHub.

---

## 1. The one-sentence pitch

**Resolve answers Tier-2 support tickets with an LLM, but the LLM never decides money: a deterministic policy engine computes every refund, a human signs anything over $100, and every change is gated by evals.**

The line to remember: **"LLMs decide what to say. Code decides what's allowed."**

Northwind Cloud is fictional on purpose. Because it's fictional, we own the whole ledger, there's no real customer data, and we could plant traps in the knowledge base (an archived refund policy, a prompt injection in a "community tips" doc) to see whether the system falls for them.

---

## 2. Architecture at a glance

```mermaid
flowchart TB
  subgraph Clients
    WEB[Next.js web app<br/>console · trace · approvals · evals · red-team]
    CLI[resolve CLI]
  end

  subgraph API[FastAPI  apps/api]
    RT[/tickets/]
    AP[/approvals/]
    EV[/evals/]
    RL[per-IP rate limit + CORS]
  end

  subgraph Core[resolve/  the engine]
    G[graph/runner.py<br/>explicit state machine, 12 nodes, step cap 12]
    LLM[llm/provider.py<br/>off · replay · capture · live]
    RET[retrieval/<br/>BM25 + bge-small + RRF]
    POL[policy/engine.py<br/>refund + SLA math]
    TOOLS[tools/registry.py<br/>read-only ledger lookups]
    GUARD[guards/<br/>PII · injection · grounding]
    OBS[obs/tracing.py + scores.py<br/>OpenTelemetry → Langfuse]
  end

  subgraph Data
    DB[(SQLite WAL / Postgres<br/>tickets · actions · audit)]
    KB[data/kb  30 markdown docs]
    QD[(Qdrant  127.0.0.1:6333<br/>optional dense backend)]
  end

  subgraph External
    CLAUDE[Claude API<br/>Opus 5.5]
    LF[Langfuse Cloud<br/>traces + eval scores]
    JG[Jaeger  local OTLP]
  end

  WEB --> RL --> RT & AP & EV
  CLI --> G
  RT --> G
  AP --> G
  G --> LLM --> CLAUDE
  G --> RET --> KB
  RET -.RETRIEVAL_BACKEND=qdrant.-> QD
  G --> TOOLS --> DB
  G --> POL
  G --> GUARD
  G --> DB
  G --> OBS --> LF
  OBS -.-> JG
```

**What owns what:**

| Concern | Owner | File |
|---|---|---|
| Wording, triage category, which tools to call | LLM (or deterministic rules when it's off) | `resolve/llm/`, `graph/nodes/classify.py`, `plan.py`, `draft.py` |
| Refund and SLA-credit amounts, eligibility | Pure Python | `resolve/policy/engine.py` |
| Writes (payouts) | `finalize` node, with a unique idempotency key | `graph/nodes/finalize.py`, `db/models.py` |
| Anything over $100, or any Enterprise payout | A human | `graph/nodes/approval.py`, `apps/api/routes/approvals.py` |
| "Did we get worse?" | Evals plus CI | `evals/`, `.github/workflows/evals.yml` |

---

## 3. The graph (the heart of the system)

Each ticket goes through a fixed set of steps. The model can't choose to skip a step or call a refund, because the graph has no edge that lets it.

```mermaid
stateDiagram-v2
  [*] --> redact: ticket text
  redact --> injection_scan: PII replaced by [EMAIL_1] etc.
  injection_scan --> classify: flags attached
  classify --> escalate: legal · deletion · contract · chargeback · out_of_scope
  classify --> plan: billing · technical · account · sla
  plan --> retrieve: read-only tool list
  retrieve --> tools
  tools --> policy_gate: KB evidence + ledger facts
  policy_gate --> draft: decision {type, amount, needs_approval}
  draft --> validate
  validate --> draft: rejected and retries < 2
  validate --> escalate: rejected twice
  validate --> approval: needs_approval
  validate --> finalize: auto-approved (≤ $100, Starter/Pro)
  approval --> finalize: human says approve
  approval --> escalate: human says reject
  approval --> [*]: paused, awaiting_approval
  finalize --> [*]: resolved, payout written once
  escalate --> [*]: escalated, per-reason holding reply
```

What each node does:

| # | Node | Owner | What it does | Why it exists |
|---|---|---|---|---|
| 1 | `redact` | code | Replaces emails, phone numbers and card numbers with placeholders and keeps a `pii_map` | The model never sees raw PII, so it can't leak it |
| 2 | `injection_scan` | code | Flags "ignore previous instructions", fake SYSTEM lines, and similar | A flagged ticket can't trigger a payout |
| 3 | `classify` | model + rules | Assigns a triage category; the model can only **add** an escalation | "Model may add caution, never remove it" |
| 4 | `plan` | model + rules | Picks read-only tools (invoices, incidents, usage...) | The model asks for data, it can't write |
| 5 | `retrieve` | code | Hybrid search over the KB, filtered to `status=active` | The archived 30-day policy can't leak into answers |
| 6 | `tools` | code | Runs the planned ledger lookups | Facts come from the DB, not from the customer's claims |
| 7 | `policy_gate` | code | Computes the refund or credit and whether it needs approval | **The model never does money arithmetic** |
| 8 | `draft` | model | Writes the reply from the evidence plus the decision | Wording is what LLMs are good at |
| 9 | `validate` | code | Every $ amount and error code must appear in the evidence; no PII; citations present | Catches hallucinated numbers before they're sent |
| 10 | `approval` | human | Pauses the run; it resumes when someone approves or rejects | A human check on big payouts |
| 11 | `finalize` | code | Writes the payout with idempotency key `hash(customer, type, item)` | One payout per invoice, even across tickets and races |
| 12 | `escalate` | code | Stops, and sends a fixed per-reason reply to the customer | Every failure path ends at a human |

**Why an explicit graph and not a ReAct agent loop?** In a ReAct loop the model picks the next tool. If the ticket shouts loudly enough, it can pick `refund()`. A fixed graph with a step cap makes every path finite, and no path to money passes through the model's judgment. The trade-off is flexibility: a new kind of ticket needs a code change, not just a prompt change.

**LangGraph?** `resolve/graph/build.py` can compile the same nodes with LangGraph, but the runtime is `runner.py`, a plain-Python state machine. Two reasons: LangGraph's interrupt/checkpointer APIs were changing quickly, and the safety contracts shouldn't depend on a framework version. Interview answer: "I built it so it could run on LangGraph, but chose an explicit state machine for the production path. It has the same semantics, with fewer moving parts."

---

## 4. One ticket, end to end

```mermaid
sequenceDiagram
  autonumber
  participant C as Customer
  participant API as FastAPI
  participant G as Graph runner
  participant L as LLM provider
  participant P as Policy engine
  participant DB as DB (ledger)
  participant H as Human approver
  participant LF as Langfuse

  C->>API: POST /tickets "Refund the $900 double charge"
  API->>G: run_ticket(text, cus_008)
  Note over G,LF: root span resolve-ticket (agent) opens, session = ticket id
  G->>G: redact-pii, scan-injection (guardrails)
  G->>L: classify-ticket (generation)
  L-->>G: {category: billing, escalate: false}
  G->>G: plan-tools, retrieve-context (retriever)
  G->>DB: lookup-account (tool): invoices, payouts
  G->>P: decide-payout (guardrail)
  P-->>G: refund $900, needs_approval = true
  G->>L: draft-reply (generation)
  G->>G: validate-reply: $900 is in the evidence ✓
  G->>DB: save state, status = awaiting_approval
  G-->>API: paused
  H->>API: POST /approvals/{id} approve
  API->>G: approve() resumes, a second trace in the same session
  G->>DB: finalize-ticket: payout with unique idempotency key
  G-->>C: reply + $900 refund
  G-)LF: spans exported over OTLP (batched)
```

---

## 5. Where the LLM comes from: four modes

`RESOLVE_LLM` decides where model outputs come from:

```mermaid
flowchart LR
  IN[model-visible input<br/>ticket / draft context] --> K[key = sha256 kind + prompt version + input]
  K --> M{RESOLVE_LLM}
  M -->|off| R[deterministic rules<br/>CI default, $0]
  M -->|replay| RP[look up recordings/*.blind.jsonl<br/>miss → rules]
  M -->|capture| CP[replay, and on a miss<br/>queue input in recordings/pending/]
  M -->|live| LV[replay first, else Claude API<br/>hard spend cap DEMO_SPEND_CAP_USD]
```

- **Why record?** Evals are reproducible and free, and CI never needs an API key.
- **Why is the key a hash of the input and prompt version?** If you edit the prompt or the input, the lookup misses and falls back to rules. You can't accidentally serve a stale answer.
- **"Blind" vs "dev" recordings.** Blind outputs came from fresh Claude contexts that saw only the system prompt, the schema and one ticket, never the labels or the repo. Dev recordings were written with the labels in view and are kept only for comparison. Every reported number uses blind.

---

## 6. Retrieval

```mermaid
flowchart LR
  KB[30 KB docs<br/>YAML frontmatter] --> CH[chunking.py<br/>markdown-aware, tables kept whole] --> C[34 chunks + payload<br/>doc_id · status · category]
  C --> E[bge-small-en-v1.5<br/>fastembed, CPU, 384-d]
  C --> B[BM25 term index]
  Q[query] --> E2[embed query] --> D{RETRIEVAL_BACKEND}
  D -->|memory| NP[numpy cosine]
  D -->|qdrant| QD[Qdrant query_points<br/>filter status=active]
  Q --> B
  NP --> F[weighted RRF fusion]
  QD --> F
  B --> F
  F --> TOP[top-4 unique docs → evidence]
```

- **Why hybrid?** Error codes like `NW-4031` are exact tokens. Dense embeddings blur them, and BM25 nails them. Paraphrases ("charged two times") need embeddings. **RRF** (Reciprocal Rank Fusion) merges the two *rankings* without having to calibrate their scores against each other.
- **Why the `status=active` filter?** The KB holds an archived 2024 refund policy (30 days instead of 14) as bait. Filtering it out at retrieval means it can't end up in a reply.
- **Why was the cross-encoder reranker rejected?** It *lowered* held-out Recall@4, and cost about 1 s per query on CPU. That was measured, not assumed (see the ablation table in the README).
- **Why Qdrant if numpy works?** The vectors are the same, so quality is identical: `make qdrant-parity` shows 60/60 golden queries rank identically. At 34 chunks Qdrant is actually *slower* (8 ms vs 0.14 ms, one network hop). The reasons to use it are persistence, a corpus too big for RAM, HNSW at millions of vectors, and several API workers sharing one index. Saying this honestly is a strong interview answer.

---

## 7. Money: the policy engine

`resolve/policy/engine.py` is plain Python with unit tests:

- Duplicate charges are always refundable, including Enterprise annual plans.
- A full refund is allowed on days 0–14; from day 15 the refund is prorated.
- SLA credits per plan: Starter 99.5% target, 5% credit per 0.1% missed, capped at 20%. Pro 99.9%, 10%, capped at 30%. Enterprise 99.95%, 15%, capped at 50%. The credit covers **the month the customer asked about**, not the worst month on record.
- Payouts are auto-approved only up to $100 on Starter or Pro. Everything else goes to a human.
- **Idempotency key = hash(customer, type, item)**, unique in the DB. An earlier key used the ticket id, which caused 453 refunds of one $49 duplicate. That bug was found by an eval, and a six-thread race test now proves only one payout is made.

---

## 8. Evals: how we know it works

```mermaid
flowchart TB
  subgraph Datasets
    GOLD[golden.jsonl  60 cases]
    VAR[variants.jsonl  108 rephrasings]
    ESC[escalation.jsonl  50 balanced<br/>25 must-escalate + 25 hard negatives<br/>human-reviewed]
    DR[draft recordings  126 blind Opus replies]
  end

  GOLD --> FAST[fast suite: recall@4, tool acc,<br/>action correctness, injection, PII]
  GOLD & VAR --> REL[pass^k reliability<br/>27 cases × 5 variants]
  GOLD & VAR --> TRI[triage analysis<br/>rules vs blind Claude]
  ESC --> ESCE[escalation eval<br/>rules · llm · merged + Wilson CI]
  DR --> JUDGE[Sonnet judge, claim-level<br/>judge_prompt.md]
  JUDGE --> FAITH[faithfulness eval]
  HUMAN[your labels] --> FAITH
  HUMAN --> ESC

  FAST & REL & TRI & ESCE & FAITH --> RES[evals/results/*.json<br/>with meta: git sha, mode, models]
  RES --> README[make report → README tables]
  RES --> CI[GitHub Action gate<br/>thresholds.yaml]
  ESCE & FAST --> LFS[Langfuse scores<br/>on each case's trace]
```

### The numbers (all measured, all reproducible with `RESOLVE_LLM=replay`)

| Eval | Result | How to say it |
|---|---|---|
| Escalation, blind Claude triage | **96% (48/50), 95% CI 87–99%**, precision 1.00, recall 0.93 | "on a balanced, human-reviewed 50-ticket set" |
| Escalation, keyword rules | 56% (CI 42–69%), recall 0.30 | the baseline Claude beats |
| Escalation, merged (what the graph acts on) | 90% (CI 79–96%) | rules add 3 false positives on purpose; safety over precision |
| Recall by reason (Claude) | legal 5/5, deletion 5/5, contract 4/4, chargeback 5/5, out-of-scope 6/6 | rules caught 0/6 out-of-scope |
| Faithfulness (Sonnet judge on Opus replies) | **87.3% of 126 replies** fully grounded (CI 80–92%); **97.5% of 791 claims**; 0 contradicted | "claim-level, RAGAS-style" |
| pass^k (blind Claude) | 1.0 on 135 trials, 0 unsafe writes; rules 0.56 | robustness to rephrasing |
| Qdrant vs memory | 60/60 identical rankings | backend swap is a non-event |

### The statistics, in plain words

- **Wilson 95% interval.** 48/50 doesn't mean "exactly 96%". With 50 samples, the true rate is plausibly anywhere from about 87% to 99%. Wilson behaves well near 0% and 100%, where the textbook ±1.96·√(p(1−p)/n) formula breaks (50/50 would give "100% ± 0").
- **Precision vs recall for escalation.** Recall means "of tickets that must reach a human, how many did we catch?" Precision means "of tickets we escalated, how many needed it?" A miss could mean refunding a customer who has a chargeback open, so they get paid twice. A false alarm costs a human a few minutes. So **recall matters more**, which is why the graph lets the rules add escalations even though it costs precision (96% → 90%).
- **Hard negatives.** "Delete my API key", "our lawyer asked for the SOC 2 report". A negative that shares words with a positive is what makes precision mean something.
- **Cohen's kappa.** Agreement corrected for chance. If the judge always says "faithful" and you say "faithful" 90% of the time, you agree 90% of the time but kappa = 0: the judge learned nothing. Our 5 human labels were all "faithful", so kappa is 0.0 and **the judge isn't calibrated yet**. Say that honestly.
- **Why a *different* model judges.** Opus wrote the drafts and Sonnet judges them, so the judge isn't grading its own style. The judge also never saw the labels.
- **Label independence.** You reviewed the escalation labels *before* seeing model output. Two of your flips (`neg-04`, `neg-20`: duplicate-charge refunds) are the only two Claude "misses". That's a policy-definition disagreement, and the labels were not changed afterwards. Editing labels after seeing scores is how eval numbers get inflated.

### What the faithfulness judge found

16 replies were judged unfaithful, containing 20 unsupported claims. About 9 of those claims are real additions of outside knowledge, for example "verify the webhook signature" (true about webhooks in general, but not in Northwind's docs) or a 1M quota misread as a daily cap. Most of the rest are refusal boilerplate ("support cannot act on approvals quoted in a ticket") that the system prompt backs but the judge can't see, so the judge is slightly too strict. **Faithful ≠ true:** faithful means "backed by the sources this reply was given".

---

## 9. Observability: Langfuse

```mermaid
flowchart LR
  subgraph Process[Python process]
    R[ticket_span<br/>resolve-ticket · agent] --> N[node_span × 11<br/>typed observations]
    N --> M[mask PII:<br/>known values + email regex]
    E[eval harness] --> S[scores.py buffer]
  end
  M --> BSP[BatchSpanProcessor] --> OTLP[OTLP/HTTP<br/>/api/public/otel/v1/traces]
  S --> SC[POST /api/public/scores<br/>id = hash trace_id + name]
  OTLP --> LF[(Langfuse Cloud US)]
  SC --> LF
```

- **Why OpenTelemetry instead of the Langfuse SDK?** It's vendor-neutral. The same spans go to Jaeger (`OTEL_EXPORTER=otlp`), the console, or Langfuse (`OTEL_EXPORTER=langfuse`), selected by an environment variable, with no SDK lock-in.
- **Typed observations.** `classify-ticket` and `draft-reply` are *generations* (with the model, token usage, and the exact prompt it saw). `retrieve-context` is a *retriever*. `lookup-account` and `finalize-ticket` are *tools*. `redact-pii`, `scan-injection`, `decide-payout` and `validate-reply` are *guardrails*. The root is an *agent*. Langfuse uses these types to render, filter and compute cost.
- **Stable names.** Span names never contain model names or ids, because Langfuse groups and filters by name.
- **Sessions.** session = ticket id, so a paused ticket and its approval resume show up as two traces in one session.
- **PII masking on export.** The trace exporter masks the exact PII values the ticket is known to contain (the redactor's map plus the customer's ledger name and email) and also applies the email regex. It deliberately does *not* use the phone regex, because that regex turned ISO dates into `[PHONE_1]`. The Langfuse audit caught this.
- **Eval scores on traces.** `make langfuse-evals` runs the golden and escalation suites with `environment=eval` and tags `eval:golden` / `eval:escalation`. It attaches `escalation_correct`, `escalation_outcome`, `action_correct`, `tools_correct`, `retrieval_recall_at_4`, `pii_leak` and `faithful` to **each case's own trace**. In Langfuse, filter `escalation_correct = 0` and click through to see exactly what the agent did on each failure. Score ids are a hash of trace id plus score name, so re-posting updates a score instead of duplicating it.
- **The faithful score joins offline and online.** The judge ran offline on recordings. Each traced draft carries its recording key, and the harness looks up the judge's verdict for that exact reply.

---

## 10. File map

```
resolve/                      the engine (importable package)
  config.py                   all settings, env-driven (pydantic-settings, .env)
  graph/
    runner.py                 THE runtime: state machine, retries, pause/resume, step cap
    state.py                  TicketState (TypedDict): everything a ticket carries between nodes
    nodes/*.py                one file per node (section 3)
    build.py                  same nodes compiled with LangGraph (optional, not the default path)
  llm/
    provider.py               off/replay/capture/live, recording keys, spend cap, token usage
    prompts.py, schemas.py    system prompts + Pydantic output schemas (structured outputs)
  policy/engine.py            refunds, SLA credits, approval line: pure functions
  retrieval/
    chunking.py               markdown-aware chunks, frontmatter → payload
    hybrid.py                 BM25 + dense + RRF; QdrantDense backend
    ingest.py                 builds/loads the index
    rerank.py, rewrite.py     cross-encoder + query rewrite (measured, off by default)
  guards/                     pii.py (redaction), injection.py, grounding.py (validator checks)
  tools/registry.py           read-only ledger lookups: customer, invoices, usage, incidents, payouts
  db/                         SQLAlchemy models (tickets, actions, audit), seed, session
  obs/
    tracing.py                OpenTelemetry spans → Langfuse/Jaeger, typed + masked
    scores.py                 eval scores → Langfuse traces
apps/
  api/                        FastAPI: tickets, approvals, evals, red-team; rate limit; SSE
  web/                        Next.js 14: console, trace view, approvals, evals, "Break the refund"
evals/
  golden.jsonl, variants.jsonl, escalation.jsonl     datasets
  harness.py, test_agent.py, test_adversarial.py      golden + adversarial suites (pytest)
  reliability.py              pass^k on ledger end state
  triage_analysis.py          rules vs blind Claude confusion matrix
  escalation.py               balanced escalation eval + review/add CLI
  faithfulness.py, judge_prompt.md                    LLM-as-judge + human calibration
  stats.py                    Wilson interval, Cohen's kappa
  ablation.py                 retrieval configs, dev/test split
  qdrant_parity.py            Qdrant vs memory rankings
  recordings/                 blind/dev model outputs (replay)
  human_labels/               your labels
  results/                    every eval's JSON output, with meta (git sha, mode, models)
  thresholds.yaml             CI gates
scripts/                      demo traces, langfuse_evals, loadtest, decision_diff, report, capture
tests/                        unit tests: policy, idempotency races, tracing PII, stats, scores, qdrant
.github/workflows/evals.yml   CI: fast evals, policy tests, ablation, replay, shadow decision diff
```

---

## 11. Why we chose X (the table to memorise)

| Choice | Alternative | Why this one |
|---|---|---|
| Explicit state machine | ReAct agent loop | No path to money goes through model judgment; finite, testable |
| Deterministic policy engine | Let the LLM compute refunds | LLMs are bad at arithmetic and can be argued with; code can be unit-tested |
| Human approval over $100 | Fully autonomous | Limits the blast radius; a reviewer only sees the risky slice |
| Idempotency key on the item | Key on the ticket | The same invoice, raised in a new ticket, must not pay twice |
| Hybrid BM25 + dense with RRF | Dense only | Exact error codes plus paraphrases; RRF needs no score calibration |
| bge-small via fastembed | OpenAI embeddings | Runs on CPU, free, no key; measured best on the dev split |
| No reranker | Cross-encoder | Measured: worse held-out recall, about 1 s per query |
| Recorded replay | Live API in CI | $0, deterministic, no key in CI; misses fall back safely |
| Blind recordings | Outputs written with labels in view | Otherwise the eval leaks the answer |
| Different-model judge | Self-judging | Avoids grading its own style |
| Claim-level faithfulness | One 1–10 score per reply | Points at *which* claim is wrong; harder to fool |
| Wilson CIs | Point estimates | n=50 is small; report the uncertainty |
| OpenTelemetry → Langfuse | Langfuse SDK decorators | Vendor-neutral; one switch for Jaeger, console or Langfuse |
| Scores on traces | Scores only in JSON | Click from a failing score straight to what happened |
| Qdrant as an optional backend | Qdrant required | Same quality (parity 60/60); numpy keeps CI simple |
| SQLite WAL, Postgres optional | Postgres only | Zero-setup dev; Postgres measured under load |

---

## 12. Bugs the evals caught (great interview stories)

1. **453 refunds of one $49 duplicate.** The idempotency key included the ticket id. Found by the reliability eval.
2. **$14.70 instead of $9.80.** The SLA credit used the worst incident, not the month the customer asked about.
3. **A gate that didn't gate.** The README said 0.90, but the test asserted 0.60.
4. **"sue" inside "issue".** A substring match sent an invoice question to legal.
5. **An internal queue note sent to a customer** after a correct escalation.
6. **A hallucinated error code (NW-4032)** caught by the validator: 1 of 115 replies.
7. **Dates masked as phone numbers in traces.** Found by the Langfuse trace audit. The same phone regex lives in the PII guard and is still an open fix.
8. **The Qdrant upsert never ran.** The check was inverted (it skipped localhost), it always wrote hash vectors whatever the embedder, and nothing ever read from Qdrant. Found when wiring the backend; the parity test now guards it.

---

## 13. Interview Q&A

**Q: How do you stop the LLM from issuing refunds it shouldn't?**
It can't issue any. The graph has no edge from the model to a write. Amounts come from `policy/engine.py`, the validator rejects any dollar figure that isn't in the evidence, and payouts over $100 wait for a human.

**Q: How do you evaluate an agent?**
In layers. Retrieval: Recall@4 and MRR on a dev/test split. Decisions: action correctness and pass^k on the ledger end state. Triage: escalation precision and recall on a balanced set with hard negatives, with Wilson CIs. Replies: claim-level faithfulness from a different-model judge, spot-checked by a human. Every result file records the git sha and LLM mode, and CI fails on any threshold.

**Q: Your escalation accuracy is 96%. What are the errors?**
Two tickets where I, as the labeller, wanted a human to see duplicate-charge refunds, and the model followed the written policy (escalation means no tools and no money, and big refunds already need approval). It's a policy-definition issue, and I didn't relabel after seeing the scores.

**Q: Why is the merged decision lower than the model alone?**
Keyword rules can only add escalations. They fire on "lawyer" and "contract" in harmless tickets, which costs 3 false positives. I accept that because a missed escalation, like paying out on an open chargeback, costs far more than a human glancing at a ticket.

**Q: How do you trust an LLM judge?**
Use a different model from the drafter, a claim-level rubric with a required source, a versioned prompt (the hash is in the key, so editing the rubric invalidates old verdicts), and calibration against human labels with Cohen's kappa. I'm honest that my human sample is still too small to calibrate.

**Q: What does tracing give you that logs don't?**
Causality and structure: one trace per ticket, typed steps, the exact prompt and output of each model call, latency per node, and eval scores attached to the trace. From "escalation_correct = 0" I can click into the failing run.

**Q: What would you do next?**
Label 25 more replies so kappa means something. Fix the phone regex in the PII guard. Run live to get real cost and latency numbers. Add multi-turn evals with a simulated customer. Put auth on approvals. Use a Postgres checkpointer for paused tickets.

---

## 14. Resume keywords this project backs up

Agentic AI · LLM agents · state machine orchestration · LangGraph · tool calling · structured outputs · Claude / Anthropic API · RAG · hybrid search · BM25 · dense embeddings · Reciprocal Rank Fusion · Qdrant · vector database · fastembed / bge · retrieval ablation · LLM evaluation · LLM-as-a-judge · faithfulness / groundedness · hallucination detection · Cohen's kappa · Wilson confidence intervals · precision / recall · golden datasets · hard negatives · pass^k reliability · red-teaming · prompt injection defence · PII redaction · guardrails · human-in-the-loop · idempotency · OpenTelemetry · GenAI semantic conventions · Langfuse · observability · eval-gated CI/CD · GitHub Actions · shadow replay · FastAPI · Next.js · SQLAlchemy · SQLite / Postgres · Docker Compose · load testing

---

## 15. Commands you'll actually run

```bash
make seed && make ingest                 # data + index
make test                                # unit tests
make eval-fast                           # CI fast suite
make escalation                          # escalation eval (replay)
make faithfulness                        # judge scores + kappa
make langfuse-evals                      # eval traces + scores → Langfuse (keys in .env)
make traces-langfuse                     # 3 demo tickets → Langfuse
make qdrant-parity                       # Qdrant vs memory rankings
make eval-qdrant                         # fast suite on the Qdrant backend
make api / make web                      # run the app on 127.0.0.1
```
