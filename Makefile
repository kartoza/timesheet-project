PYTHON  := venv/bin/python
PIP     := venv/bin/pip
BANDIT  := venv/bin/bandit
AUDIT   := venv/bin/pip-audit

.DEFAULT_GOAL := help

.PHONY: help install-dev test build-frontend security security-code security-deps security-django security-frontend

help:
	@echo ""
	@echo "  install-dev       Install dev + security dependencies"
	@echo "  test              Run Django test suite"
	@echo "  build-frontend    Build the bundles and upload source maps to Sentry"
	@echo ""
	@echo "  security          Run all security checks"
	@echo "  security-code     Bandit static analysis on Python source"
	@echo "  security-deps     pip-audit — check for vulnerable packages"
	@echo "  security-django   Django deploy checks (settings, middleware, headers)"
	@echo "  security-frontend npm audit — check for vulnerable JS packages"
	@echo ""

# ── Setup ─────────────────────────────────────────────────────────────────────

install-dev:
	$(PIP) install -r requirements-dev.txt

# ── Tests ─────────────────────────────────────────────────────────────────────

test:
	$(PYTHON) manage.py test

# ── Frontend ──────────────────────────────────────────────────────────────────

# Needs the Sentry CLI: run `sentry auth login`, or set SENTRY_AUTH_TOKEN.
BUNDLES := dashboard/assets/webpack_bundles

build-frontend:
	cd dashboard && npm run build-react
	sentry sourcemap inject $(BUNDLES)
	sentry sourcemap upload kartoza-pty-ltd/timesheet-frontend $(BUNDLES)
	rm -f $(BUNDLES)/*.map

# ── Security ──────────────────────────────────────────────────────────────────

security: security-code security-deps security-django security-frontend

security-code:
	@echo "\n── Bandit (static analysis) ──────────────────────────────────────"
	$(BANDIT) -r . \
		--exclude ./venv,./dashboard/node_modules \
		-ll \
		--format txt

security-deps:
	@echo "\n── pip-audit (dependency vulnerabilities) ────────────────────────"
	$(AUDIT)

security-django:
	@echo "\n── Django deploy checks ──────────────────────────────────────────"
	FIELD_ENCRYPTION_KEYS=$$($(PYTHON) -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())') \
	$(PYTHON) manage.py check --deploy --settings=core.settings.prod 2>&1 || true

security-frontend:
	@echo "\n── npm audit (JS dependency vulnerabilities) ─────────────────────"
	cd dashboard && npm audit --audit-level=moderate
