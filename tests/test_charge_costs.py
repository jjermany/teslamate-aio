import json
import logging
import pathlib
import ssl
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.message import EmailMessage
from email.utils import format_datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import NOW, VIN

from chargecosts import cli, db, mailbox, prices, receipts, tesla, web
from chargecosts.config import Config
from chargecosts.engine import Engine

CENTRAL = ZoneInfo("America/Chicago")


# -- made-up receipts in the layout the networks use -------------------------

def rows(pairs):
    return "<html><head><style>x{}</style></head><body><table>" + "".join(
        f"<tr><td>{a}</td><td><b>{b}</b></td></tr>" for a, b in pairs) + "</table></body></html>"


def mail(sender, subject, html, sent, message_id="<1@example>"):
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"], m["Message-ID"] = sender, subject, format_datetime(sent), message_id
    m.set_content("see HTML")
    m.add_alternative(html, subtype="html")
    return m


def walmart(start, kwh="20.000", total="9.74", zone=CENTRAL, tc="1234", delay=30, **kw):
    a, b = start.astimezone(zone), (start + timedelta(minutes=22)).astimezone(zone)
    fmt = "%m/%d/%y %-I:%M%p"
    return mail("EV Charging at Walmart <help@walmart.com>", "Charging session summary", rows([
        ("TC #" + tc, ""), ("Store location", "Walmart #1, ANYTOWN, TX"),
        ("Total includes all discounts, taxes and fees", "$" + total),
        ("Start time", a.strftime(fmt)), ("End time", b.strftime(fmt)),
        ("Total energy delivered", kwh + "1 kWh"), ("Total energy billed", kwh + " kWh"),
        ("Price per kWh", "$0.45"), ("Subtotal", "$9.00"), ("Tax", "$0.74"),
    ]), start + timedelta(minutes=22, seconds=delay), **kw)


def ionna(start, zone=CENTRAL):
    fmt = "%b %-d, %Y, %-I:%M:%S %p"
    a, b = start.astimezone(zone), (start + timedelta(minutes=9)).astimezone(zone)
    return mail("IONNA <donotreply@ionna.com>", "Your charging session receipt", rows([
        ("Sale Amount", "3.90 USD"), ("Tax (8.25%)", "0.32 USD"), ("Total Cost", "4.22 USD"),
        ("Location", "Anytown, TX Rechargery"), ("Start Time", a.strftime(fmt)), ("End Time", b.strftime(fmt)),
        ("Total Energy", "10.0000 kWh"), ("Transaction ID", "abc-1"), ("Currency", "USD"),
    ]), start + timedelta(minutes=10))


class FakeImap:
    box, commands, validity, missing, selected = [], [], b"1", (), None

    def __init__(self, host, ssl_context=None, timeout=None):
        FakeImap.context = ssl_context

    def login(self, user, password):
        self.commands.append(("login", password))

    def select(self, folder, readonly=False):
        assert readonly
        if folder.strip('"') in self.missing:
            return "NO", [b"no such folder"]
        FakeImap.selected = folder.strip('"')
        return "OK", [b"1"]

    def logout(self):
        pass

    def response(self, code):
        return code, [self.validity]

    def uid(self, command, *args):
        self.commands.append((command, *args))
        if command == "SEARCH":
            return "OK", [" ".join(str(i) for i in range(len(self.box))).encode()]
        assert "PEEK" in args[1]
        raw = self.box[int(args[0])].as_bytes()
        if "HEADER" in args[1]:
            raw = raw.split(b"\n\n")[0] + b"\n\n"
        return "OK", [(b"x", raw), b")"]


@pytest.fixture
def imap(monkeypatch):
    monkeypatch.setenv("RECEIPT_IMAP_USER", "me@example.com")
    monkeypatch.setenv("RECEIPT_IMAP_PASSWORD", "abcd efgh")
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", FakeImap)
    FakeImap.box, FakeImap.commands, FakeImap.validity = [], [], b"1"
    FakeImap.missing, FakeImap.selected = (), None
    return FakeImap


def run(dry_run=False, engine=None):
    e = engine or Engine(Config(), dry_run)
    e.run()
    if not engine:
        e.close()


def feed(world, *stations):
    base = dict(network="Walmart", name="Walmart EV", lat=33.0301, lon=-96.5101, price_per_kwh=0.44,
                off_peak_price=None, per_minute=None, session_fee=None, time_of_day=[], free=False)
    world.web.routes["/feed/states/TX.json"] = {"stations": [{**base, **s} for s in stations or [{}]]}


# -- receipts ----------------------------------------------------------------

def test_parsers():
    start = datetime(2026, 12, 1, 1, 30, tzinfo=timezone.utc)
    r = receipts.parse_message(walmart(start), CENTRAL)
    assert (r.started_at, r.kwh, r.total, r.network) == (start, Decimal("20.000"), Decimal("9.74"), "Walmart")
    assert round(r.tax_rate, 4) == Decimal("0.0822")
    r = receipts.parse_message(ionna(start), CENTRAL)
    assert (r.started_at, r.kwh, r.total, r.external_id) == (start, 10, Decimal("4.22"), "abc-1")


def test_receipt_from_another_time_zone():
    start = datetime(2026, 7, 1, 18, 0, tzinfo=timezone.utc)
    for zone in ("America/Denver", "America/New_York", "America/Los_Angeles"):
        assert receipts.parse_message(ionna(start, ZoneInfo(zone)), CENTRAL).started_at == start


def test_late_receipt_keeps_both_readings_of_its_time_zone():
    """Sent 58 minutes after the end, or 2 minutes before it one zone to the west: the email cannot tell."""
    start, hour = datetime(2026, 12, 1, 1, 30, tzinfo=timezone.utc), timedelta(hours=1)
    r = receipts.parse_message(walmart(start, delay=58 * 60), CENTRAL)
    # as if sent at once comes first; then 58 minutes late (the truth) and 118 minutes late
    assert (r.started_at, r.other_starts) == (start + hour, [start, start - hour])
    r = receipts.parse_message(walmart(start, delay=70 * 60), CENTRAL)  # or 10 minutes, one zone to the west
    assert r.other_starts == [start]
    r = receipts.parse_message(ionna(start), CENTRAL)  # sent at once: the first reading is the plain one
    assert r.started_at == start and r.other_starts == [start - timedelta(hours=1)]


def test_sender_is_checked():
    assert not receipts.find_parser("Walmart <help@walmart.com.evil.example>", "Charging session summary")
    assert not receipts.find_parser("Walmart <help@walmart.com>", "Your order")


# -- the order of trust ------------------------------------------------------

def test_estimate_then_receipt_then_locked(world, imap):
    feed(world)
    sid = world.session(kwh=18)
    run()
    assert (world.cost(sid), world.source(sid)) == (7.92, "estimate")  # 18 * 0.44, tax unknown yet
    imap.box = [walmart(NOW - timedelta(hours=2, minutes=1))]
    run()
    assert (world.cost(sid), world.source(sid)) == (9.74, "receipt")
    run()
    assert world.cost(sid) == 9.74
    # the tax rate of that receipt is now used for the next estimate
    other = world.session(NOW - timedelta(minutes=50), kwh=10)
    run()
    assert world.cost(other) == round(4.4 * (1 + 0.74 / 9), 2)


def test_manual_cost_is_never_changed(world, imap):
    feed(world)
    sid = world.session(cost=1.23)
    imap.box = [walmart(NOW - timedelta(hours=2))]
    run()
    assert world.cost(sid) == 1.23
    # edited after we filled it in
    world.sql("UPDATE charging_processes SET cost = NULL")
    run()
    assert world.cost(sid) == 9.74
    world.sql("UPDATE charging_processes SET cost = 5")
    run()
    assert world.cost(sid) == 5


def test_edit_of_an_estimate_beats_a_later_receipt(world, imap):
    feed(world)
    sid = world.session()
    run()
    world.sql("UPDATE charging_processes SET cost = 5")
    imap.box = [walmart(NOW - timedelta(hours=2))]
    run()
    assert world.cost(sid) == 5


def test_geofence_price_counts_as_estimate(world, imap):
    g = world.sql("INSERT INTO geofences (name, cost_per_unit) VALUES ('W', 0.5) RETURNING id")[0][0]
    sid = world.session(kwh=18, cost=9.00, geofence=g)
    run()
    assert world.cost(sid) == 9
    imap.box = [walmart(NOW - timedelta(hours=2))]
    run()
    assert world.cost(sid) == 9.74


def test_receipt_before_teslamate_closes_the_session(world, imap):
    imap.box = [walmart(NOW - timedelta(hours=2))]
    run()
    sid = world.session()
    run()
    assert world.cost(sid) == 9.74


def test_doubtful_matches_are_left_alone(world, imap):
    start = NOW - timedelta(hours=2)
    imap.box = [walmart(start)]
    far, small = world.session(start - timedelta(minutes=30)), world.session(start, kwh=4)
    run()
    assert world.cost(far) is world.cost(small) is None
    a, b = world.session(start), world.session(start + timedelta(minutes=5))
    run()
    assert world.cost(a) is world.cost(b) is None
    assert "more than one" in world.sql("SELECT reason FROM charge_costs.bills")[0][0]


def test_dry_run_saves_nothing(world, imap):
    feed(world)
    sid = world.session()
    imap.box = [walmart(NOW - timedelta(hours=2))]
    run(dry_run=True)
    assert world.cost(sid) is None
    assert world.sql("SELECT count(*) FROM charge_costs.bills")[0][0] == 0
    run()
    assert world.cost(sid) == 9.74


def test_bad_and_unknown_mail(world, imap):
    broken = mail("x@ionna.com", "Your charging session receipt", "<p>new layout</p>", NOW, "<2@x>")
    other = mail("x@newnet.com", "Your charging receipt", "<p>hi</p>", NOW, "<3@x>")
    promo = mail("x@uber.com", "Save on charging", "<p>hi</p>", NOW, "<4@x>")
    imap.box = [broken, other, promo, walmart(NOW - timedelta(hours=2))]
    sid = world.session()
    run()
    assert world.cost(sid) == 9.74
    seen = dict(world.sql("SELECT message_key, result FROM charge_costs.mail_seen"))
    # mail from other senders may be private: it is kept under a hash of its Message-ID
    assert seen["<2@x>"].startswith("failed") and seen[receipts.hidden("<3@x>")] == "unsupported"
    assert "<3@x>" not in seen and "<4@x>" not in seen
    before = sum(1 for c in imap.commands if c[-1] == "(BODY.PEEK[])")
    run()
    assert sum(1 for c in imap.commands if c[-1] == "(BODY.PEEK[])") == before  # not downloaded again


def test_mailbox_failure_does_not_stop_estimates(world, imap, monkeypatch):
    monkeypatch.setattr(FakeImap, "login", lambda *a: (_ for _ in ()).throw(OSError("no")))
    feed(world)
    sid = world.session()
    run()
    assert world.cost(sid) == 7.92


class Raw:
    """An email as the server holds it, for mail that Python cannot write out again."""

    def __init__(self, data):
        self.data = data

    def as_bytes(self):
        return self.data


def test_unreadable_email_does_not_block_later_receipts(world, imap, monkeypatch):
    undecodable = Raw(b"From: EV Charging at Walmart <help@walmart.com>\nSubject: Charging session summary\n"
                      b"Date: " + format_datetime(NOW).encode() + b"\nMessage-ID: <bad@x>\nMIME-Version: 1.0\n"
                      b'Content-Type: text/html; charset="no-such-charset"\n\n<p>hi</p>\n')
    lost = walmart(NOW - timedelta(hours=6), tc="9", message_id="<lost@x>")
    imap.box = [undecodable, lost, walmart(NOW - timedelta(hours=2))]
    working = FakeImap.uid

    def uid(self, command, *args):
        if args == ("1", "(BODY.PEEK[])"):
            return "OK", [None]  # the server does not hand this one over
        return working(self, command, *args)
    monkeypatch.setattr(FakeImap, "uid", uid)
    sid = world.session()
    run()
    assert world.cost(sid) == 9.74  # the receipt after the two bad ones
    seen = dict(world.sql("SELECT message_key, result FROM charge_costs.mail_seen"))
    assert seen["<bad@x>"].startswith("failed: LookupError") and "<lost@x>" not in seen
    # recorded: not downloaded again; the one the server kept back is
    monkeypatch.setattr(FakeImap, "uid", working)
    late = world.session(NOW - timedelta(hours=6))
    imap.commands.clear()
    run()
    assert world.cost(late) == 9.74
    assert [c[1] for c in imap.commands if c[-1] == "(BODY.PEEK[])"] == ["1"]


# -- live prices -------------------------------------------------------------

def test_feed_time_windows(world):
    start = (NOW - timedelta(hours=2)).astimezone(CENTRAL)
    hour = lambda h: f"{(start.hour + h) % 24:02d}:00"
    feed(world, dict(price_per_kwh=0.50, time_of_day=[
        dict(start=hour(-3), end=hour(0), price_per_kwh=0.10), dict(start=hour(0), end=hour(2), price_per_kwh=0.30)]))
    sid = world.session(kwh=10)
    run()
    assert world.cost(sid) == 3.00


def test_price_record_without_a_price_is_no_price(world):
    day = lambda n: (NOW - timedelta(days=n)).astimezone(CENTRAL).date()
    feed(world, dict(station_ref="nrel:1"))
    world.web.routes[f"/feed/history/{day(50)}.json"] = {"nrel:1": [None, None, 0.10]}
    world.web.routes[f"/feed/history/{day(40)}.json"] = {"nrel:1": [0.40, None, None]}
    empty, later = (world.session(NOW - timedelta(days=n), kwh=10) for n in (50, 40))
    run()
    assert (world.cost(empty), world.cost(later)) == (None, 4.0)
    detail = world.sql("SELECT detail FROM charge_costs.costs WHERE charging_process_id = %s", empty)[0][0]
    assert f"no price was published for Walmart EV on {day(50)}" in detail
    with pytest.raises(prices.NoPrice):
        prices.Price("Walmart EV", "Walmart", "test").cost(Decimal(10), 20)


def test_one_bad_session_does_not_stop_the_others(world, monkeypatch):
    feed(world)
    bad, later = world.session(NOW - timedelta(hours=5)), world.session()
    lookup = prices.Prices.lookup
    monkeypatch.setattr(prices.Prices, "lookup",
                        lambda self, s, past=False: 1 / 0 if s["id"] == bad else lookup(self, s, past))
    run()
    assert (world.cost(bad), world.cost(later)) == (None, 7.92)
    detail = world.sql("SELECT detail FROM charge_costs.costs WHERE charging_process_id = %s", bad)[0][0]
    assert "ZeroDivisionError" in detail


def test_bad_tax_setting_is_reported_and_does_not_stop_the_pass(world, monkeypatch, caplog):
    monkeypatch.setenv("CHARGE_COSTS_TAX_PERCENT", "8.25%")
    feed(world)
    first, second = world.session(NOW - timedelta(hours=5), kwh=10), world.session(kwh=18)
    run()
    assert (world.cost(first), world.cost(second)) == (4.4, 7.92)  # no tax: there is no receipt either
    assert "CHARGE_COSTS_TAX_PERCENT must be a number such as 8.25, not '8.25%'" in caplog.text
    monkeypatch.setenv("CHARGE_COSTS_TAX_PERCENT", "8.25")
    third = world.session(NOW - timedelta(hours=8), kwh=10)
    run()
    assert world.cost(third) == 4.76


@pytest.mark.parametrize("clock,rate", [("23:30", 1), ("03:59", 1), ("04:00", 2), ("20:59", 2), ("21:00", 1)])
def test_window_wraps_midnight(clock, rate):
    w = [dict(a="21:00", b="04:00", r=1), dict(a="04:00", b="21:00", r=2)]
    assert prices.window_rate(w, datetime.strptime(clock, "%H:%M"), "a", "b", "r") == rate


def test_until_midnight():
    assert prices.window_rate([dict(a="21:00", b="24:00", r=1)], datetime(2026, 1, 1, 23, 59), "a", "b", "r") == 1


def test_no_estimate_when_unsure(world):
    feed(world, dict(network="EVgo", lat=33.0302), dict(), dict(network="Tesla", lat=33.03, lon=-96.51))
    shared = world.session()
    faraway = world.session(lat=34.0)
    supercharger = world.session(tesla=True)
    slow = world.session(dc=False)
    old = world.session(NOW - timedelta(days=10))
    run()
    assert [world.cost(s) for s in (shared, faraway, supercharger, slow, old)] == [None] * 5
    detail = world.sql("SELECT detail FROM charge_costs.costs WHERE charging_process_id = %s", shared)[0][0]
    assert "both at this location" in detail


def test_hourly_supercharger_price(world, monkeypatch):
    monkeypatch.setenv("DCFC_API_KEY", "dcfc_x")
    monkeypatch.setenv("CHARGE_COSTS_TAX_PERCENT", "8.25")
    start = (NOW - timedelta(hours=2)).astimezone(ZoneInfo("America/Denver"))
    a, b = f"{start.hour:02d}:00", f"{start.hour + 1:02d}:00"
    station = dict(id="9", name="Anytown Supercharger", network="Tesla", networkName="Tesla", lat=33.0302, lng=-96.51)
    world.web.routes["/dcfc/stations"] = {"data": [station], "pagination": {}}
    world.web.routes["/dcfc/stations/9"] = dict(station=station, timeZone="America/Denver", pricing=dict(
        unit="kWh", tracks=[dict(type="public", flatRate=0.6, schedule=[]),
                            dict(type="member", flatRate=0.4, schedule=[{"from": a, "to": b, "rate": 0.21}])]))
    sid = world.session(kwh=20, tesla=True)
    run()
    assert world.cost(sid) == 4.20
    assert world.web.calls[0]["auth"] == "Bearer dcfc_x"
    q = world.web.calls[0]["query"]
    assert float(q["south"]) < 33.03 < float(q["north"]) and float(q["west"]) < -96.51 < float(q["east"])


def test_old_missing_costs_are_filled_at_start(world, imap):
    """A restart fills in old sessions: receipt, that day's price, or nothing."""
    day = lambda n: (NOW - timedelta(days=n)).astimezone(CENTRAL).date()
    feed(world, dict(station_ref="nrel:1", price_per_kwh=0.99))
    world.web.routes[f"/feed/history/{day(40)}.json"] = {"nrel:1": [0.40, None, None]}
    world.web.routes[f"/feed/history/{day(61)}.json"] = {"nrel:1": [0.30, None, 0.10]}
    exact, closest, unknown, billed, manual = (
        world.session(NOW - timedelta(days=n), kwh=10, cost=c)
        for n, c in ((40, None), (60, None), (80, None), (200, None), (41, 3)))
    supercharger = world.session(NOW - timedelta(days=40, hours=5), tesla=True)
    world.sql("UPDATE charging_processes SET charge_energy_added = 19 WHERE id = %s", billed)
    imap.box = [walmart(NOW - timedelta(days=200))]
    e = Engine(Config())
    run(engine=e)
    assert [world.cost(s) for s in (exact, closest, unknown, billed, manual, supercharger)] == [
        round(4 * (1 + 0.74 / 9), 2), round(3 * (1 + 0.74 / 9), 2), None, 9.74, 3, None]
    since = [c[2].split()[1] for c in imap.commands if c[0] == "SEARCH"][0]
    assert datetime.strptime(since, "%d-%b-%Y").date() <= day(200)
    calls = len(world.web.calls)
    run(engine=e)
    assert len(world.web.calls) == calls  # does not keep asking
    e.close()


def test_missing_price_is_not_asked_every_few_minutes(world):
    world.session()
    e = Engine(Config())
    run(engine=e)
    n = len(world.web.calls)
    run(engine=e)
    assert n and len(world.web.calls) == n
    e.close()


# -- Tesla billing -----------------------------------------------------------

@pytest.fixture
def signed_in(world, monkeypatch):
    monkeypatch.setenv("TESLA_CLIENT_ID", "id")
    monkeypatch.setenv("TESLA_CLIENT_SECRET", "secret")
    db.Secrets(Config()).set("tesla_token", json.dumps(dict(access="old", refresh="r1", expires=0)))
    n = [1]

    def token(call):
        if call["form"].get("grant_type") == "refresh_token" and call["form"]["refresh_token"] != f"r{n[0]}":
            return 401, {"error": "token already used"}
        n[0] += 1
        return {"access_token": f"a{n[0]}", "refresh_token": f"r{n[0]}", "expires_in": 0}
    world.web.routes["/token"] = token
    return world


def bill(start, total=6.5, extra=(), sid=7):
    iso = lambda t: t.astimezone(timezone(timedelta(hours=-6))).isoformat()
    return dict(sessionId=sid, vin=VIN, siteLocationName="Anytown, TX", chargeStartDateTime=iso(start),
                chargeStopDateTime=iso(start + timedelta(minutes=20)), fees=[
                    dict(feeType="CHARGING", currencyCode="USD", pricingType="PAYMENT", uom="kwh", usageBase=20,
                         totalDue=total), *extra])


def test_tesla_bill_and_late_fee(signed_in):
    w, start = signed_in, NOW - timedelta(hours=2)
    path = "/api/1/dx/charging/history"
    w.web.routes[path] = {"data": [bill(start)], "totalResults": 1}
    sid = w.session(start, kwh=18.5, tesla=True)
    run()
    assert (w.cost(sid), w.source(sid)) == (6.5, "tesla")
    fee = dict(feeType="CONGESTION", currencyCode="USD", pricingType="PAYMENT", uom="min", totalDue=4)
    w.web.routes[path] = {"response": {"data": [bill(start, extra=[fee])]}}
    run()
    assert w.cost(sid) == 10.5
    # the rotating refresh token survived, encrypted, including in a dry run
    run(dry_run=True)
    run()
    assert "refresh" not in w.sql("SELECT value FROM charge_costs.secrets")[0][0]
    assert {c["query"]["vin"] for c in w.web.calls if c["path"] == path} == {VIN}


def test_tesla_is_asked_sparingly(signed_in):
    w = signed_in
    path = "/api/1/dx/charging/history"
    w.web.routes[path] = {"data": []}
    w.session()
    e = Engine(Config())
    for _ in range(3):
        run(engine=e)
    assert sum(c["path"] == path for c in w.web.calls) == 0  # no Supercharger session is waiting
    w.session(tesla=True)
    for _ in range(3):
        run(engine=e)
    assert sum(c["path"] == path for c in w.web.calls) == 1
    e.last_tesla -= 3700
    run(engine=e)
    assert sum(c["path"] == path for c in w.web.calls) == 1  # the database remembers the last search too
    w.sql("UPDATE charge_costs.searches SET searched_at = searched_at - interval '61 minutes'")
    run(engine=e)
    assert sum(c["path"] == path for c in w.web.calls) == 2  # still waiting an hour later
    e.close()


def test_history_paging(signed_in):
    w, start = signed_in, NOW - timedelta(days=5)
    all_rows = [bill(start - timedelta(hours=i), sid=i) for i in range(30)]
    w.web.routes["/api/1/dx/charging/history"] = lambda c: {
        "data": all_rows[(int(c["query"]["pageNo"]) - 1) * 25:][:25]}
    t = tesla.Tesla(Config(), db.Secrets(Config()))
    assert len(t.history(VIN, NOW - timedelta(days=30))) == 30


def test_free_session():
    row = bill(NOW, extra=[])
    row["fees"][0].update(pricingType="NO_CHARGE", totalDue=0)
    assert tesla.to_bill(row, VIN)["total"] == 0


def test_tesla_problem_does_not_stop_the_rest(signed_in):
    feed(signed_in)
    sid = signed_in.session()
    run()  # history route is missing: HTTP 404
    assert signed_in.cost(sid) == 7.92


# -- only bills that are still needed are looked for --------------------------

HISTORY = "/api/1/dx/charging/history"
imap_day = lambda t: f"{t.day}-{mailbox.MONTHS[t.month - 1]}-{t.year}"
searched_from = lambda imap: {c[2].split()[1] for c in imap.commands if c[0] == "SEARCH"}
mail_from = lambda start: imap_day(start - timedelta(days=1))  # where the search for a session starts


def test_nothing_needs_a_bill_no_mailbox_or_tesla_request(signed_in, imap):
    w = signed_in
    w.web.routes[HISTORY] = {"data": []}
    w.session(cost=4)  # typed in by hand
    w.session(NOW - timedelta(hours=9), cost=4, tesla=True)
    w.session(NOW - timedelta(hours=12), dc=False)  # not a fast charge
    w.session(NOW - timedelta(hours=15), dc=False, tesla=True)
    run()
    assert imap.commands == [] and w.web.calls == []
    # a matched bill ends the search as well
    billed = w.session(NOW - timedelta(days=2))
    imap.box = [walmart(NOW - timedelta(days=2))]
    run()
    assert w.cost(billed) == 9.74
    imap.commands.clear()
    run()
    assert imap.commands == [] and w.web.calls == []
    assert cli.main(["run"]) == 0  # also when it is started by hand
    assert imap.commands == [] and w.web.calls == []


def test_estimated_and_geofence_costs_still_need_a_bill(world, imap):
    feed(world)
    g = world.sql("INSERT INTO geofences (name, cost_per_unit) VALUES ('W', 0.5) RETURNING id")[0][0]
    estimated = world.session()
    run()
    assert world.source(estimated) == "estimate"
    world.session(NOW - timedelta(days=9), kwh=18, cost=9.00, geofence=g)
    world.session(NOW - timedelta(days=20), cost=4)  # typed in by hand: not this one
    imap.commands.clear()
    run()
    assert searched_from(imap) == {mail_from(NOW - timedelta(hours=2)), mail_from(NOW - timedelta(days=9))}


def test_mailbox_is_searched_only_around_sessions(world, imap):
    for days in (30, 29, 10):
        world.session(NOW - timedelta(days=days))
    world.session(NOW - timedelta(days=20), tesla=True)  # Superchargers send no receipt
    world.session(NOW - timedelta(days=50), cost=4)  # typed in by hand
    run()
    last = lambda start: imap_day(start + timedelta(minutes=22) + timedelta(days=3 + 1))  # BEFORE leaves its day out
    spans = list(dict.fromkeys(" ".join(c[2].split()[:4]) for c in imap.commands if c[0] == "SEARCH"))
    assert spans == [
        # 1 day before to 3 days after; the two that overlap are one search
        f"SINCE {mail_from(NOW - timedelta(days=30))} BEFORE {last(NOW - timedelta(days=29))}",
        f"SINCE {mail_from(NOW - timedelta(days=10))} BEFORE {last(NOW - timedelta(days=10))}"]


def test_merge_days():
    from datetime import date
    from chargecosts.engine import merge_days
    d = lambda n: date(2026, 3, n)
    assert merge_days([(d(10), d(14)), (d(1), d(5)), (d(3), d(7)), (d(8), d(9)), (d(20), d(24))]) == [
        (d(1), d(14)), (d(20), d(24))]


def test_emails_dealt_with_are_not_downloaded_again(world, imap):
    promo = mail("x@uber.com", "Save on charging", "<p>hi</p>", NOW, "<4@x>")
    imap.box = [promo, walmart(NOW - timedelta(hours=2))]
    sid = world.session()
    world.session(NOW - timedelta(hours=7))  # still needs a receipt, so the mailbox is read again
    run()
    assert world.cost(sid) == 9.74
    assert sum(c[0] == "FETCH" for c in imap.commands) == 4  # two headers, two emails
    imap.commands.clear()
    run()
    assert searched_from(imap) and not [c for c in imap.commands if c[0] == "FETCH"]
    # the server numbers its mail anew: every email is looked at again, none is read twice
    imap.validity = b"2"
    run()
    assert [c[-1] for c in imap.commands if c[0] == "FETCH"] == [
        "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)])"] * 2
    assert world.sql("SELECT count(*) FROM charge_costs.bills")[0][0] == 1


def test_back_off_is_remembered_across_restarts(world, imap):
    new, week, old = (NOW - timedelta(hours=2), NOW - timedelta(days=8), NOW - timedelta(days=40))
    for start in (new, week, old):
        world.session(start)

    def restart_and_run():
        imap.commands.clear()
        run()  # a new engine, as after a restart
        return searched_from(imap)
    a_day_passes = lambda: world.sql("UPDATE charge_costs.searches SET searched_at = searched_at - interval '25 hours'")
    # first enabled: every session is searched for once, also the old one
    assert restart_and_run() == {mail_from(new), mail_from(week), mail_from(old)}
    # the first 24 hours after a session: every pass
    assert restart_and_run() == {mail_from(new)}
    # up to 14 days: once a day. Older: not again.
    a_day_passes()
    assert restart_and_run() == {mail_from(new), mail_from(week)}
    assert restart_and_run() == {mail_from(new)}
    # after 14 days it stops, and the mailbox is not opened
    world.sql("UPDATE charging_processes SET start_date = start_date - interval '15 days', "
              "end_date = end_date - interval '15 days'")
    a_day_passes()
    assert restart_and_run() == set() and imap.commands == []


def test_failed_search_does_not_count(world, imap, monkeypatch):
    world.session(NOW - timedelta(days=40))
    with monkeypatch.context() as m:
        m.setattr(FakeImap, "login", lambda *a: (_ for _ in ()).throw(OSError("no")))
        run()
    assert world.sql("SELECT count(*) FROM charge_costs.searches")[0][0] == 0
    run()
    assert searched_from(imap) == {mail_from(NOW - timedelta(days=40))}
    assert world.sql("SELECT count(*) FROM charge_costs.searches")[0][0] == 1


def test_incomplete_mailbox_search_is_repeated(world, imap, monkeypatch):
    """It only counts when every SEARCH was answered and every header and email was fetched."""
    old = world.session(NOW - timedelta(days=40))  # past the back-off: searched for once
    imap.box = [walmart(NOW - timedelta(days=40))]
    working = FakeImap.uid
    refused = lambda self, command, *args: ("NO", [b"busy"])
    nothing = lambda self, command, *args: ("OK", [None])
    for fails, answer in (
            (lambda command, args: command == "SEARCH" and "ionna" in args[1], refused),
            (lambda command, args: command == "SEARCH", refused),
            (lambda command, args: command == "FETCH" and "HEADER" in args[1], nothing),
            (lambda command, args: command == "FETCH" and "HEADER" in args[1], refused),
            (lambda command, args: args[-1] == "(BODY.PEEK[])", nothing)):
        with monkeypatch.context() as m:
            m.setattr(FakeImap, "uid", lambda self, command, *args: (
                answer if fails(command, args) else working)(self, command, *args))
            world.sql("UPDATE charging_processes SET cost = NULL")
            world.sql("DELETE FROM charge_costs.bills")
            world.sql("DELETE FROM charge_costs.mail_seen")
            world.sql("DELETE FROM charge_costs.mail_uids")
            run()
        assert world.sql("SELECT count(*) FROM charge_costs.searches")[0][0] == 0
    imap.commands.clear()
    run()  # so it is searched for again, on the next pass
    assert world.cost(old) == 9.74 and searched_from(imap) == {mail_from(NOW - timedelta(days=40))}
    assert world.sql("SELECT count(*) FROM charge_costs.searches")[0][0] == 1


def test_mail_server_certificate_is_verified(world, imap):
    world.session()
    run()
    assert imap.context.verify_mode == ssl.CERT_REQUIRED and imap.context.check_hostname
    # and the image has the certificate authorities to verify it against
    assert pathlib.Path("/etc/ssl/certs/ca-certificates.crt").stat().st_size > 100000


# -- receipts from any network ---------------------------------------------------

def voltco(start, kwh="18.5", total="8.20", when=None, sender="VoltCo <receipts@voltco.example>",
           subject="Your charging receipt", message_id="<v1@voltco.example>"):
    """A made-up network's receipt, as plain text. `when`: the line that says when the session was."""
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = sender, subject, message_id
    m["Date"] = format_datetime(start + timedelta(minutes=23))
    m.set_content(f"Thanks for charging with us.\n\n{when or 'Started: ' + start.isoformat()}\n"
                  f"Energy: {kwh} kWh\nAmount paid: ${total}\n")
    return m


def on_the_day(start):
    local = start.astimezone(CENTRAL)
    return f"Session date: {local:%B} {local.day}, {local.year}"


def offer(world, message):
    """Hands the add-on one receipt, as charge-costs import-receipt does, and says what became of it."""
    e = Engine(Config())
    e.add_receipt(message)
    e.commit()
    run(engine=e)
    e.close()
    return world.sql("SELECT status, reason FROM charge_costs.bills ORDER BY id DESC LIMIT 1")[0]


def test_receipt_from_any_network(world, imap, capsys):
    sid = world.session()
    imap.box = [voltco(NOW - timedelta(hours=2))]
    run()
    assert (world.cost(sid), world.source(sid)) == (8.2, "receipt (general)")
    assert any('BODY "kWh"' in c[2] for c in imap.commands if c[0] == "SEARCH")
    assert not [c for c in imap.commands if c[0] not in ("login", "SEARCH", "FETCH")]  # nothing is changed
    # the label and the sender's domain, in status and in the dashboard
    assert cli.main(["status"]) == 0
    assert "8.20  receipt (general) voltco.example" in capsys.readouterr().out
    from conftest import HERE
    panel = json.loads((HERE.parent / "rootfs/charge-costs/dashboards/charge-cost-sources.json").read_text())["panels"][0]
    shown = world.sql(panel["targets"][0]["rawSql"].replace("$__timeFilter(cp.start_date)", "true"))
    assert shown[0][-2:] == ("receipt (general)", "voltco.example")


def test_private_mail_leaves_no_trace(world, imap, caplog):
    caplog.set_level(logging.INFO)
    sid = world.session()
    imap.box = [
        mail("A Friend <friend@family.example>", "Dinner on Friday?", "<p>Our solar made 12 kWh today!</p>", NOW,
             "<1@family.example>"),
        mail("Anytown Power <billing@anytownpower.example>", "Your electricity bill is ready", rows([
            ("Billing period", "Nov 1 - Nov 30, 2026"), ("Date", "Dec 1, 2026"), ("Energy used", "642 kWh"),
            ("Total", "$91.33"), ("Amount due", "$91.33")]), NOW, "<2@anytownpower.example>"),
        voltco(NOW - timedelta(hours=2), subject="Your refund for a charging session", message_id="<3@voltco.example>"),
        mail("VoltCo <receipts@voltco.example>", "Your November charging statement", rows([
            ("Statement date", "Dec 1, 2026"), ("Number of sessions", "6"), ("Energy", "120 kWh"),
            ("Total", "$48.10")]), NOW, "<4@voltco.example>"),
        mail("NewNet <hello@newnet.example>", "Your charging receipt", "<p>See the app for details.</p>", NOW,
             "<5@newnet.example>"),
    ]
    run()
    assert world.cost(sid) is None and world.sql("SELECT count(*) FROM charge_costs.bills")[0][0] == 0
    seen = dict(world.sql("SELECT message_key, result FROM charge_costs.mail_seen"))
    assert all(key.startswith("sha256:") for key in seen)
    assert sorted(seen.values()) == ["ignored"] * 4 + ["unsupported"]
    kept = "".join(str(world.sql(f"SELECT * FROM charge_costs.{table}"))
                   for table in ("mail_seen", "mail_uids", "bills", "costs", "searches"))
    for word in ("Dinner", "Friend", "family.example", "solar", "Anytown", "anytownpower", "electricity", "refund",
                 "November", "statement", "voltco", "NewNet", "newnet", "See the app"):
        assert word.lower() not in (kept + caplog.text).lower(), word
    # only what looks like a charging receipt is mentioned, and then only the field that is missing
    assert "an email that looks like a charging receipt was not used: no total, no energy in kWh, " \
           "no start time or date found" in caplog.text


def test_general_receipt_is_only_for_a_session_whose_cost_is_open(world, imap):
    start = NOW - timedelta(hours=2)
    supercharger, by_hand = world.session(start, tesla=True), world.session(start, cost=1.23)
    assert offer(world, voltco(start)) == ("pending", "no TeslaMate session at that time")
    assert (world.cost(supercharger), world.cost(by_hand)) == (None, 1.23)
    other = world.session(start + timedelta(minutes=4))
    run()
    assert (world.cost(supercharger), world.cost(by_hand), world.cost(other)) == (None, 1.23, 8.2)


def test_general_receipt_needs_exactly_one_session_that_fits(world, imap):
    start = NOW - timedelta(hours=2)
    a, b = world.session(start), world.session(start + timedelta(minutes=5))
    assert offer(world, voltco(start)) == ("pending", "more than one session fits")
    world.sql("UPDATE charging_processes SET charge_energy_added = 40")
    run()
    assert world.sql("SELECT reason FROM charge_costs.bills")[0][0] == \
        "a session started at that time, but its energy does not fit"
    assert world.cost(a) is world.cost(b) is None
    world.sql("UPDATE charging_processes SET charge_energy_added = 18 WHERE id = %s", b)
    run()
    assert (world.cost(a), world.cost(b)) == (None, 8.2)


def test_receipt_with_only_a_date_needs_exactly_one_session_that_day(world, imap):
    start = NOW - timedelta(hours=2)
    local = start.astimezone(CENTRAL)
    a, b = world.session(start), world.session(local.replace(hour=(local.hour + 12) % 24))
    day_before = world.session(start - timedelta(days=1))
    assert offer(world, voltco(start, when=on_the_day(start))) == ("pending", "more than one session fits")
    world.sql("UPDATE charging_processes SET charge_energy_added = 40 WHERE id = %s", a)
    run()
    assert [world.cost(s) for s in (a, b, day_before)] == [None, 8.2, None]


def test_receipt_with_only_a_date_and_no_session_that_day(world, imap):
    start = NOW - timedelta(hours=2)
    sid = world.session(start - timedelta(days=2))
    assert offer(world, voltco(start, when=on_the_day(start))) == ("pending", "no TeslaMate session on that day")
    assert world.cost(sid) is None


def test_general_receipt_is_never_for_charging_at_home(world, imap):
    start = NOW - timedelta(hours=2)
    home = world.session(start, dc=False)  # not a fast charge
    assert offer(world, voltco(start)) == ("pending", "no TeslaMate session at that time")
    assert offer(world, voltco(start, when=on_the_day(start), message_id="<v2@voltco.example>", total="8.30")) == (
        "pending", "no TeslaMate session on that day")
    assert world.cost(home) is None


def test_receipt_with_only_a_date_waits_for_a_session_that_is_still_charging(world, imap):
    start = NOW - timedelta(hours=2)
    ended, charging = world.session(start), world.session(start)
    world.sql("UPDATE charging_processes SET end_date = NULL WHERE id = %s", charging)
    assert offer(world, voltco(start, when=on_the_day(start))) == (
        "pending", "a fast charge on that day has not ended yet")
    assert world.cost(ended) is None
    world.sql("UPDATE charging_processes SET end_date = start_date + interval '22 minutes', charge_energy_added = 40 "
              "WHERE id = %s", charging)
    run()
    assert (world.cost(ended), world.cost(charging)) == (8.2, None)


def test_receipt_with_only_a_date_does_not_wait_for_other_charging(world, imap):
    start = NOW - timedelta(hours=2)
    ended = world.session(start)
    for other in (world.session(start, dc=False), world.session(start, tesla=True)):  # at home, at a Supercharger
        world.sql("UPDATE charging_processes SET end_date = NULL WHERE id = %s", other)
    assert offer(world, voltco(start, when=on_the_day(start)))[0] == "matched"
    assert world.cost(ended) == 8.2


def test_emails_from_tesla_are_not_read(world, imap):
    sid = world.session()
    imap.box = [voltco(NOW - timedelta(hours=2), sender="Tesla <no-reply@tesla.com>")]
    run()
    assert world.cost(sid) is None and not [c for c in imap.commands if c[-1] == "(BODY.PEEK[])"]
    assert world.sql("SELECT count(*) FROM charge_costs.mail_seen")[0][0] == 0


def test_failed_emails_are_read_once_more_when_the_parsers_change(world, imap, monkeypatch):
    broken = mail("x@ionna.com", "Your charging session receipt", "<p>new layout</p>", NOW, "<2@x>")
    other = mail("NewNet <hello@newnet.example>", "Your charging receipt", "<p>See the app.</p>", NOW, "<3@x>")
    private = mail("A Friend <friend@family.example>", "Dinner?", "<p>12 kWh of solar</p>", NOW, "<4@x>")
    imap.box = [broken, other, private]
    world.session()  # it keeps needing a receipt, so the mailbox is read on every run
    downloads = lambda: [c[1] for c in imap.commands if c[-1] == "(BODY.PEEK[])"]
    run()
    assert downloads() == ["0", "1", "2"]
    run()
    assert downloads() == ["0", "1", "2"]
    monkeypatch.setattr(receipts, "PARSER_VERSION", receipts.PARSER_VERSION + 1)
    run()
    assert downloads() == ["0", "1", "2", "0", "1"]  # the failed and the unsupported one; not the private one
    run()
    assert downloads() == ["0", "1", "2", "0", "1"]  # once
    assert sorted(v for _, v in world.sql("SELECT message_key, parser FROM charge_costs.mail_seen")) == [
        receipts.PARSER_VERSION - 1, receipts.PARSER_VERSION, receipts.PARSER_VERSION]


def test_run_by_hand_ignores_the_back_off(world, imap):
    old = world.session(NOW - timedelta(days=40))
    run()  # searched for once; nothing there yet
    imap.box = [walmart(NOW - timedelta(days=40))]
    imap.commands.clear()
    run()
    assert world.cost(old) is None and imap.commands == []
    assert cli.main(["run", "--dry-run"]) == 0
    assert world.cost(old) is None and searched_from(imap)
    assert cli.main(["run"]) == 0
    assert world.cost(old) == 9.74


def test_bill_for_a_hand_typed_cost_is_kept_aside(world, imap):
    """Such a session is not searched for. A bill that turns up anyway does not replace the cost."""
    sid = world.session(cost=1.23)
    e = Engine(Config())
    e.add_receipt(walmart(NOW - timedelta(hours=2)))
    e.commit()
    run(engine=e)
    e.close()
    assert world.cost(sid) == 1.23 and imap.commands == []
    assert world.sql("SELECT status FROM charge_costs.bills")[0][0] == "kept_manual"


def test_tesla_is_asked_only_for_cars_and_days_that_need_it(signed_in):
    w, other = signed_in, "5YJ3E1EA0LF000002"
    w.web.routes[HISTORY] = {"data": []}
    w.session(NOW - timedelta(days=5), tesla=True)
    w.session(NOW - timedelta(days=2), tesla=True)
    w.session(NOW - timedelta(days=30), tesla=True, cost=3)  # typed in by hand
    w.session(NOW - timedelta(days=9), vin=other)  # not at a Supercharger
    w.session(NOW - timedelta(days=9, hours=3), tesla=True, cost=3, vin=other)
    run()
    asked = [(c["query"]["vin"], c["query"]["startTime"]) for c in w.web.calls if c["path"] == HISTORY]
    # one car, from a day before its oldest session that needs a bill
    assert asked == [(VIN, (NOW - timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ"))]


def test_tesla_back_off_is_remembered_across_restarts(signed_in):
    w = signed_in
    w.web.routes[HISTORY] = {"data": []}
    w.session(NOW - timedelta(days=3), tesla=True)
    asked = lambda: sum(c["path"] == HISTORY for c in w.web.calls)
    run()
    run()  # restarted: not asked again the same day
    assert asked() == 1
    w.sql("UPDATE charge_costs.searches SET searched_at = searched_at - interval '25 hours'")
    run()
    assert asked() == 2
    w.sql("UPDATE charging_processes SET start_date = start_date - interval '15 days', "
          "end_date = end_date - interval '15 days'")
    w.sql("UPDATE charge_costs.searches SET searched_at = searched_at - interval '25 hours'")
    run()
    assert asked() == 2  # after 14 days it stops
    assert cli.main(["run"]) == 0
    assert asked() == 3  # unless it is started by hand


def test_tesla_is_asked_again_soon_after_a_charge(signed_in):
    """Tesla's bill can be minutes late: in the hour after a charge it is asked for every 10 minutes."""
    w, start = signed_in, NOW - timedelta(minutes=25)  # ended 3 minutes ago
    w.web.routes[HISTORY] = {"data": []}
    sid = w.session(start, kwh=18.5, tesla=True)
    asked = lambda: sum(c["path"] == HISTORY for c in w.web.calls)
    e = Engine(Config())
    for _ in range(3):
        run(engine=e)
    assert asked() == 1  # not on every pass
    e.last_tesla -= 660
    run(engine=e)
    assert asked() == 1  # the database remembers the last search too
    w.sql("UPDATE charge_costs.searches SET searched_at = searched_at - interval '11 minutes'")
    w.web.routes[HISTORY] = {"data": [bill(start)]}
    run(engine=e)
    assert (w.cost(sid), asked()) == (6.5, 2)  # not an hour later
    e.close()


def test_late_fees_are_checked_daily_for_a_week(signed_in):
    w, start = signed_in, NOW - timedelta(hours=2)
    w.web.routes[HISTORY] = {"data": [bill(start)]}
    sid = w.session(start, kwh=18.5, tesla=True)
    asked = lambda: sum(c["path"] == HISTORY for c in w.web.calls)
    e = Engine(Config())
    run(engine=e)
    assert (w.cost(sid), asked()) == (6.5, 1)
    fee = dict(feeType="CONGESTION", currencyCode="USD", pricingType="PAYMENT", uom="min", totalDue=4)
    w.web.routes[HISTORY] = {"data": [bill(start, extra=[fee])]}
    e.last_tesla -= 3700
    run(engine=e)
    assert (w.cost(sid), asked()) == (6.5, 1)  # it has its bill: not every hour
    e.last_tesla -= 3700
    e.last_late_fees -= 86400
    run(engine=e)
    assert (w.cost(sid), asked()) == (10.5, 2)  # a day later
    w.sql("UPDATE charging_processes SET start_date = start_date - interval '8 days', "
          "end_date = end_date - interval '8 days'")
    e.last_tesla -= 3700
    e.last_late_fees -= 86400
    run(engine=e)
    assert asked() == 2  # after a week it stops
    e.close()


def test_tesla_failure_is_tried_again_and_does_not_stop_the_rest(signed_in):
    w = signed_in
    feed(w)
    w.session(NOW - timedelta(hours=5), tesla=True)
    sid = w.session()
    run()  # the history route is missing: HTTP 404
    assert w.cost(sid) == 7.92
    assert w.sql("SELECT count(*) FROM charge_costs.searches WHERE service = 'tesla'")[0][0] == 0


def test_lasting_error_keeps_the_retry_limits(signed_in, imap, monkeypatch):
    """serve() tries again every 15 seconds; Tesla, the mailbox and prices are not asked each time."""
    w, path = signed_in, HISTORY
    monkeypatch.setenv("CHARGE_COSTS_ENABLED", "true")
    w.web.routes[path] = {"data": []}
    w.session(tesla=True)  # waits for Tesla's bill
    w.session(NOW - timedelta(hours=5))  # no price is published for it
    estimate = Engine.estimate

    def fails_at_the_end(self):
        estimate(self)
        raise RuntimeError("a problem that stays")
    monkeypatch.setattr(Engine, "estimate", fails_at_the_end)

    class Stop(BaseException):
        pass
    pauses = []

    def pause(seconds):
        pauses.append(seconds)
        if len(pauses) == 5:
            raise Stop
    monkeypatch.setattr(cli.time, "sleep", pause)
    with pytest.raises(Stop):
        cli.serve(Config())
    assert pauses == [15] * 5  # five failed passes
    assert sum(c["path"] == path for c in w.web.calls) == 1
    assert sum(c[0] == "login" for c in imap.commands) == 1
    assert sum(c["path"].startswith("/feed/") for c in w.web.calls) == 1


# -- commands ----------------------------------------------------------------

# -- the six findings of the last review --------------------------------------

def test_receipt_waits_for_a_session_that_is_still_charging(world, imap):
    start = NOW - timedelta(hours=2)
    ended, charging = world.session(start), world.session(start + timedelta(minutes=4))
    world.sql("UPDATE charging_processes SET end_date = NULL WHERE id = %s", charging)
    assert offer(world, walmart(start)) == ("pending", "a session that started at that time has not ended yet")
    assert world.cost(ended) is None
    world.sql("UPDATE charging_processes SET end_date = start_date + interval '22 minutes', charge_energy_added = 40 "
              "WHERE id = %s", charging)
    run()
    assert (world.cost(ended), world.cost(charging)) == (9.74, None)


def test_general_receipt_with_a_time_waits_only_for_a_fast_charge(world, imap):
    start = NOW - timedelta(hours=2)
    ended, at_home = world.session(start), world.session(start, dc=False)
    world.sql("UPDATE charging_processes SET end_date = NULL WHERE id = %s", at_home)
    assert offer(world, voltco(start))[0] == "matched"
    assert world.cost(ended) == 8.2
    later = start + timedelta(hours=1)
    ended, charging = world.session(later), world.session(later)
    world.sql("UPDATE charging_processes SET end_date = NULL WHERE id = %s", charging)
    assert offer(world, voltco(later, message_id="<v2@voltco.example>")) == (
        "pending", "a session that started at that time has not ended yet")
    assert world.cost(ended) is None


def test_receipt_does_not_wait_for_a_session_left_open_for_days(world, imap):
    start = NOW - timedelta(days=5)
    ended, stuck = world.session(start), world.session(start)
    world.sql("UPDATE charging_processes SET end_date = NULL WHERE id = %s", stuck)
    assert offer(world, walmart(start))[0] == "matched"
    assert world.cost(ended) == 9.74


def test_receipt_an_hour_late_still_finds_its_session(world, imap):
    start = (NOW - timedelta(hours=5)).replace(second=0)
    sid = world.session(start)
    assert offer(world, walmart(start, delay=58 * 60))[0] == "matched"
    assert world.cost(sid) == 9.74
    # also when no session started at either reading yet: it is found later
    start2 = start - timedelta(hours=7)
    assert offer(world, walmart(start2, delay=70 * 60, tc="5678"))[0] == "pending"
    sid2 = world.session(start2)
    run()
    assert world.cost(sid2) == 9.74
    # the bill now carries the start that was right
    assert world.sql("SELECT started_at, other_starts FROM charge_costs.bills ORDER BY id") == [
        (start, None), (start2, None)]


def test_session_at_the_time_as_printed_comes_first(world, imap):
    """The other reading of the time zone is only tried when no session started at the first."""
    start = (NOW - timedelta(hours=5)).replace(second=0)
    right, hour_before = world.session(start), world.session(start - timedelta(hours=1))
    assert offer(world, walmart(start))[0] == "matched"
    assert (world.cost(right), world.cost(hour_before)) == (9.74, None)
    # a second receipt for that time: its session has a bill, and the one an hour away is not taken instead
    assert offer(world, walmart(start, tc="5678")) == ("pending", "no TeslaMate session at that time")
    assert world.cost(hour_before) is None
    # nor when the session at the printed time does not fit by its energy
    start = start - timedelta(hours=6)
    small, hour_before = world.session(start, kwh=4), world.session(start - timedelta(hours=1))
    assert offer(world, walmart(start, tc="9012")) == (
        "pending", "a session started at that time, but its energy does not fit")
    assert world.cost(small) is world.cost(hour_before) is None


def test_old_estimate_includes_the_session_fee(world):
    day = (NOW - timedelta(days=40)).astimezone(CENTRAL).date()
    feed(world, dict(station_ref="nrel:1", session_fee=1.5))
    world.web.routes[f"/feed/history/{day}.json"] = {"nrel:1": [0.40, None, None]}
    sid = world.session(NOW - timedelta(days=40), kwh=10)
    run()
    assert world.cost(sid) == 5.5  # 10 * 0.40 + 1.50


def test_dashboard_works_while_the_add_on_is_off(world, monkeypatch):
    monkeypatch.delenv("CHARGE_COSTS_ENABLED", raising=False)
    world.sql("DROP SCHEMA charge_costs CASCADE")
    assert cli.main(["serve"]) == 0
    test_dashboard_queries(world)


def test_bill_of_a_session_that_teslamate_opened_again(world, imap):
    sid = world.session()
    assert offer(world, walmart(NOW - timedelta(hours=2)))[0] == "matched"
    world.sql("UPDATE charging_processes SET cost = NULL, end_date = NULL WHERE id = %s", sid)
    run()  # must not fail
    assert world.cost(sid) is None
    world.sql("UPDATE charging_processes SET end_date = start_date + interval '22 minutes' WHERE id = %s", sid)
    run()
    assert world.cost(sid) == 9.74


def test_import_does_not_run_beside_a_pass(world, tmp_path, capsys, monkeypatch):
    from chargecosts.engine import LOCK
    sid = world.session()
    path = tmp_path / "r.eml"
    path.write_bytes(walmart(NOW - timedelta(hours=2)).as_bytes())
    monkeypatch.setattr(cli, "IMPORT_WAIT", 0)
    world.sql("SELECT pg_advisory_lock(%s)", LOCK)  # a pass is running
    assert cli.main(["import-receipt", str(path)]) == 1
    assert "another run is in progress" in capsys.readouterr().err
    assert world.cost(sid) is None and world.sql("SELECT count(*) FROM charge_costs.bills")[0][0] == 0
    world.sql("SELECT pg_advisory_unlock(%s)", LOCK)
    assert cli.main(["import-receipt", str(path)]) == 0
    assert world.cost(sid) == 9.74
    run()  # and the lock was given back


def test_commands(world, imap, tmp_path, capsys, monkeypatch):
    sid = world.session()
    path = tmp_path / "r.eml"
    path.write_bytes(walmart(NOW - timedelta(hours=2)).as_bytes())
    assert cli.main(["import-receipt", str(path)]) == 0
    assert world.cost(sid) == 9.74
    assert cli.main(["import-receipt", str(path)]) == 0
    imap.box = [walmart(NOW)]
    assert cli.main(["status"]) == cli.main(["mail-test"]) == cli.main(["run", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "9.74  receipt" in out and "1 receipt(s)" in out and "folder [Gmail]/All Mail." in out
    assert cli.main(["tesla-key", "https://car.example.com/"]) == 0
    first = capsys.readouterr().out
    assert "car.example.com {" in first and "BEGIN PUBLIC KEY" in first and "PRIVATE" not in first
    assert "WARNING: this example answers 404 for every other page on car.example.com" in first
    cli.main(["tesla-key", "car.example.com"])
    assert capsys.readouterr().out == first  # same key again


def test_login(world, monkeypatch, capsys):
    monkeypatch.setenv("TESLA_CLIENT_ID", "id")
    monkeypatch.setenv("TESLA_CLIENT_SECRET", "secret")
    world.web.routes["/token"] = {"access_token": "a", "refresh_token": "r", "expires_in": 100}
    monkeypatch.setattr(tesla.pysecrets, "token_urlsafe", lambda n: "STATE")
    monkeypatch.setattr("builtins.input", lambda _: "https://car.example.com/callback?code=C&state=other")
    assert cli.main(["tesla-login"]) == 1
    monkeypatch.setattr("builtins.input", lambda _: "https://car.example.com/callback?code=C&state=STATE")
    assert cli.main(["tesla-login"]) == 0
    assert json.loads(db.Secrets(Config()).get("tesla_token"))["refresh"] == "r"


# -- simpler setup -----------------------------------------------------------------

def folder_read(monkeypatch, folder=None, host=None, missing=()):
    for name, value in (("RECEIPT_IMAP_FOLDER", folder), ("RECEIPT_IMAP_HOST", host)):
        monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
    FakeImap.missing, FakeImap.selected = missing, None
    with mailbox.Mailbox(Config()) as box:
        assert box.folder == FakeImap.selected
        return box.folder, box.name


def test_gmail_reads_all_mail_unless_a_folder_is_set(imap, monkeypatch):
    all_mail, name = folder_read(monkeypatch)
    assert all_mail == "[Gmail]/All Mail"
    # an account without that folder: INBOX, and what was seen in one folder is not taken for the other
    inbox, other_name = folder_read(monkeypatch, missing=["[Gmail]/All Mail"])
    assert inbox == "INBOX" and other_name != name
    # a folder that was set always wins, as before; an empty template field is "not set"
    assert folder_read(monkeypatch, "INBOX")[0] == "INBOX"
    assert folder_read(monkeypatch, "Receipts")[0] == "Receipts"
    assert folder_read(monkeypatch, "")[0] == "[Gmail]/All Mail"
    with pytest.raises(RuntimeError, match="cannot open mail folder 'Receipts'"):
        folder_read(monkeypatch, "Receipts", missing=["Receipts"])  # and is not swapped for another
    # another mail server: INBOX
    assert folder_read(monkeypatch, host="imap.example.org")[0] == "INBOX"
    with pytest.raises(RuntimeError, match="cannot open mail folder 'INBOX'"):
        folder_read(monkeypatch, host="imap.example.org", missing=["INBOX"])


def test_template_asks_for_little():
    import xml.dom.minidom
    from conftest import HERE
    fields = {c.getAttribute("Name"): c for c in xml.dom.minidom.parse(
        str(HERE.parent / "unraid/teslamate-aio.xml")).getElementsByTagName("Config")}
    folder, redirect = fields["RECEIPT_IMAP_FOLDER"], fields["TESLA_REDIRECT_URI"]
    assert folder.getAttribute("Default") == "" and not folder.childNodes
    assert redirect.getAttribute("Display") == "advanced" and fields["TESLA_CLIENT_ID"].getAttribute("Display") == "always"


@pytest.fixture
def tesla_app(world, monkeypatch):
    """An app on developer.tesla.com, and the pages that are online at https://<domain>."""
    monkeypatch.setenv("TESLA_CLIENT_ID", "id")
    monkeypatch.setenv("TESLA_CLIENT_SECRET", "secret")
    monkeypatch.delenv("TESLA_REDIRECT_URI")
    monkeypatch.setattr(tesla.pysecrets, "token_urlsafe", lambda n: "STATE")
    world.web.routes["/token"] = {"access_token": "a", "refresh_token": "r", "expires_in": 100}
    world.web.routes["/api/1/partner_accounts"] = {"response": {}}
    world.online, real = {}, web.request

    def request(url, *args, **kw):
        if not url.startswith("https://"):
            return real(url, *args, **kw)
        if url not in world.online:
            raise web.HttpError(404, f"{url.removeprefix('https://')}: HTTP 404")
        return world.online[url]
    monkeypatch.setattr(web, "request", request)
    world.registered = lambda: len([c for c in world.web.calls if c["path"] == "/api/1/partner_accounts"])
    return world


def public_key(curve=None):
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.generate_private_key(curve or ec.SECP256R1()).public_key().public_bytes(
        s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo).decode()


KEY_URL = "https://car.example.com" + tesla.KEY_PATH


def test_tesla_setup(tesla_app, monkeypatch, capsys):
    from cryptography.hazmat.primitives.asymmetric import ec
    setup = lambda: cli.main(["tesla-setup", "https://car.example.com/"])
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("asked to sign in"))
    # the key must be online first, and be a key Tesla accepts
    for online in (None, "<html>welcome</html>", public_key(ec.SECP384R1())):
        tesla_app.online = {KEY_URL: online} if online else {}
        assert setup() == 1
        assert "charge-costs tesla-key car.example.com" in capsys.readouterr().err
    assert tesla_app.registered() == 0
    # any valid key that is online will do: this one was not made by tesla-key
    tesla_app.online = {KEY_URL: public_key()}
    monkeypatch.setattr("builtins.input", lambda _: "https://car.example.com/callback?code=C&state=STATE")
    assert setup() == 0
    out = capsys.readouterr().out
    assert "1. Public key: found" in out and "2. Registered car.example.com" in out and "Signed in." in out
    # with no TESLA_REDIRECT_URI the sign-in comes back to /callback on that domain
    assert "redirect_uri=https%3A%2F%2Fcar.example.com%2Fcallback" in out
    code = [c["form"] for c in tesla_app.web.calls if c["form"].get("grant_type") == "authorization_code"]
    assert [c["redirect_uri"] for c in code] == ["https://car.example.com/callback"]
    assert json.loads(db.Secrets(Config()).get("tesla_token"))["refresh"] == "r"
    # again: checked and registered again, and no second sign-in
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("asked to sign in again"))
    assert setup() == 0
    assert "Already signed in" in capsys.readouterr().out and tesla_app.registered() == 2
    assert len([c for c in tesla_app.web.calls if c["form"].get("grant_type") == "authorization_code"]) == 1


def test_redirect_address(tesla_app, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda _: "https://x.example/?code=C&state=STATE")
    # nothing to go by yet
    assert cli.main(["tesla-login"]) == 1
    assert "charge-costs tesla-setup <domain>" in capsys.readouterr().err
    assert cli.main(["tesla-setup", "not a domain"]) == 1
    # the domain given to tesla-key is remembered
    assert cli.main(["tesla-key", "car.example.com"]) == 0
    assert cli.main(["tesla-login"]) == 0
    assert "redirect_uri=https%3A%2F%2Fcar.example.com%2Fcallback" in capsys.readouterr().out
    # a redirect URI that is set wins, as before
    monkeypatch.setenv("TESLA_REDIRECT_URI", "https://other.example.com/back")
    assert cli.main(["tesla-login"]) == 0
    assert "redirect_uri=https%3A%2F%2Fother.example.com%2Fback" in capsys.readouterr().out
    assert tesla_app.web.calls[-1]["form"]["redirect_uri"] == "https://other.example.com/back"


def test_off_by_default(world, monkeypatch):
    monkeypatch.delenv("CHARGE_COSTS_ENABLED", raising=False)
    assert cli.main(["serve"]) == 0


def test_dashboard_queries(world):
    from conftest import HERE
    d = json.loads((HERE.parent / "rootfs/charge-costs/dashboards/charge-cost-sources.json").read_text())
    world.session(cost=2)
    for p in d["panels"]:
        q = p["targets"][0]["rawSql"].replace("$__timeFilter(cp.start_date)", "true").replace(
            "$__timeFilter(started_at)", "true")
        world.sql(q)
