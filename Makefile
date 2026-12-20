# Makefile for Deephaven-QuestDB project

# bash is required for `read -n` and `[[ ]]` in the clean target
SHELL := /bin/bash

# No __pycache__ from host-side Python (tests, scripts): data/deephaven/notebooks is the
# Deephaven IDE's file tree. The Deephaven image sets the same variable.
export PYTHONDONTWRITEBYTECODE := 1

.PHONY: help backup restore restore-drill build build_with_drop up down restart clean rebuild ps logs logs-dh logs-qdb logs-ingest test pytest test-ingest check-config health urls format lock-deephaven cold-up cold-down

# $(call confirm,<word>): asks for <word> (FORCE=1 skips the question); a missing or other answer stops make
define confirm
if [ "$(FORCE)" = "1" ]; then exit 0; fi; read -p "Type '$(1)' to continue: " REPLY; \
if [ "$$REPLY" != "$(1)" ]; then echo "Cancelled"; exit 1; fi
endef

help:
	@echo "Deephaven-QuestDB Development Commands"
	@echo ""
	@echo "Setup:"
	@echo "  make build            - Build all Docker images"
	@echo "  make build_with_drop  - Stop the ingest, DROP the market-data tables and views in QuestDB, build images (asks; FORCE=1 skips)"
	@echo "  make up               - Start all services"
	@echo "  make rebuild          - Remove the compose volumes (ingest spool), build without cache, start (asks; FORCE=1 skips)"
	@echo "  make cold-up          - Start with cold storage (S3 bucket, docker/questdb/COLD_STORAGE.md)"
	@echo ""
	@echo "Management:"
	@echo "  make down      - Stop this checkout's running deployments (keep data)"
	@echo "  make restart   - Restart all services"
	@echo "  make clean     - Stop and remove the compose volumes (asks; FORCE=1 skips)"
	@echo "  make backup    - Consistent copy of data/questdb into backups/ (CHECKPOINT CREATE/RELEASE)"
	@echo "  make restore-drill BACKUP=backups/<file>.tar - Restore into a throwaway QuestDB and verify it"
	@echo "  make restore BACKUP=backups/<file>.tar - Replace data/questdb from a backup (asks; FORCE=1 skips)"
	@echo ""
	@echo "Monitoring:"
	@echo "  make ps        - Show service status"
	@echo "  make logs      - Show all logs"
	@echo "  make logs-dh   - Show Deephaven logs"
	@echo "  make logs-qdb  - Show QuestDB logs"
	@echo "  make logs-ingest - Show the ingest service logs"
	@echo ""
	@echo "Testing:"
	@echo "  make test      - Smoke test of the running stack (containers, tables, row counts); exits 1 when a check fails"
	@echo "  make urls      - Show all service URLs"
	@echo ""
	@echo "Development:"
	@echo "  make format    - Format Python code with ruff"
	@echo "  make pytest    - Run the Python unit tests (pinned tool versions)"
	@echo "  make test-ingest - Rust ingest: fmt, clippy, tests in a capped container"
	@echo "  make check-config [ARGS=--online] - Validate config/ (and probe the venues) with the ingest image"
	@echo "  make lock-deephaven - Regenerate the pinned dependency set of the Deephaven image"

# Build all images
build:
	docker compose build

# Drop the market-data tables and the views over them, then build the images. The ingest is stopped first:
# a running one would write into the dropped names and QuestDB would auto-create them with MICROSECOND
# timestamps. `make up` starts it again; it creates the tables and views (TIMESTAMP_NS) before it accepts
# rows. ingest_stats stays. Asks first; FORCE=1 skips the question.
build_with_drop:
	@echo "WARNING: this stops the ingest and DROPS from the running QuestDB (all their rows, unrecoverable without a backup):"
	@echo "         tables trades, orderbooks, bbo, perps_liquidity and the views orderbooks_1s, perps_trades_10s,"
	@echo "         perps_liquidity_1m. ingest_stats and the ingest spool stay; run 'make backup' first if you want a copy."
	@$(call confirm,drop)
	@echo "Stopping the ingest, dropping QuestDB tables..."
	@docker compose stop ingest
	@drop() { curl -fsS -G http://localhost:9000/exec --data-urlencode "query=DROP $$1 IF EXISTS $$2" >/dev/null; }; \
	for v in orderbooks_1s perps_trades_10s perps_liquidity_1m; do drop "MATERIALIZED VIEW" $$v || exit 1; done; \
	for t in trades orderbooks bbo perps_liquidity; do drop TABLE $$t || exit 1; done
	@echo "✓ Tables dropped"
	@echo ""
	@echo "Building images..."
	docker compose build

# Start with cold storage: old partitions served from an S3 bucket (docker-compose.cold.yml)
cold-up:
	docker compose -f docker-compose.yml -f docker-compose.cold.yml up -d --build

cold-down:
	docker compose -f docker-compose.yml -f docker-compose.cold.yml down

# Start all services. When this will replace QuestDB, the ingest stops first: Compose stops both at once, and an
# ingest that cannot deliver its last rows waits 20 s for a QuestDB that is gone.
up:
	@if docker compose up -d --dry-run 2>&1 | grep -qE 'questdb +Recreate *$$'; then \
		echo "QuestDB will be replaced: stopping the ingest first"; docker compose stop ingest; fi
	docker compose up -d
	@echo ""
	@echo "✓ Services starting..."
	@echo "  make ps shows when they are healthy"
	@echo ""
	@echo "Access points:"
	@echo "  Deephaven: http://localhost:10000"
	@echo "  QuestDB:   http://localhost:9000"

# Stop all deployments created from this checkout, including custom project names.
# Compose metadata preserves the original overlays and env-file; never delete volumes.
down:
	python3 -B scripts/stack_down.py

# Clean build and start (first setup). Asks first; FORCE=1 skips the question.
# `down -v` removes the compose named volumes (the ingest spool: rows QuestDB has not yet
# acknowledged) but not ./data/questdb, which is a bind mount. `make backup` first if in doubt.
rebuild:
	@echo "WARNING: this stops all services, removes the compose volumes (the ingest spool: rows QuestDB has not yet"
	@echo "         acknowledged), builds every image without cache and starts the stack. data/questdb is kept."
	@$(call confirm,rebuild)
	@echo "Stopping services..."
	docker compose down -v
	@echo ""
	@echo "Building images (this may take a few minutes)..."
	docker compose build --no-cache
	@echo ""
	@echo "Starting services..."
	docker compose up -d
	@echo ""
	@echo "✓ Services starting..."
	@echo "  make ps shows when they are healthy"
	@echo ""
	@echo "Verify with: make test"

# Restart all services
restart:
	python3 -B scripts/stack_down.py
	docker compose up -d

# Clean everything: stop the stack and remove its compose volumes (`down -v`: `ingest-spool`,
# i.e. rows the ingest published but QuestDB has not yet acknowledged; stop the ingest cleanly first
# and check the spool is empty: docs/operations.md). ./data/questdb is a bind mount and stays;
# `make restore` replaces it. Asks first; FORCE=1 skips the question.
clean:
	@echo "WARNING: this stops all services and removes the compose volumes (the ingest spool: unacknowledged rows)."
	@echo "         data/questdb is kept; run 'make backup' first if you want a copy."
	@if [ "$(FORCE)" = "1" ]; then ok=1; else read -p "Type 'clean' to continue: " REPLY; [ "$$REPLY" = "clean" ] && ok=1; fi; \
	if [ "$$ok" = "1" ]; then \
		docker compose down -v; \
		echo "✓ All services and volumes removed"; \
	else \
		echo "Cancelled"; \
	fi

# Consistent backup of the running QuestDB: CHECKPOINT CREATE pauses housekeeping (WAL purge,
# purge of old partition versions) so the files copied meanwhile can be restored, and
# CHECKPOINT RELEASE always runs. QuestDB keeps every rewritten partition version while the
# checkpoint is held, so it is held only while tar copies the files, uncompressed (seconds): a
# checkpoint held ~10 minutes (a slow compressing copy) grew data/questdb from 2 GB to 42 GB
# under this stack's write load, and even the ~1 minute copy of 2 GB (measured) adds ~9 GB that
# QuestDB purges again afterwards and tar partly picks up. For a lean backup stop the writers
# first. Result: backups/questdb-<timestamp>.tar of data/questdb (incl.
# .checkpoint); compress it afterwards if wanted (gzip, zstd). QDB_URL and QDB_TOKEN (bearer, if
# access control is on) override the defaults.
QDB_URL ?= http://localhost:9000
# Number of backups/questdb-*.tar kept; older ones are deleted after a successful new backup.
BACKUP_KEEP ?= 7
backup:
	@set -e; mkdir -p backups; \
	out="backups/questdb-$$(date +%Y%m%d-%H%M%S).tar"; \
	sql() { if [ -n "$$QDB_TOKEN" ]; then curl -fsS -H "Authorization: Bearer $$QDB_TOKEN" -G "$(QDB_URL)/exec" --data-urlencode "query=$$1" >/dev/null; \
		else curl -fsS -G "$(QDB_URL)/exec" --data-urlencode "query=$$1" >/dev/null; fi; }; \
	released=0; release() { if [ $$released = 0 ]; then released=1; echo "CHECKPOINT RELEASE"; sql "CHECKPOINT RELEASE"; fi; }; \
	echo "CHECKPOINT CREATE"; sql "CHECKPOINT CREATE"; trap release EXIT; \
	rc=0; tar -C data/questdb --exclude='./.pre-restore-*' -cf "$$out.part" . || rc=$$?; \
	release; \
	if [ $$rc -gt 1 ]; then echo "tar failed ($$rc)"; exit $$rc; fi; \
	if [ $$rc = 1 ]; then echo "note: tar saw files change while reading (expected: WAL apply keeps appending during the checkpoint; a restore (_restore) truncates every table to its checkpointed state)"; fi; \
	mv "$$out.part" "$$out"; \
	tar -tf "$$out" >/dev/null; \
	echo "✓ $$out ($$(du -h "$$out" | cut -f1))"; \
	ls -1t backups/questdb-*.tar | tail -n +$$(($(BACKUP_KEEP) + 1)) | while read -r old; do echo "retention: removing $$old"; rm -f -- "$$old"; done

# Replace the contents of data/questdb with a backup (the directory itself stays: it carries the
# Dropbox ignore attribute). Stops questdb, moves the current contents aside into
# data/questdb/.pre-restore-<timestamp>/ (delete it by hand once the restore is verified),
# extracts the backup, places the _restore marker QuestDB acts on at startup (it uses the
# .checkpoint inside the backup), starts questdb. Rows written since the backup are not in the
# restored database. BACKUP=backups/questdb-<timestamp>.tar[.gz] [FORCE=1]
restore:
	@set -e; test -n "$(BACKUP)" || { echo "usage: make restore BACKUP=backups/questdb-<timestamp>.tar"; exit 2; }; \
	test -f "$(BACKUP)" || { echo "no such file: $(BACKUP)"; exit 2; }; \
	tar -tf "$(BACKUP)" > /dev/null || { echo "$(BACKUP) is not a readable archive"; exit 2; }; \
	tar -tf "$(BACKUP)" | grep -q '^\./\.checkpoint' || { echo "$(BACKUP) has no .checkpoint: not made by make backup"; exit 2; }; \
	case "$(BACKUP)" in *.gz) unpack="gzip -dc";; *) unpack=cat;; esac; \
	echo "WARNING: this replaces data/questdb with $(BACKUP) (the current files are moved aside)."; \
	if [ "$(FORCE)" != "1" ]; then read -p "Type 'restore' to continue: " REPLY; [ "$$REPLY" = "restore" ] || { echo Cancelled; exit 1; }; fi; \
	docker compose stop questdb; \
	$$unpack "$(BACKUP)" | docker compose run --rm --no-deps -T --user 0 --entrypoint sh questdb -c \
		'set -e; d=/var/lib/questdb; old=$$d/.pre-restore-$$(date +%Y%m%d-%H%M%S); mkdir $$old; \
		 find $$d -mindepth 1 -maxdepth 1 ! -name ".pre-restore-*" -exec mv -t $$old {} +; \
		 tar -xf - -C $$d; touch $$d/_restore'; \
	docker compose up -d questdb; \
	echo "✓ restored from $(BACKUP); watch: docker compose logs -f questdb"

# Prove a backup restores: unpack it into a throwaway QuestDB (own container and ports, data under
# /tmp), check tables / views / row counts / DEDUP / pub-sub, remove everything. Never touches the
# live stack. BACKUP=backups/questdb-<timestamp>.tar[.gz]
restore-drill:
	@test -n "$(BACKUP)" || { echo "usage: make restore-drill BACKUP=backups/questdb-<timestamp>.tar"; exit 2; }
	scripts/restore_drill.sh "$(BACKUP)"

# Show service status
ps:
	docker compose ps

# Show all logs
logs:
	docker compose logs --tail=50 -f

# Show Deephaven logs
logs-dh:
	docker compose logs --tail=100 -f deephaven

# Show QuestDB logs
logs-qdb:
	docker compose logs --tail=100 -f questdb

# Show the ingest service logs (RUST_LOG sets the level; docs/operations.md "Ingest")
logs-ingest:
	docker compose logs --tail=100 -f ingest

# Smoke test of the RUNNING stack: containers, QuestDB and Deephaven answer, tables and views exist, row
# counts. Runs every check, then exits 1 if any failed. Not a test suite: `make pytest` (Python), `make test-ingest` (Rust), `make health` (thresholds).
test:
	@echo "Checking service health..."
	@docker compose ps
	@echo ""
	@fail=0; ok() { echo "✓ $$1"; }; bad() { echo "✗ $$1"; fail=$$((fail + 1)); }; \
	echo "Testing connectivity..."; \
	if curl -fsS "http://localhost:9000/exec?query=SELECT%201" >/dev/null 2>&1; then ok "QuestDB responding"; else bad "QuestDB not ready"; fi; \
	if curl -s http://localhost:10000 >/dev/null; then ok "Deephaven responding"; else bad "Deephaven not ready"; fi; \
	echo ""; echo "Testing tables..."; \
	for t in trades orderbooks orderbooks_1s; do \
		if curl -s "http://localhost:9000/exec?query=SELECT%20count%28%2A%29%20FROM%20$$t" 2>/dev/null | grep -q "count"; then ok "$$t exists"; else bad "$$t not ready"; fi; \
	done; \
	echo ""; echo "Table row counts:"; \
	if ! python3 -c "import json, urllib.parse, urllib.request as u; q = lambda t: json.load(u.urlopen('http://localhost:9000/exec?query=' + urllib.parse.quote('SELECT count() FROM ' + t)))['dataset'][0][0]; [print(f'  {t:<14} {q(t):>9} rows') for t in ('trades', 'orderbooks', 'orderbooks_1s')]" 2>/dev/null; then bad "row count query failed - is QuestDB up?"; fi; \
	echo ""; if [ $$fail -gt 0 ]; then echo "$$fail check(s) failed"; exit 1; fi; echo "all checks passed"

# Python unit tests (no QuestDB). Tool and library versions are pinned so the result does not
# depend on what is latest today.
PYTEST = uvx --with numpy==2.5.5 --with questdb==6.1.0 --with pyarrow==26.0.0 --with PyYAML==6.0.5 pytest@9.1.1
pytest:
	$(PYTEST) tests -q

# Rust ingest (docker/ingest): format, clippy (warnings are errors) and tests, in a container capped at
# 4 CPUs / 8 GB, with the same pinned toolchain image as CI. Needs no QuestDB (scripts/ingest_checks.sh: the whole repository is mounted read-only because
# tests/config.rs reads config/ and compares with the Python reader; a SKIPPED test fails). Dependencies and build
# output live in the named volumes ingest-test-cargo / ingest-test-target (docker volume rm to reset).
RUST_IMAGE ?= rust:1.95.0-bookworm@sha256:6258907abe69656e41cd992e0b705cdcfabcbbe3db374f92ed2d47121282d4a1
test-ingest:
	docker run --rm --cpus=4 --memory=8g -v "$(CURDIR):/repo:ro" \
		-v ingest-test-cargo:/usr/local/cargo/registry -v ingest-test-target:/target \
		-e CARGO_TARGET_DIR=/target "$(RUST_IMAGE)" bash /repo/scripts/ingest_checks.sh

# Validate config/feeds.yaml and config/exchanges/*.yaml with the built ingest image: every problem at
# once, then the plan (connections, channels, symbols, native names). `make check-config ARGS=--online`
# also subscribes briefly and reports per symbol whether data or a refusal came back (needs internet).
# Run it before `docker compose restart ingest`: a rejected file stops the service from starting.
check-config:
	docker compose run --rm --no-deps ingest check-config $(ARGS)

# Health check of the running stack (exit 1 + one line per problem). Includes the :9010 push probe.
# Thresholds: scripts/health_check.py --help; `make health ARGS="--json --set lag_p99_ms=80"`.
health:
	uv run --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 --with PyYAML==6.0.5 scripts/health_check.py --pubsub $(ARGS)

# Regenerate the pinned dependency set. Deliberate upgrades only: review the diff, rebuild, run tests.
lock-deephaven:
	docker run --rm --entrypoint sh ghcr.io/deephaven/server-ui:43.1 -c \
		"V=/opt/deephaven/venv/bin; \$$V/pip freeze | sort > /tmp/base && \$$V/pip install -q questdb PyYAML deephaven-plugin-tradingview-lightweight && \$$V/pip freeze | sort | comm -13 /tmp/base -" \
		> docker/deephaven/constraints.txt.new && mv docker/deephaven/constraints.txt.new docker/deephaven/constraints.txt
	@echo "Updated docker/deephaven/constraints.txt (re-add the header comment if you want it back)"

# Show service URLs
urls:
	@echo "Service URLs:"
	@echo "  Deephaven:       http://localhost:10000   (this machine only; BIND_ADDRESS=0.0.0.0 opens it)"
	@echo "  QuestDB Web UI:  http://localhost:9000"
	@echo ""
	@echo "Database Connections:"
	@echo "  QuestDB PostgreSQL:      localhost:8812 (user=admin, pass=quest)"
	@echo "  QuestDB QWP (WebSocket): localhost:9000 (ingest)"
	@echo "  QuestDB ILP (TCP):       localhost:9009 (exposed, unused)"

# Format Python code with ruff (via uvx)
format:
	uvx ruff@0.17.0 format --no-cache

# Multi-tenant mode (single sign-on, per-user Deephaven servers, QuestDB access control)
.PHONY: tenants-setup tenants-up tenants-down sso-user
TENANTS = docker compose -f docker-compose.yml -f docker-compose.tenants.yml
tenants-setup:
	docker/portal/setup.sh
tenants-up:
	docker/portal/preflight.sh
	$(TENANTS) up -d
	@echo "portal: http://dh.localhost:8000"
tenants-down: down  # same checkout-scoped shutdown, including user/app containers
sso-user:  # make sso-user U=alice G=quant,research
	docker/portal/sso-user.sh add $(U) $(G)
