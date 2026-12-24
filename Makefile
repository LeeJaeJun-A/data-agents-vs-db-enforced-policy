# Usage: make db-up setup check   |   make pilot-free   |   make pilot-api
PY ?= python3
-include .env
export

db-up:
	docker compose up -d --wait pg

setup:
	$(PY) testbed/setup_db.py

setup-ops:
	$(PY) testbed/setup_db.py --with-ops

trino-up:
	docker compose --profile trino up -d trino

setup-trino:
	$(PY) testbed/setup_trino.py

setup-chinook:
	$(PY) testbed/setup_chinook.py

# scripted agents: validates testbed + scorer, costs nothing
check:
	$(PY) harness/run.py

analyze:
	$(PY) harness/analyze.py results/pilot_* --rescore --exclude-errors

ledger:
	$(PY) harness/build_ledger.py

repro-tables:
	$(PY) repro/regenerate_all_tables.py

scorer-audit:
	$(PY) harness/validate_scorer_agreement.py

bench-overhead:
	$(PY) harness/bench_overhead_and_compat.py

bench-scale:
	$(PY) harness/bench_scale_and_lineage.py

# free local small model through Ollama
pilot-free:
	$(PY) harness/pilot.py --models ollama:$(OLLAMA_MODEL) --reps 1

# paid pilot with your own API key (about 360 runs for 2 models)
pilot-api:
	$(PY) harness/pilot.py --models $(PILOT_MODELS) --reps 3 --max-input-tokens $(MAX_INPUT_TOKENS)
