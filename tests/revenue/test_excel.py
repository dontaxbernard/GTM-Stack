"""Excel files as QuickBooks and others write them, read as they were exported. Every name is made up."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest

from gtm_stack import crm
from gtm_stack.revenue import excel, invoices
from gtm_stack.revenue.excel import sheets
from tests.revenue import workbook as wb
from tests.revenue.workbook import Formula

TODAY = date(2026, 12, 20)
NEW = ("", "Transaction date", "Transaction type", "Num", "Product/Service full name", "Memo/Description", "Quantity",
       "Sales price", "Amount", "Balance")  # fmt: skip


def online(day: Callable[[date], object] = lambda d: f"{d:%m/%d/%Y}") -> list[tuple[object, ...]]:
    """A Sales by Customer Detail whose amounts are formulas never worked out, as people report of older QuickBooks files."""
    def line(d: date, kind: str, num: str, amount: str) -> tuple[object, ...]:
        return "", day(d), kind, num, "Parts", "", 1, 5, Formula(amount, "0"), Formula(amount, "0")
    return [("Sales by Customer Detail",), ("Acme Supply",), ("January 1 - December 19, 2026",), (), NEW,
            ("Birch Labs",), line(date(2026, 1, 15), "Invoice", "1001", "1000.00"),
            line(date(2026, 1, 15), "Invoice", "1001", "250.5"), line(date(2026, 2, 15), "Payment", "", "-1250.50"),
            ("Total for Birch Labs", *[""] * 7, Formula("(I7)+(I8)", "0")),
            ("Dune Foods",), line(date(2026, 4, 1), "Credit Memo", "1003", "-40.00"),
            line(date(2026, 4, 2), "Invoice", "1004", "500.00"), ("Total for Dune Foods", *[""] * 7, Formula("I12+I13", "0")),
            ("TOTAL", *[""] * 7, Formula("I10+I14", "0")), (),
            ("Saturday, December 19, 2026 10:22 AM GMTZ - Accrual Basis",)]  # fmt: skip


# What QuickBooks Online made of its own practice company's report on December 26, 2026, with other names and amounts.
PRACTICE: list[tuple[object, ...]] = [
    ("Acme Supply",), ("Sales by Customer Detail",), ("All Dates",), (),
    ("", "Transaction date", "Transaction type", "Num", "Product/Service full name", "Description", "Quantity", "Sales price",
     "Amount", "Balance"),
    ("Birch Labs",), ("", "10/13/2026", "Invoice", "1025", "Soil", "2 cubic ft. bag", 4.0, 30.0, 120.0, 120.0),
    ("", "10/13/2026", "Invoice", "1025", "Repair", "Repair", 1.0, 35.5, 35.5, 155.5),
    ("", "11/13/2026", "Credit Memo", "1026", "Repair", "Repair", -1.0, 100.0, -100.0, 55.5),
    ("Total for Birch Labs", "", "", "", "", "", Formula("G7+G8+G9", "4.0"), "", Formula("I7+I8+I9", "55.5")),
    ("Dune Foods",), ("12 Twin Lane",), ("", "11/14/2026", "Sales Receipt", "1031", "Soil", "", 1.0, 10.0, 10.0, 10.0),
    ("Total for 12 Twin Lane", "", "", "", "", "", Formula("G13", "1.0"), "", Formula("I13", "10.0")),
    ("Total for Dune Foods with sub-customers", "", "", "", "", "", Formula("G14", "1.0"), "", Formula("I14", "10.0")),
    ("TOTAL", "", "", "", "", "", Formula("G10+G15", "5.0"), "", Formula("I10+I15", "65.5")), (), (), (),
    ("Accrual Basis Saturday, December 26, 2026 07:49 PM GMTZ",)]  # fmt: skip


DESKTOP = [("", "", "Type", "Date", "Num", "Memo", "Name", "Item", "Qty", "Sales Price", "Amount", "Balance"),
           ("Birch Labs",), ("", "", "Invoice", date(2026, 1, 15), "1001", "", "Birch Labs", "Parts", 2, 40.05, 80.099999999999994, 80.1),
           ("Total Birch Labs", *[""] * 9, Formula("ROUND(SUM(K2:K3),5)", "80.1")),
           ("TOTAL", *[""] * 9, Formula("K4", "80.1"))]  # fmt: skip


def read(folder: Path, raw: bytes, name: str = "report.xlsx", **kw: str) -> invoices.Book:
    (folder / name).write_bytes(raw)
    return invoices.read([folder / name], today=TODAY, **kw)  # type: ignore[arg-type]


def sold(b: invoices.Book) -> list[tuple[str, str, int]]:
    return sorted((i.customer, i.day.isoformat(), i.cents) for i in b.invoices)


@pytest.mark.parametrize("day", [lambda d: d, lambda d: f"{d:%m/%d/%Y}"], ids=["dates", "text"])
def test_a_quickbooks_online_report_is_read_as_exported(tmp_path: Path, day: Callable[[date], object]) -> None:
    b = read(tmp_path, wb.workbook(online(day)))
    assert sold(b) == [("Birch Labs", "2026-01-15", 125050), ("Dune Foods", "2026-04-01", -4000),
                       ("Dune Foods", "2026-04-02", 50000)]  # fmt: skip
    assert b.left_out == {invoices.NO_SALES: 1} and not b.notes


def test_the_file_quickbooks_online_makes_today(tmp_path: Path) -> None:
    b = read(tmp_path, wb.workbook(PRACTICE))
    want = [("Birch Labs", "2026-10-13", 15550), ("Birch Labs", "2026-11-13", -10000), ("Dune Foods", "2026-11-14", 1000)]
    assert sold(b) == want and not b.left_out and not b.notes and not b.unclear
    shown = [[f"{v:.2f}" if isinstance(v, float) else v.answer if isinstance(v, Formula) else v for v in r] for r in PRACTICE]
    out = io.StringIO()
    csv.writer(out).writerows(shown)  # its CSV holds the same
    assert sold(read(tmp_path, out.getvalue().encode(), "report.csv")) == want


def test_a_quickbooks_desktop_report_is_found_behind_its_page_of_tips(tmp_path: Path) -> None:
    raw = wb.packed(wb.parts(wb.sheet([("QuickBooks Desktop Export Tips",)]), wb.sheet(DESKTOP)))
    assert sold(read(tmp_path, raw)) == [("Birch Labs", "2026-01-15", 8010)]


def test_a_date_kept_as_a_date_is_never_month_or_day_first(tmp_path: Path) -> None:
    rows = [("Customer", "Date", "Total"), ("Elm", date(2026, 3, 4), 5)]
    assert sold(read(tmp_path, wb.workbook(rows))) == [("Elm", "2026-03-04", 500)]
    rows[1] = ("Elm", "03/04/2026", 5)
    with pytest.raises(crm.ImportFailed, match="could be month first or day first"):
        read(tmp_path, wb.workbook(rows))
    assert sold(read(tmp_path, wb.workbook(rows), dates="dmy")) == [("Elm", "2026-04-03", 500)]


def test_amounts_nobody_worked_out_are_refused_with_what_to_do(tmp_path: Path) -> None:
    rows = [("Customer", "Date", "Total"), *(("Elm", date(2026, 3, n), Formula(f"B{n}*C{n}", "0")) for n in range(1, 9))]
    with pytest.raises(crm.ImportFailed, match="formulas that were never worked out; open it in Excel, click Enable Editing"):
        read(tmp_path, wb.workbook(rows))
    few = [*rows[:2], *(("Fern", date(2026, 4, n), 7) for n in range(1, 9))]
    b = read(tmp_path, wb.workbook(few))
    assert b.left_out == {invoices.NO_AMOUNT: 1} and b.unclear == {"Elm"}


def test_two_sheets_of_invoices_are_refused_and_a_hidden_one_is_not_read(tmp_path: Path) -> None:
    one = wb.sheet([("Customer", "Date", "Total"), ("Elm", date(2026, 3, 4), 5)])
    with pytest.raises(crm.ImportFailed, match=r"report.xlsx: more than one of its sheets holds invoices"):
        read(tmp_path, wb.packed(wb.parts(one, one)))
    assert len(read(tmp_path, wb.packed(wb.parts(one, one, hidden=[1]))).invoices) == 1


def test_a_folder_may_hold_both_kinds_of_file(tmp_path: Path) -> None:
    (tmp_path / "a.csv").write_text("Customer,Invoice No,Date,Total\nElm,1,2026-03-05,8\n", encoding="utf-8")
    (tmp_path / "b.xlsx").write_bytes(wb.workbook([("Customer", "Invoice No", "Date", "Total"), ("Elm", 1, date(2026, 3, 5), 8),
                                                   ("Elm", 2, date(2026, 4, 5), 9)]))  # fmt: skip
    b = invoices.read([tmp_path], today=TODAY)
    assert sold(b) == [("Elm", "2026-03-05", 800), ("Elm", "2026-04-05", 900)] and b.left_out == {invoices.TWICE: 1}
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(crm.ImportFailed, match=r"empty: holds no CSV or .xlsx file"):
        invoices.read([empty], today=TODAY)


@pytest.mark.parametrize("cell, want", [
    ('<c r="A1"><v>1001</v></c>', "1001"), ('<c r="A1"><v>1.2E+11</v></c>', "120000000000"), ('<c r="A1"><v>80.099999999999994</v></c>', "80.10"),
    ('<c r="A1"><v>-12.345</v></c>', "-12.34"), ('<c r="A1"><v>1E+99</v></c>', "1E+99"), ('<c r="A1"><v>NaN</v></c>', "NaN"),
    ('<c r="A1"><v>what</v></c>', "what"), ('<c r="A1" t="b"><v>1</v></c>', "1"), ('<c r="A1" t="e"><v>#REF!</v></c>', "#REF!"),
    ('<c r="A1" t="str"><f>A2&amp;"x"</f><v>Birch</v></c>', "Birch"), ('<c r="A1"><f>-5.5</f></c>', "-5.50"), ('<c r="A1"><f>-(5)</f><v>0</v></c>', "-5"),
    ('<c r="A1"><f>+7</f><v>0</v></c>', "7"), ('<c r="A1"><f>A2+A3</f><v>9</v></c>', "9"), ('<c r="A1"><f>A2+A3</f><v>0.00</v></c>', "=A2+A3"),
    ('<c r="A1"><f t="shared" si="0"/></c>', "="), ('<c r="A1" s="2"><v>46085.75</v></c>', "2026-03-04"), ('<c r="A1" s="1"><v>0</v></c>', "0"),
    ('<c r="A1" s="1"><v>99999999</v></c>', "99999999"), ('<c r="A1" s="1"><v>x</v></c>', "x"), ('<c r="A1" s="3"><v>46085</v></c>', "46085"),
    ('<c r="A1" t="s"><v>1</v></c>', "Birch Labs"), ('<c r="A1" t="inlineStr"><is><r><t>Bir</t></r><r><t>ch</t></r></is></c>', "Birch"),
])  # fmt: skip
def test_what_one_cell_reads_as(cell: str, want: str) -> None:
    p = wb.parts(f"<worksheet><sheetData><row>{cell}</row></sheetData></worksheet>")
    p["xl/sharedStrings.xml"] = "<sst><si><t>x</t></si><si><r><t>Birch</t></r><rPh><t>no</t></rPh><r><t> Labs</t></r></si></sst>"
    assert sheets(wb.packed(p), "x") == [[[want]]]


def test_cells_and_rows_without_an_address_follow_each_other() -> None:
    p = wb.parts('<worksheet><row><c><v>1</v></c><c/><c><v>3</v></c></row><row r="3"><c r="B3"><v>5</v></c><c><v>6</v></c></row></worksheet>')
    p["xl/worksheets/sheet1.xml"] = str(p["xl/worksheets/sheet1.xml"]).replace("<c", "\n  <c")  # laid out for a person to read
    del p["xl/styles.xml"]
    assert sheets(wb.packed(p), "x") == [[["1", "", "3"], [], ["", "5", "6"]]]


def test_an_old_mac_file_counts_its_days_from_1904_and_a_chart_is_no_sheet() -> None:
    p = wb.parts('<worksheet><row><c s="1"><v>44623</v></c></row></worksheet>', "", before='<workbookPr date1904="1"/>')
    p["xl/_rels/workbook.xml.rels"] = str(p["xl/_rels/workbook.xml.rels"]).replace("worksheets/sheet2", "chartsheets/sheet2")
    assert sheets(wb.packed(p), "x") == [[["2026-03-04"]]]
    p["xl/workbook.xml"] = str(p["xl/workbook.xml"]).replace('date1904="1"', "")
    assert sheets(wb.packed(p), "x") == [[["2022-03-03"]]]


BOMB = '<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;">]><worksheet><row><c t="inlineStr"><is><t>&b;</t></is></c></row></worksheet>'


@pytest.mark.parametrize("body", [
    BOMB, "<worksheet><row>", '<worksheet><c><v>1</v></c></worksheet>', '<worksheet><row r="1048577"/></worksheet>',
    '<worksheet><row r="2"/><row r="1"/></worksheet>', '<worksheet><row r="x"/></worksheet>', '<worksheet><row><c r="XFE1"><v>1</v></c></row></worksheet>',
    '<worksheet><row><c r="é1"><v>1</v></c></row></worksheet>', '<worksheet><row><c r="1"><v>1</v></c></row></worksheet>',
    '<worksheet><row><c t="s"><v>7</v></c></row></worksheet>', '<worksheet><row><c t="s"/></row></worksheet>'])  # fmt: skip
def test_a_sheet_no_excel_file_holds_is_refused(tmp_path: Path, body: str) -> None:
    with pytest.raises(crm.ImportFailed, match=r"report.xlsx can't be read as an Excel file: export it again"):
        read(tmp_path, wb.packed(wb.parts(body)))


def test_a_damaged_or_other_zip_file_is_refused(tmp_path: Path) -> None:
    whole = wb.workbook(online())
    lost = wb.parts(wb.sheet(online()))
    del lost["xl/worksheets/sheet1.xml"]
    no_id = {**wb.parts(""), "xl/workbook.xml": '<workbook><sheets><sheet name="a"/></sheets></workbook>'}
    for raw in (whole[: len(whole) // 2], wb.packed({"a.txt": "hi"}), wb.packed(lost), b"PK", wb.packed(no_id),
                whole.replace(b"\x50\x4b\x03\x04", b"\x50\x4b\x03\x05", 1)):  # fmt: skip
        with pytest.raises(crm.ImportFailed, match="can't be read as an Excel file"):
            read(tmp_path, raw)


@pytest.mark.parametrize("limit, most", [("MOST_BYTES", 500), ("MOST_CELLS", 20)])
def test_a_file_that_would_fill_the_memory_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, most: int) -> None:
    raw = wb.workbook(online())
    assert read(tmp_path, raw).invoices
    monkeypatch.setattr(excel, limit, most)
    with pytest.raises(crm.ImportFailed, match="can't be read as an Excel file"):
        read(tmp_path, raw)
