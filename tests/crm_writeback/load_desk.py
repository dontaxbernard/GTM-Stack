"""One made-up business with loading turned on, for the tests of `make crm-load` and of the page."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.core.client import Monitor
from gtm_stack.crm_writeback import desk, load_run
from gtm_stack.data import warehouse
from tests.crm_writeback.load_world import WORLDS, World

ENV = {"GTM_ACME_KEY": "made-up"}
FIELDS = {"hubspot": "accounts:industry", "salesforce": "accounts:Industry"}
APPROVER = "Ana Diaz"
# Our words for a column -> each CRM's field, spelled out here so that a wrong map in the code is caught.
NAMES = {"hubspot": {"name": "name", "site": "domain", "trade": "industry", "staff": "numberofemployees",
                     "country": "country", "first": "firstname", "last": "lastname", "email": "email",
                     "title": "jobtitle", "phone": "phone", "mobile": "mobilephone", "deal": "dealname",
                     "amount": "amount", "money": "deal_currency_code", "day": "closedate", "stage": "dealstage"},
         "salesforce": {"name": "Name", "site": "Website", "trade": "Industry", "staff": "NumberOfEmployees",
                        "country": "BillingCountry", "first": "FirstName", "last": "LastName", "email": "Email",
                        "title": "Title", "phone": "Phone", "mobile": "MobilePhone", "deal": "Name",
                        "amount": "Amount", "day": "CloseDate", "stage": "StageName"}}  # fmt: skip


class Office:
    """A CRM, and the computer GTM Stack runs on."""

    def __init__(self, crm: str, home: Path, **settings: str) -> None:
        self.crm, self.home, self.w = crm, home, WORLDS[crm]()
        self.naps: list[float] = []
        self.audit = guard.ListAudit()
        self.set(**settings)

    def set(self, **settings: str) -> None:
        conn = warehouse.connect(self.home / "warehouse.db")
        warehouse.migrate(conn)
        given = {"fields": FIELDS[self.crm], "max_adds": "100000", "approver": APPROVER} | settings
        if self.crm == "salesforce":
            given["instance_url"] = "https://acme.my.salesforce.com"
        name = f"{self.crm}-write"
        ig.connect(conn, "acme", name, {"token": "env:GTM_ACME_KEY"}, settings={k: v for k, v in given.items() if v})
        ok, why = ig.test(conn, "acme", name, transport=self.w, audit=guard.ListAudit(), monitor=Monitor(), env=ENV)
        assert ok, why
        ig.enable(conn, "acme", name)
        conn.commit()
        conn.close()

    @contextmanager
    def desk(self) -> Iterator[desk.Desk]:
        with desk.opened("acme", self.crm, db=self.home / "warehouse.db", out=self.home, env=ENV, transport=self.w,
                         sleep=self.naps.append, audit=self.audit, area=load_run.AREA) as d:  # fmt: skip
            yield d

    # --- what the CRM has ---

    def put(self, kind: str, at: str = "", **said: Any) -> str:
        words = NAMES[self.crm]
        return self.w.put(kind, {words.get(k, k): v for k, v in said.items()}, at)

    def firm(self, name: str = "Birch Labs", site: str = "birch.example", **more: Any) -> str:
        return self.put("accounts", name=name, site=site, **more)

    def person(self, first: str = "Ana", last: str = "Ruiz", email: str = "", at: str = "", **more: Any) -> str:
        return self.put("contacts", at, first=first, last=last, email=email, **more)

    def all(self, kind: str) -> list[dict[str, Any]]:
        """Every record of a kind in our words, with its company's name."""
        back = {v: k for k, v in reversed(NAMES[self.crm].items())}
        firms = self.w.recs["accounts"]
        site = NAMES[self.crm]["name"]
        out = []
        for i, v in self.w.recs[kind].items():
            at = self.w.at[kind][i]
            mine = {("deal" if kind == "opportunities" and back.get(n) == "name" else back.get(n, n)): x
                    for n, x in v.items()}  # fmt: skip
            out.append(mine | ({"at": firms[at][site]} if at else {}))
        return out

    # --- a load ---

    def file(self, text: str, name: str = "leads.csv") -> Path:
        path = self.home / "in" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def plan(self, text: str, **options: Any) -> load_run.Plan:
        with self.desk() as d:
            return load_run.plan(d, [self.file(text)], load_run.Options(**options))

    def folder(self, p: load_run.Plan) -> Path:
        return self.home / "load" / "acme" / self.crm / "runs" / p.run_id

    def table(self, p: load_run.Plan, name: str) -> list[dict[str, str]]:
        return table(self.folder(p) / name)

    def answers(self, text: str, kind: str = "contact", **options: Any) -> list[tuple[str, str]]:
        """What each row of a kind is, and why."""
        return [(r["answer"], r["why"]) for r in self.table(self.plan(text, **options), load_run.ROWS_CSV)
                if r["record"] == kind]  # fmt: skip

    def go(self, p: load_run.Plan, **typed: str) -> load_run.Outcome:
        with self.desk() as d:
            c = load_run.confirmation(d, p.run_id)
            return load_run.apply(d, p.run_id, **{"name": APPROVER, "phrase": c.phrase, "digest": c.digest,
                                                  "user": "ana", **typed})  # fmt: skip

    def load(self, text: str, **options: Any) -> load_run.Outcome:
        return self.go(self.plan(text, **options))

    @property
    def checks(self) -> Path:
        return self.home / "load" / "acme" / self.crm / load_run.CHECK_CSV


def table(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def csv_text(*rows: dict[str, str]) -> str:
    """Rows as a CSV file, with a column for everything any of them says."""
    heads = list(dict.fromkeys(k for r in rows for k in r))

    def cell(v: str) -> str:
        return '"' + v.replace('"', '""') + '"' if re.search(r'[",\n]', v) else v

    return "\n".join([",".join(heads), *(",".join(cell(r.get(h, "")) for h in heads) for r in rows)]) + "\n"


__all__ = ["APPROVER", "ENV", "FIELDS", "NAMES", "Office", "World", "csv_text", "table"]
