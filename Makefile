.PHONY: sync lint format typecheck test build check
.PHONY: lint-api typecheck-api test-api check-api

sync:
	uv sync

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

typecheck:
	uv run mypy src tests

test:
	uv run pytest -v

build:
	rm -rf dist
	uv build

check: lint typecheck test

lint-api:
	uv run --locked --group api ruff check api
	uv run --locked --group api ruff format --check api

typecheck-api:
	uv run --locked --group api mypy api

test-api:
	uv run --locked --group api pytest api/tests

check-api: lint-api typecheck-api test-api
