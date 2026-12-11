COMPOSE := docker compose
TOOLS := $(COMPOSE) --profile tools run --rm --build tools

.PHONY: up down logs test lint keys seed-50m benchmark psql

up:  ## Start postgres + api
	$(COMPOSE) up --build -d --wait

down:  ## Stop the stack, keep the data volume
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f api

test:  ## Integration suite against a throwaway `metering_test` database
	$(TOOLS) pytest -q

lint:  ## ruff + mypy --strict
	$(TOOLS) sh -c "ruff check . && ruff format --check . && mypy"

keys:  ## Print the demo API keys
	$(COMPOSE) exec -T postgres psql -U postgres -d metering -c \
	  "SELECT id, slug, tier, demo_api_key(id) AS api_key FROM tenants WHERE id IN (1, 10, 500, 999) ORDER BY id"

seed-50m:  ## Load 50,000,000 events across 1,000 tenants
	$(TOOLS) python -m scripts.seed --rows 50000000 --tenants 1000

benchmark:  ## Run the benchmark against the live stack, write benchmarks/results.md
	$(TOOLS) python -m scripts.benchmark

psql:
	$(COMPOSE) exec postgres psql -U postgres -d metering
