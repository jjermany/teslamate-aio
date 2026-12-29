"""One pass: collect bills, match them to sessions, estimate the rest.

Order of trust: a cost the user typed in > receipt or Tesla billing > estimate.
"""
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import psycopg2

from . import db, receipts
from .mailbox import Mailbox
from .prices import CENT, NoPrice, Prices
from .tesla import NotSignedIn, Tesla

log = logging.getLogger("charge-costs")
LOCK = 4823017
RETRY_PRICE, RETRY_PAST = 1800, 86400  # seconds
MAX_LOOKBACK = 730  # days
START_TOLERANCE = timedelta(minutes=10)
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
BACK_OFF_ENDS = 14 * DAY  # after a session; later it is searched for only once
LATE_FEES = 7  # days after a session in which Tesla can still add fees
MAIL_BEFORE, MAIL_AFTER = 1 * DAY, 3 * DAY  # a receipt arrives in this time around its session
TESLA_MARGIN = DAY
TESLA_SOON = timedelta(minutes=10)  # between requests in the hour after a Supercharger session
OPEN_WAIT = "3 days"  # a bill waits this long for a session that TeslaMate has not closed


def merge_days(ranges):
    """Joins (first day, last day) ranges that overlap or touch, oldest first."""
    merged = []
    for first, last in sorted(ranges):
        if merged and first <= merged[-1][1] + DAY:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return [tuple(r) for r in merged]


def kwh_fits(bill, session):
    """Stations meter more than the battery receives, never much less."""
    if bill is None or session is None:
        return True
    return session * Decimal("0.90") - 1 <= bill <= session * Decimal("1.35") + 2


class Engine:
    def __init__(self, cfg, dry_run=False, by_hand=False):
        """`by_hand`: started by the user, who wants every search tried again now."""
        self.cfg, self.dry_run, self.by_hand = cfg, dry_run, by_hand
        self.conn = db.connect(cfg)
        self.prices = Prices(cfg)
        # When each service was last asked. serve() keeps the engine after an
        # error, so that a lasting problem cannot make it ask more often.
        self.last_mail = self.last_tesla = self.last_late_fees = None
        self.said = {}
        self.retry_at = {}

    def close(self):
        """Closes the database connection; run() opens a new one."""
        self.conn.close()

    def commit(self):
        if not self.dry_run:
            self.conn.commit()

    def warn_once(self, topic, message):
        """Log a lasting problem when it appears, not every few minutes."""
        if self.said.get(topic) != message:
            self.said[topic] = message
            log.warning("%s: %s", topic, message)

    def lock(self, wait=0):
        """One at a time may collect and match bills. False: someone else still does, after `wait` seconds."""
        if self.conn.closed:
            self.conn = db.connect(self.cfg)
        deadline = time.monotonic() + wait
        while True:
            ok = db.query(self.conn, "SELECT pg_try_advisory_lock(%s) AS ok", (LOCK,))[0]["ok"]
            self.conn.commit()
            if ok or time.monotonic() >= deadline:
                return ok
            time.sleep(1)

    def unlock(self):
        # Everything worth keeping was committed step by step.
        self.conn.rollback()
        db.query(self.conn, "SELECT pg_advisory_unlock(%s)", (LOCK,))
        self.conn.commit()

    def run(self):
        if not self.lock():
            log.info("another run is in progress; try again in a minute")
            return
        try:
            self.collect_mail()
            self.collect_tesla()
            self.match_bills()
            self.estimate()
        finally:
            self.unlock()
        if self.dry_run:
            log.info("dry run: nothing was saved")

    # -- which bills are still needed -------------------------------------

    def wanted(self, service, pace, soon=None):
        """Fast charges that need a bill from `service` (mail or tesla) and are due for a search.

        A session needs a bill when none is matched to it and its cost was
        not typed in by hand: no cost, an estimate and a geofence price all
        count. The mailbox is searched for other networks, Tesla for
        Superchargers.

        Back-off, by the time since the session ended: the first day at the
        usual `pace`, then once a day for two weeks, after that only if it
        was never searched for (older sessions, once, when the add-on is
        first turned on). charge_costs.searches remembers the last search,
        so a restart changes nothing. A run started by hand tries them all.
        `soon`: a shorter pace for the first hour, when the bill is most
        likely to appear.
        """
        sessions = db.sessions(self.conn, """
            ch.dc AND ch.tesla = %s
            AND cp.end_date > (now() AT TIME ZONE 'UTC') - make_interval(days => %s)
            AND NOT EXISTS (SELECT 1 FROM charge_costs.bills b WHERE b.charging_process_id = cp.id)""",
                               (service == "tesla", MAX_LOOKBACK))
        searched = {r["charging_process_id"]: r["searched_at"] for r in db.query(
            self.conn, "SELECT charging_process_id, searched_at FROM charge_costs.searches WHERE service = %s",
            (service,))}
        now = datetime.now(timezone.utc)

        def due(s):
            last, age = searched.get(s["id"]), now - s["ended_at"]
            if self.by_hand or last is None:
                return True
            if age <= DAY:
                return now - last >= (soon if soon is not None and age <= HOUR else pace)
            return age <= BACK_OFF_ENDS and now - last >= DAY
        return [s for s in sessions if db.owner(s) != "user" and due(s)]

    def searched(self, sessions, service):
        for s in sessions:
            db.query(self.conn, """
                INSERT INTO charge_costs.searches (charging_process_id, service) VALUES (%s, %s)
                ON CONFLICT (charging_process_id, service) DO UPDATE SET searched_at = now()""", (s["id"], service))

    # -- collecting -------------------------------------------------------

    def collect_mail(self):
        if not self.cfg.mail_enabled:
            return
        # Not more often than the usual pause, also when a pass is repeated
        # early after an error.
        if self.last_mail is not None and time.monotonic() - self.last_mail < self.cfg.interval:
            return
        sessions = self.wanted("mail", timedelta(0))
        if not sessions:
            return  # nothing needs a receipt: the mailbox is not opened
        utc_day = lambda t: t.astimezone(timezone.utc).date()
        days = merge_days((utc_day(s["started_at"] - MAIL_BEFORE), utc_day(s["ended_at"] + MAIL_AFTER))
                          for s in sessions)
        self.last_mail = time.monotonic()
        try:
            complete = True
            with Mailbox(self.cfg) as box:
                # Emails that were dealt with are skipped without a download.
                # One that failed is read once more when the parsers change.
                version = receipts.PARSER_VERSION
                again = lambda result: result.startswith(("failed", "unsupported"))
                done = [] if box.name is None else [str(r["uid"]) for r in db.query(
                    self.conn, "SELECT uid FROM charge_costs.mail_uids WHERE mailbox = %s AND (final OR parser = %s)",
                    (box.name, version))]
                new = []
                for uid, key, headers, load in box.candidates(days, set(done)):
                    known = bool(receipts.find_parser(headers["From"], headers["Subject"]))
                    if not known:
                        key = receipts.hidden(key)  # it may be private mail
                    seen = db.query(self.conn, "SELECT result, parser FROM charge_costs.mail_seen "
                                               "WHERE message_key = %s", (key,))
                    if seen and not (again(seen[0]["result"]) and seen[0]["parser"] < version):
                        result = seen[0]["result"]
                    else:
                        result = self.read_receipt(key, headers, load, known)
                        self.commit()
                    if result is None:
                        complete = False
                    else:
                        new.append((uid, not again(result)))
                if box.name is not None:
                    for uid, final in new + [(uid, True) for uid in box.not_receipts]:
                        db.query(self.conn, """
                            INSERT INTO charge_costs.mail_uids (mailbox, uid, parser, final) VALUES (%s, %s, %s, %s)
                            ON CONFLICT (mailbox, uid) DO UPDATE SET parser = EXCLUDED.parser, final = EXCLUDED.final
                            """, (box.name, int(uid), version, final))
                complete = complete and box.complete
            # Only a search in which every query was answered and every email
            # was fetched counts. Otherwise the same sessions are due again
            # on the next pass.
            if complete:
                self.searched(sessions, "mail")
            self.commit()
            self.said.pop("receipts", None)
        except Exception as e:
            self.recover()
            self.warn_once("receipts", f"cannot read the mailbox: {e}")

    def read_receipt(self, key, headers, load, known):
        """Reads one email, records the result and returns it. None: try it again later.

        `known`: it is a charging email from a network with its own parser,
        and may be named in the log. Any other email may be private mail that
        only mentions charging or kWh: its subject, sender and text are never
        logged or stored. Only if it is a charging receipt are its figures
        and the sender's domain kept, as a bill.
        """
        name = f"{headers['Subject']!r} from {headers['From']}" if known else "an email"
        message = load()
        if message is None:
            # The server did not hand it over. The next emails are still read.
            self.warn_once(f"receipt {key}" if known else "receipts",
                           f"could not download {name}; trying again later")
            return None
        try:
            receipt = receipts.parse_message(message, self.cfg.tz)
        except Exception as e:
            # Also mail that cannot be decoded at all, such as an unknown
            # character set: one bad email must not block the ones after it.
            # A ReceiptError names the field, never what the email says.
            if isinstance(e, receipts.ReceiptError):
                reason = str(e)
            else:
                reason = f"{type(e).__name__}: {e}" if known else type(e).__name__
            if known:
                result = f"failed: {reason}"
                log.warning("receipts: could not read %s: %s", name, reason)
            elif receipts.looks_like_receipt(headers["Subject"]):
                result = "unsupported"
                log.warning("receipts: an email that looks like a charging receipt was not used: %s", reason)
            else:
                result = "ignored"  # not a receipt: nothing about it is logged
        else:
            self.store_receipt(receipt)
            result = "read"
        db.query(self.conn, """
            INSERT INTO charge_costs.mail_seen (message_key, result, parser) VALUES (%s, %s, %s)
            ON CONFLICT (message_key) DO UPDATE
            SET result = EXCLUDED.result, parser = EXCLUDED.parser, seen_at = now()""",
                 (key, result, receipts.PARSER_VERSION))
        return result

    def add_receipt(self, message):
        r = receipts.parse_message(message, self.cfg.tz)
        self.store_receipt(r)
        return r

    def store_receipt(self, r):
        # From the general parser: the network is the sender's domain.
        self.add_bill(dict(source=db.GENERAL if r.general else "receipt", external_id=f"{r.network}:{r.external_id}",
                           network=r.network, station=r.station, vin=None, started_at=r.started_at,
                           ended_at=r.ended_at, kwh=r.kwh, total=r.total, tax_rate=r.tax_rate,
                           currency=r.currency or self.cfg.currency, date_only=r.date_only,
                           other_starts=list(r.other_starts) or None))

    def add_bill(self, bill):
        # Tesla adds idle and congestion fees later: a changed total is
        # matched again.
        rows = db.query(self.conn, """
            INSERT INTO charge_costs.bills
                (source, external_id, network, station, vin, started_at, ended_at, kwh, total, tax_rate, currency,
                 date_only, other_starts)
            VALUES (%(source)s, %(external_id)s, %(network)s, %(station)s, %(vin)s, %(started_at)s, %(ended_at)s,
                    %(kwh)s, %(total)s, %(tax_rate)s, %(currency)s, %(date_only)s, %(other_starts)s::timestamptz[])
            ON CONFLICT (source, external_id) DO UPDATE
            SET total = EXCLUDED.total, kwh = EXCLUDED.kwh, ended_at = EXCLUDED.ended_at, status = 'pending'
            WHERE bills.total <> EXCLUDED.total
            RETURNING id""", {"date_only": False, "other_starts": None, **bill})
        if rows:
            log.info("%s: %s, %s kWh, %s %s", bill["source"], bill["station"] or bill["network"], bill["kwh"],
                     bill["total"], bill["currency"])

    def collect_tesla(self):
        if not self.cfg.tesla_enabled:
            return
        sessions = self.wanted("tesla", HOUR, TESLA_SOON)
        # Each request is metered by Tesla: never more than once an hour,
        # also when the last one failed. Only in the hour after a charge is
        # it asked more often, because the bill can be a few minutes late and
        # the session would otherwise show no cost for another hour.
        now = datetime.now(timezone.utc)
        fresh = any(now - s["ended_at"] <= HOUR for s in sessions)
        pause = TESLA_SOON.total_seconds() if fresh else 3600
        if self.last_tesla is not None and time.monotonic() - self.last_tesla < pause:
            return
        # Tesla adds idle and congestion fees later: sessions that have their
        # bill are checked once a day (and after a restart) for a week.
        late_fees = self.last_late_fees is None or time.monotonic() - self.last_late_fees >= 86400
        billed = db.sessions(self.conn, f"""
            ch.tesla AND cp.end_date > (now() AT TIME ZONE 'UTC') - interval '{LATE_FEES} days'
            AND EXISTS (SELECT 1 FROM charge_costs.bills b
                        WHERE b.charging_process_id = cp.id AND b.source = 'tesla')""") if late_fees else []
        # Only cars that need it, and only as far back as their oldest session.
        since = {}
        for s in sessions + billed:
            if s["vin"]:
                since[s["vin"]] = min(since.get(s["vin"], s["started_at"]), s["started_at"])
        if not since:
            if late_fees:
                self.last_late_fees = time.monotonic()
            return  # nothing to ask Tesla for
        self.last_tesla = time.monotonic()
        try:
            tesla = Tesla(self.cfg, db.Secrets(self.cfg))
            for vin, start in since.items():
                for bill in tesla.history(vin, start - TESLA_MARGIN):
                    self.add_bill(bill)
            self.searched(sessions, "tesla")
            self.commit()
            if late_fees:
                self.last_late_fees = time.monotonic()
            self.said.pop("tesla", None)
        except NotSignedIn as e:
            self.last_tesla = None  # try again as soon as the user signs in
            self.warn_once("tesla", str(e))
        except Exception as e:
            self.recover()
            self.warn_once("tesla", str(e))

    def recover(self):
        """After a failure: drop a broken transaction, keep a dry run's data."""
        if not self.dry_run or self.conn.get_transaction_status() == 3:
            self.conn.rollback()

    # -- matching ---------------------------------------------------------

    def match_bills(self):
        for bill in db.query(self.conn, "SELECT * FROM charge_costs.bills WHERE status = 'pending' ORDER BY id"):
            self.match(bill)
            self.commit()
        # A cost that was cleared in TeslaMate gets its bill back.
        for bill in db.query(self.conn, """
                SELECT b.* FROM charge_costs.bills b JOIN charging_processes cp ON cp.id = b.charging_process_id
                WHERE b.status <> 'pending' AND cp.cost IS NULL"""):
            # Not while TeslaMate has opened that session again: it is not in
            # the list then, and gets its bill back when it has ended.
            for session in db.sessions(self.conn, "cp.id = %s", (bill["charging_process_id"],)):
                self.apply(bill, session)
            self.commit()

    def match(self, bill):
        def undecided(reason):
            if bill["reason"] != reason:
                db.query(self.conn, "UPDATE charge_costs.bills SET reason = %s WHERE id = %s", (reason, bill["id"]))
                log.info("%s of %s %s not used: %s", bill["source"], bill["total"], bill["currency"], reason)

        if bill["currency"] != self.cfg.currency:
            return undecided(f"it is in {bill['currency']}, not {self.cfg.currency}")
        general, when = bill["source"] == db.GENERAL, "at that time"
        # A fast charge at another network, which is all a general receipt is for.
        fast = """ AND EXISTS (SELECT 1 FROM charges x WHERE x.charging_process_id = cp.id
            AND x.fast_charger_present
            AND NOT COALESCE(x.fast_charger_type LIKE 'Tesla%%' OR x.fast_charger_brand = 'Tesla', false))"""
        # A session that TeslaMate has not closed yet may be the one, or may
        # fit better than one that has ended: the bill waits for it. Not for
        # ever, because TeslaMate can leave a session open after a problem.
        def still_charging(where, args):
            return db.query(self.conn, f"""
                SELECT 1 FROM charging_processes cp JOIN cars c ON c.id = cp.car_id
                WHERE cp.end_date IS NULL AND cp.start_date > (now() AT TIME ZONE 'UTC') - interval '{OPEN_WAIT}'
                AND {where}{fast if general else ''} LIMIT 1""", args)

        def fitting(near):
            if general:
                # A receipt from the general parser is only for a fast charge
                # whose cost is not settled: not at a Supercharger, not typed
                # in by hand, and with its energy on record to compare. Never
                # for charging at home, which a receipt with only a date and a
                # similar amount of energy would otherwise fit.
                near = [s for s in near if s["dc"] and not s["tesla"] and s["kwh"] is not None
                        and db.owner(s) != "user"]
            return near, [s for s in near if kwh_fits(bill["kwh"], s["kwh"])]

        start = bill["started_at"]
        if bill["charging_process_id"]:
            found = db.sessions(self.conn, "cp.id = %s", (bill["charging_process_id"],))
        elif bill["date_only"]:
            # The receipt only prints a day: every session that started on it.
            when = "on that day"
            that_day = (str(self.cfg.tz), start.astimezone(self.cfg.tz).date())
            if still_charging("(cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %s)::date = %s", that_day):
                return undecided("a fast charge on that day has not ended yet")
            near, found = fitting(db.sessions(self.conn, """
                (cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %s)::date = %s
                AND NOT EXISTS (SELECT 1 FROM charge_costs.bills b WHERE b.charging_process_id = cp.id)""",
                                              that_day))
            if near and not found:
                return undecided("a session started on that day, but its energy does not fit")
        else:
            # The start as printed, then as read in another time zone that
            # fits the email as well. The first reading at which any session
            # started decides, also if that session has its bill already or
            # does not fit: another zone is only tried when nothing started.
            near = found = []
            for start in [bill["started_at"], *(bill["other_starts"] or [])]:
                around = (start - START_TOLERANCE, start + START_TOLERANCE, bill["vin"], bill["vin"])
                span = """cp.start_date BETWEEN (%s AT TIME ZONE 'UTC') AND (%s AT TIME ZONE 'UTC')
                    AND (%s::text IS NULL OR c.vin = %s)"""
                if still_charging(span, around):
                    return undecided("a session that started at that time has not ended yet")
                if not db.sessions(self.conn, span, around):
                    continue
                near, found = fitting(db.sessions(self.conn, span + """
                    AND NOT EXISTS (SELECT 1 FROM charge_costs.bills b WHERE b.charging_process_id = cp.id)""",
                                                  around))
                break
            if near and not found:
                return undecided("a session started at that time, but its energy does not fit")
        if not found:
            return undecided(f"no TeslaMate session {when}")
        if len(found) > 1:
            return undecided("more than one session fits")
        if start != bill["started_at"]:
            # It was the other time zone: the bill now says so.
            db.query(self.conn, """
                UPDATE charge_costs.bills SET ended_at = ended_at + (%s - started_at), started_at = %s,
                       other_starts = NULL WHERE id = %s""", (start, start, bill["id"]))
        self.apply(bill, found[0])

    def apply(self, bill, session):
        detail = ", ".join(filter(None, (bill["network"], bill["station"])))
        who = db.owner(session)
        status = "matched"
        if who == "user":
            status = "kept_manual"
            log.info("session %s keeps the cost entered by hand (%s); the %s says %s",
                     session["id"], session["cost"], bill["source"], bill["total"])
        elif not db.set_cost(self.conn, session, bill["total"], bill["source"], detail):
            return  # it changed under us; next pass
        else:
            old = f" (was {session['cost']}, {who})" if session["cost"] is not None else ""
            log.info("session %s: %s from %s%s", session["id"], bill["total"], bill["source"], old)
        db.query(self.conn, "UPDATE charge_costs.bills SET charging_process_id = %s, status = %s, reason = NULL "
                            "WHERE id = %s", (session["id"], status, bill["id"]))

    # -- estimating -------------------------------------------------------

    def tax_rate(self):
        """Set by the user, or the rate on the newest receipt."""
        if self.cfg.tax_percent:
            try:
                percent = Decimal(self.cfg.tax_percent)
                if not 0 <= percent < 100:
                    raise InvalidOperation
                return percent / 100
            except InvalidOperation:  # not a number, or NaN in the comparison
                self.warn_once("tax", f"CHARGE_COSTS_TAX_PERCENT must be a number such as 8.25, not "
                                      f"{self.cfg.tax_percent!r}; using the rate on your newest receipt instead")
        rows = db.query(self.conn, "SELECT tax_rate FROM charge_costs.bills WHERE tax_rate IS NOT NULL "
                                   "ORDER BY started_at DESC LIMIT 1")
        return rows[0]["tax_rate"] if rows else Decimal(0)

    def estimate(self):
        # Every fast charge without a cost, also old ones after a restart.
        recent = datetime.now(timezone.utc) - timedelta(days=self.cfg.estimate_days)
        for s in db.sessions(self.conn, "cp.cost IS NULL AND ch.dc"):
            past = s["ended_at"] < recent
            if self.retry_at.get(s["id"], 0) > time.monotonic():
                continue
            try:
                price = self.prices.lookup(s, past)
                amount, detail = price.cost(s["kwh"], s["duration_min"]), price.describe()
                tax = Decimal(0) if s["tesla"] else self.tax_rate()
                if tax and amount:
                    amount *= 1 + tax
                    detail += f" + {(tax * 100).normalize():f}% tax"
                amount = amount.quantize(CENT)
                if db.set_cost(self.conn, s, amount, "estimate", detail):
                    log.info("session %s: %s estimated, %s", s["id"], amount, detail)
            except NoPrice as e:
                self.no_estimate(s, past, str(e))
            except psycopg2.Error:
                raise  # the database: the whole pass is tried again
            except Exception as e:
                # One odd session must not stop the others.
                self.no_estimate(s, past, f"unexpected problem ({type(e).__name__}: {e})")
            self.commit()

    def no_estimate(self, s, past, reason):
        self.retry_at[s["id"]] = time.monotonic() + (RETRY_PAST if past else RETRY_PRICE)
        if self.said.get(s["id"]) != reason:
            self.said[s["id"]] = reason
            log.info("session %s at %s: no estimate, %s", s["id"], s["place"], reason)
        db.note_cost(self.conn, s["id"], None, "none", reason)
