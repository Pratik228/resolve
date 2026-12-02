.PHONY: traces-langfuse faithfulness escalation label-faithfulness review-escalation traces api-traced triage-analysis capture up down seed ingest eval eval-fast ablate api web test policy install snapshot report

up:
	docker compose up -d postgres qdrant redis
	@echo "waiting for healthchecks..."
	@sleep 3
	@docker compose ps

down:
	docker compose down

install:
	python -m venv .venv
	. .venv/bin/activate && pip install -e ".[dev,retrieve]"

seed:
	python -m resolve.db.seed

ingest:
	python -m resolve.retrieval.ingest

eval:
	PYTHONHASHSEED=0 pytest evals/ -q

eval-fast:
	PYTHONHASHSEED=0 pytest evals/ -m fast -q

ablate:
	PYTHONHASHSEED=0 python -m evals.ablation

snapshot:
	PYTHONHASHSEED=0 python -m evals.snapshot

traces:
	docker compose up -d jaeger
	@echo "Jaeger UI: http://127.0.0.1:16686  (run the API with OTEL_EXPORTER=otlp)"

api-traced:
	OTEL_EXPORTER=otlp PYTHONPATH=. uvicorn apps.api.main:app --host 127.0.0.1 --port 8000

triage-analysis:
	RESOLVE_LLM=replay PYTHONHASHSEED=0 python -m evals.triage_analysis

capture:
	RESOLVE_LLM=capture PYTHONHASHSEED=0 python scripts/capture_inputs.py

report:
	python scripts/make_report.py

test:
	PYTHONHASHSEED=0 pytest tests/ -q

api:
	PYTHONPATH=. uvicorn apps.api.main:app --reload --host 127.0.0.1 --port 8000

web:
	cd apps/web && npm install && npm run dev -- --hostname 127.0.0.1 --port 3000

policy:
	pytest tests/test_policy_engine.py -q

cli:
	python -m resolve.cli "I was charged twice this month and the API keeps throwing NW-4031. Refund me." --customer cus_014

faithfulness:
	python -m evals.faithfulness score

label-faithfulness:
	python -m evals.faithfulness label

escalation:
	RESOLVE_LLM=replay PYTHONHASHSEED=0 python -m evals.escalation

review-escalation:
	python -m evals.escalation review

traces-langfuse:   # demo tickets -> Langfuse Cloud (keys in .env)
	OTEL_EXPORTER=langfuse RESOLVE_LLM=replay RESOLVE_ENV=development python scripts/demo_traces.py

langfuse-evals:   # golden + escalation traces with eval scores attached -> Langfuse (keys in .env)
	OTEL_EXPORTER=langfuse RESOLVE_ENV=eval RESOLVE_LLM=replay PYTHONHASHSEED=0 python scripts/langfuse_evals.py

qdrant-parity:    # dense search via Qdrant (127.0.0.1:6333) must rank exactly like the in-memory index
	docker compose up -d qdrant && python -m evals.qdrant_parity

eval-qdrant:      # the fast eval suite with dense retrieval served by Qdrant
	RETRIEVAL_BACKEND=qdrant PYTHONHASHSEED=0 pytest evals/ -m fast -q
