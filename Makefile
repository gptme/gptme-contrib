.PHONY: help test typecheck typecheck-coverage typecheck-scripts typecheck-plugins test-packages test-changed-packages typecheck-packages typecheck-fast test-plugin test-plugins test-integration test-unit check-names list-packages list-plugins

# Plugins not yet CI-ready (tests exist but weren't validated before dynamic discovery)
# TODO: Fix these tests and remove from exclude list - see GitHub issue tracking
# - gptme-ace, gptme-attention-tracker: tests never ran in CI
# - gptme-imagen: only test_image_gen_phase1.py was tested before, full dir fails
# - gptme-claude-code, gptme-lsp, gptme-warpgrep: tests never ran in CI
EXCLUDE_PLUGINS :=

# Dynamic discovery - find all directories with Makefile (skip symlinks)
PACKAGE_DIRS := $(shell find packages -maxdepth 1 -mindepth 1 -type d ! -type l ! -name '__pycache__' 2>/dev/null)
# Packages that have a tests/ directory. CI discovery is by test presence, not
# by Makefile presence: a package with tests but no Makefile used to get NO CI
# job at all, so a stale test expectation survived a dependency pin bump
# unnoticed (gptme-usage, 11 days - gptme/gptme-contrib#1973).
PACKAGE_TEST_DIRS := $(shell for d in $(PACKAGE_DIRS); do [ -d "$$d/tests" ] && echo "$$d"; done)
# Packages excluded from the CI package matrix. Keep this empty unless a suite
# genuinely cannot run - the discovery job prints the excluded set so a silent
# coverage loss shows up in the CI log instead of vanishing.
EXCLUDE_PACKAGES :=
# Base ref for changed-package detection (override with BASE=<ref>)
BASE ?= origin/master
PLUGIN_DIRS := $(shell find plugins -maxdepth 1 -mindepth 1 -type d ! -type l 2>/dev/null)

# Centralize tool caches at the repo root so per-package runs (which cd into
# each package via `make -C`) don't scatter cache dirs into packages/* dirs.
# A leftover cache dir keeps a removed package's directory alive as an untracked
# orphan, which uv's `members = ["packages/*"]` glob then rejects (missing
# pyproject.toml) — breaking ALL uv workspace resolution and every service that
# shells out to uv. Absolute paths so they stay central under `-C`.
export MYPY_CACHE_DIR := $(CURDIR)/.mypy_cache
export RUFF_CACHE_DIR := $(CURDIR)/.ruff_cache

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

test: test-packages test-plugins test-integration test-unit  ## Run all tests

test-integration:  ## Run integration tests (git hooks, etc.)
	@echo "Running integration tests..."
	uv run --with pytest pytest tests/integration/ -v

test-unit:  ## Run unit tests (tests/ excluding tests/integration/)
	@echo "Running unit tests..."
	uv run --with pytest --with pytest-xdist --with rich --with ./packages/gptmail \
		--with feedparser --with beautifulsoup4 --with python-dotenv --with requests --with pyyaml --with click \
		pytest $(if $(strip $(UNIT_TESTS)),$(UNIT_TESTS),tests/ --ignore=tests/integration/) \
		-n auto --dist worksteal \
		-v

typecheck: typecheck-packages typecheck-scripts typecheck-plugins  ## Run all type checks

# Hook scripts are consumed by the brain repo through symlinks and typechecked
# there with gptme-rag importable. Without this target, a signature drift in an
# import fallback (gptme/gptme-contrib#1934) lands green here and turns the
# brain's scheduled typecheck red.
typecheck-scripts:  ## Run mypy for harness hook scripts
	@# --no-sync: the hook imports gptme_rag and gptme, which are workspace
	@# members rather than root dependencies. Requires `uv sync --all-packages`
	@# first (CI does this); a bare `uv run` would sync the root env without them
	@# and report false import-not-found errors.
	@echo "Running typecheck for scripts/claude-code-hooks..."
	@# Supply the Python <3.11 tomli fallback even on newer Python: mypy checks
	@# that import too. Do not suppress missing imports globally: unresolved
	@# gptme_rag/gptme must fail rather than silently skip signature checking.
	@uv run --no-sync --with mypy --with tomli python -m mypy --config-file scripts/claude-code-hooks/mypy.ini scripts/claude-code-hooks/ --no-incremental

# One mypy pass over every package's src/ to produce a type-precision report
# (cobertura XML, uploaded to Codecov with the `type-coverage` flag). This is
# a metric, not a gate: the per-package `typecheck-packages` target stays the
# gate, so errors here (a package whose deps aren't importable in this single
# environment) do not fail the target; only a missing report does.
# Read the number as a trend, not an absolute: `--ignore-missing-imports` turns
# an unimportable optional dep into `Any`, and those lines still count as
# checked, so a dependency-resolution change can move the number without any
# annotation change.
typecheck-coverage:  ## Write a mypy type-precision report (.mypy_coverage_report/cobertura.xml)
	@echo "Generating type coverage report..."
	@rm -rf .mypy_coverage_report
	@MYPYPATH="$$(ls -d packages/*/src | tr '\n' ':')" \
		uv run --no-sync --with mypy --with lxml --with types-PyYAML --with types-requests mypy $$(ls -d packages/*/src) \
		--ignore-missing-imports --explicit-package-bases --namespace-packages \
		--cobertura-xml-report .mypy_coverage_report --no-incremental > .mypy_coverage_report.log 2>&1 || true
	@tail -1 .mypy_coverage_report.log
	@# Fail loudly if mypy wrote no report, but never block: CI runs this step
	@# with `continue-on-error`, so this is a warning signal, not a gate.
	@test -f .mypy_coverage_report/cobertura.xml

# ============================================================
# Package targets (dynamically discovered)
# ============================================================

list-packages:  ## List all discovered packages
	@echo "Discovered packages:"
	@for pkg in $(PACKAGE_DIRS); do echo "  - $$(basename $$pkg)"; done

# Run the test suite of one package. Packages with their own Makefile use it
# (per-package extras, custom pytest flags); packages without one fall back to
# a generic pytest run of their tests/ directory from the workspace root, so a
# missing Makefile can never silently drop a package from coverage.
test-package:  ## Run tests for one package (PKG=<name>)
	@pkg="packages/$(PKG)"; \
	if [ ! -d "$$pkg/tests" ]; then echo "no tests/ directory for $(PKG)"; exit 1; fi; \
	if [ -f "$$pkg/Makefile" ]; then \
		$(MAKE) -C "$$pkg" test; \
	else \
		uv run --all-packages pytest "$$pkg/tests" -v; \
	fi

test-packages:  ## Run tests for all packages
	@echo "Running tests for all packages..."
	@failed=; \
	for pkg in $(PACKAGE_TEST_DIRS); do \
		name=$$(basename $$pkg); \
		excluded=false; \
		for ex in $(EXCLUDE_PACKAGES); do \
			if [ "$$name" = "$$ex" ]; then excluded=true; break; fi; \
		done; \
		if [ "$$excluded" = "false" ]; then \
			echo "\n=== Testing $$name ==="; \
			$(MAKE) test-package PKG=$$name || failed=1; \
		fi; \
	done; \
	if [ -n "$$failed" ]; then exit 1; fi

test-changed-packages:  ## Run tests only for packages/plugins changed since BASE (default: origin/master)
	@ALL=$$(git diff --name-only "$(BASE)"...HEAD 2>/dev/null); \
	CHANGED=$$(echo "$$ALL" | grep -E '^(packages|plugins)/' | cut -d/ -f1-2 | sort -u \
		| while IFS= read -r p; do [ -d "$$p/tests" ] && echo "$$p"; done); \
	if echo "$$ALL" | grep -qE '^(Makefile|pyproject\.toml|uv\.lock|\.github/workflows/test-packages\.yml)'; then \
		echo "Shared workspace config changed vs $(BASE) — running all packages and plugins"; \
		failed=; \
		$(MAKE) test-packages || failed=1; \
		$(MAKE) test-plugins || failed=1; \
		if [ -n "$$failed" ]; then exit 1; fi; \
	elif [ -z "$$CHANGED" ]; then \
		echo "No changed packages or plugins detected vs $(BASE) — running all packages and plugins"; \
		failed=; \
		$(MAKE) test-packages || failed=1; \
		$(MAKE) test-plugins || failed=1; \
		if [ -n "$$failed" ]; then exit 1; fi; \
	else \
		printf 'Changed packages/plugins:\n'; \
		echo "$$CHANGED" | sed 's/^/  /'; \
		failed=; \
		for dir in $$CHANGED; do \
			name=$$(basename "$$dir"); \
			case "$$dir" in \
				plugins/*) excludes="$(EXCLUDE_PLUGINS)"; exclude_var=EXCLUDE_PLUGINS ;; \
				*) excludes="$(EXCLUDE_PACKAGES)"; exclude_var=EXCLUDE_PACKAGES ;; \
			esac; \
			skip=false; \
			for ex in $$excludes; do \
				if [ "$$name" = "$$ex" ]; then skip=true; break; fi; \
			done; \
			if [ "$$skip" = "true" ]; then \
				printf '\n=== Skipping %s (listed in %s) ===\n' "$$name" "$$exclude_var"; \
				continue; \
			fi; \
			printf '\n=== Testing %s (changed) ===\n' "$$dir"; \
			case "$$dir" in \
				plugins/*) $(MAKE) test-plugin PLUGIN=$$name || failed=1 ;; \
				*) $(MAKE) test-package PKG=$$name || failed=1 ;; \
			esac; \
		done; \
		if [ -n "$$failed" ]; then exit 1; fi; \
	fi

typecheck-packages:  ## Run mypy for all packages (or PACKAGES="pkg1 pkg2")
	@echo "Running typecheck for $(if $(strip $(PACKAGES)),$(PACKAGES),all) packages..."
	@failed=; \
	for pkg in $(if $(strip $(PACKAGES)),$(addprefix packages/,$(PACKAGES)),$(PACKAGE_DIRS)); do \
		if [ -f "$$pkg/Makefile" ]; then \
			echo "\n=== Typechecking $$(basename $$pkg) ==="; \
			$(MAKE) -C "$$pkg" typecheck || failed=1; \
		fi \
	done; \
	if [ -n "$$failed" ]; then exit 1; fi

# Plugins are workspace members but were never type-checked: pre-commit mypy
# excludes plugins/ and typecheck-packages loops over packages/ only, so a
# StopPropagation(msg) call that silently disabled the action-receipts scope
# gate shipped despite a plain mypy call-arg error (gptme/gptme-contrib#3262).
# One pass per plugin src/ with the root mypy config; src/ dirs without Python
# files are skipped (mypy aborts on an empty target). Needs `uv sync
# --all-packages` first: with --ignore-missing-imports an absent gptme would
# pass silently. unused-ignore is off because the installed gptme version and
# optional deps (faiss, sentence-transformers) decide whether a compat ignore
# is used, so that error would flip with the environment.
typecheck-plugins:  ## Run mypy for each plugin's src/
	@echo "Running typecheck for plugins..."
	@failed=; \
	for plugin in $(PLUGIN_DIRS); do \
		[ -n "$$(find "$$plugin/src" -name '*.py' -print -quit 2>/dev/null)" ] || continue; \
		echo "\n=== Typechecking $$(basename $$plugin) ==="; \
		uv run --no-sync --with mypy --with types-PyYAML --with types-requests python -m mypy \
			--ignore-missing-imports --disable-error-code=unused-ignore "$$plugin/src" || failed=1; \
	done; \
	if [ -n "$$failed" ]; then exit 1; fi

# Opt-in ty 1.0 whole-tree pass. ~120x faster than the per-package mypy loop
# (1.44s vs 173.5s, 2026-12-02) but not gate-ready: default settings report
# ~187 errors that are mostly dict-literal inference false positives. Keep
# mypy as the blocking gate. Re-evaluate when those settle.
# Install: uv tool install ty
typecheck-fast:  ## Fast whole-tree ty check (opt-in; not a gate)
	@command -v ty >/dev/null || { echo "ty not found. Install with: uv tool install ty"; exit 1; }
	@targets=$$(for d in packages/*/src; do \
		[ -n "$$(find "$$d" -name '*.py' -print -quit 2>/dev/null)" ] && echo "$$d"; \
	done); \
	echo "Running ty check (advisory) on:"; echo "$$targets" | tr ' ' '\n'; \
	ty check $$targets

# ============================================================
# Plugin targets (dynamically discovered)
# ============================================================

list-plugins:  ## List all discovered plugins
	@echo "Discovered plugins:"
	@for plugin in $(PLUGIN_DIRS); do echo "  - $$(basename $$plugin)"; done

test-plugin:  ## Run tests for one plugin (PLUGIN=name)
	@test -n "$(PLUGIN)" || { echo "usage: make test-plugin PLUGIN=name"; exit 2; }
	uv run --with pytest --with pytest-timeout --with "./plugins/$(PLUGIN)[test]" pytest "plugins/$(PLUGIN)/tests" -v -m "not slow" --timeout=30

test-plugins:  ## Run tests for all plugins with test directories (honours EXCLUDE_PLUGINS)
	@echo "Running tests for all plugins..."
	@failed=; \
	for plugin in $(PLUGIN_DIRS); do \
		if [ -d "$$plugin/tests" ]; then \
			name=$$(basename $$plugin); \
			excluded=false; \
			for ex in $(EXCLUDE_PLUGINS); do \
				if [ "$$name" = "$$ex" ]; then excluded=true; break; fi; \
			done; \
			if [ "$$excluded" = "true" ]; then \
				echo "\n=== Skipping $$name (listed in EXCLUDE_PLUGINS) ==="; \
				continue; \
			fi; \
			echo "\n=== Testing $$name ==="; \
			$(MAKE) test-plugin PLUGIN=$$name || failed=1; \
		fi \
	done; \
	if [ -n "$$failed" ]; then exit 1; fi

# ============================================================
# CI Helper targets (for GitHub Actions matrix)
# ============================================================

ci-list-packages-json:  ## Output packages with tests/ as JSON array for CI matrix (excludes EXCLUDE_PACKAGES)
	@for pkg in $(PACKAGE_TEST_DIRS); do \
		name=$$(basename $$pkg); \
		excluded=false; \
		for ex in $(EXCLUDE_PACKAGES); do \
			if [ "$$name" = "$$ex" ]; then excluded=true; break; fi; \
		done; \
		if [ "$$excluded" = "false" ]; then echo $$name; fi; \
	done | python3 -c 'import json, sys; print(json.dumps(sys.stdin.read().splitlines()))'

ci-list-excluded-packages:  ## Print packages excluded from the CI package matrix
	@for pkg in $(PACKAGE_TEST_DIRS); do \
		name=$$(basename $$pkg); \
		for ex in $(EXCLUDE_PACKAGES); do \
			if [ "$$name" = "$$ex" ]; then echo "$$name (listed in EXCLUDE_PACKAGES)"; fi; \
		done; \
	done

ci-list-plugins-json:  ## Output plugins with tests as JSON array for CI matrix (excludes EXCLUDE_PLUGINS)
	@for plugin in $(PLUGIN_DIRS); do \
		name=$$(basename $$plugin); \
		if [ -d "$$plugin/tests" ]; then \
			excluded=false; \
			for ex in $(EXCLUDE_PLUGINS); do \
				if [ "$$name" = "$$ex" ]; then excluded=true; break; fi; \
			done; \
			if [ "$$excluded" = "false" ]; then echo $$name; fi; \
		fi; \
	done | jq -R -s -c 'split("\n") | map(select(length > 0))'

check-names:  ## Validate naming patterns (no instance names in template)
	@bash scripts/precommit/check-names.sh

publish-package:  ## Publish a specific package (usage: make publish-package PKG=gptodo)
	@test -n "$(PKG)" || (echo "Usage: make publish-package PKG=gptodo" && exit 1)
	$(MAKE) -C packages/$(PKG) publish
