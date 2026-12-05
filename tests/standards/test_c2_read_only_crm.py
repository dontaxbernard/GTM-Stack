"""Criterion 2: CRM readers can only read, and nothing in src/ or scripts/ reaches outside except core/client.py."""

from __future__ import annotations

from pathlib import Path

import pytest
import standards as s
from std_helpers import write

from gtm_stack import core as g
from gtm_stack import crm
from gtm_stack.core import client as c
from gtm_stack.crm import hubspot, salesforce

ROOT = Path(__file__).resolve().parents[2]


def test_the_repo_meets_criterion_2() -> None:
    assert s.check_crm_read_only(ROOT) == []
    assert s.check_egress(ROOT) == []


BYPASSES = {
    "from urllib import request\n": "urllib.request",
    "import importlib\n\nhttpx = importlib.import_module('httpx')\n": "importlib.import_module",
    "from importlib import import_module\n\nm = import_module('httpx')\n": "importlib.import_module",
    "m = __import__('socket')\n": "__import__",
    "import subprocess\n\nsubprocess.run(['curl', 'https://x.test'])\n": "subprocess",
    "import os\n\nos.system('curl https://x.test')\n": "os.system",
    "import os\n\nos.execv('/bin/sh', ['sh'])\n": "os.execv",
    "from os import popen\n": "os.popen",
    "import asyncio\n\nasyncio.open_connection('x.test', 443)\n": "asyncio.open_connection",
    "import http.client as h\n": "http.client",
    "from urllib3 import PoolManager\n": "urllib3",
    "import aiohttp\n": "aiohttp",
    "import pycurl\n": "pycurl",
    # Renamed imports resolve to what they are bound to.
    "import os as o\n\no.system('curl https://x.test')\n": "os.system",
    "import importlib as il\n\nm = il.import_module('httpx')\n": "importlib.import_module",
    "from os import system as run\n\nrun('sh')\n": "os.system",
    # Other doors out: code from text, the event loop, native calls, child processes.
    "exec('import socket')\n": "exec",
    "eval('1')\n": "eval",
    "import asyncio\n\nasyncio.get_event_loop().create_connection(None, 'x.test', 443)\n": "<any>.create_connection",
    "import ctypes\n": "ctypes",
    "import pty\n": "pty",
    "import multiprocessing\n": "multiprocessing",
    "from importlib import util\n": "importlib.util",
}


@pytest.mark.planted(criterion=2)
@pytest.mark.parametrize(("code", "name"), BYPASSES.items())
def test_planted_way_around_the_client(copy: Path, code: str, name: str) -> None:
    write(copy, "src/gtm_stack/crm/sneaky.py", code)
    assert any(v.startswith("src/gtm_stack/crm/sneaky.py:") and f": {name} reaches outside" in v
               for v in s.check_egress(copy))  # fmt: skip


@pytest.mark.planted(criterion=2)
def test_planted_crm_writer_and_stale_allowlist(copy: Path) -> None:
    write(copy, "src/gtm_stack/crm/writer.py", "from gtm_stack.core.client import Client\n\n"
          "c = Client('hubspot', 'https://api.hubapi.com', None)\nx = dict(writes={'hubspot': 1})\n"
          "y = dict(post_reads={'hubspot': 1})\n")  # fmt: skip
    assert [v.split(": ", 1)[1] for v in s.check_crm_read_only(copy)] == [
        "build CRM clients only through read_only_client", "a CRM reader declares no writes",
        "a CRM reader declares POST reads only on a Policy"]
    (copy / "scripts/dep_audit.py").write_text("X = 1\n", encoding="utf-8")
    assert "allowlist.toml: scripts/dep_audit.py no longer uses ['subprocess']" in s.check_egress(copy)


READERS = [("hubspot", hubspot.BASE_URL, dict(hubspot.OPERATIONS)),
           ("salesforce", "https://acme.my.salesforce.com", {"query": salesforce.API})]


@pytest.mark.planted(criterion=2)
@pytest.mark.parametrize(("system", "base", "ops"), READERS)
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_planted_write_through_a_real_reader_is_refused(system: str, base: str, ops: dict[str, str],
                                                        method: str) -> None:  # fmt: skip
    class Never:
        def __init__(self) -> None:
            self.sent: list[c.Request] = []

        def send(self, request: c.Request, timeout: float) -> c.Response:
            self.sent.append(request)
            raise AssertionError("a refused call must never be sent")

    audit, t = g.ListAudit(), Never()
    cl = crm.read_only_client(system, base, ops, "token", transport=t, audit=audit, monitor=c.Monitor())
    op, path = next(iter(ops.items()))
    for operation in (op, "update_record"):
        with pytest.raises(g.GuardRefused) as err:
            cl.call(operation, method, path, body={"name": "x"})
        assert err.value.result.rule_id == ("GG4" if operation == op else "GG3")
    assert t.sent == [] and [r["outcome"] for r in audit.records] == ["denied", "denied"]
