import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.message import EmailMessage
from email.utils import format_datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import NOW, VIN

from chargecosts import cli, db, mailbox, prices, receipts, tesla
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
    box, commands = [], []

    def __init__(self, host, timeout=None):
        pass

    def login(self, user, password):
        self.commands.append(("login", password))

    def select(self, folder, readonly=False):
        assert readonly
        return "OK", [b"1"]

    def logout(self):
        pass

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
    FakeImap.box, FakeImap.commands = [], []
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
    assert seen["<2@x>"].startswith("failed") and seen["<3@x>"] == "unsupported" and "<4@x>" not in seen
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
    assert sum(c["path"] == path for c in w.web.calls) == 1
    e.last_tesla -= 3700
    run(engine=e)
    assert sum(c["path"] == path for c in w.web.calls) == 1  # nothing waiting
    w.session(tesla=True)
    run(engine=e)
    assert sum(c["path"] == path for c in w.web.calls) == 2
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


def test_old_session_without_a_cost_is_searched_for_once(signed_in, imap):
    """It must not keep the mailbox and Tesla searches at 2 years for good."""
    w, path = signed_in, "/api/1/dx/charging/history"
    w.web.routes[path] = {"data": []}
    w.session(NOW - timedelta(days=400), tesla=True)  # nothing will ever price this one
    days_back = lambda: [(NOW.date() - datetime.strptime(c[2].split()[1], "%d-%b-%Y").date()).days
                         for c in imap.commands if c[0] == "SEARCH"]
    asked = lambda: [c["query"]["startTime"] for c in w.web.calls if c["path"] == path]
    cut = lambda days: (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    e = Engine(Config())
    run(engine=e)
    assert days_back()[0] >= 400 and asked()[0] <= cut(400)
    e.last_mail = e.last_tesla = None  # the next time each is due
    run(engine=e)
    assert days_back()[-1] <= 91 and asked()[1] >= cut(91)
    # a session that turns up later is searched for, once
    w.session(NOW - timedelta(days=300))
    e.last_mail = e.last_tesla = None
    run(engine=e)
    assert days_back()[-1] >= 300 and asked()[2] <= cut(300)
    e.last_mail = e.last_tesla = None
    run(engine=e)
    assert days_back()[-1] <= 91 and asked()[3] >= cut(91) and len(asked()) == 4
    e.close()


def test_lasting_error_keeps_the_retry_limits(signed_in, imap, monkeypatch):
    """serve() tries again every 15 seconds; Tesla, the mailbox and prices are not asked each time."""
    w, path = signed_in, "/api/1/dx/charging/history"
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
    assert "9.74  receipt" in out and "1 receipt(s)" in out
    assert cli.main(["tesla-key", "https://car.example.com/"]) == 0
    first = capsys.readouterr().out
    assert "car.example.com {" in first and "BEGIN PUBLIC KEY" in first and "PRIVATE" not in first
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
