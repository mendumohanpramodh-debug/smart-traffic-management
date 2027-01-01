# Smart Traffic Management - Developer & Operations Makefile
#
# Run `make` or `make help` to list available targets.
# Override defaults on the command line, e.g.:
#   make PYTHON=.venv/bin/python test
#   make DOCKER_BUILD_ARGS="--build-arg DOWNLOAD_MODELS=1" docker-build

.DEFAULT_GOAL := help

PYTHON            ?= python3
PIP               ?= $(PYTHON) -m pip
PYTEST            ?= pytest
RUFF              ?= ruff
DOCKER            ?= docker
DOCKER_COMPOSE    ?= $(DOCKER) compose
IMAGE_NAME        ?= smart-traffic
IMAGE_TAG         ?= 2.0.0
DOCKER_BUILD_ARGS ?=

.PHONY: help install install-cpu test test-fast lint format run \
	docker-build docker-up docker-down clean

help: ## Show available targets and their descriptions
	@echo "Smart Traffic Management - available targets:"
	@echo ""
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  %-14s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install core runtime dependencies (requirements.txt)
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements.txt

install-cpu: ## Install CPU-only dependencies and pytest (requirements-cpu.txt)
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements-cpu.txt

test: ## Run the full pytest test suite
	$(PYTEST)

test-fast: ## Run pytest quietly with the live worker disabled
	TRAFFIC_DISABLE_WORKER=1 $(PYTEST) -q

lint: ## Run ruff linter checks (requires ruff)
	@command -v $(RUFF) >/dev/null 2>&1 || { \
		echo "Error: '$(RUFF)' is not installed. Install it with: $(PIP) install ruff" >&2; \
		exit 1; \
	}
	$(RUFF) check .

format: ## Format Python code with ruff (requires ruff)
	@command -v $(RUFF) >/dev/null 2>&1 || { \
		echo "Error: '$(RUFF)' is not installed. Install it with: $(PIP) install ruff" >&2; \
		exit 1; \
	}
	$(RUFF) format .

run: ## Launch the dashboard application locally
	$(PYTHON) dashboard/app.py

docker-build: ## Build the Docker image (IMAGE_NAME:IMAGE_TAG)
	$(DOCKER) build $(DOCKER_BUILD_ARGS) -t $(IMAGE_NAME):$(IMAGE_TAG) .

docker-up: ## Start services in the background with Docker Compose
	$(DOCKER_COMPOSE) up -d --build

docker-down: ## Stop and remove Docker Compose services
	$(DOCKER_COMPOSE) down

clean: ## Remove __pycache__, pytest/ruff caches, and coverage artifacts
	find . \( -path './.git' -o -path './.venv' -o -path './venv' \) -prune -o \
		-type d -name '__pycache__' -prune -exec rm -rf {} +
	find . \( -path './.git' -o -path './.venv' -o -path './venv' \) -prune -o \
		-type f \( -name '*.pyc' -o -name '*.pyo' \) -exec rm -f {} +
	rm -rf .pytest_cache .ruff_cache .coverage .coverage.* htmlcov coverage.xml
