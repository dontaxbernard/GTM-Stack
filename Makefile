# Everything runs on generated sample data with no API keys.
PY ?= .venv/bin/python
# The engine is installed as a pinned dependency at one exact commit, the way a real customer would use it.
ENGINE_COMMIT := 8fc6f40c121d7807ae898aa724de9aa790b7e1eb
# shortcut: the engine repo is private, so a local checkout can stand in: make setup ENGINE_SRC=../gtm-platform
ENGINE_SRC ?= git+https://github.com/dontaxbernard/gtm-platform@$(ENGINE_COMMIT)
export PYTHONPATH := src

.PHONY: setup test lint deps-audit demo eval audit outbound reliability copilot eval-results eval-accept inbound crm-import crm-sync integrations data

setup:
	python3 -m venv .venv
	$(PY) -m pip install --require-hashes --no-deps -r requirements.txt
	$(PY) -m pip install --no-deps "$(ENGINE_SRC)"
	$(PY) scripts/check_engine_pin.py $(ENGINE_COMMIT)

# Bandit scans shipped code only; tests use assert by design.
# shortcut: Bandit 1.9.4 prints 9 harmless "nosec encountered" warnings on the f-string SQL lines (each nosec is still
# needed: removing one fails the scan); re-check when Bandit is upgraded past 1.9.4.
# shortcut: the scan list (src scripts) is fixed; add any new top-level code folder to it when one is created.
# pip-audit checks requirements.txt against PyPI's advisories (needs network); triaged false positives go in
# security/pip-audit-allowlist.toml with a reason and an expiry. The daily audit runs it too, for new disclosures.
lint:
	$(PY) -m ruff check .
	$(PY) -m mypy src scripts tests
	$(PY) -m bandit -q -r src scripts
	$(PY) scripts/dep_audit.py
	$(PY) scripts/lint_workflows.py
	$(PY) scripts/lint_readme.py

deps-audit:
	$(PY) scripts/dep_audit.py

test: lint
	$(PY) -m pytest --cov --cov-report=term-missing --cov-fail-under=100

demo:
	$(PY) -m gtm_stack.cli.demo --out out

# The CI regression gate: exits 1 if the accepted prompt version falls under the floor or below its committed result.
eval:
	$(PY) -m gtm_stack.cli.demo --out out --only eval $(EVAL_ARGS)

# After a reviewed prompt or golden change: rewrite each prompt version's committed results, then commit them.
eval-results:
	$(PY) -m gtm_stack.cli.demo --out out --only eval --write-results

# Only in a reviewed PR that accepts a new prompt version (ACCEPTED in src/gtm_stack/copilot/__init__.py): the gate's new baseline.
eval-accept:
	$(PY) -m gtm_stack.cli.demo --out out --only eval --write-results --accept

copilot:
	$(PY) -m gtm_stack.cli.demo --out out --only copilot

audit:
	$(PY) -m gtm_stack.cli.demo --out out --only audit $(AUDIT_ARGS)

outbound:
	$(PY) -m gtm_stack.cli.demo --out out --only outbound

reliability:
	$(PY) -m gtm_stack.cli.demo --out out --only reliability

inbound:
	$(PY) -m gtm_stack.cli.demo --out out --only inbound

# Read a real CRM (read-only) into out/crm/$(CRM)/ and score it. Tokens come from the environment: see src/gtm_stack/cli/crm_import.py.
crm-import:
	$(PY) -m gtm_stack.cli.crm_import --crm $(CRM)

# Keep out/crm/$(CRM)/warehouse.db current, read-only: run it from a scheduler (docs/runbook.md, section 2b).
# Optional: MAPPING=crm-mapping.toml (the company's own and Clay-filled fields), SYNC_ARGS="--mode full".
crm-sync:
	$(PY) -m gtm_stack.cli.crm_sync --crm $(CRM) $(if $(MAPPING),--mapping $(MAPPING)) $(SYNC_ARGS)

# Connect, test, turn on or off, and disconnect the business's own accounts: enrichment, calendars, email and AI models.
# Keys stay in the environment; see src/gtm_stack/cli/connect.py. Example: make integrations ARGS=list
integrations:
	$(PY) -m gtm_stack.cli.connect $(ARGS)

# Back up, restore, erase one person, offboard a business with a deletion receipt. See src/gtm_stack/cli/data_ops.py.
# Example: make data ARGS=backup
data:
	$(PY) -m gtm_stack.cli.data_ops $(ARGS)
