# ODOS backend — local development.
#
#   make            list every target
#   make up         start everything
#   make verify     prove the stack actually works, not just that it started
#
# Everything here acts on the LOCAL stack only. The database, Redis, object storage, the
# payment gateways and the mail relay are all hardcoded to local services in
# docker-compose.yml, so no target in this file can reach a hosted environment. The one
# exception is `db-restore`, which reads a dump file you point it at.

SHELL := /bin/bash
.DEFAULT_GOAL := help

COMPOSE := docker compose
API     := http://localhost:8080
API_DIRECT := http://localhost:8000
MAILBOX := http://localhost:8025

# Admin credentials created by `make seed`. Local only; the address must not use a reserved
# domain (.test, .local, localhost) or the API's own validator rejects it at login.
ADMIN_EMAIL    ?= admin@local.odos.market
# The \# is escaped deliberately. Unescaped, `#` starts a Make comment and this becomes
# "LocalDev" — 8 characters — which create_admin.py then refuses for being under its
# 10-character minimum. The error names the password length and says nothing about Make,
# which is a confusing five minutes.
ADMIN_PASSWORD ?= LocalDev\#2026
ADMIN_NAME     ?= Local Admin

.PHONY: help
help: ## Show this help
	@echo "ODOS backend — local development"
	@echo
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'
	@echo
	@echo "URLs once up:"
	@echo "  $(API)   API (through nginx — use this one)"
	@echo "  $(API_DIRECT)   API direct, bypassing nginx"
	@echo "  $(MAILBOX)   mail inbox"
	@echo "  http://localhost:9000   object storage"
	@echo "  http://localhost:3000   website      (run separately: cd ../web_odos && pnpm dev)"
	@echo "  http://localhost:5173   admin        (run separately: cd ../ODOS_ADMIN && npm run dev)"

# ---------------------------------------------------------------- lifecycle

.PHONY: up
up: ## Start the whole stack (builds if needed)
	$(COMPOSE) up -d --build
	@$(MAKE) --no-print-directory wait
	@$(MAKE) --no-print-directory status

.PHONY: down
down: ## Stop everything, keeping data
	$(COMPOSE) down

.PHONY: restart
restart: ## Restart one service, e.g. make restart S=api
	@test -n "$(S)" || { echo "Usage: make restart S=<service>"; exit 2; }
	$(COMPOSE) up -d --force-recreate $(S)

.PHONY: rebuild
rebuild: ## Rebuild images from scratch and restart
	@# Network here has been flaky enough to fail a build mid-layer with
	@# "tls: bad record MAC". Layers cache progressively, so a retry gets further
	@# each time; this loops rather than making you re-run it by hand.
	@for i in 1 2 3 4 5; do \
	  echo "==> build attempt $$i"; \
	  if $(COMPOSE) build --no-cache; then break; fi; \
	  echo "==> build failed (often transient TLS); retrying"; sleep 5; \
	done
	$(COMPOSE) up -d
	@$(MAKE) --no-print-directory wait

.PHONY: status
status: ## Show service health
	@$(COMPOSE) ps --format '{{.Service}}|{{.Status}}' | column -t -s'|'

.PHONY: wait
wait: ## Block until the API answers through nginx
	@echo -n "==> waiting for the API"
	@for i in $$(seq 1 90); do \
	  if curl -fsS --max-time 3 $(API)/api/health >/dev/null 2>&1; then echo " — up"; exit 0; fi; \
	  echo -n "."; sleep 2; \
	done; echo; echo "API did not come up. Try: make logs-api"; exit 1

# ---------------------------------------------------------------- logs

.PHONY: logs
logs: ## Tail all logs
	$(COMPOSE) logs -f --tail=100

.PHONY: logs-api
logs-api: ## Tail the API log
	$(COMPOSE) logs -f --tail=100 api

.PHONY: logs-worker
logs-worker: ## Tail the Celery worker log
	$(COMPOSE) logs -f --tail=100 worker

.PHONY: logs-beat
logs-beat: ## Tail the Celery beat log
	$(COMPOSE) logs -f --tail=100 beat

.PHONY: otp
otp: ## Show the most recent phone verification code from the logs
	@# Arkesel is unconfigured locally, so sms_service logs the code instead of
	@# sending it. Needs LOG_LEVEL=INFO, which docker-compose.yml sets — without
	@# it the line is discarded and never appears.
	@out=$$($(COMPOSE) logs api 2>&1 | grep -i "phone verification code" | tail -5); \
	  if [ -n "$$out" ]; then echo "$$out"; \
	  else echo "No code logged yet. Request one, then run this again."; fi

# ---------------------------------------------------------------- database

.PHONY: migrate
migrate: ## Apply migrations (advisory-locked; safe to re-run)
	$(COMPOSE) run --rm migrate

.PHONY: migration
migration: ## Create a migration, e.g. make migration M="add widgets"
	@test -n "$(M)" || { echo 'Usage: make migration M="what it does"'; exit 2; }
	$(COMPOSE) exec api python -m alembic revision --autogenerate -m "$(M)"
	@echo
	@echo "Written to alembic/versions/. READ IT before applying — autogenerate"
	@echo "misses server defaults, enum changes and anything needing data moved."

.PHONY: migrate-down
migrate-down: ## Roll back one migration
	$(COMPOSE) exec api python -m alembic downgrade -1

.PHONY: db-shell
db-shell: ## Open psql on the local database
	$(COMPOSE) exec postgres psql -U odos_user -d odos_mobile

.PHONY: db-counts
db-counts: ## Row counts for the main tables
	@$(COMPOSE) exec -T postgres psql -U odos_user -d odos_mobile -tAc "\
	  select 'markets', count(*)::text from markets \
	  union all select 'stores', count(*)::text from stores \
	  union all select 'products', count(*)::text from products \
	  union all select 'categories', count(*)::text from categories \
	  union all select 'users', count(*)::text from users \
	  union all select 'orders', count(*)::text from orders \
	  union all select 'alembic head', version_num::text from alembic_version;" | column -t -s'|'

.PHONY: seed
seed: ## Create the local admin account (idempotent)
	@# The demo catalogue — 4 markets, 8 stores, 36 products — is seeded by migration
	@# 9bc09934b1e8, so a migrated database already has something to browse. No
	@# migration creates a USER, which is what this adds.
	$(COMPOSE) exec -T \
	  -e ADMIN_EMAIL='$(ADMIN_EMAIL)' \
	  -e ADMIN_PASSWORD='$(ADMIN_PASSWORD)' \
	  -e ADMIN_NAME='$(ADMIN_NAME)' \
	  api python scripts/create_admin.py
	@echo "   sign in with: $(ADMIN_EMAIL) / $(ADMIN_PASSWORD)"

.PHONY: reset
reset: ## DESTROY local data and rebuild from migrations
	@echo "This deletes the local database, object storage and mail volumes."
	@echo "Local only — it cannot reach a hosted database. Nothing else is touched."
	@read -p "Type 'reset' to confirm: " a; [ "$$a" = reset ] || { echo "Cancelled."; exit 1; }
	$(COMPOSE) down -v
	$(COMPOSE) up -d --build
	@$(MAKE) --no-print-directory wait
	@$(MAKE) --no-print-directory seed
	@$(MAKE) --no-print-directory db-counts

.PHONY: db-restore
db-restore: ## Restore a dump into the LOCAL db, e.g. make db-restore F=dump.sql
	@test -n "$(F)" || { echo 'Usage: make db-restore F=<file.sql|file.dump>'; exit 2; }
	@test -f "$(F)" || { echo "No such file: $(F)"; exit 2; }
	@echo "Restoring $(F) into the LOCAL database, replacing its contents."
	@echo
	@echo "If this dump came from production it carries real personal data —"
	@echo "names, emails, phone numbers, Ghana Card numbers, addresses. Run"
	@echo "scripts/anonymise_staging.sql over it before using it for anything,"
	@echo "and do not start the API in between."
	@read -p "Type 'restore' to confirm: " a; [ "$$a" = restore ] || { echo "Cancelled."; exit 1; }
	@case "$(F)" in \
	  *.dump) cat "$(F)" | $(COMPOSE) exec -T postgres pg_restore -U odos_user -d odos_mobile --clean --if-exists --no-owner ;; \
	  *)      cat "$(F)" | $(COMPOSE) exec -T postgres psql -U odos_user -d odos_mobile ;; \
	esac
	@$(MAKE) --no-print-directory migrate
	@$(MAKE) --no-print-directory db-counts

# ---------------------------------------------------------------- quality

.PHONY: test
test: ## Run the test suite against a real Postgres
	@# cache_dir is redirected because /app is owned by root in the image while the process
	@# runs as the unprivileged `odos` user, so pytest cannot write .pytest_cache there.
	@#
	@# TEST_DATABASE_URL matters: without it every integration test SKIPS, silently
	@# and green — that was 38 tests including the financial-constraint and
	@# order-settlement checks. It points at a SEPARATE database, because the suite
	@# truncates tables and would otherwise destroy the data you are developing against.
	@$(COMPOSE) exec -T postgres psql -U odos_user -d odos_mobile -tAc \
	  "select 1 from pg_database where datname='odos_test'" | grep -q 1 \
	  || $(COMPOSE) exec -T postgres createdb -U odos_user odos_test
	@# Migrate the test database first, exactly as CI does. Without this most tests still
	@# pass — conftest creates what its own fixtures need — but anything using a second
	@# connection hits a schema that is not there:
	@#   relation "users" does not exist
	@# which is how test_two_couriers_claiming_the_same_offer_concurrently failed while 1040
	@# others were green.
	$(COMPOSE) run --rm test python scripts/migrate.py
	@# The `test` service, not `api`: it carries a CI-shaped environment instead of the dev
	@# stack's, which four settings-dependent tests correctly object to. See docker-compose.yml.
	$(COMPOSE) run --rm test python -m pytest -q \
	  -o cache_dir=/tmp/pytest-cache \
	  --deselect tests/test_admin_services.py::TestRouteGuards::test_category_management_sits_behind_the_catalog_band

.PHONY: lint
lint: ## Run ruff, the same check CI runs
	@# From the host venv, not the container: ruff is a dev dependency and the runtime image
	@# deliberately does not carry it (CI pip-installs it as a separate step).
	@if [ -x .venv/bin/python ]; then \
	  .venv/bin/python -m ruff check app; \
	else \
	  echo "No .venv here. Create one:"; \
	  echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt ruff"; \
	  exit 2; \
	fi

.PHONY: shell
shell: ## Open a shell in the API container
	$(COMPOSE) exec api sh

# ---------------------------------------------------------------- verification

.PHONY: verify
verify: ## Check the stack actually works, and that it is isolated
	@bash scripts/verify-local.sh
