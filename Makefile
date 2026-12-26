# Everything runs on generated sample data with no API keys.
PY ?= .venv/bin/python
# The Python that makes .venv; it must be 3.11 or newer.
PYTHON ?= python3
# The engine is installed as a pinned dependency at one exact commit, the way a real customer would use it.
ENGINE_COMMIT := ebd4373dbd15e36184ac678b06a99b535b2daee4
# To try a local checkout without verifying the Git pin: make setup ENGINE_SRC=../gtm-platform
ENGINE_SRC ?= git+https://github.com/dontaxbernard/gtm-platform@$(ENGINE_COMMIT)
export PYTHONPATH := src

.PHONY: setup setup-crm test lint deps-audit demo eval audit outbound reliability copilot eval-results eval-accept inbound crm-import crm-sync crm-writeback crm-cleanup crm-load outbound-run outbound-send by-hand metrics-launcher page page-launcher inbound-run integrations data dns-check results triggers stress-lists stress-merges customer-package

# All that reading a CRM needs (crm-import, crm-sync, data): no engine. An older python3? PYTHON=python3.13
setup-crm:
	$(PYTHON) -c 'import sys; sys.exit("GTM Stack needs Python 3.11 or newer: make setup PYTHON=python3.13" if sys.version_info < (3, 11) else 0)'
	$(PYTHON) -m venv .venv
	$(PY) -m pip install --require-hashes --no-deps -r requirements.txt

setup: setup-crm
	$(PY) -m pip install --no-deps "$(ENGINE_SRC)"
	$(PY) scripts/check_engine_pin.py $(ENGINE_COMMIT)

# Bandit scans shipped code only; tests use assert by design.
# shortcut: Bandit 1.9.4 prints 9 harmless "nosec encountered" warnings on the f-string SQL lines (each nosec is still
# needed: removing one fails the scan); re-check when Bandit is upgraded past 1.9.4.
# shortcut: the scan list (src scripts tools) is fixed; add any new top-level code folder to it when one is created.
# pip-audit checks requirements.txt against PyPI's advisories (needs network); triaged false positives go in
# security/pip-audit-allowlist.toml with a reason and an expiry. The daily audit runs it too, for new disclosures.
lint:
	$(PY) -m ruff check .
	$(PY) -m mypy src scripts tests
	$(PY) -m mypy tools/buy-gate/gate.py
	$(PY) -m bandit -q -r src scripts tools
	$(PY) scripts/dep_audit.py
	$(PY) scripts/lint_workflows.py
	$(PY) scripts/lint_readme.py

deps-audit:
	$(PY) scripts/dep_audit.py

test: lint
	$(PY) -m pytest --cov --cov-report=term-missing --cov-fail-under=100

# The commands that read a whole lead list, against made-up CRMs of 40,000 leads, about 6 minutes for each seed: make stress-lists SEEDS="4 5 6"
SEEDS ?= 1
stress-lists:
	$(PY) -m tests.scale.run --seeds $(SEEDS)

# Every duplicate in a made-up CRM of 40,000 leads merged by the monthly cleanup, and every record checked afterwards: make stress-merges SEEDS="4 5 6" CRM=salesforce
stress-merges:
	$(PY) -m tests.scale.merges --seeds $(SEEDS) $(if $(CRM),--crm $(CRM))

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

# Read a real CRM (read-only) into out/crm/$(CRM)/, score it and list its proposed merges and records to fix. Tokens
# come from the environment: see src/gtm_stack/cli/crm_import.py. One folder per business: IMPORT_ARGS="--out out/acme".
crm-import:
	$(PY) -m gtm_stack.cli.crm_import --crm $(CRM) $(IMPORT_ARGS)

# The same from CSV files into out/crm/csv/: HubSpot, Salesforce or Clay exports, or a spreadsheet of leads. FILES is
# files or a folder. Example: make csv-import FILES="companies.csv contacts.csv" IMPORT_ARGS="--out out/acme"
.PHONY: csv-import
csv-import:
	$(PY) -m gtm_stack.cli.crm_import --crm csv $(IMPORT_ARGS) --files $(FILES)

# Keep out/crm/$(CRM)/warehouse.db current, read-only: run it from a scheduler (docs/runbook.md, section 2b).
# Optional: MAPPING=crm-mapping.toml (the company's own and Clay-filled fields), SYNC_ARGS="--mode full".
crm-sync:
	$(PY) -m gtm_stack.cli.crm_sync --crm $(CRM) $(if $(MAPPING),--mapping $(MAPPING)) $(SYNC_ARGS)

# What went wrong in the CRM since the last check: new duplicates, details that went missing, values that look wrong.
# Reads the copy the last crm-sync, crm-import or csv-import left, so run it after one; changes nothing in the CRM.
# See docs/crm-watch.md. Example: make crm-watch CRM=hubspot ARGS="--days 30"
.PHONY: crm-watch
crm-watch:
	$(PY) -m gtm_stack.cli.crm_watch --crm $(CRM) $(ARGS)

# Look a CRM over on a schedule, by itself: set it with ARGS="--every month --day 1 --hour 9", then turn the timer on with
# scripts/regular_check.sh. It lists fixes and can email a summary; it changes nothing. See docs/regular-check.md.
.PHONY: regular-check
regular-check:
	$(PY) -m gtm_stack.cli.regular_check --tenant $(TENANT) --crm $(CRM) $(ARGS)

# Write scores, owners and enrichment back to the CRM: a preview first (nothing sent), then ARGS='--apply <run>' after
# a typed yes; ARGS='--undo <run>' puts it back. Off until connected and turned on. See src/gtm_stack/cli/crm_writeback.py.
# Example: make crm-writeback TENANT=acme CRM=hubspot ARGS='--from-outbound out/outbound/hubspot/plan.json'
crm-writeback:
	$(PY) -m gtm_stack.cli.crm_writeback --tenant $(TENANT) --crm $(CRM) $(ARGS)

# Clean the CRM once a month: ARGS=--list, a person's yes or no on each row, ARGS=--plan (saves every affected record),
# then ARGS='--apply <run>' with two typed confirmations. Merges are permanent. CRM=csv makes a clean copy of each file of
# the last csv-import instead, and never changes the files themselves. See src/gtm_stack/cli/crm_cleanup.py.
crm-cleanup:
	$(PY) -m gtm_stack.cli.crm_cleanup --tenant $(TENANT) --crm $(CRM) $(ARGS)

# Load CSV files into the CRM: ARGS='--plan leads.csv' matches every row and shows what would change (nothing sent), then
# ARGS='--apply <run>' with two typed confirmations. Off until `max_adds` is set. See src/gtm_stack/cli/crm_load.py.
crm-load:
	$(PY) -m gtm_stack.cli.crm_load --tenant $(TENANT) --crm $(CRM) $(ARGS)

# Today's outbound leads from the synced CRM, as a plan in out/outbound/<crm>/ (nothing sent or written). See
# src/gtm_stack/cli/outbound_run.py. Example: make outbound-run CRM=hubspot ARGS=--paid-lookups
outbound-run:
	$(PY) -m gtm_stack.cli.outbound_run --crm $(CRM) $(ARGS)

# Send the latest plan's first emails: shows each one in full, then sends exactly those after a typed yes. Nothing goes
# out until the business's email provider is on and in draft or live mode. See src/gtm_stack/cli/outbound_send.py.
# Example: make outbound-send TENANT=acme CRM=hubspot ARGS="--only hubspot:123" (CRM=csv: the last csv-import)
outbound-send:
	$(PY) -m gtm_stack.cli.outbound_send --tenant $(TENANT) --crm $(CRM) $(ARGS)

# Which leads are real enough to pay for an email or phone lookup: a list to buy from with its price, and the rest with
# why. Reads two CSV files, buys nothing. See docs/lead-check.md and src/gtm_stack/cli/lead_check.py.
# Example: make lead-check LEADS=leads.csv ARGS="--proof proof.csv --price email=0.02 --price phone=0.05"
.PHONY: lead-check
lead-check:
	$(PY) -m gtm_stack.cli.lead_check --leads "$(LEADS)" $(ARGS)

# Internal, not in the customer package.
# Which companies to contact first, from what changed there lately (a purchase, a new order system, an empty territory):
# out/triggers/contact-first.html. Contacts nobody, opens no page. See docs/triggers.md and src/gtm_stack/cli/triggers.py.
# Example: make triggers TENANT=acme ARGS="--add seen.csv"
triggers:
	$(PY) -m gtm_stack.cli.triggers --tenant $(TENANT) $(ARGS)

# Deals gone quiet, lost deals worth another try and leads nobody followed up with, as a call list ranked by what each
# deal is worth, from the last import or sync. Sends and changes nothing. See docs/missed-revenue.md and
# src/gtm_stack/cli/missed_revenue.py. Example: make missed-revenue TENANT=acme CRM=hubspot ARGS="--quiet-days 45"
.PHONY: missed-revenue slipping win-back
missed-revenue:
	$(PY) -m gtm_stack.cli.missed_revenue --tenant $(TENANT) --crm $(CRM) $(ARGS)

# Customers who stopped ordering or order less than they did, in dollars, from the invoices the accounting system exports.
# Reads files only; sends and changes nothing. FILES is one file, or a folder that holds several. See docs/slipping.md and
# src/gtm_stack/cli/slipping.py. Example: make slipping TENANT=acme FILES=invoices.csv ARGS="--dates mdy"
slipping:
	$(PY) -m gtm_stack.cli.slipping --tenant "$(TENANT)" --files "$(FILES)" $(ARGS)

# The same customers with whom to contact there, who owns the account and an email ready to send, from the invoices and
# the last CRM import or sync. Sends nothing without --send and a yes typed at a terminal. See docs/win-back.md and
# src/gtm_stack/cli/win_back.py. Example: make win-back TENANT=acme CRM=hubspot FILES=invoices.csv NAME="Acme Supply"
win-back:
	$(PY) -m gtm_stack.cli.win_back --tenant "$(TENANT)" --crm $(CRM) --files "$(FILES)" --name "$(NAME)" $(ARGS)

# LinkedIn notes and calls done by a person: today's list with the text, a log of what happened, and results per test
# version. Nothing is sent. See src/gtm_stack/cli/by_hand.py. Example: make by-hand TENANT=acme ARGS="list --copy emails.toml"
by-hand:
	$(PY) -m gtm_stack.cli.by_hand --tenant $(TENANT) $(ARGS)

# Write a small program that serves one business's counts per test version (no names) to the GTM Engine or another
# local MCP client, read-only. See src/gtm_stack/cli/campaign_metrics.py.
# Example: make metrics-launcher TENANT=acme TO=~/gtm-stack-metrics
metrics-launcher:
	$(PY) -m gtm_stack.cli.campaign_metrics --tenant $(TENANT) --launcher $(TO)

# One page for the owner on what a month brought in: out/results/<month>.html. Reads only. See docs/results.md and
# src/gtm_stack/cli/results.py. Example: make results TENANT=acme CRM=hubspot MONTH=2026-12 ARGS="--engine ../acme"
results:
	$(PY) -m gtm_stack.cli.results --tenant $(TENANT) --crm $(CRM) $(if $(MONTH),--month $(MONTH)) $(ARGS)

# GTM Stack as a page with buttons, in the browser of this computer: bring customers in, answer, approve, clean. Or write a
# file to double-click that opens it. See docs/page.md. Example: make page-launcher TENANT=acme TO=~/Desktop/GTM-Stack.command
page:
	$(PY) -m gtm_stack.cli.page --tenant $(TENANT) $(PAGE_ARGS)

page-launcher:
	$(PY) -m gtm_stack.cli.page --tenant $(TENANT) $(PAGE_ARGS) --launcher $(TO)

# The zip a business installs from by opening one file (docs/delivery.md): this commit, and the engine at its pinned one.
customer-package:
	packaging/build.sh "$(ENGINE)"

# Route the company's real website sign-ups against the synced CRM, as a plan in out/inbound/<crm>/ (nothing
# assigned or held). See src/gtm_stack/cli/inbound_run.py. Example: make inbound-run CRM=hubspot ARGS="--form <id> --sdr <rep>"
inbound-run:
	$(PY) -m gtm_stack.cli.inbound_run --crm $(CRM) $(ARGS)

# Connect, test, turn on or off, and disconnect the business's own accounts: enrichment, calendars, email and AI models.
# Keys stay in the environment; see src/gtm_stack/cli/connect.py. Example: make integrations ARGS=list
integrations:
	$(PY) -m gtm_stack.cli.connect $(ARGS)

# Back up, restore, erase one person, offboard a business with a deletion receipt. See src/gtm_stack/cli/data_ops.py.
# Example: make data ARGS=backup
data:
	$(PY) -m gtm_stack.cli.data_ops $(ARGS)

# Check a sending domain before any live send: reads its public MX, SPF, DKIM and DMARC records with dig (on this
# computer) into out/dns/$(DOMAIN).txt, then checks them. Example: make dns-check DOMAIN=example.com SENDER=gmail
dns-check:
	@case "$(DOMAIN)" in ""|*[!a-zA-Z0-9.-]*) echo "DOMAIN must be a domain name, e.g. DOMAIN=example.com"; exit 2;; esac
	@mkdir -p out/dns
	@for q in "$(DOMAIN) MX" "$(DOMAIN) TXT" "_dmarc.$(DOMAIN) TXT" \
	  google._domainkey.$(DOMAIN)\ TXT selector1._domainkey.$(DOMAIN)\ CNAME selector2._domainkey.$(DOMAIN)\ CNAME \
	  s1._domainkey.$(DOMAIN)\ CNAME s2._domainkey.$(DOMAIN)\ CNAME k1._domainkey.$(DOMAIN)\ TXT \
	  mx._domainkey.$(DOMAIN)\ TXT smtp._domainkey.$(DOMAIN)\ TXT pic._domainkey.$(DOMAIN)\ TXT \
	  krs._domainkey.$(DOMAIN)\ TXT; do \
	  set -- $$q; dig +short "$$1" "$$2" | sed "s|^|$$1 $$2 |"; done > out/dns/$(DOMAIN).txt
	$(PY) -m gtm_stack.cli.connect dns-check $(DOMAIN) --records out/dns/$(DOMAIN).txt --sender $(SENDER)
