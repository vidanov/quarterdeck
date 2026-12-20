.PHONY: bootstrap verify test build help clean constraints

help:
	@echo "bootstrap  — set up venv and install all dependencies"
	@echo "verify     — run tests and build frontend (matches CI)"
	@echo "test       — run backend tests only"
	@echo "build      — build frontend bundle only"
	@echo "constraints — re-resolve requirements.txt to the newest versions into constraints.txt"

# Every install is held to the exact versions in constraints.txt. CI's weekly
# `latest` job runs `make verify CONSTRAINTS=` to test the newest releases.
CONSTRAINTS ?= -c constraints.txt
# The project runs on Python 3.14; on macOS a bare python3 is Apple's 3.9.
PYTHON ?= $(shell command -v python3.14 || echo python3)

# Set up the project from scratch
bootstrap:
	$(PYTHON) -m venv venv
	venv/bin/pip install -r requirements.txt $(CONSTRAINTS)
	npm --prefix frontend ci

# Run all checks (matches CI)
verify: venv
	venv/bin/python -m pytest tests/ -q
	npm --prefix frontend run build

# Tests only
test: venv
	venv/bin/python -m pytest tests/ -q

# Create venv and install deps if missing
venv:
	$(PYTHON) -m venv venv
	venv/bin/pip install -r requirements.txt $(CONSTRAINTS)

# Build frontend bundle
build:
	npm --prefix frontend run build

# Re-resolve requirements.txt to the newest releases and rewrite
# constraints.txt (its header is kept). Run `make verify` before committing.
constraints:
	rm -rf .constraints-venv
	$(PYTHON) -m venv .constraints-venv
	.constraints-venv/bin/pip install -q -r requirements.txt
	{ sed -n '/^#/p' constraints.txt; .constraints-venv/bin/pip freeze | grep -viE '^(pip|setuptools)=='; } > constraints.txt.new
	mv constraints.txt.new constraints.txt
	rm -rf .constraints-venv
