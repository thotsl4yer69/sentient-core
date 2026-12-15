.PHONY: help install install-voice lint test status logs clean

PYTHON := python3
PIP := $(PYTHON) -m pip

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?##' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-16s\033[0m %s\n", $$1, $$2}'

install: ## Install for development
	$(PIP) install -e ".[dev]"

install-voice: ## Install with voice support
	$(PIP) install -e ".[voice,dev]"

lint: ## Lint with ruff (same scope as CI)
	$(PYTHON) -m ruff check sc tests/sc tools/sc_acceptance.py

test: ## Run the sc and unit tests (same as CI's unit job)
	$(PYTHON) -m pytest -q tests/sc --ignore=tests/sc/test_voice_loop.py
	$(PYTHON) -m pytest -q tests/unit

status: ## Show the sc services on the Orin
	@systemctl list-units 'sc*' --no-pager

logs: ## Follow sc-core and sc-llm logs on the Orin
	journalctl -fu sc-core -u sc-llm --no-pager

clean: ## Remove build artifacts
	rm -rf build/ dist/ *.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
