# umcp -- developer convenience targets
#
# Most targets shell out to ``uv`` so the test environment is hermetic
# and the Python version is pinned.  Override the Python version with::
#
#     make test PY=3.11
#
# Falls back to plain ``python -m pytest`` if uv is not installed.

PY ?= 3.12
PYTEST_ARGS ?=
PROJECT_NAME := umcp
ORIGINAL_TMPDIR := $(TMPDIR)
PROJECT_TMP_ROOT_RESOLVED := $(strip $(shell PROJECT_TMP_BASE="$(PROJECT_TMP_BASE)" PROJECT_TMP_ROOT="$(PROJECT_TMP_ROOT)" ORIGINAL_TMPDIR="$(ORIGINAL_TMPDIR)" RUNNER_TEMP="$(RUNNER_TEMP)" CI="$(CI)" python3 scripts/project_tmp.py))
ifeq ($(PROJECT_TMP_ROOT_RESOLVED),)
$(error Cannot resolve a usable $(PROJECT_NAME) temporary root; inspect scripts/project_tmp.py)
endif

export PROJECT_TMP_ROOT := $(PROJECT_TMP_ROOT_RESOLVED)
export TMPDIR := $(PROJECT_TMP_ROOT)
export TMP := $(PROJECT_TMP_ROOT)
export TEMP := $(PROJECT_TMP_ROOT)
export PYTHONPYCACHEPREFIX := $(PROJECT_TMP_ROOT)/cache/pycache
export PIP_CACHE_DIR := $(PROJECT_TMP_ROOT)/cache/pip
export UV_CACHE_DIR := $(PROJECT_TMP_ROOT)/cache/uv
export COVERAGE_FILE := $(PROJECT_TMP_ROOT)/tests/.coverage
PYTEST_TEMP := $(PROJECT_TMP_ROOT)/tests/pytest

UV := $(shell command -v uv 2>/dev/null)

# Opt-in interoperability run against the official SDK clients. The SDKs are
# rebuildable caches under the project temp root, never runtime dependencies.
CONFORMANCE_DIR := $(PROJECT_TMP_ROOT)/cache/conformance
CONFORMANCE_PY_SDK ?= mcp==2.3.0
CONFORMANCE_TS_SDK ?= @modelcontextprotocol/sdk@1.32.2
export npm_config_cache := $(PROJECT_TMP_ROOT)/cache/npm

ifdef UV
RUN := uv run --with pytest --with pytest-asyncio --python $(PY)
RUN_COV := uv run --with pytest --with pytest-asyncio --with coverage --python $(PY)
else
RUN :=
RUN_COV :=
endif

.PHONY: help test test-fast coverage coverage-html conformance lint clean install dev temp-info

help:
	@echo "Targets:"
	@echo "  test          -- run the full test suite ($(PY))"
	@echo "  test-fast     -- run the suite with -x and quiet output"
	@echo "  coverage      -- run the suite under coverage and print a report"
	@echo "  coverage-html -- run the suite under coverage and emit htmlcov/"
	@echo "  conformance   -- interoperate with the official Python/TypeScript SDK clients (needs network once)"
	@echo "  lint          -- run ruff (if installed) over the runtime modules"
	@echo "  clean         -- remove caches, coverage data, log files"
	@echo "  install       -- install umcp into the current environment (pip)"
	@echo ""
	@echo "Override the Python version with PY=3.11 (default 3.12)"

test:
	mkdir -p $(PYTEST_TEMP)
	$(RUN) python -m pytest tests/ -p no:cacheprovider --basetemp=$(PYTEST_TEMP) $(PYTEST_ARGS)

test-fast:
	mkdir -p $(PYTEST_TEMP)
	$(RUN) python -m pytest tests/ -x -q -p no:cacheprovider --basetemp=$(PYTEST_TEMP) $(PYTEST_ARGS)

coverage:
	mkdir -p $(PYTEST_TEMP)
	$(RUN_COV) python -m coverage run --source=umcp,aioumcp,umcp_shared,umcp_openapi,umcp_apidoc -m pytest tests/ -q -p no:cacheprovider --basetemp=$(PYTEST_TEMP) $(PYTEST_ARGS)
	$(RUN_COV) python -m coverage report

coverage-html: coverage
	$(RUN_COV) python -m coverage html
	@echo "Report written to htmlcov/index.html"

conformance:
	mkdir -p $(PYTEST_TEMP) $(CONFORMANCE_DIR)/ts
	test -x $(CONFORMANCE_DIR)/pyenv/bin/python || python3 -m venv $(CONFORMANCE_DIR)/pyenv
	$(CONFORMANCE_DIR)/pyenv/bin/python -m pip install -q '$(CONFORMANCE_PY_SDK)'
	cd $(CONFORMANCE_DIR)/ts && npm install --silent --no-audit --no-fund '$(CONFORMANCE_TS_SDK)'
	UMCP_CONFORMANCE_PYTHON=$(CONFORMANCE_DIR)/pyenv/bin/python UMCP_CONFORMANCE_NODE_PATH=$(CONFORMANCE_DIR)/ts/node_modules \
		$(RUN) python -m pytest tests/test_sdk_conformance.py -q -p no:cacheprovider --basetemp=$(PYTEST_TEMP) $(PYTEST_ARGS)

lint:
	@if command -v ruff >/dev/null; then \
		ruff check umcp.py aioumcp.py umcp_shared.py umcp_openapi.py umcp_apidoc.py umcp_openapi_hub.py umcp_auth.py examples/proxmox_server.py examples/portainer_server.py tests/test_openapi.py tests/test_openapi_async.py tests/test_openapi_hub.py tests/test_auth.py tests/test_protocol_revisions.py tests/test_stream_resumption.py tests/test_sdk_conformance.py tests/test_oauth_resource.py tests/test_elicitation.py tests/test_mcp_2026_fixtures.py tests/conformance; \
	else \
		echo "ruff not installed; skipping"; \
	fi

temp-info:
	@echo "PROJECT_TMP_ROOT=$(PROJECT_TMP_ROOT)"
	@echo "TMPDIR=$(TMPDIR)"
	@echo "PYTHONPYCACHEPREFIX=$(PYTHONPYCACHEPREFIX)"
	@echo "PIP_CACHE_DIR=$(PIP_CACHE_DIR)"

clean:
	rm -rf $(PROJECT_TMP_ROOT)/cache/pycache $(PROJECT_TMP_ROOT)/cache/pip $(PROJECT_TMP_ROOT)/cache/uv \
		$(PROJECT_TMP_ROOT)/cache/npm $(CONFORMANCE_DIR) \
		$(PROJECT_TMP_ROOT)/build $(PROJECT_TMP_ROOT)/tests $(PROJECT_TMP_ROOT)/logs
	rm -rf .pytest_cache .coverage htmlcov __pycache__ .ruff_cache
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete
	find . -type f -name 'mcpserver.log' -delete

install:
	pip install .

dev:
	pip install -e '.[dev]' || pip install -e .
