"""Turns charging receipt emails into bills.

Walmart and IONNA have their own parser, which knows their wording and date
format. Any other sender goes through the general parser. Both read labelled
fields the same way, and the rule is to never guess: a receipt with a missing,
doubtful or contradictory value is not used.
"""
import hashlib
import re
from dataclasses import dataclass
from datetime import date as Date, datetime, time as Time, timedelta, timezone
from decimal import Decimal
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

US_ZONES = [ZoneInfo(z) for z in (
    "America/Chicago", "America/New_York", "America/Denver", "America/Phoenix",
    "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu")]


class ReceiptError(ValueError):
    pass


@dataclass
class Receipt:
    network: str
    external_id: str
    station: str | None
    started_at: datetime
    ended_at: datetime | None
    kwh: Decimal
    total: Decimal
    tax_rate: Decimal | None
    currency: str | None = "USD"  # None: not printed, a bare "$" for example
    general: bool = False  # read by the general parser
    date_only: bool = False  # the receipt has a day but no start time
    other_starts: tuple = ()  # the start read in other time zones that fit as well


class _Text(HTMLParser):
    HIDDEN = {"style", "script", "head", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in self.HIDDEN and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_lines(html):
    parser = _Text()
    parser.feed(html)
    lines = (re.sub(r"\s+", " ", p).strip() for part in parser.parts for p in part.split("\n"))
    return [line for line in lines if line]


def message_lines(message):
    """The text of an email, line by line: its HTML part, or else its plain text."""
    plain = None
    for part in message.walk():
        if part.get_content_type() == "text/html" and part.get_content_disposition() != "attachment":
            return html_lines(part.get_content())
        if part.get_content_type() == "text/plain" and plain is None and part.get_content_disposition() != "attachment":
            plain = part.get_content()
    lines = (re.sub(r"\s+", " ", line).strip() for line in (plain or "").split("\n"))
    return [line for line in lines if line]


def has_pdf(message):
    return any(part.get_content_type() == "application/pdf" or (part.get_filename() or "").lower().endswith(".pdf")
               for part in message.walk())


def to_utc(start, end, sent, home):
    """Receipts print station-local times without a zone.

    They are sent right after the session, so the zone is the one that puts
    the end just before the email. Falls back to the container's TZ.

    Returns the start, the end, and other starts that are also possible. An
    email that took an hour reads just as well as one sent at once from the
    next zone, so every reading up to two hours late is kept; the sessions in
    TeslaMate tell which one it was.
    """
    utc = lambda moment, zone: moment.replace(tzinfo=zone).astimezone(timezone.utc)
    first, starts = None, []
    for zone in [home, *US_ZONES]:
        delay = sent - end.replace(tzinfo=zone)
        if not timedelta(minutes=-3) <= delay <= timedelta(hours=2):
            continue
        if first is None and delay <= timedelta(minutes=55):
            first = zone
        if utc(start, zone) not in starts:
            starts.append(utc(start, zone))
    if first is None:
        # Only a late reading fits, or none: then the container's zone.
        first = home
    started = utc(start, first)
    return started, utc(end, first), [s for s in starts if s != started]


def _tax_rate(tax, subtotal):
    return (tax / subtotal).quantize(Decimal("0.00001")) if tax is not None and subtotal else None


# Receipts from other networks are listed in the log so a parser can be added.
LOOKS_LIKE_RECEIPT = r"charg\w*.*\b(receipt|summary|invoice)\b|\b(receipt|invoice)\b.*\bcharg"


def sender_domain(sender):
    return parseaddr(sender or "")[1].rpartition("@")[2].lower()


def known_sender(sender):
    """A network with its own parser."""
    domain = sender_domain(sender)
    return any(domain == known or domain.endswith("." + known) for known in PARSERS)


def from_tesla(sender):
    """Tesla's own emails are not used: Supercharger bills come from Tesla's billing history."""
    domain = sender_domain(sender)
    return domain == "tesla.com" or domain.endswith(".tesla.com")


def looks_like_receipt(subject):
    return bool(re.search(LOOKS_LIKE_RECEIPT, subject or "", re.I))


def hidden(key):
    """Stands in for a Message-ID, which often names the sender, where an email may not be a receipt."""
    return "sha256:" + hashlib.sha256(key.encode()).hexdigest()


def find_parser(sender, subject):
    domain = sender_domain(sender)
    for known, (pattern, parser) in PARSERS.items():
        if domain == known or domain.endswith("." + known):
            return parser if re.search(pattern, subject or "", re.I) else None
    return None


def parse_message(message, home):
    """The receipt in an email, or ReceiptError saying why it is not used.

    For a sender without its own parser the reason never quotes the email.
    """
    parser = find_parser(message["From"], message["Subject"])
    try:
        sent = parsedate_to_datetime(message["Date"])
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise ReceiptError("the email has no valid Date")
    if parser:
        receipt = parser(message_lines(message), sent, home)
    else:
        receipt = parse_general(message, sent, home)
    if receipt.ended_at is not None and receipt.ended_at < receipt.started_at:
        raise ReceiptError("the session ends before it starts")
    return receipt


# -- the general parser ------------------------------------------------------

# Raise this when a parser changes: emails that failed or were unsupported are
# then read once more.
PARSER_VERSION = 3

CENTS = Decimal("0.05")  # "within a few cents"

# The labels each field may be printed under. They are compared without case,
# extra spaces, trailing punctuation and a trailing note in brackets. A label
# belongs to one field only: a subtotal, tax, discount or unit price can never
# be taken for the total.
LABELS = {
    "total": """total|total cost|total paid|total charged|total amount|total price|grand total|amount paid|
        amount charged|session total|session cost|you paid|payment total|total billed""",
    "subtotal": "subtotal|sub total|sale amount|energy cost|energy charge|energy charges|charging cost|energy total",
    "tax": "tax|taxes|sales tax|tax amount|vat|gst|hst",
    "price": """price per kwh|price|unit price|rate|energy rate|energy price|cost per kwh|rate per kwh|kwh rate|
        price / kwh|price/kwh""",
    "kwh": """energy|energy delivered|energy used|energy added|energy dispensed|energy consumed|energy charged|
        total energy|total energy delivered|total energy billed|kwh|kwh delivered|kwh used|total kwh""",
    "start": """start time|start|started|started at|session start|session started|session start time|start date|
        charging started|charging start|charge start|plug in time|start date/time""",
    "end": """end time|end|ended|ended at|session end|session ended|session end time|end date|charging ended|
        charging end|charge end|stop time|end date/time""",
    "date": "date|session date|transaction date|charge date|charging date|date of session",
    "station": "location|station|station name|charger location|charging station|site|site name",
    "id": """transaction id|session id|receipt number|receipt #|receipt no|transaction number|transaction #|
        session number|session #|order number|invoice number|confirmation number""",
    "fee": """session fee|idle fee|idle fees|idle time fee|fees|service fee|connection fee|parking fee|parking|
        transaction fee|start fee|congestion fee""",
    "discount": "discount|discounts|promo|promotion|promo discount|member discount|savings|credit applied|coupon",
}


def _labels(fields):
    return {field: [re.sub(r"\s+", " ", label).strip() for label in labels.split("|")]
            for field, labels in fields.items()}


LABELS = _labels(LABELS)
# The wording Walmart and IONNA use for a field where it says more than the
# general labels do. It is tried first, so that a receipt as they send it
# today reads as it always did; the general labels stand in when they reword.
# Walmart prints the energy twice: the cost is for the energy billed.
WALMART = _labels({
    "total": """total includes all discounts, taxes and fees|total includes all discounts, taxes, and fees|
        total including all discounts, taxes and fees|total with all discounts, taxes and fees""",
    "kwh": """total energy billed|energy billed|billed energy|total billed energy|total kwh billed|kwh billed|
        billed kwh|total billed kwh""",
    "station": "store location|store address|store",
})
IONNA = _labels({"total": "total cost", "kwh": "total energy", "station": "location", "id": "transaction id",
                 "currency": "currency"})
NAMES = {"total": "total", "subtotal": "subtotal", "tax": "tax", "price": "price per kWh", "kwh": "energy in kWh",
         "start": "start time", "end": "end time", "date": "date", "station": "location", "id": "receipt number"}

# What a charging receipt never has. Such an email is about something else.
NOT_ONE_SESSION = {
    "a refund": (r"\brefund", "refund|refunded|refund amount|refund total|amount refunded|refunded amount"),
    "an account top-up": (
        r"\b(top[- ]?up|auto[- ]?reload|funds added|added funds|add funds|balance reload|wallet reload)\b",
        """top up|top-up|top up amount|top-up amount|funds added|amount added|added funds|auto-reload|auto reload|
        reload amount|new balance|wallet balance|account balance"""),
    "a statement": (
        r"\b(statement|monthly|billing period|bill is ready|your bill)\b",
        """billing period|statement period|statement date|statement number|previous balance|balance forward|
        amount due|total amount due|due date|payment due|meter number|meter reading|
        number of sessions|sessions this month"""),
}
NOT_ONE_SESSION = {what: (subject, {re.sub(r"\s+", " ", label).strip() for label in labels.split("|")})
                   for what, (subject, labels) in NOT_ONE_SESSION.items()}

MONTH_NAMES = {name: i + 1 for i, names in enumerate(zip(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(),
    "january february march april may june july august september october november december".split(),
    "jan feb mar apr may jun jul aug sept oct nov dec".split())) for name in names}
# Only abbreviations that mean one thing on a North American receipt.
ZONES = {"utc": 0, "gmt": 0, "z": 0, "est": -5, "edt": -4, "cst": -6, "cdt": -5, "mst": -7, "mdt": -6,
         "pst": -8, "pdt": -7, "akst": -9, "akdt": -8, "hst": -10}


def clean_label(text):
    text = re.sub(r"\s+", " ", text).strip().lower().rstrip(" :.-\u2013\u2014*")
    text = re.sub(r"\s*\([^()]*\)$", "", text)
    return text.rstrip(" :.-\u2013\u2014*").strip()


def read_money(text):
    """(amount, currency or None), or None if `text` is not one plain amount."""
    m = re.fullmatch(r"(?P<minus>-|\()?\s*(?P<a>usd|cad|eur|gbp|us\$|c\$|ca\$|\$|\u20ac|\u00a3)?\s*(?P<minus2>-)?\s*"
                     r"(?P<n>\d{1,3}(?:,\d{3})+|\d+)(?P<d>\.\d{1,2})?\)?\s*(?P<b>usd|cad|eur|gbp)?",
                     text.strip(), re.I)
    if not m:
        return None
    amount = Decimal(m["n"].replace(",", "") + (m["d"] or ""))
    code = (m["b"] or m["a"] or "").lower()
    currency = {"usd": "USD", "us$": "USD", "cad": "CAD", "c$": "CAD", "ca$": "CAD", "eur": "EUR", "\u20ac": "EUR",
                "gbp": "GBP", "\u00a3": "GBP"}.get(code)
    return (-amount if m["minus"] or m["minus2"] else amount), currency


def read_kwh(text):
    m = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*(?:kwh)?", text.strip(), re.I)
    return Decimal(m[1].replace(",", "") + (m[2] or "")) if m else None


def read_price(text):
    """A price per kWh. None for anything else, such as a price per minute."""
    m = re.fullmatch(r"(?:usd|us\$|\$)?\s*(\d+(?:\.\d{1,4})?)\s*(?:usd)?\s*(?:(?:/|per)\s*kwh)?", text.strip(), re.I)
    return Decimal(m[1]) if m else None


def read_when(text):
    """(date or None, time or None, zone or None) from a date, a time or both.

    Only forms that can be read one way: a month by name, or year-month-day,
    or day and month in figures when one of them is over 12; a time with
    AM/PM, or on the 24-hour clock where that is certain (an hour of 0 or
    13 to 23, or next to a year-month-day date). Anything else is ValueError.
    """
    t = re.sub(r"\s+", " ", text).strip().lower().replace("a.m.", "am").replace("p.m.", "pm")
    t = re.sub(r"^(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?,? ", "", t)
    t = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", t).replace(" at ", " ").replace(" @ ", " ")
    zone = None
    m = re.search(r"(?: ?(utc|gmt|e[sd]t|c[sd]t|m[sd]t|p[sd]t|ak[sd]t|hst)|(?<=\d)(z)| ?([+-])(\d{2}):?(\d{2}))$", t)
    if m:
        if m[3]:
            offset = timedelta(hours=int(m[4]), minutes=int(m[5]))
            zone = timezone(offset if m[3] == "+" else -offset)
        else:
            zone = timezone(timedelta(hours=ZONES[m[1] or m[2]]))
        t = t[:m.start()].strip()
    iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:[t ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?)?", t)
    if iso:
        day = Date(int(iso[1]), int(iso[2]), int(iso[3]))
        if iso[4] is None:
            if zone:
                raise ValueError("a zone without a time")
            return day, None, None
        return day, Time(int(iso[4]), int(iso[5]), int(iso[6] or 0)), zone
    clock = None
    m = re.search(r"(?:^|[ ,]+)(\d{1,2}):(\d{2})(?::(\d{2}))? ?(am|pm)?$", t)
    if m:
        hour, minute, second = int(m[1]), int(m[2]), int(m[3] or 0)
        if m[4]:
            if not 1 <= hour <= 12:
                raise ValueError("not a time")
            hour = hour % 12 + (12 if m[4] == "pm" else 0)
        elif 1 <= hour <= 12:
            raise ValueError("a time that can be AM or PM")
        clock = Time(hour, minute, second)
        t = t[:m.start()].strip(" ,")
    elif zone:
        raise ValueError("a zone without a time")
    if not t:
        if clock is None:
            raise ValueError("empty")
        return None, clock, zone
    m = re.fullmatch(r"([a-z]{3,9})\.? (\d{1,2}),? (\d{4})", t)
    if m and m[1] in MONTH_NAMES:
        return Date(int(m[3]), MONTH_NAMES[m[1]], int(m[2])), clock, zone
    m = re.fullmatch(r"(\d{1,2}) ([a-z]{3,9})\.?,? (\d{4})", t)
    if m and m[2] in MONTH_NAMES:
        return Date(int(m[3]), MONTH_NAMES[m[2]], int(m[1])), clock, zone
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", t)
    if m:
        a, b = int(m[1]), int(m[2])
        if a > 12 >= b or a == b:
            return Date(int(m[3]), b, a), clock, zone
        if b > 12 >= a:
            return Date(int(m[3]), a, b), clock, zone
        raise ValueError("a date that can be read two ways")
    raise ValueError("not a date")


class Labelled:
    """The labelled values of a receipt.

    A value stands on the line after its label, or on the same line after
    a colon, a dash or, for a figure, a space.
    """

    def __init__(self, lines, known=None):
        """`known`: field -> labels, if not the general ones."""
        self.lines = lines
        self.labels = [clean_label(line) for line in lines]
        self.known = LABELS if known is None else known

    def texts(self, field):
        """[(label, value text)] for every place the field is printed."""
        found, labels = [], self.known.get(field, ())
        for i, (line, label) in enumerate(zip(self.lines, self.labels)):
            if label in labels:
                if i + 1 < len(self.lines):
                    found.append((label, self.lines[i + 1]))
                continue
            for known in sorted(labels, key=len, reverse=True):
                m = re.match(re.escape(known).replace(r"\ ", r"\s+") + r"\s*(?:\([^()]*\))?\s*(?:([:=\u2013\u2014-])\s*|\s+)"
                             r"(\S.*)$", line, re.I)
                if m and (m[1] or re.match(r"[-(]?[$\u20ac\u00a3]?\s*\d", m[2])):
                    found.append((known, m[2].strip()))
                    break
        return found

    def one(self, field, read):
        """The field's value, None if it is not there. Two different values: the receipt is not used."""
        values = set()
        for _, text in self.texts(field):
            try:
                value = read(text)
            except ValueError:
                value = None
            if value is not None:
                values.add(value)
        if len(values) > 1:
            raise ReceiptError(f"it has more than one {NAMES[field]}")
        return values.pop() if values else None

    def when(self, field, read=None):
        """The field's (date, time, zone), each None if not printed.

        The date and the time may stand under two labels, such as "Start
        date" and "Start time". Two different dates or two different times:
        the receipt is not used.
        """
        days, clocks = set(), set()
        for _, text in self.texts(field):
            try:
                day, clock, zone = (read or read_when)(text)
            except ValueError:
                continue
            if day:
                days.add(day)
            if clock:
                clocks.add((clock, zone))
        if len(days) > 1 or len(clocks) > 1:
            raise ReceiptError(f"it has more than one {NAMES[field]}")
        clock, zone = clocks.pop() if clocks else (None, None)
        return (days.pop() if days else None, clock, zone) if days or clock else None

    def text(self, field):
        """For a field that only describes the receipt: the first value printed."""
        return next((text.strip() for _, text in self.texts(field) if text.strip()), None)

    def first(self, field):
        """The same, cut short: an unknown sender may print anything there."""
        text = self.text(field)
        return text and text[:80]

    def has(self, labels):
        """Whether a line is, or starts with, one of these labels."""
        starts = re.compile("(?:%s)\\s*(?:$|[:=\u2013\u2014-])" % "|".join(
            re.escape(label).replace("\\ ", "\\s+") for label in sorted(labels, key=len, reverse=True)), re.I)
        return any(label in labels for label in self.labels) or any(starts.match(line) for line in self.lines)

    def amounts(self, field):
        """The sum of the amounts under each of the field's labels, such as every fee."""
        by_label = {}
        for label, text in self.texts(field):
            value = read_money(text)
            if value is not None:
                by_label.setdefault(label, set()).add(abs(value[0]))
        if any(len(values) > 1 for values in by_label.values()):
            raise ReceiptError(f"it lists the same {field} with two amounts")
        return sum((values.pop() for values in by_label.values()), Decimal(0))


def check_figures(f, total, kwh):
    """The figures must agree with each other where the receipt prints them.

    Returns the subtotal and the tax, each None if not printed, and the
    currency named next to an amount, if any.
    """
    subtotal, tax, price = f.one("subtotal", read_money), f.one("tax", read_money), f.one("price", read_price)
    fees, discounts = f.amounts("fee"), f.amounts("discount")
    extras = {Decimal(0), fees, -discounts, fees - discounts}
    close = lambda a, b, slack=0: abs(a - b) <= CENTS + slack
    if subtotal is not None and tax is not None and not any(close(subtotal[0] + tax[0] + x, total[0]) for x in extras):
        raise ReceiptError("subtotal and tax do not add up to the total")
    if subtotal is not None and price is not None and subtotal[0] != 0:  # a free session still prints the price
        # A price is printed rounded: $0.45 is anything from 0.445 to 0.455.
        rounding = kwh * Decimal(1).scaleb(price.as_tuple().exponent) / 2
        if not any(close(kwh * price + x, subtotal[0], rounding) for x in extras):
            raise ReceiptError("energy times price does not give the subtotal")
    currencies = {c for c in (total[1], subtotal and subtotal[1], tax and tax[1]) if c}
    if len(currencies) > 1:
        raise ReceiptError("it has amounts in two currencies")
    return subtotal and subtotal[0], tax and tax[0], currencies.pop() if currencies else None


def session_times(start_day, start_time, zone, end, sent, home):
    """(start, end or None, other possible starts) in UTC, from what the receipt prints.

    `end`: the end's (date, time, zone), or None.
    """
    begin = datetime.combine(start_day, start_time)
    finish = None
    if end and end[1] is not None:
        finish = datetime.combine(end[0] or start_day, end[1])
        if finish < begin and end[0] is None:
            finish += timedelta(days=1)  # past midnight
    # A zone printed next to one of the two times holds for the other.
    end_zone = (end[2] if end else None) or zone
    zone = zone or end_zone
    if zone is not None:
        return (begin.replace(tzinfo=zone).astimezone(timezone.utc),
                finish.replace(tzinfo=end_zone).astimezone(timezone.utc) if finish else None, ())
    if finish is not None:
        return to_utc(begin, finish, sent, home)
    return begin.replace(tzinfo=home).astimezone(timezone.utc), None, ()


def read_when_us(text):
    """As read_when, and also Walmart's MM/DD/YY: the month first, the year in two figures."""
    t = re.sub(r"\s+", " ", text).strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})(?:,? (?:at )?(.+))?", t, re.I)
    if not m:
        return read_when(text)
    year = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
    day = Date(year, int(m[1]), int(m[2]))
    if m[4] is None:
        return day, None, None
    again, clock, zone = read_when(m[4])
    if again is not None or clock is None:
        raise ValueError("not a time")
    return day, clock, zone


def parse_known(lines, sent, home, network, own, read=None, billed=False):
    """A receipt from a network whose wording is known: its own labels first, then the general ones.

    `billed`: the network prints the energy delivered and the energy billed.
    """
    readers = (Labelled(lines, own), Labelled(lines))

    def pick(get):
        for f in readers:
            value = get(f)
            if value is not None:
                return value

    # The total and the energy of these networks were always read with words
    # after the figure: "$9.74 (Visa)", "20.000 kWh*". The value still has to
    # begin with the amount, sign included, or with the energy and its unit.
    def money(text):
        words = text.split()
        return next((value for value in (read_money(" ".join(words[:n])) for n in (len(words), 2, 1))
                     if value is not None), None)

    def energy(text):
        value = read_kwh(text)
        if value is None:
            m = re.match(r"(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*kwh\b", text.strip(), re.I)
            value = Decimal(m[1].replace(",", "") + (m[2] or "")) if m else None
        return value

    f = readers[1]
    total = pick(lambda f: f.one("total", money))
    kwh = readers[0].one("kwh", energy)
    if kwh is None:
        # The energy delivered is never taken for the energy billed.
        if billed and any(re.search(r"\bbilled\b", line, re.I) for line in lines):
            raise ReceiptError("the energy billed could not be read")
        kwh = f.one("kwh", energy)
    start, end, day = (f.when(field, read) for field in ("start", "end", "date"))
    start_day, start_time, zone = start or (None, None, None)
    start_day = start_day or (day[0] if day else None)
    # Unlike a receipt from an unknown network, never by its day alone.
    # The end time tells the time zone, unless the receipt names one.
    zoned = zone is not None or (end is not None and end[2] is not None)
    missing = [name for name, there in (
        ("total", total is not None), ("energy in kWh", kwh is not None),
        ("start time", start_time is not None and start_day is not None),
        ("end time", zoned or (end is not None and end[1] is not None))) if not there]
    if missing:
        raise ReceiptError("no " + ", no ".join(missing) + " found")
    if total[0] < 0:
        raise ReceiptError("it is a refund, not the receipt of one charging session")
    subtotal, tax, currency = check_figures(f, total, kwh)
    printed = pick(lambda f: f.text("currency"))
    if printed and re.fullmatch(r"[A-Za-z]{3}", printed):
        currency = printed.upper()
    started, ended, others = session_times(start_day, start_time, zone, end, sent, home)
    return Receipt(network, pick(lambda f: f.text("id")), pick(lambda f: f.text("station")), started, ended, kwh,
                   total[0], _tax_rate(tax, subtotal), currency or "USD", other_starts=others)


def parse_walmart(lines, sent, home):
    r = parse_known(lines, sent, home, "Walmart", WALMART, read_when_us, billed=True)
    # Walmart's own number is the line "TC # ...", not a labelled field.
    r.external_id = (next((line for line in lines if line.startswith("TC #")), None)
                     or f"{r.station} {r.started_at.isoformat()}")
    return r


def parse_ionna(lines, sent, home):
    r = parse_known(lines, sent, home, "IONNA", IONNA)
    r.external_id = r.external_id or f"{r.station} {r.started_at.isoformat()}"
    return r


# sender domain -> (subject, parser)
PARSERS = {
    "walmart.com": (r"charging session", parse_walmart),
    "ionna.com": (r"charging session receipt", parse_ionna),
}


def parse_general(message, sent, home):
    """A receipt from a network without its own parser.

    It needs a total, the energy in kWh, and a start time or at least a date.
    """
    subject = (message["Subject"] or "").lower()
    lines = message_lines(message)
    f = Labelled(lines)
    for what, (in_subject, labels) in NOT_ONE_SESSION.items():
        if re.search(in_subject, subject) or f.has(labels):
            raise ReceiptError(f"it is {what}, not the receipt of one charging session")

    total = f.one("total", read_money)
    kwh = f.one("kwh", read_kwh)
    start, end, day = (f.when(field) for field in ("start", "end", "date"))
    start_day, start_time, zone = start or (None, None, None)
    start_day = start_day or (day[0] if day else None)
    missing = [name for name, value in (("total", total), ("energy in kWh", kwh), ("start time or date", start_day))
               if value is None]
    if missing:
        if has_pdf(message):
            raise ReceiptError("the receipt is only in an attached PDF, which is not read")
        raise ReceiptError("no " + ", no ".join(missing) + " found")
    if total[0] < 0:
        raise ReceiptError("it is a refund, not the receipt of one charging session")
    if kwh <= 0:
        raise ReceiptError("it has no energy")
    _, _, currency = check_figures(f, total, kwh)
    total = total[0]

    domain = sender_domain(message["From"]) or "unknown sender"
    station = f.first("station")
    # A receipt may print several numbers (transaction, order), and a number
    # may not be unique. They only help to name the bill.
    numbers = sorted({text.strip() for _, text in f.texts("id") if re.fullmatch(r"[\w#./-]{3,64}", text.strip())})
    date_only = start_time is None
    ended, others = None, ()
    if date_only:
        started = datetime.combine(start_day, Time(0), home).astimezone(timezone.utc)
    else:
        started, ended, others = session_times(start_day, start_time, zone, end, sent, home)
    # The same receipt always gets the same name, and two sessions never share
    # one, even if a network repeats its receipt numbers.
    number = hashlib.sha256(f"{numbers} {started.isoformat()} {total} {kwh}".encode()).hexdigest()[:16]
    return Receipt(domain, number, station, started, ended, kwh, total, None, currency,
                   general=True, date_only=date_only, other_starts=others)
