# The make gate (frostyard core ADR-0043, ADR-0044, ADR-0071 row B4).
# These targets need no cluster, no credentials, no root and no image: they
# check the repository, not the images that frostyard/lab tests with it.
#
#   make verify          the baseline gate: verify-template and verify-python.
#                        It does not change the tracked files.
#   make verify-template the template gate (agent symlinks, docs index,
#                        risk-path list, corrections, vendored core copies)
#                        and its Node tests.
#   make verify-python   the repository policy check, the policy unittest
#                        suite, the pytest unit suite of tests/unit, and the
#                        behave feature-discovery check of tests/smoke/features.
#   make lint            the shared Ruff correctness check
#                        (`ruff check --select E,F`) that `make ci` and the
#                        nightly both run; Ruff comes from mise, and the
#                        target fails closed when the ruff on PATH is not the
#                        version pinned in mise.toml. The pin is read with the
#                        shared TOML interpretation in policies/mise_pins.py,
#                        the same one the policy gate uses, so every spelling
#                        the policy accepts reaches Ruff, and the value is
#                        compared as shell data, never spliced into the
#                        command.
#   make check           the developer gate; the same as verify.
#   make ci              verify, plus the shared lint target and the
#                        corrections records check against BASE when BASE is
#                        set (CI passes the pull request base commit): no
#                        record removed or renamed, and the old corrections
#                        file does not come back.
#
# behave and pytest are not pinned here: they come from the Debian or Ubuntu
# packages `python3-behave` and `python3-pytest`, and behave is 1.2.6, the
# same version the images under test install. mise pins Node and Ruff.
NODE_MAJOR := $(shell node -p "process.versions.node.split('.')[0]" 2>/dev/null)
PYTHON ?= python3
# The one Ruff pin lives in mise.toml (mise.lock locks its checksums); the
# lint target compares the ruff on PATH with it and fails closed otherwise.
# The lookup is the shared TOML reader the policy gate uses, so a dotted-key,
# quoted-key, literal-string or inline-table spelling that the policy accepts
# is read here as well (policies/mise_pins.py documents the accepted forms),
# and the reader rejects anything that is not an exact version before the
# value is carried at all.
# No recipe expands $(RUFF_PIN): a decoded TOML value is data, not shell
# source, and $(shell) strips trailing line breaks from what it captures, so an
# expanded value could splice file text into a command or let a pin the policy
# rejects compare equal to the pinned Ruff. The lint target therefore reads the
# pin into a shell variable itself; this definition is what $(origin RUFF_PIN)
# protects from an environment or command-line override.
RUFF_PIN := $(shell $(PYTHON) policies/mise_pins.py mise.toml 2>/dev/null)

.PHONY: verify verify-template verify-python lint check ci

verify: verify-template verify-python

# Node.js exits 0 when its test glob matches nothing (ADR-0010), so each
# Node test recipe first requires at least 1 test file.
verify-template:
	@if ! ls test/*.test.mjs >/dev/null 2>&1; then echo "FAIL: no files match test/*.test.mjs; node --test would run zero tests"; exit 1; fi
	@if ! command -v node >/dev/null 2>&1; then echo "FAIL: make verify-template requires Node.js 22 or later (mise install)"; exit 1; fi
	@if [ "$(NODE_MAJOR)" = "" ] || [ "$(NODE_MAJOR)" -lt 22 ]; then echo "FAIL: make verify-template requires Node.js 22 or later (found: $$(node --version 2>/dev/null || echo missing))"; exit 1; fi
	node scripts/check-template.mjs
	node --test test/*.test.mjs

# Each command fails on an empty input (ADR-0010): `unittest discover` exits 5
# when it runs no test (Python 3.12 and later), pytest exits 5 when it collects
# none, and check_feature_discovery.py fails when it selects no scenario.
verify-python:
	$(PYTHON) -m unittest discover -s policies -p 'test_*.py'
	$(PYTHON) policies/check_repository.py
	PYTHONPATH=. $(PYTHON) -m pytest -q tests/unit
	PYTHONPATH=. $(PYTHON) policies/check_feature_discovery.py tests/smoke/features/

lint:
	@if [ "$(origin RUFF_PIN)" != "file" ]; then echo "FAIL: RUFF_PIN must come from mise.toml, not the $(origin RUFF_PIN)"; exit 1; fi
	@pin=$$($(PYTHON) policies/mise_pins.py mise.toml) || exit 1; \
	if [ -z "$$pin" ]; then echo "FAIL: mise.toml has no ruff pin"; exit 1; fi; \
	if ! command -v ruff >/dev/null 2>&1; then echo "FAIL: make lint requires Ruff $$pin (mise install)"; exit 1; fi; \
	if [ "$$(ruff --version 2>/dev/null)" != "ruff $$pin" ]; then echo "FAIL: make lint requires Ruff $$pin, found $$(ruff --version 2>/dev/null || echo missing); run mise install and put its shims first on PATH"; exit 1; fi; \
	ruff check --select E,F

check: verify

ci: verify lint
	@if [ -n "$(BASE)" ]; then node scripts/check-corrections.mjs --base "$(BASE)"; fi
