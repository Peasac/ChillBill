PY_PKGS := $(wildcard shared erp_mock tasks agents gate evals)
export MAX_TASKS ?= 30
export K ?= 3

.PHONY: install test lint typecheck eval-small up down
install:
	uv sync

test:
	uv run pytest -n 4 -m "not docker and not llm and not ui"

lint:
	uv run ruff check . && uv run ruff format --check .

typecheck:
	uv run mypy $(PY_PKGS)

eval-small:
	uv run python -m evals.run

up:
	docker compose up --build -d --wait

down:
	docker compose down
