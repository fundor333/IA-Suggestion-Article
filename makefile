SHELL := /bin/bash

# Pass .env to uv when it exists (secrets for the commands that talk to FreshRSS or Telegram).
UV_RUN := uv run $(if $(wildcard .env),--env-file=.env,)

.PHONY: help
help: ## Show this help
	@grep -hE '\s##\s' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

.PHONY: install
install: ## Install the dependencies and the git hooks
	@uv sync
	@uv run pre-commit install

.PHONY: lint
lint: ## Check style and common bugs (ruff)
	@uv run ruff check src tests
	@uv run ruff format --check src tests

.PHONY: format
format: ## Format the code and apply the safe fixes
	@uv run ruff format src tests
	@uv run ruff check --fix src tests

.PHONY: typecheck
typecheck: ## Type-check the code (ty)
	@uv run ty check

.PHONY: test
test: ## Run the tests with coverage
	@uv run pytest

.PHONY: check
check: lint typecheck test ## Lint, type-check and test

.PHONY: precommit
precommit: ## Run every pre-commit hook on every file
	@uv run pre-commit run --all-files

.PHONY: run
run: ## The daily job: sync, recommend, deliver
	@$(UV_RUN) gazzetta run

.PHONY: dry-run
dry-run: ## Show today's picks without saving or delivering them
	@$(UV_RUN) gazzetta recommend --dry-run

.PHONY: doctor
doctor: ## Check configuration, sources, model and channels
	@$(UV_RUN) gazzetta doctor

.PHONY: evaluate
evaluate: ## Backtest the ranking on your own history and tune the weights
	@$(UV_RUN) gazzetta evaluate --tune

.PHONY: profile
profile: ## Show what gazzetta learned about your interests
	@$(UV_RUN) gazzetta profile

.PHONY: update
update: ## Update the dependencies and the hooks
	@uv lock --upgrade
	@uv run pre-commit autoupdate

.PHONY: build
build: ## Build the wheel and the source distribution
	@uv build

.PHONY: docker-build
docker-build: ## Build the Docker image
	@docker build -t gazzetta:$$(uv version --short) -t gazzetta:latest .

.PHONY: docs
docs: ## Preview the documentation site at http://localhost:8000
	@uv run --only-group docs zensical serve

.PHONY: docs-build
docs-build: ## Build the documentation site into site/, failing on warnings
	@uv run --only-group docs zensical build --clean --strict

.PHONY: patch
patch: ## Increment patch version
	@uv version --bump patch

.PHONY: minor
minor: ## Increment minor version
	@uv version --bump minor

.PHONY: major
major: ## Increment major version
	@uv version --bump major

.PHONY: changelog
changelog: ## Update CHANGELOG.md and amend it on the last commit
	@uv run git-cliff --config pyproject.toml --output CHANGELOG.md
	@git add CHANGELOG.md
	@git commit --amend --no-edit
