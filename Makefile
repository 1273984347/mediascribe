# MediaScribe — Agent-friendly Makefile
#
# Works on Linux, macOS, and Windows (with GNU Make from MinGW / Chocolatey /
# Scoop, or via WSL). Every target is also a no-op `python -m` command so
# AI agents can run them directly without `make`.
#
# Common targets:
#   make help       list all targets
#   make install    install runtime deps
#   make dev        install runtime + dev deps
#   make test       run unit tests (same selection as CI's unit job)
#   make gate       pre-push gate: CI's checks locally (hygiene, actionlint, lint, bandit, fast pytest)
#   make push       gate then git push
#   make lint       run ruff (lint + format check)
#   make format     auto-format with ruff
#   make demo       run scripts/demo_v3.py
#   make clean      remove __pycache__ and build artefacts
#   make verify     import + syntax + tests (agent smoke test)
#   make up         one-click: start Web UI in foreground (Ctrl-C to stop)
#   make up-daemon  one-click: start Web UI in background, return immediately
#   make down       one-click: stop the daemonised Web UI
#   make status     one-click: show whether the Web UI is running
#   make logs       one-click: tail -f the .one-click.log log file
#   make docker-up  one-click: start Web UI via Docker compose

PY      ?= python
PIP     ?= $(PY) -m pip
PYTEST  ?= $(PY) -m pytest
RUFF    ?= $(PY) -m ruff

REQUIREMENTS      := requirements.txt
REQUIREMENTS_DEV  := requirements-dev.txt

.PHONY: help install dev test test-verbose test-e2e test-i18n test-cross test-imports test-syntax lint format gate push demo clean verify all install-browser up up-daemon down status logs docker-up

help:
	@echo "MediaScribe — available targets:"
	@echo "  install         pip install -r $(REQUIREMENTS)"
	@echo "  dev             pip install -r $(REQUIREMENTS) -r $(REQUIREMENTS_DEV)"
	@echo "  install-browser playwright install chromium (for Douyin/Bilibili scraping)"
	@echo "  test            run unit tests (CI-same selection)"
	@echo "  test-verbose    run unit tests with verbose output"
	@echo "  test-e2e        run the opt-in real-network e2e suite"
	@echo "  test-i18n       run i18n integration tests"
	@echo "  test-cross      run cross-platform tests"
	@echo "  gate            pre-push gate: lint + fast pytest"
	@echo "  push            gate then git push"
	@echo "  lint            ruff check + ruff format --check"
	@echo "  format          ruff check --fix + ruff format"
	@echo "  demo            run scripts/demo_v3.py"
	@echo "  clean           remove __pycache__ and build artefacts"
	@echo "  verify          import + syntax + tests (agent smoke test)"
	@echo ""
	@echo "One-click Web UI (Docker + browser extension):"
	@echo "  up              start Web UI in foreground (Ctrl-C to stop)"
	@echo "  up-daemon       start Web UI in background, return immediately"
	@echo "  down            stop the daemonised Web UI"
	@echo "  status          show whether the Web UI is running"
	@echo "  logs            tail -f the .one-click.log log file"
	@echo "  docker-up       start Web UI via Docker compose"

install:
	$(PIP) install -r $(REQUIREMENTS)

dev:
	$(PIP) install -r $(REQUIREMENTS) -r $(REQUIREMENTS_DEV)

install-browser:
	$(PIP) install playwright
	$(PY) -m playwright install chromium

test:
	$(PYTEST) -m "not integration and not network" --ignore=tests/test_e2e_real_urls.py -q

test-verbose:
	$(PYTEST) -m "not integration and not network" --ignore=tests/test_e2e_real_urls.py

test-e2e:
	$(PYTEST) tests/test_e2e_real_urls.py

test-i18n:
	$(PYTEST) tests/test_i18n_integration.py

test-cross:
	$(PYTEST) tests/test_cross_platform.py

test-imports:
	$(PYTEST) tests/test_imports.py

test-syntax:
	$(PYTEST) tests/test_syntax.py

gate:
	$(PY) scripts/gates/pre_push_gate.py

push: gate
	git push

lint:
	$(RUFF) check .
	$(RUFF) format --check .

format:
	$(RUFF) check --fix .
	$(RUFF) format .

demo:
	$(PY) scripts/demo_v3.py

clean:
	@find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	@find . -type d -name *.egg-info -exec rm -rf {} + 2>/dev/null || true
	@find . -type f -name "*.pyc" -delete 2>/dev/null || true
	@rm -rf build dist .coverage htmlcov 2>/dev/null || true
	@echo "Cleaned."

verify: test-syntax test-imports test
	@echo ""
	@echo "✅ All verifications passed."

all: dev lint test

# ---------------------------------------------------------------------------
# One-click Web UI launcher
# ---------------------------------------------------------------------------
# All targets below delegate to scripts/launch/one_click_up.py, which is the
# canonical implementation.  On Windows the .ps1 wrapper is equivalent;
# on Linux/macOS the .sh wrapper is equivalent.

up:
	$(PY) scripts/launch/one_click_up.py up

up-daemon:
	$(PY) scripts/launch/one_click_up.py up --daemon

down:
	$(PY) scripts/launch/one_click_up.py stop

status:
	-$(PY) scripts/launch/one_click_up.py status

logs:
	@if [ -f .one-click.log ]; then tail -f .one-click.log; else echo "(no .one-click.log yet)"; fi

docker-up:
	$(PY) scripts/launch/one_click_up.py up --daemon --mode docker

# Help AI agents discover the right command
# Equivalent without `make`:
#   pip install -r requirements.txt
#   python -m pytest -m "not integration and not network" --ignore=tests/test_e2e_real_urls.py
#   python -m ruff check .
#   python -m ruff format --check .
