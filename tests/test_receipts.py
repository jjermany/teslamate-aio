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


# -- Walmart and IONNA: their own wording, read with the same tolerance --------

WALMART = [("TC #1234", ""), ("Store location", "Walmart #1, ANYTOWN, TX"),
           ("Total includes all discounts, taxes and fees", "$9.74"),
           ("Start time", "11/30/26 7:30PM"), ("End time", "11/30/26 7:52PM"),
           ("Total energy delivered", "20.0001 kWh"), ("Total energy billed", "20.000 kWh"),
           ("Price per kWh", "$0.45"), ("Subtotal", "$9.00"), ("Tax", "$0.74")]
IONNA = [("Sale Amount", "3.90 USD"), ("Tax (8.25%)", "0.32 USD"), ("Total Cost", "4.22 USD"),
         ("Location", "Anytown, TX Rechargery"), ("Start Time", "Nov 30, 2026, 7:30:00 PM"),
         ("End Time", "Nov 30, 2026, 7:52:00 PM"), ("Total Energy", "10.0000 kWh"), ("Transaction ID", "abc-1"),
         ("Currency", "USD")]


def reworded(pairs, labels=(), values=(), without=()):
    """The receipt with some labels renamed, some values changed and some rows left out."""
    labels, values = dict(labels), dict(values)
    return [(labels.get(label, label), values.get(label, value)) for label, value in pairs if label not in without]


def walmart(pairs=WALMART, html=None):
    return email(html=html or table(pairs), subject="Charging session summary",
                 sender="EV Charging at Walmart <help@walmart.com>")


def ionna(pairs=IONNA):
    return email(html=table(pairs), subject="Your charging session receipt", sender="IONNA <donotreply@ionna.com>")


def what(r):
    return (r.network, r.external_id, r.station, r.started_at, r.ended_at, r.kwh, r.total, r.tax_rate, r.currency,
            r.general, r.date_only)


AS_WALMART = ("Walmart", "TC #1234", "Walmart #1, ANYTOWN, TX", START, END, Decimal("20.000"), Decimal("9.74"),
              Decimal("0.08222"), "USD", False, False)
AS_IONNA = ("IONNA", "abc-1", "Anytown, TX Rechargery", START, END, Decimal("10.0000"), Decimal("4.22"),
            Decimal("0.08205"), "USD", False, False)


def test_walmart_and_ionna_as_they_are_sent_today():
    assert what(read(walmart())) == AS_WALMART
    assert what(read(ionna())) == AS_IONNA
    assert receipts.PARSER_VERSION >= 3  # emails that failed before are read once more


def test_walmart_with_small_changes_in_the_wording():
    for labels in ({"Start time": "Start time:"}, {"Start time": "Session started", "End time": "Session ended"},
                   {"Start time": "START  TIME", "Total energy billed": "Energy billed (kWh):"},
                   {"Total includes all discounts, taxes and fees": "Total includes all discounts, taxes, and fees:"},
                   {"Total includes all discounts, taxes and fees": "Total paid", "Store location": "Location",
                    "Tax": "Sales tax", "Subtotal": "Sub total"}):
        assert what(read(walmart(reworded(WALMART, labels)))) == AS_WALMART, labels  # the same bill, the same name
    # and with a little space before AM or PM, or seconds
    times = {"Start time": "11/30/26 7:30 PM", "End time": "11/30/2026, 7:52:00 pm"}
    assert what(read(walmart(reworded(WALMART, values=times)))) == AS_WALMART


def test_walmart_with_label_and_value_on_one_line():
    lines = ["TC #1234"] + [f"{label}: {value}" for label, value in WALMART[1:]]
    assert what(read(walmart(html=paragraphs(lines)))) == AS_WALMART
    lines = ["TC #1234", "Store location", "Walmart #1, ANYTOWN, TX"] + [
        f"{label} {value}" for label, value in WALMART[2:] if "time" not in label] + [
        "Start time - 11/30/26 7:30PM", "End time - 11/30/26 7:52PM"]
    assert what(read(walmart(html=paragraphs(lines)))) == AS_WALMART


def test_walmart_cost_is_for_the_energy_billed():
    more = reworded(WALMART, values={"Total energy delivered": "21.900 kWh"})
    assert read(walmart(more)).kwh == Decimal("20.000")
    # only one of the two printed: that one
    assert read(walmart(reworded(WALMART, without=["Total energy billed"]))).kwh == Decimal("20.0001")


def test_walmart_date_has_the_month_first():
    """03/04/26 is refused from an unknown network; Walmart is known to mean March 4."""
    march = {"Start time": "03/04/26 7:30PM", "End time": "03/04/26 7:52PM"}
    r = read(walmart(reworded(WALMART, values=march)))
    assert r.started_at == datetime(2026, 3, 4, 19, 30, tzinfo=CENTRAL)
    assert "start time" in refused(changed(session="03/04/2026 7:30 PM"))


def test_walmart_and_ionna_figures_must_agree():
    assert refused(walmart(reworded(WALMART, values={"Total includes all discounts, taxes and fees": "$10.74"}))) == (
        "subtotal and tax do not add up to the total")
    assert refused(walmart(reworded(WALMART, values={"Price per kWh": "$0.55"}))) == (
        "energy times price does not give the subtotal")
    assert refused(ionna(reworded(IONNA, values={"Total Cost": "5.22 USD"}))) == (
        "subtotal and tax do not add up to the total")
    assert refused(walmart(reworded(WALMART, values={"Subtotal": "$8.00"}) + [("Sub total", "$9.00")])) == (
        "it has more than one subtotal")
    # figures that are not printed are not missed
    r = read(walmart(reworded(WALMART, without=["Price per kWh", "Subtotal", "Tax"])))
    assert (r.total, r.kwh, r.tax_rate) == (Decimal("9.74"), Decimal("20.000"), None)
    # a fee that is listed explains the difference
    fee = reworded(WALMART, values={"Total includes all discounts, taxes and fees": "$10.74"}) + [("Idle fee", "$1.00")]
    assert read(walmart(fee)).total == Decimal("10.74")


def test_price_is_printed_rounded():
    """61.3 kWh at $0.4549 is $27.89, and the receipt says $0.45."""
    long = {"Total energy billed": "61.300 kWh", "Subtotal": "$27.89", "Tax": "$2.29",
            "Total includes all discounts, taxes and fees": "$30.18"}
    assert read(walmart(reworded(WALMART, values=long))).total == Decimal("30.18")
    assert refused(walmart(reworded(WALMART, values={**long, "Price per kWh": "$0.4000"}))) == (
        "energy times price does not give the subtotal")


def test_ionna_with_small_changes_in_the_wording():
    for labels in ({"Start Time": "Start time:", "End Time": "End time:"},
                   {"Start Time": "Session Start", "End Time": "Session End", "Total Energy": "Energy Delivered"},
                   {"Total Cost": "Total", "Transaction ID": "Transaction ID:", "Location": "Station"},
                   {"Tax (8.25%)": "Tax", "Sale Amount": "Subtotal"}):
        assert what(read(ionna(reworded(IONNA, labels)))) == AS_IONNA, labels


def test_walmart_and_ionna_need_a_start_and_an_end_time():
    assert refused(walmart(reworded(WALMART, {"Start time": "Plugged"}))) == "no start time found"
    assert refused(walmart(reworded(WALMART, values={"Start time": "11/30/26"}))) == "no start time found"
    assert refused(ionna(reworded(IONNA, {"Total Cost": "Balance"}))) == "no total found"
    # the end time tells the time zone: without it the start is not guessed
    assert refused(walmart(reworded(WALMART, {"End time": "Finished"}))) == "no end time found"
    assert refused(ionna(reworded(IONNA, without=["End Time"]))) == "no end time found"
    zone = {"Start Time": "Nov 30, 2026, 8:30:00 PM EST"}
    assert read(ionna(reworded(IONNA, values=zone, without=["End Time"]))).started_at == START


def test_walmart_never_takes_the_energy_delivered_for_the_energy_billed():
    apart = reworded(WALMART, values={"Total energy delivered": "20.400 kWh"}, without=["Price per kWh"])
    for label in ("Billed kWh", "Total billed energy", "Energy billed"):
        assert read(walmart(reworded(apart, {"Total energy billed": label}))).kwh == Decimal("20.000"), label
    # a wording for it that is not known: refused, not swapped for the other figure
    assert refused(walmart(reworded(apart, {"Total energy billed": "Energy you were billed for"}))) == (
        "the energy billed could not be read")
    assert refused(walmart(reworded(apart, values={"Total energy billed": "see below"}))) == (
        "the energy billed could not be read")


def test_walmart_and_ionna_values_with_words_around_the_figure():
    """As before the labels became flexible: the figure in the value counts."""
    noted = {"Total includes all discounts, taxes and fees": "$9.74 (Visa 1234)", "Total energy billed": "20.000 kWh*"}
    assert what(read(walmart(reworded(WALMART, values=noted)))) == AS_WALMART
    assert what(read(ionna(reworded(IONNA, values={"Total Cost": "4.22 USD paid", "Total Energy": "10.0000 kWh DC"})))
                ) == AS_IONNA
    # but the value begins with the amount, and a minus stays a minus
    total = "Total includes all discounts, taxes and fees"
    for back in ("-$9.74 (Visa 1234)", "($9.74) refunded"):
        assert refused(walmart(reworded(WALMART, values={total: back}))) == (
            "it is a refund, not the receipt of one charging session")
    assert refused(walmart(reworded(WALMART, values={total: "Visa 1234"}))) == "no total found"
    # and a number that is not an amount of energy is not taken for one
    for other in ("Meter 4411", "4411", "port 2 of 4"):
        other = reworded(WALMART, values={"Total energy billed": other, "Total energy delivered": "20.000 kWh"})
        assert refused(walmart(other)) in ("the energy billed could not be read",
                                           "energy times price does not give the subtotal"), other
    assert refused(ionna(reworded(IONNA, values={"Total Energy": "Meter 4411"}))) == "no energy in kWh found"


def test_free_session_still_prints_its_price():
    free = {"Total includes all discounts, taxes and fees": "$0.00", "Subtotal": "$0.00", "Tax": "$0.00"}
    r = read(walmart(reworded(WALMART, values=free)))
    assert (r.total, r.kwh) == (Decimal("0.00"), Decimal("20.000"))


def test_subject_that_looks_like_a_receipt():
    assert receipts.looks_like_receipt("Your charging receipt") and receipts.looks_like_receipt("Invoice for EV charging")
    assert not receipts.looks_like_receipt("Save on charging") and not receipts.looks_like_receipt(None)
