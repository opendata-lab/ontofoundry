PYTHON ?= ../../apps/api/.venv/bin/python
DIST := dist

.PHONY: zip clean

# Each archive includes shared licence/provenance files; fixtures and budgets stay local.
zip:
	@PYTHONDONTWRITEBYTECODE=1 $(PYTHON) build_packages.py --output-dir $(DIST)

clean:
	@rm -rf $(DIST)
