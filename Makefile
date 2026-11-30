.DEFAULT_GOAL := help

.PHONY: help
help: ## Show this help message
	@echo "Available targets:"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-15s %s\n", $$1, $$2}'

.PHONY: venv
venv:  ## Install clean venv
	uv venv --clear --force && uv sync

.PHONY: test
test:  ## Run tests
	uv run python -m pytest

.PHONY: lint
lint:  ## Run ruff check
	uv run ruff check .

.PHONY: format
format:  ## Format code with ruff
	uv run ruff format .
