"""Turns charging receipt emails into bills. One parser per network."""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
    station: str
    started_at: datetime
    ended_at: datetime
    kwh: Decimal
    total: Decimal
    tax_rate: Decimal | None
    currency: str = "USD"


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


def message_html(message):
    for part in message.walk():
        if part.get_content_type() == "text/html":
            return part.get_content()
    raise ReceiptError("the email has no HTML part")


class Fields:
    """Looks up the value printed after a label."""

    def __init__(self, lines):
        self.lines = lines

    def after(self, label, required=True):
        for i, line in enumerate(self.lines[:-1]):
            if re.fullmatch(label, line, re.I):
                return self.lines[i + 1]
        if required:
            raise ReceiptError(f"could not find '{label}'")

    def number(self, label, required=True):
        text = self.after(label, required)
        if text is None:
            return None
        m = re.search(r"\d[\d,]*(?:\.\d+)?|\.\d+", text)
        if not m:
            raise ReceiptError(f"no number after '{label}': {text!r}")
        return Decimal(m.group().replace(",", ""))


def local_time(text, *formats):
    for fmt in formats:
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            pass
    raise ReceiptError(f"unknown time {text!r}")


def to_utc(start, end, sent, home):
    """Receipts print station-local times without a zone.

    They are sent right after the session, so the zone is the one that puts
    the end just before the email. Falls back to the container's TZ.
    """
    for zone in [home, *US_ZONES]:
        delay = sent - end.replace(tzinfo=zone)
        if timedelta(minutes=-3) <= delay <= timedelta(minutes=55):
            break
    else:
        zone = home
    return (start.replace(tzinfo=zone).astimezone(timezone.utc),
            end.replace(tzinfo=zone).astimezone(timezone.utc))


def _tax_rate(tax, subtotal):
    return (tax / subtotal).quantize(Decimal("0.00001")) if tax is not None and subtotal else None


def parse_walmart(f, sent, home):
    fmt = "%m/%d/%y %I:%M%p"
    start = local_time(f.after("Start time"), fmt)
    end = local_time(f.after("End time"), fmt)
    receipt_no = f.after(r"Store location")
    tc = next((line for line in f.lines if line.startswith("TC #")), None)
    started, ended = to_utc(start, end, sent, home)
    return Receipt("Walmart", tc or f"{receipt_no} {started.isoformat()}", receipt_no, started, ended,
                   f.number("Total energy billed"), f.number("Total includes all discounts, taxes and fees"),
                   _tax_rate(f.number("Tax", False), f.number("Subtotal", False)))


def parse_ionna(f, sent, home):
    fmt = "%b %d, %Y, %I:%M:%S %p"
    start = local_time(f.after("Start Time"), fmt)
    end = local_time(f.after("End Time"), fmt)
    started, ended = to_utc(start, end, sent, home)
    return Receipt("IONNA", f.after("Transaction ID"), f.after("Location"), started, ended,
                   f.number("Total Energy"), f.number("Total Cost"),
                   _tax_rate(f.number(r"Tax \(.*%\)|Tax", False), f.number("Sale Amount", False)),
                   f.after("Currency", False) or "USD")


# sender domain -> (subject, parser)
PARSERS = {
    "walmart.com": (r"charging session", parse_walmart),
    "ionna.com": (r"charging session receipt", parse_ionna),
}
# Receipts from other networks are listed in the log so a parser can be added.
LOOKS_LIKE_RECEIPT = r"charg\w*.*\b(receipt|summary|invoice)\b|\b(receipt|invoice)\b.*\bcharg"


def find_parser(sender, subject):
    domain = parseaddr(sender or "")[1].rpartition("@")[2].lower()
    for known, (pattern, parser) in PARSERS.items():
        if domain == known or domain.endswith("." + known):
            return parser if re.search(pattern, subject or "", re.I) else None
    return None


def parse_message(message, home):
    parser = find_parser(message["From"], message["Subject"])
    if not parser:
        raise ReceiptError(f"no parser for {message['Subject']!r} from {message['From']}")
    try:
        sent = parsedate_to_datetime(message["Date"])
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise ReceiptError("the email has no valid Date")
    receipt = parser(Fields(html_lines(message_html(message))), sent, home)
    if receipt.ended_at < receipt.started_at:
        raise ReceiptError("the session ends before it starts")
    return receipt
