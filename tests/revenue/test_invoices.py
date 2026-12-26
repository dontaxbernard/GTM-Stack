"""Invoice files as accounting systems export them, each with what is really in it. Every name is made up."""

from datetime import date
from pathlib import Path

import pytest

from gtm_stack import crm
from gtm_stack.revenue import invoices
from gtm_stack.revenue.invoices import Book, cents, read

TODAY = date(2026, 12, 20)
QUICKBOOKS = """Sales by Customer Detail,,,,,
Acme Supply,,,,,
"January 1 - December 19, 2026",,,,,

,Date,Transaction Type,Num,Product/Service,Amount,Balance
Birch Labs,,,,,,
,01/15/2026,Invoice,1001,Parts,"1,000.00","1,000.00"
,01/15/2026,Invoice,1001,Labor,250.50,"1,250.50"
,02/15/2026,Payment,,,"-1,250.50",0.00
Site 2,,,,,,
,03/20/2026,Sales Receipt,1002,Parts,80.00,80.00
Total for Site 2,,,,,$80.00,
Total for Birch Labs with sub-customers,,,,,"$1,330.50",
Total Dune Foods,,,,,,
,04/01/2026,Credit Memo,1003,Parts,-40.00,-40.00
,04/02/2026,Invoice,1004,Parts,500.00,460.00
Total for Total Dune Foods,,,,,$460.00,
Elm Partners,,,,,,
,05/02/2026,Estimate,9,Parts,"9,999.00",
,05/03/2026,Invoice,1005,Parts,10.00,10.00
TOTAL,,,,,"$1,800.50",

"Saturday, Dec 19, 2026 10:22 AM GMT-8 - Accrual Basis",,,,,
"""


def files(folder: Path, **texts: str) -> list[Path]:
    out = []
    for name, text in texts.items():
        path = folder / f"{name}.csv"
        path.write_text(text, encoding="utf-8")
        out.append(path)
    return out


def book(folder: Path, dates: str | None = None, named: dict[str, str] | None = None, **texts: str) -> Book:
    return read(files(folder, **texts), today=TODAY, dates=dates, named=named)


def sold(b: Book) -> list[tuple[str, str, int]]:
    return sorted((i.customer, i.day.isoformat(), i.cents) for i in b.invoices)


@pytest.mark.parametrize("raw, want", [
    ("1200", (120000, "")), ("$1,200.50", (120050, "")), ("(45.00)", (-4500, "")), ("-$45", (-4500, "")),
    ("$-45", (-4500, "")), ("45.00-", (-4500, "")), ("($45.00)", (-4500, "")), ("\u221245", (-4500, "")), (".50", (50, "")),
    ("1.200,50 €", (120050, "EUR")), ("USD 9,000", (900000, "USD")), ("9000 CAD", (900000, "CAD")), ("US$5", (500, "")),
    ("CA$5", (500, "CA")), ("£5", (500, "GBP")), ("0.00", (0, "")), ("5.", (500, "")), ("1.234", (123400, "")),
    ("", None), ("n/a", None), ("(45.00", None), ("45.00)", None), ("(-45)", None), ("-45-", None), ("1.5M", None),
    ("5-3", None), ("1,2,3", None), ("12/03/2026", None),
])  # fmt: skip
def test_an_amount_is_read_as_a_person_would_or_not_at_all(raw: str, want: tuple[int, str] | None) -> None:
    assert cents(raw) == want


def test_a_point_is_a_decimal_one_when_the_file_writes_them_so() -> None:
    assert cents("1.234", point=True) == (123, "")
    assert cents("1,234", point=True) == (123400, "")


def test_a_quickbooks_report_by_customer(tmp_path: Path) -> None:
    b = book(tmp_path, qb=QUICKBOOKS)
    assert sold(b) == [("Birch Labs", "2026-01-15", 125050), ("Birch Labs", "2026-03-20", 8000),
                       ("Elm Partners", "2026-05-03", 1000), ("Total Dune Foods", "2026-04-01", -4000),
                       ("Total Dune Foods", "2026-04-02", 50000)]  # fmt: skip
    assert b.left_out == {invoices.NO_SALES: 2} and b.unclear == set()


def test_headings_with_no_totals_each_end_at_the_next(tmp_path: Path) -> None:
    b = book(tmp_path, plain=",Date,Amount\nBirch,,\n,2026-01-05,10\nElm,,\n,2026-01-06,20\nTotal for Fern,,30\nTOTAL,,\n")
    assert sold(b) == [("Birch", "2026-01-05", 1000), ("Elm", "2026-01-06", 2000)]


def test_a_reports_equal_lines_are_added_up_whatever_the_column_is_called(tmp_path: Path) -> None:
    b = book(tmp_path, a=",Date,Num,Item,Total\nBirch,,,,\n,2026-01-05,1,Eggs,10\n,2026-01-05,1,Milk,10\nTotal for Birch,,,,20\n")
    assert sold(b) == [("Birch", "2026-01-05", 2000)] and not b.notes


def test_a_heading_inside_another_with_no_total_ends_with_it(tmp_path: Path) -> None:
    b = book(tmp_path, a=",Date,Amount\nBirch,,\nSite 2,,\n,2026-01-05,10\nTotal for Birch,,10\nElm,,\n,2026-01-06,20\n")
    assert sold(b) == [("Birch", "2026-01-05", 1000), ("Elm", "2026-01-06", 2000)]


def test_xero_lines_are_added_up_and_never_mixed_with_the_total_beside_them(tmp_path: Path) -> None:
    b = book(tmp_path, xero=(
        "ContactName,EmailAddress,InvoiceNumber,InvoiceDate,DueDate,Total,LineAmount,Currency,Type,Status\n"
        "Birch,a@birch.example,INV-1,5 Mar 2026,4 Apr 2026,30.00,15.00,USD,Sales invoice,Paid\n"
        "Birch,a@birch.example,INV-1,5 Mar 2026,4 Apr 2026,30.00,15.00,USD,Sales invoice,Paid\n"
        "Birch,a@birch.example,CN-1,6 Mar 2026,,5.00,5.00,USD,Sales credit note,Paid\n"
        "Birch,a@birch.example,INV-2,7 Mar 2026,,9.00,9.00,USD,Sales invoice,Voided\n"
        "Vendor,a@vendor.example,B-2,7 Mar 2026,,9.00,9.00,USD,Bill,Paid\n"))  # fmt: skip
    assert sold(b) == [("Birch", "2026-03-05", 3000), ("Birch", "2026-03-06", -500)]
    assert {i.currency for i in b.invoices} == {"USD"}
    assert b.left_out == {invoices.NOT_REAL: 1, invoices.NO_SALES: 1}


def test_a_total_written_on_every_line_counts_once(tmp_path: Path) -> None:
    text = ("Customer,Invoice #,Invoice Date,Total,Item\nBirch,1,2026-03-05,30,Eggs\nBirch,1,2026-03-05,30,Milk\n"
            "Elm,2,2026-03-06,7,Eggs\n")  # fmt: skip
    b = book(tmp_path, a=text)
    assert "counted once" in b.notes[0]
    assert sold(b) == [("Birch", "2026-03-05", 3000), ("Elm", "2026-03-06", 700)]
    lines = text + "Fern,3,2026-03-07,1,Eggs\nFern,3,2026-03-07,2,Milk\n"  # another one differs, so these are lines
    assert ("Birch", "2026-03-05", 6000) in sold(book(tmp_path, a=lines))


def test_equal_lines_are_added_up_unless_the_column_says_it_is_a_total(tmp_path: Path) -> None:
    b = book(tmp_path, a="Customer,Num,Date,Amount,Item,Qty\nBirch,1,2026-03-05,30,Eggs,2\nBirch,1,2026-03-05,30,Eggs,2\n")
    assert sold(b) == [("Birch", "2026-03-05", 6000)] and not b.left_out  # the same thing on two lines
    assert "1 rows are the same as another one of their invoice" in b.notes[0]
    b = book(tmp_path, a="Customer,Num,Date,Amount,Rep\nBirch,1,2026-03-05,30,Ana\nBirch,1,2026-03-05,30,Lee\n")
    assert sold(b) == [("Birch", "2026-03-05", 6000)] and "added up, as its lines" in b.notes[0]


@pytest.mark.parametrize("sold_by", ["Part No", "Qty Shipped", "Price", "Stock Code", "Units", "Hours", "Part Number", "Description"])
@pytest.mark.parametrize("amount", ["Amount", "Net Amount", "Total", "Sales", "Subtotal"])
def test_two_equal_lines_and_another(sold_by: str, amount: str, tmp_path: Path) -> None:
    b = book(tmp_path, a=f"Customer,Invoice No,Date,{sold_by},{amount}\nBirch,1,2026-03-05,1,800\nBirch,1,2026-03-05,1,800\n"
             "Birch,1,2026-03-05,2,50\n")  # fmt: skip
    assert sold(b) == [("Birch", "2026-03-05", 165000)] and not b.unclear


@pytest.mark.parametrize("sold_by", ["Part No", "Price", "Stock Code", "Item", "Description"])
def test_a_total_that_may_be_written_on_every_line_is_added_up_with_a_warning(sold_by: str, tmp_path: Path) -> None:
    b = book(tmp_path, a=f"Customer,Invoice No,Date,{sold_by},Amount\nBirch,1,2026-03-05,A,800\nBirch,1,2026-03-05,B,800\n")
    assert sold(b) == [("Birch", "2026-03-05", 160000)]
    assert "one amount on all of them; it was added up, as its lines" in b.notes[0]


@pytest.mark.parametrize("about", ["Business Unit", "Price Level", "Service Address", "Service Center"])
def test_a_column_about_the_customer_does_not_make_rows_lines(about: str, tmp_path: Path) -> None:
    b = book(tmp_path, a=f"Customer,Invoice No,Date,{about},Amount\n" + "Birch,1,2026-03-05,A,800\n" * 2)
    assert sold(b) == [("Birch", "2026-03-05", 80000)] and b.unclear == {"Birch"}


def test_the_column_named_as_the_amount_does_not_make_rows_lines(tmp_path: Path) -> None:
    f = tmp_path / "a.csv"
    f.write_text("Customer,Invoice No,Date,Price\n" + "Birch,1,2026-03-05,800\n" * 2)
    b = invoices.read([f], today=date(2026, 12, 1), named={"amount": "Price"})
    assert sold(b) == [("Birch", "2026-03-05", 80000)] and b.unclear == {"Birch"}


def test_lines_are_told_by_two_amounts_on_one_invoice_when_no_column_says_so(tmp_path: Path) -> None:
    rows_ = "Birch,1,2026-03-05,800\nBirch,1,2026-03-05,800\nElm,2,2026-03-05,5\nElm,2,2026-03-05,6\n"
    assert ("Birch", "2026-03-05", 160000) in sold(book(tmp_path, a="Customer,Invoice No,Date,Amount\n" + rows_))


def test_a_row_that_is_in_the_file_twice_counts_once(tmp_path: Path) -> None:
    b = book(tmp_path, a="Customer,Num,Date,Amount\nBirch,1,2026-03-05,30\nBirch,1,2026-03-05,30\n")
    assert sold(b) == [("Birch", "2026-03-05", 3000)] and b.left_out == {invoices.TWICE: 1} and b.unclear == {"Birch"}


def test_rows_with_no_number_that_repeat_are_said(tmp_path: Path) -> None:
    b = book(tmp_path, a="Customer,My Num,Date,Total\n" + "".join(f"Birch,{n // 3},2026-03-{n // 3 + 1:02},30\n" for n in range(30)))
    assert len(b.invoices) == 30 and "20 rows repeat another's customer, day and amount" in b.notes[0]


def test_sales_that_never_happened_are_left_out_whatever_their_word(tmp_path: Path) -> None:
    head = "Customer,Date,Total,Status\nElm,2026-03-01,5,Paid\nElm,2026-03-02,5,Overdue 3 days\nElm,2026-03-03,5,Partially refunded\n"
    words = ("Failed", "Expired", "Uncaptured", "VOID", "Void - duplicate", "Refunded", "Draft", "Cancelled", "requires_payment_method")
    b = book(tmp_path, a=head + "".join(f"Birch,2026-03-04,5,{w}\n" for w in words) + "Fern,2026-03-04,5,Zonk\n")
    assert len(b.invoices) == 3 and b.left_out == {invoices.NOT_REAL: len(words), invoices.UNKNOWN: 1} and b.unclear == {"Fern"}
    odd = book(tmp_path, a="Customer,Date,Total,Status\nElm,2026-03-01,5,Zonk\n")
    assert len(odd.invoices) == 1 and "its status column has no word this knows" in odd.notes[0]


def test_a_status_is_read_past_its_first_word(tmp_path: Path) -> None:
    words = ("Closed - Cancelled", "Sent - Rejected", "Completed (Voided)", "Paid/Refunded")
    b = book(tmp_path, a="Customer,Date,Total,Status\nElm,2026-03-01,5,Paid\n" + "".join(f"Birch,2026-03-04,5,{w}\n" for w in words))
    assert len(b.invoices) == 1 and b.left_out == {invoices.NOT_REAL: 4}


def test_a_refund_beside_a_total_that_is_repeated(tmp_path: Path) -> None:
    head = "Customer,Invoice Number,Invoice Date,Item,Total,Refunded Amount\n"
    b = book(tmp_path, a=head + "Birch,1,2026-03-05,a,100,20\nBirch,1,2026-03-05,b,100,\nBirch,1,2026-03-05,c,100,\n"
             "Oak,2,2026-03-05,a,50,\nOak,2,2026-03-05,b,50,\nElm,3,2026-03-05,a,100,20\nElm,3,2026-03-05,b,100,20\n")  # fmt: skip
    assert sold(b) == [("Birch", "2026-03-05", 8000), ("Elm", "2026-03-05", 8000), ("Oak", "2026-03-05", 5000)]


def test_an_invoice_with_no_amount_on_any_row_is_counted_as_unread(tmp_path: Path) -> None:
    b = book(tmp_path, a="Customer,No,Date,Total\nBirch,1,2026-03-05,30\nBirch,2,2026-04-05,\nBirch,3,,\n,,,x\n")
    assert b.left_out == {invoices.NO_AMOUNT: 1, invoices.NO_DATE: 1} and "Birch" in b.unclear


def test_a_currency_that_is_no_code_gets_a_number(tmp_path: Path) -> None:
    b = book(tmp_path, a="Customer,Date,Total,Currency\nA,2026-03-01,5,usd\nB,2026-03-01,5,EUR - Euro\nC,2026-03-01,5,Euro\n"
             "D,2026-03-01,5,US Dollar\nE,2026-03-01,5,euro\n")  # fmt: skip
    assert [i.currency for i in b.invoices] == ["USD", "EUR", "currency 1", "currency 2", "currency 1"]


def test_many_rows_still_to_come_or_of_an_unknown_kind(tmp_path: Path) -> None:
    head, ok = "Customer,Date,Total,Type\n", "".join(f"Elm,2026-03-{d:02},5,Invoice\n" for d in range(1, 21))
    b = book(tmp_path, a=head + ok + "Elm,2027-03-01,5,Invoice\n" * 4)
    assert len(b.invoices) == 20 and "4 rows are dated after today" in b.notes[0]
    with pytest.raises(crm.ImportFailed, match="most for a type or status this doesn't know"):
        book(tmp_path, a=head + ok + "Elm,2026-03-01,5,Faktura\n" * 4)


def test_sages_codes(tmp_path: Path) -> None:
    b = book(tmp_path, a="Type,Customer,Date,Ref,Net Amount\nSI,Elm,01/12/2026,1,50\nSC,Elm,02/12/2026,2,20\nSR,Elm,13/12/2026,3,30\n")
    assert sold(b) == [("Elm", "2026-12-01", 5000), ("Elm", "2026-12-02", -2000)] and b.left_out == {invoices.NO_SALES: 1}


def test_shopify_orders_with_cancellations_and_refunds(tmp_path: Path) -> None:
    b = book(tmp_path, a=(
        "Name,Email,Financial Status,Currency,Total,Created at,Lineitem name,Billing Name,Cancelled at,Refunded Amount\n"
        "#1,a@birch.example,paid,USD,30.00,2026-03-05 10:00:00 -0800,Eggs,Birch,,0.00\n"
        "#1,a@birch.example,,,,2026-03-05 10:00:00 -0800,Milk,,,\n"
        "#2,a@birch.example,voided,USD,31.00,2026-03-06 10:00:00 -0800,Eggs,Birch,,0.00\n"
        "#3,a@birch.example,paid,USD,32.00,2026-03-07 10:00:00 -0800,Eggs,Birch,2026-03-08 10:00:00 -0800,0.00\n"
        "#4,a@birch.example,partially_refunded,USD,33.00,2026-03-08 10:00:00 -0800,Eggs,Birch,,3.00\n"))  # fmt: skip
    assert [(i.customer, i.number, i.cents) for i in b.invoices] == [("Birch", "#1", 3000), ("Birch", "#4", 3000)]
    odd = book(tmp_path, a="Customer,Date,Total,Amount Refunded\nElm,2026-03-01,5,1\nElm,2026-03-02,5,some\n")
    assert sold(odd) == [("Elm", "2026-03-01", 400)] and odd.unclear == {"Elm"}


def test_a_folder_with_a_file_that_would_be_passed_over_is_refused(tmp_path: Path) -> None:
    files(tmp_path, a="Customer,Date,Total\nElm,2026-03-01,5\n")
    (tmp_path / ".hidden.xls").touch()
    (tmp_path / "read me.txt").touch()
    assert len(read([tmp_path], today=TODAY).invoices) == 1
    (tmp_path / "Dec.xls").touch()
    with pytest.raises(crm.ImportFailed, match=r"Dec.xls: is in the folder but is no CSV or .xlsx file"):
        read([tmp_path], today=TODAY)


def test_an_orders_other_lines_may_leave_the_total_and_the_date_empty(tmp_path: Path) -> None:
    b = book(tmp_path, a="Name,Billing Name,Created at,Total,Item\n#1,Birch,2026-03-05 10:00:00 -0800,30,Eggs\n#1,,,,Milk\n",
             b="Customer,Invoice No,Date,Total\nElm,1,2026-03-05,8\nElm,1,2026-03-05,\n")  # fmt: skip
    assert sold(b) == [("Birch", "2026-03-05", 3000), ("Elm", "2026-03-05", 800)] and not b.left_out


def test_an_invoice_in_two_exports_counts_once_as_the_later_one_has_it(tmp_path: Path) -> None:
    head = "Customer,Invoice Number,Invoice Date,Total\n"
    b = book(tmp_path, old=head + "Birch,1,2026-03-05,30\nBirch,2,2026-04-05,40\n",
             new=head + "Birch,2,2026-04-05,45\nBirch,3,2026-05-05,50\n")  # fmt: skip
    assert sold(b) == [("Birch", "2026-03-05", 3000), ("Birch", "2026-04-05", 4500), ("Birch", "2026-05-05", 5000)]
    assert b.left_out == {invoices.TWICE: 1} and b.files == 2


def test_two_files_that_may_hold_the_same_sales_are_refused(tmp_path: Path) -> None:
    head = "Customer,Date,Total\n"
    ok = book(tmp_path, a=head + "Birch,2026-03-05,30\nBirch,2026-03-05,30\n", b=head + "Birch,2026-03-06,30\n")
    assert len(ok.invoices) == 3
    with pytest.raises(crm.ImportFailed, match=r"a.csv: some of its sales are in b.csv too"):
        book(tmp_path, a=head + "Birch,2026-03-05,30\n", b=head + "birch,2026-03-05,30\nBirch,2026-03-06,30\n")


def test_a_row_that_cant_be_read_is_counted_and_its_customer_noted(tmp_path: Path) -> None:
    good = "".join(f"Elm,2026-03-{d:02},5\n" for d in range(1, 29))
    b = book(tmp_path, a="Customer,Date,Total\n" + good + "Birch,soon,30\nFern,2026-01-01,lots\n,2026-01-02,4\n")
    assert b.left_out == {invoices.NO_DATE: 1, invoices.NO_AMOUNT: 1, invoices.NO_CUSTOMER: 1}
    assert b.unclear == {"Birch", "Fern"}
    with pytest.raises(crm.ImportFailed, match=r"4 of 32 rows can't be used, most for no date that can be read \(row 30, 33\)"):
        book(tmp_path, a="Customer,Date,Total\n" + good + "Birch,soon,30\nFern,2026-01-01,lots\n,2026-01-02,4\nBirch,x,3\n")


def test_other_rows_that_are_no_invoice_yet(tmp_path: Path) -> None:
    b = book(tmp_path, a="Customer,Date,Total,Type\nElm,2026-03-01,5,Invoice\nElm,2026-03-02,0,Invoice\n"
             "Birch,2027-03-01,5,Invoice\nFern,2026-03-01,5,Barter\nElm,1899-12-30,5,Invoice\n")  # fmt: skip
    assert sold(b) == [("Elm", "2026-03-01", 500)]
    assert b.left_out == {invoices.NOTHING: 1, invoices.AHEAD: 1, invoices.UNKNOWN: 1, invoices.TOO_OLD: 1}
    assert b.unclear == {"Birch", "Fern", "Elm"}


def test_a_type_that_is_the_products_is_no_kind_of_row(tmp_path: Path) -> None:
    assert len(book(tmp_path, a="Customer,Date,Total,Type\nElm,2026-03-01,5,Eggs\nElm,2026-03-02,6,Milk\n").invoices) == 2


def test_dates_that_could_be_month_or_day_first(tmp_path: Path) -> None:
    head, both = "Customer,Date,Total\n", "Elm,03/04/2026,5\n"
    with pytest.raises(crm.ImportFailed, match="could be month first or day first; add --dates"):
        book(tmp_path, a=head + both)
    assert sold(book(tmp_path, "mdy", a=head + both))[0][1] == "2026-03-04"
    assert sold(book(tmp_path, "dmy", a=head + both))[0][1] == "2026-04-03"
    assert sold(book(tmp_path, "mdy", a=head + both + "Elm,25/04/2026,5\n"))[0][1] == "2026-04-03"  # the file says
    assert sold(book(tmp_path, a=head + both + "Elm,04/25/2026,5\n"))[0][1] == "2026-03-04"
    assert sold(book(tmp_path, a=head + "Elm,04/04/2026,5\n"))[0][1] == "2026-04-04"
    with pytest.raises(crm.ImportFailed, match="some of its dates are month first and some day first"):
        book(tmp_path, a=head + "Elm,25/04/2026,5\nElm,04/25/2026,5\n")


def test_columns_by_other_names(tmp_path: Path) -> None:
    b = book(tmp_path, a="Report\nid,Customer,Customer Name,Date (UTC),Total\nin_1,cus_9,Birch,2026-03-01,5\nin_2,cus_8,,2026-03-01,6\n")
    assert [(i.customer, i.id, i.number) for i in b.invoices] == [("Birch", "cus_9", "in_1"), ("cus_8", "cus_8", "in_2")]
    only = book(tmp_path, a="Customer Number;Date;Total\n77;2026-03-01;5\n")
    assert only.invoices[0].customer == "77"
    mine = "Who;When;How Much\nBirch;2026-03-01;5\n"
    b = book(tmp_path, named={"customer": "who", "date": "When", "amount": "How much"}, a=mine)
    assert sold(b) == [("Birch", "2026-03-01", 500)]


def test_a_job_is_its_customers(tmp_path: Path) -> None:
    b = book(tmp_path, a="Customer,Date,Total\nBirch:Site 2,2026-03-01,5\nRe: Elm,2026-03-01,5\n  Fern   Co ,2026-03-01,5\n")
    assert [i.customer for i in b.invoices] == ["Birch", "Re: Elm", "Fern Co"]


@pytest.mark.parametrize("text, named, why", [
    ("Customer,Total\nBirch,5\n", {}, "no row of headers has both a date and an amount"),
    ("Customer,Date,Total\n\"Birch,2026-03-01,5\n", {}, "a broken quote"),
    ("Customer,Date,Total\nBirch,2026-03-01,5\n", {"id": "Nope"}, "no column is called what --column id=... says"),
    ("Date,Total\n2026-03-01,5\n", {}, "no column names the customer"),
    ("Sales by Product/Service Detail\n,Date,Amount\nEggs,,\n,2026-03-01,5\n", {}, "not a list of sales by customer"),
    ("Bills\nDate,Amount\n2026-03-01,5\n", {}, "not a list of sales by customer"),
    ("Customer,Date,Total,Type\nBirch,2026-03-01,5,Payment\n", {}, "no row is an invoice or a sale"),
    ("Customer,Date,Total\n", {}, "no row is an invoice or a sale"),
])  # fmt: skip
def test_a_file_that_cant_be_used_is_refused_by_name_and_never_names_a_customer(
        text: str, named: dict[str, str], why: str, tmp_path: Path) -> None:  # fmt: skip
    with pytest.raises(crm.ImportFailed) as err:
        book(tmp_path, named=named, a=text)
    assert why in str(err.value) and str(err.value).startswith("a.csv: ") and "Birch" not in str(err.value)


def test_a_file_that_is_not_there_or_is_a_spreadsheet(tmp_path: Path) -> None:
    with pytest.raises(crm.ImportFailed, match=r"gone.csv: can't be read"):
        read([tmp_path / "gone.csv"], today=TODAY)
    (tmp_path / "book.csv").write_bytes(b"PK\x03\x04")
    with pytest.raises(crm.ImportFailed, match="save it as CSV UTF-8"):
        read([tmp_path / "book.csv"], today=TODAY)
