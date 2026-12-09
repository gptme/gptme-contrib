.PHONY: test typecheck

test:  ## Run tests with the wheel-build regression test's dependencies
	uv run --extra test pytest tests/ -v

typecheck:
	uv run --with mypy mypy src/ --ignore-missing-imports
