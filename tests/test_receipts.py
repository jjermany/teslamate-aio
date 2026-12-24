"""The general receipt parser, on made-up emails from made-up networks.

Every session here starts on 30 Nov 2026 at 7:30 PM in Chicago (1 Dec, 01:30 UTC).
"""
from datetime import datetime, timezone
from decimal import Decimal
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from chargecosts import receipts

CENTRAL = ZoneInfo("America/Chicago")
START = datetime(2026, 12, 1, 1, 30, tzinfo=timezone.utc)
END = datetime(2026, 12, 1, 1, 52, tzinfo=timezone.utc)
SENT = "Tue, 01 Dec 2026 01:53:00 +0000"


def email(text=None, html=None, subject="Your charging receipt", sender="VoltCo <receipts@voltco.example>",
          pdf=False):
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"], m["Message-ID"] = sender, subject, SENT, "<made-up@voltco.example>"
    m.set_content(text or "See the HTML version.")
    if html:
        m.add_alternative(html, subtype="html")
    if pdf:
        m.add_attachment(b"%PDF-1.4 made up", maintype="application", subtype="pdf", filename="receipt.pdf")
    return m


def table(pairs):
    return "<html><head><style>td{}</style></head><body><h1>Thanks for charging</h1><table>" + "".join(
        f"<tr><td>{label}</td><td><b>{value}</b></td></tr>" for label, value in pairs) + "</table></body></html>"


def paragraphs(lines):
    return "<html><body>" + "".join(f"<p>{line}</p>" for line in lines) + "</body></html>"


def read(message):
    return receipts.parse_message(message, CENTRAL)


def refused(message):
    """Why a receipt is not used."""
    try:
        receipt = read(message)
    except receipts.ReceiptError as e:
        return str(e)
    raise AssertionError(f"it was used: {receipt}")


TABLE = [("Location", "Anytown Plaza"), ("Session start", "Nov 30, 2026 7:30 PM"),
         ("Session end", "Nov 30, 2026 7:52 PM"), ("Energy delivered", "20.5 kWh"), ("Price per kWh", "$0.40"),
         ("Subtotal", "$8.20"), ("Tax", "$0.68"), ("Total", "$8.88"), ("Transaction ID", "VC-1001")]


def changed(**values):
    return email(html=table([(label, values.get(label.split()[0].lower(), value)) for label, value in TABLE]))


# -- five layouts --------------------------------------------------------------

def test_layout_table_with_the_value_in_the_next_cell():
    r = read(email(html=table(TABLE)))
    assert (r.started_at, r.ended_at, r.kwh, r.total) == (START, END, Decimal("20.5"), Decimal("8.88"))
    assert (r.network, r.station) == ("voltco.example", "Anytown Plaza")
    assert r.general and not r.date_only and r.currency is None and r.tax_rate is None


def test_layout_plain_text_with_colons_on_the_same_line():
    r = read(email(text="Thanks for charging with us.\n\nStarted: 2026-11-30T19:30:00-06:00\n"
                        "Ended: 2026-11-30T19:52:00-06:00\nEnergy: 20.5 kWh\nRate: $0.40/kWh\n"
                        "Amount paid: USD 8.20\n\nQuestions? Reply to this email.\n"))
    assert (r.started_at, r.ended_at, r.kwh, r.total, r.currency) == (START, END, Decimal("20.5"), Decimal("8.20"), "USD")


def test_layout_renamed_labels_in_another_order_and_case():
    r = read(email(html=paragraphs(["TOTAL  PAID :", "$8.88", "kWh delivered", "20.50", "Charging started -",
                                    "Monday, 30 November 2026, 19:30", "Station: Anytown Plaza"])))
    assert (r.started_at, r.ended_at, r.kwh, r.total, r.station) == (START, None, Decimal("20.5"), Decimal("8.88"),
                                                                     "Anytown Plaza")


def test_layout_date_and_times_apart_with_a_fee_and_a_discount():
    r = read(email(text="Date: 11/30/2026\nStart time: 7:30 PM\nEnd time: 7:52 PM\nTotal energy 20.5 kWh\n"
                        "Price per kWh $0.40\nEnergy cost $8.20\nSession fee $1.00\nDiscount -$0.50\n"
                        "Sales tax (8.25%) $0.72\nTotal charged $9.42\n"))
    assert (r.started_at, r.ended_at, r.kwh, r.total) == (START, END, Decimal("20.5"), Decimal("9.42"))


def test_layout_with_only_a_date():
    r = read(email(html=table([("Session date", "November 30th, 2026"), ("Energy used", "20.5 kWh"),
                               ("Amount charged", "$8.20 USD")])))
    assert r.date_only and r.started_at == datetime(2026, 11, 30, tzinfo=CENTRAL) and r.ended_at is None
    assert (r.kwh, r.total, r.currency) == (Decimal("20.5"), Decimal("8.20"), "USD")


def test_time_zone_named_on_the_receipt():
    r = read(email(text="Session start: Nov 30, 2026 5:30 PM PST\nEnergy: 20.5 kWh\nTotal: $8.20\n"))
    assert r.started_at == START
    # named next to one of the two times, it holds for both
    r = read(email(text="Start time: Nov 30, 2026 5:30 PM\nEnd time: Nov 30, 2026 5:52 PM PST\n"
                        "Energy: 20.5 kWh\nTotal: $8.20\n"))
    assert (r.started_at, r.ended_at) == (START, END)
    r = read(email(text="Start time: Nov 30, 2026 5:30 PM PST\nEnd time: Nov 30, 2026 5:52 PM\n"
                        "Energy: 20.5 kWh\nTotal: $8.20\n"))
    assert (r.started_at, r.ended_at) == (START, END)


def test_name_of_the_bill():
    same, again = read(email(html=table(TABLE))), read(email(html=table(list(reversed(TABLE)))))
    assert same.external_id == again.external_id and "VC-1001" not in same.external_id
    # a network that repeats its receipt numbers: two sessions are still two bills
    later = [(label, value.replace("7:", "9:")) if "Session" in label else (label, value) for label, value in TABLE]
    assert read(email(html=table(later))).external_id != same.external_id
    # a text that is no number does not hide the one that is
    assert read(email(html=table([("Receipt number", "see below")] + TABLE))).external_id == same.external_id


def test_date_and_time_under_two_labels():
    r = read(email(html=table([("Start date", "Nov 30, 2026"), ("Start time", "7:30 PM"), ("End date", "Nov 30, 2026"),
                               ("End time", "7:52 PM"), ("Energy", "20.5 kWh"), ("Total", "$8.20")])))
    assert (r.started_at, r.ended_at, r.date_only) == (START, END, False)
    assert read(email(text="Start date: Nov 30, 2026\nStarted: Nov 30, 2026 7:30 PM\nEnergy: 20.5 kWh\n"
                           "Total: $8.20\n")).started_at == START  # the same day twice
    assert refused(email(text="Start date: Nov 29, 2026\nStart time: Nov 30, 2026 7:30 PM\nEnergy: 20.5 kWh\n"
                              "Total: $8.20\n")) == "it has more than one start time"
    assert refused(email(text="Start date: Nov 30, 2026\nStart time: 7:30 PM\nStarted: 9:10 PM\n"
                              "Energy: 20.5 kWh\nTotal: $8.20\n")) == "it has more than one start time"


# -- strict figures ------------------------------------------------------------

def test_total_that_does_not_add_up_is_refused():
    assert refused(changed(total="$9.88")) == "subtotal and tax do not add up to the total"
    assert refused(changed(tax="$1.68")) == "subtotal and tax do not add up to the total"
    assert read(changed(total="$8.90")).total == Decimal("8.90")  # a few cents of rounding


def test_energy_times_price_must_give_the_subtotal():
    assert refused(changed(price="$0.50")) == "energy times price does not give the subtotal"
    assert refused(changed(energy="25.5 kWh")) == "energy times price does not give the subtotal"


def test_two_different_values_for_one_field_are_refused():
    assert refused(email(html=table(TABLE + [("Amount paid", "$7.00")]))) == "it has more than one total"
    assert refused(email(html=table(TABLE + [("Start time", "Nov 30, 2026 9:10 PM")]))) == \
        "it has more than one start time"
    assert refused(email(html=table(TABLE + [("Total energy", "11 kWh")]))) == "it has more than one energy in kWh"
    # a second number, such as an order number, is no second value
    assert read(email(html=table(TABLE + [("Order number", "ORD-77")]))).total == Decimal("8.88")
    assert read(email(html=table(TABLE + [("Amount paid", "$8.88")]))).total == Decimal("8.88")  # the same twice


def test_subtotal_tax_discount_and_price_are_never_the_total():
    without_total = [pair for pair in TABLE if pair[0] != "Total"] + [("Discount", "$1.00")]
    assert refused(email(html=table(without_total))) == "no total found"
    assert refused(email(text="Start time: Nov 30, 2026 7:30 PM\nPrice: $0.40\nTax: $0.68\n")) == \
        "no total, no energy in kWh found"
    assert refused(email(text="Total: $8.88\nEnergy: 20.5 kWh\n")) == "no start time or date found"


def test_values_that_are_not_plain_figures_are_not_used():
    for total in ("$8.88 for 20.5 kWh", "8.888", "about $9", "$0.40/kWh", "20.5 kWh"):
        assert refused(changed(total=total)) == "no total found", total
    assert refused(changed(energy="22 min")) == "no energy in kWh found"
    assert refused(changed(total="-$8.88")).startswith("it is a refund")


def test_dates_and_times_that_can_be_read_two_ways_are_refused():
    when = receipts.read_when
    day, clock = datetime(2026, 11, 30).date(), datetime(2026, 11, 30, 19, 30).time()
    for text in ("Nov 30, 2026 7:30 PM", "November 30, 2026 at 7:30:00 pm", "Mon, Nov 30, 2026, 19:30",
                 "30 Nov 2026 19:30", "2026-11-30 19:30", "2026-11-30T19:30:00", "11/30/2026 7:30 p.m.",
                 "30/11/2026 19:30", "30.11.2026 19:30"):
        assert when(text) == (day, clock, None), text
    assert when("2026-11-30 07:30") == (day, clock.replace(hour=7), None)  # year first: the 24-hour clock
    assert when("2026-11-30") == (day, None, None) and when("7:30 PM") == (None, clock, None)
    assert when("2026-11-30T19:30:00Z")[2].utcoffset(None).total_seconds() == 0
    for text in ("03/04/2026 7:30 PM",  # 3 April or 4 March
                 "11/30/26 7:30 PM",  # which part is the year
                 "Nov 30, 2026 7:30",  # morning or evening
                 "Nov 30 7:30 PM", "yesterday", "Nov 31, 2026", "2026-11-30 25:00", "13:30 PM"):
        try:
            when(text)
        except ValueError:
            continue
        raise AssertionError(text)
    assert refused(changed(session="03/04/2026 7:30 PM")) == "no start time or date found"


# -- emails that are not the receipt of one session ------------------------------

def test_utility_bill_is_ignored():
    bill = email(subject="Your electricity bill is ready", sender="Anytown Power <billing@anytownpower.example>",
                 html=table([("Billing period", "Nov 1 - Nov 30, 2026"), ("Date", "Dec 1, 2026"),
                             ("Energy used", "642 kWh"), ("Total", "$91.33"), ("Amount due", "$91.33")]))
    assert refused(bill) == "it is a statement, not the receipt of one charging session"
    # also when nothing but its labels gives it away
    bill.replace_header("Subject", "Anytown Power")
    assert refused(bill) == "it is a statement, not the receipt of one charging session"


def test_refund_is_ignored():
    assert refused(email(subject="Your refund for a charging session", html=table(TABLE))) == \
        "it is a refund, not the receipt of one charging session"
    assert refused(email(html=table(TABLE + [("Refund amount", "$8.88")]))) == \
        "it is a refund, not the receipt of one charging session"


def test_monthly_statement_is_ignored():
    assert refused(email(subject="Your November charging statement", html=table([
        ("Statement date", "Dec 1, 2026"), ("Number of sessions", "6"), ("Energy", "120 kWh"),
        ("Total", "$48.10")]))) == "it is a statement, not the receipt of one charging session"
    assert refused(email(subject="Charging summary", text="Sessions this month: 6\nDate: Dec 1, 2026\n"
                                                         "Energy: 120 kWh\nTotal: $48.10\n")) == \
        "it is a statement, not the receipt of one charging session"


def test_account_top_up_is_ignored():
    assert refused(email(subject="Funds added to your charging account", text="Date: Nov 30, 2026\n"
                         "Amount added: $25.00\nTotal: $25.00\nEnergy: 0 kWh\n")) == \
        "it is an account top-up, not the receipt of one charging session"
    assert refused(email(html=table(TABLE + [("New balance", "$16.12")]))) == \
        "it is an account top-up, not the receipt of one charging session"


def test_email_with_two_sessions_is_refused():
    two = TABLE + [(label, value.replace("Nov 30", "Nov 29")) for label, value in TABLE if "Session" in label]
    assert refused(email(html=table(two))) == "it has more than one start time"


def test_receipt_only_in_a_pdf_is_skipped():
    assert refused(email(text="Your receipt is attached.", pdf=True)) == \
        "the receipt is only in an attached PDF, which is not read"
    assert read(email(html=table(TABLE), pdf=True)).total == Decimal("8.88")  # the text is enough


def test_reasons_never_quote_the_email():
    private = email(subject="Dinner on Friday?", sender="A Friend <friend@family.example>",
                    text="Our solar made 12 kWh today! Total: unknown. See you at 7:30 PM.\n")
    why = refused(private)
    assert why == "no total, no energy in kWh, no start time or date found"
    for word in ("Dinner", "Friend", "family", "solar"):
        assert word.lower() not in why.lower()


def test_tesla_and_known_senders():
    assert receipts.from_tesla("Tesla <no-reply@tesla.com>") and receipts.from_tesla("x@mail.tesla.com")
    assert not receipts.from_tesla("x@nottesla.com") and not receipts.from_tesla("x@tesla.com.evil.example")
    assert receipts.known_sender("EV Charging at Walmart <help@walmart.com>")
    assert not receipts.known_sender("x@walmart.com.evil.example")
    assert receipts.hidden("<1@voltco.example>").startswith("sha256:")
    assert "voltco" not in receipts.hidden("<1@voltco.example>")
