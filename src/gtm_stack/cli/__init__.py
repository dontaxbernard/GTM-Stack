"""The commands: `demo` (make demo and its steps), `connect` (make integrations) and `crm_import` (make crm-import).
Run one with `python -m gtm_stack.cli.<name>`.

Every command imports this package first, so the files and folders they write (packets with raw emails, plans,
warehouses, backups, receipts) are readable by the owner of the process only, whatever the shell's umask is.
"""

import os

os.umask(0o077)
