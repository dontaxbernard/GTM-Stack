"""The page's screen for who is slipping, from the invoice file to the list. Every customer here is made up."""

from __future__ import annotations

import csv
import http.client
import json
import threading
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import pytest

from gtm_stack.cli import data_ops, page, slipping
from gtm_stack.cli.page_work import Work
from tests.cli.page_browser import Person, Seen, upload
from tests.cli.test_page import person
from tests.cli.test_page_clean import refused
from tests.cli.test_page_results import tiles
from tests.cli.test_slipping import ALL, every
from tests.revenue import workbook as wb

END = date.today() - timedelta(days=1)
TITLE = ("", "Transaction date", "Transaction type", "Num", "Product/Service full name", "Amount", "Balance")


def report(rows: list[tuple[int, str, str]] | None = None) -> bytes:
    """What QuickBooks Online's Sales by Customer Detail holds for these orders, as an Excel file."""
    by: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for ago, who, total in ALL if rows is None else rows:
        by[who].append((ago, float(total)))
    n = 1000
    out: list[tuple[object, ...]] = [("Sales by Customer Detail",), ("Acme Supply",), (), TITLE]
    for who, orders in by.items():
        out.append((who,))
        for ago, worth in orders:
            n += 1
            out.append(("", f"{END - timedelta(days=ago):%m/%d/%Y}", "Invoice", str(n), "Parts", worth, ""))
        out.append((f"Total for {who}", "", "", "", "", wb.Formula("F6+F7", f"{sum(t for _, t in orders)}"), ""))
    return wb.workbook(out)


def text(rows: list[tuple[int, str, str]], how: str = "%Y-%m-%d") -> bytes:
    body = "".join(f"{n},{who},{END - timedelta(days=ago):{how}},{total}\n" for n, (ago, who, total) in enumerate(rows))
    return f"Invoice Number,Customer Name,Invoice Date,Total\n{body}".encode()


def send(p: Person, files: dict[str, bytes], **fields: str) -> page.Reply:
    kind, body = upload(files, fields)
    return p.post("/slipping/files", body, kind)


def after(p: Person, r: page.Reply) -> Seen:
    """The screen once the files were read."""
    assert (r.status, r.headers["Location"]) == (303, "/slipping"), r.body
    while p.app.work.running():
        threading.Event().wait(0.001)
    return p.see("/slipping")


def copies(tmp_path: Path) -> list[Path]:
    return [x for x in (tmp_path / "out" / "page-files").rglob("*") if x.is_file()]


def test_from_the_button_to_the_list(tmp_path: Path) -> None:
    p = person(tmp_path)
    assert "/slipping" in p.see().links  # with no CRM read in
    first = p.see("/slipping")
    assert "Sales by Customer Detail" in first.text and "Customers who are slipping" not in first.text
    assert [f["action"] for f in first.forms if f["action"] != "/close"] == ["/slipping/files"]
    seen = after(p, send(p, {"Acme_Sales by Customer Detail.xlsx": report()}))
    assert "Your invoices were read, and the list is ready." in seen.text and "Please check" not in seen.text
    got = tiles(p.get("/slipping").body)
    assert got["Stopped ordering"][0] == "1" and got["Stopped ordering"][1].startswith("$13,000 billed in the 12 months")
    assert got["Ordering less"][0] == "1" and "less than a year earlier" in got["Ordering less"][1]
    assert copies(tmp_path) == []  # nobody's invoices stay behind

    r = p.get("/slipping/csv")
    assert r.headers["Content-Disposition"].startswith('attachment; filename="slipping_customers.csv"')
    rows = list(csv.DictReader(r.body.decode("utf-8-sig").splitlines()))
    assert [(x["What Happened"], x["Customer"].lstrip("'")) for x in rows if not x["Check First"]] == [
        ("Stopped ordering", "=Birch Labs"), ("Ordering less", "Elm Partners")]  # fmt: skip
    assert got["Check first"][0] == str(sum(bool(x["Check First"]) for x in rows))


def test_the_whole_list_opens_and_runs_nothing(tmp_path: Path) -> None:
    p = person(tmp_path)
    after(p, send(p, {"a.csv": text([*ALL, *every("<script>alert(1)</script>", 30, stop=150)])}))
    r = p.app.handle("GET", "/slipping/list", p.headers, b"")
    seen = Seen(r.body.decode())
    assert "<script>alert(1)</script>" in seen.text and "script" not in {t for t, _ in seen.tags}
    rules = r.headers["Content-Security-Policy"]
    assert "default-src 'none'" in rules and "script" not in rules and "http" not in rules
    assert "--" not in seen.text  # nothing to type at a terminal


@pytest.mark.parametrize("files, says", [
    ({}, "Choose your invoice file."),
    ({"a.csv": b"x", "book.xls": b"x"}, "book.xls is not an Excel (.xlsx) or CSV file. Open it in your spreadsheet and save it as CSV"),
    ({"report.pdf": b"%PDF"}, "report.pdf is not an Excel (.xlsx) or CSV file")])  # fmt: skip
def test_the_wrong_kind_of_file_is_refused_and_not_kept(tmp_path: Path, files: dict[str, bytes], says: str) -> None:
    p = person(tmp_path)
    assert refused(send(p, files), 400, says)
    assert copies(tmp_path) == [] and p.app.slips.folder is None


def test_a_customer_file_for_the_crm_still_has_to_be_a_csv(tmp_path: Path) -> None:
    p = person(tmp_path)
    assert refused(p.choose({"a.xlsx": report()}), 400, "a.xlsx is not a CSV file")


@pytest.mark.parametrize("files, says", [
    ({"a.xlsx": report()[:900]}, "No list was made: a.xlsx can't be read as an Excel file: export it again"),
    ({"a.csv": b"Name,Color\nBirch,Red\n"}, "No list was made: "),
    ({"a.csv": text([(d + 60, w, t) for d, w, t in ALL])}, "No list was made: ")])  # fmt: skip
def test_a_file_it_cannot_trust_gives_no_list_and_no_command_to_type(tmp_path: Path, files: dict[str, bytes], says: str) -> None:
    p = person(tmp_path)
    after(p, send(p, {"good.csv": text(ALL)}))
    seen = after(p, send(p, files))
    assert says in seen.text and "--" not in seen.text and "Customers who are slipping" not in seen.text
    assert refused(p.get("/slipping/list"), 404, "no list yet") and refused(p.get("/slipping/csv"), 404, "no list yet")
    assert len(copies(tmp_path)) == 1  # kept for one more try


def test_a_date_that_could_be_two_days_is_asked_about_and_the_same_files_read_again(tmp_path: Path) -> None:
    p = person(tmp_path)
    early = [(ago, who, t) for ago, who, t in every("Steady", 1) if (END - timedelta(days=ago)).day <= 12]
    raw = text(early, "%m/%d/%Y")
    seen = after(p, send(p, {"a.csv": raw}))
    assert "Say below what such a date means" in seen.text and "--" not in seen.text
    seen = after(p, p.post("/slipping/again", {"dates": "mdy", "closed": "yes"}))
    assert "the list is ready" in seen.text and copies(tmp_path) == []
    assert "/slipping/again" not in [f["action"] for f in seen.forms]
    # The same said beside the file the first time; and anything else there is no answer.
    assert "the list is ready" in after(p, send(p, {"a.csv": raw}, dates="mdy", closed="yes")).text
    assert "Say below what such a date means" in after(p, send(p, {"a.csv": raw}, dates="ymd; rm")).text


def test_a_month_with_nothing_billed_needs_a_person_to_say_it_was_closed(tmp_path: Path) -> None:
    p = person(tmp_path)
    daily = [*every("Steady", 1, stop=300), *every("Steady", 1, start=240)]
    seen = after(p, send(p, {"a.csv": text(daily)}))
    assert "No list was made" in seen.text and "say below that you were closed" in seen.text
    assert "No list was made" in after(p, p.post("/slipping/again", {"dates": ""})).text
    assert "the list is ready" in after(p, p.post("/slipping/again", {"dates": "", "closed": "yes"})).text


def test_a_warning_is_passed_on(tmp_path: Path) -> None:
    p = person(tmp_path)
    seen = after(p, send(p, {"a.csv": text([(d + 20, w, t) for d, w, t in ALL])}))
    assert "the list is ready. Please check: " in seen.text


def test_reading_again_needs_files(tmp_path: Path) -> None:
    assert refused(person(tmp_path).post("/slipping/again", {"dates": "mdy"}), 409, "hoose your invoice file first")


def test_choosing_other_files_drops_the_first_ones(tmp_path: Path) -> None:
    p = person(tmp_path)
    after(p, send(p, {"a.csv": b"Name,Color\nBirch,Red\n"}))
    after(p, send(p, {"b.csv": b"Name,Color\nBirch,Red\n"}))
    assert [x.name for x in copies(tmp_path)] == ["b.csv"]


def test_while_it_reads_the_screen_waits_and_a_second_press_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p, go = person(tmp_path), threading.Event()
    real = slipping.main
    monkeypatch.setattr(slipping, "main", lambda *a, **k: (go.wait(30), real(*a, **k))[1])
    try:
        assert send(p, {"a.csv": text(ALL)}).status == 303
        waiting = p.see("/slipping")
        assert "Reading your invoices" in waiting.text and waiting.forms == [f for f in waiting.forms if f["action"] == "/close"]
        assert refused(send(p, {"b.csv": text(ALL)}), 409, "still working")
    finally:
        go.set()
    p.wait()
    assert "Customers who are slipping" in p.see("/slipping").text


def test_another_businesss_list_is_never_shown(tmp_path: Path) -> None:
    p = person(tmp_path)
    after(p, send(p, {"a.csv": text(ALL)}))
    out = tmp_path / "out"
    other = Person(page.App(Work("birch", out, out / "warehouse.db", {})))
    assert "Customers who are slipping" not in other.see("/slipping").text
    assert other.get("/slipping/list").status == other.get("/slipping/csv").status == 404
    (out / "brief-owner.json").write_text(json.dumps("birch"), encoding="utf-8")
    assert p.get("/slipping/csv").status == 404


def test_erasing_a_person_takes_the_list_and_the_copy_away(tmp_path: Path) -> None:
    p = person(tmp_path)
    after(p, send(p, {"a.csv": text(ALL)}))
    p.app.slips.folder = None
    kind, body = upload({"b.csv": b"Name,Color\nBirch,Red\n"}, {})
    after(p, p.post("/slipping/files", body, kind))
    assert copies(tmp_path)
    assert data_ops.run(["--out", str(tmp_path / "out"), "erase", "--tenant", "acme"], say=lambda _: None,
                        ask=lambda _: "ana@birch.example") == 0  # fmt: skip
    assert copies(tmp_path) == [] and p.get("/slipping/csv").status == 404
    r = p.post("/slipping/again", {"dates": ""})
    assert "No list was made" in after(p, r).text


ONE = b"Customer,Date,Total\nBirch,2026-01-01,5\nFern,2026-01-02,5\n"


def twice() -> bytes:
    """Every order on two rows, with no invoice number to tell whether they are one."""
    body = "".join(f"{who},{END - timedelta(days=ago)},{t}\n" * 2 for ago, who, t in ALL)
    return f"Customer,Date,Total\n{body}".encode()


@pytest.mark.parametrize("files, says", [
    ({"a.csv": b"Name,Color\nBirch,Red\n"}, "Use the Sales by Customer Detail report"),
    ({"a.csv": b"Invoice Date,Total\n2026-01-01,5\n2026-01-02,5\n"}, "Use the Sales by Customer Detail report"),
    ({"a.csv": ONE, "b.csv": ONE}, "give files that don't overlap"),
    ({"a.csv": ONE + b"Elm,2026-01-01,what\n" * 9}, "fix the file, or take out rows that are no sale"),
    ({"a.csv": twice()}, "no column has invoice numbers; export it with the invoice number")])  # fmt: skip
def test_every_way_out_is_one_the_page_has(tmp_path: Path, files: dict[str, bytes], says: str) -> None:
    p = person(tmp_path)
    seen = after(p, send(p, files))
    assert says in seen.text and "--" not in seen.text, seen.text
    whole = p.get("/slipping/list")
    assert b"--column" not in whole.body and b"--dates" not in whole.body


def test_no_page_leaves_the_copy_behind_when_it_closes(tmp_path: Path) -> None:
    p = person(tmp_path)
    after(p, send(p, {"a.csv": b"Name,Color\nBirch,Red\n"}))
    assert copies(tmp_path)
    p.app.slips.forget()
    p.app.slips.forget()
    assert copies(tmp_path) == []


def test_stopping_the_program_deletes_the_copy_even_while_it_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "a.csv").write_text("Customer\n")

    def stop(server: page.Server) -> None:
        server.app.slips.folder = copy
        monkeypatch.setattr(server.app.work, "running", lambda: True)
        raise KeyboardInterrupt

    monkeypatch.setattr(page.Server, "handle_request", stop)
    assert page.main(["--tenant", "acme", "--out", str(tmp_path)], say=lambda _: None, show=lambda a: True) == 0
    assert not copy.exists()


def test_a_large_invoice_file_is_let_in_and_a_larger_one_is_refused_before_it_is_read(tmp_path: Path) -> None:
    a = page.App(Work("acme", tmp_path, tmp_path / "w.db", {}))
    with page.Server(a) as server:
        host = f"127.0.0.1:{server.server_address[1]}"

        def ask(path: str, size: int) -> int:
            c = http.client.HTTPConnection(host, timeout=5)
            c.putrequest("POST", path)
            for k, v in {"Origin": f"http://{host}", "Content-Length": str(size)}.items():
                c.putheader(k, v)
            c.endheaders()
            done = threading.Thread(target=server.handle_request)
            done.start()
            try:
                return c.getresponse().status
            finally:
                done.join(10)
                c.close()

        # With no key it goes no further than who is asking, and that comes after the size.
        assert ask("/slipping/files", page.FILES_BYTES + 1) == 403 and ask("/files", page.FILES_BYTES + 1) == 413
        assert ask("/slipping/files", page.INVOICE_BYTES + 1) == 413
