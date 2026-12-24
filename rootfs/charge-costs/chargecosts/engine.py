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


def kwh_fits(bill, session):
    """Stations meter more than the battery receives, never much less."""
    if bill is None or session is None:
        return True
    return session * Decimal("0.90") - 1 <= bill <= session * Decimal("1.35") + 2


class Engine:
    def __init__(self, cfg, dry_run=False):
        self.cfg, self.dry_run = cfg, dry_run
        self.conn = db.connect(cfg)
        self.prices = Prices(cfg)
        # When each service was last asked. serve() keeps the engine after an
        # error, so that a lasting problem cannot make it ask more often.
        self.last_mail = self.last_tesla = None
        # Sessions without a cost that each service was already searched for.
        self.mail_searched, self.tesla_searched = set(), set()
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

    def run(self):
        if self.conn.closed:
            self.conn = db.connect(self.cfg)
        ok = db.query(self.conn, "SELECT pg_try_advisory_lock(%s) AS ok", (LOCK,))[0]["ok"]
        self.conn.commit()
        if not ok:
            log.info("another run is in progress; try again in a minute")
            return
        try:
            self.collect_mail()
            self.collect_tesla()
            self.match_bills()
            self.estimate()
        finally:
            # Everything worth keeping was committed step by step.
            self.conn.rollback()
            db.query(self.conn, "SELECT pg_advisory_unlock(%s)", (LOCK,))
            self.conn.commit()
        if self.dry_run:
            log.info("dry run: nothing was saved")

    def lookback(self, searched):
        """How many days back to read bills, and the sessions that covers.

        Far enough for the oldest fast charge without a cost, but only once
        per session: one that `searched` holds was looked for before, and a
        session that never gets a cost must not keep the search at 2 years.
        A bill that arrives later is new, so the usual days cover it.
        """
        rows = db.query(self.conn, """
            SELECT cp.id, extract(day FROM (now() AT TIME ZONE 'UTC') - cp.start_date)::int + 2 AS days
            FROM charging_processes cp
            WHERE cp.cost IS NULL AND cp.end_date IS NOT NULL
              AND EXISTS (SELECT 1 FROM charges x WHERE x.charging_process_id = cp.id AND x.fast_charger_present)
            """)
        days = [min(r["days"], MAX_LOOKBACK) for r in rows if r["id"] not in searched]
        return max([self.cfg.lookback_days, *days]), {r["id"] for r in rows}

    # -- collecting -------------------------------------------------------

    def collect_mail(self):
        if not self.cfg.mail_enabled:
            return
        # Not more often than the usual pause, also when a pass is repeated
        # early after an error.
        if self.last_mail is not None and time.monotonic() - self.last_mail < self.cfg.interval:
            return
        self.last_mail = time.monotonic()
        try:
            days, missing = self.lookback(self.mail_searched)
            complete = True
            with Mailbox(self.cfg) as box:
                for key, headers, load in box.candidates(days):
                    if db.query(self.conn, "SELECT 1 FROM charge_costs.mail_seen WHERE message_key = %s", (key,)):
                        continue
                    complete &= self.read_receipt(key, headers, load)
                    self.commit()
            if complete:
                self.mail_searched = missing
            self.said.pop("receipts", None)
        except Exception as e:
            self.recover()
            self.warn_once("receipts", f"cannot read the mailbox: {e}")

    def read_receipt(self, key, headers, load):
        """Reads one email and records the result. False: try it again later."""
        subject = f"{headers['Subject']!r} from {headers['From']}"
        if not receipts.find_parser(headers["From"], headers["Subject"]):
            result = "unsupported"
            log.warning("receipts: %s is from a network without a parser yet", subject)
        else:
            message = load()
            if message is None:
                # The server did not hand it over. The next emails are still read.
                self.warn_once(f"receipt {key}", f"could not download {subject}; trying again later")
                return False
            try:
                receipt = receipts.parse_message(message, self.cfg.tz)
            except Exception as e:
                # Also mail that cannot be decoded at all, such as an unknown
                # character set: one bad email must not block the ones after it.
                reason = str(e) if isinstance(e, receipts.ReceiptError) else f"{type(e).__name__}: {e}"
                result = f"failed: {reason}"
                log.warning("receipts: could not read %s: %s", subject, reason)
            else:
                self.store_receipt(receipt)
                result = "read"
        db.query(self.conn, "INSERT INTO charge_costs.mail_seen (message_key, result) VALUES (%s, %s) "
                            "ON CONFLICT DO NOTHING", (key, result))
        return True

    def add_receipt(self, message):
        r = receipts.parse_message(message, self.cfg.tz)
        self.store_receipt(r)
        return r

    def store_receipt(self, r):
        self.add_bill(dict(source="receipt", external_id=f"{r.network}:{r.external_id}", network=r.network,
                           station=r.station, vin=None, started_at=r.started_at, ended_at=r.ended_at, kwh=r.kwh,
                           total=r.total, tax_rate=r.tax_rate, currency=r.currency))

    def add_bill(self, bill):
        # Tesla adds idle and congestion fees later: a changed total is
        # matched again.
        rows = db.query(self.conn, """
            INSERT INTO charge_costs.bills
                (source, external_id, network, station, vin, started_at, ended_at, kwh, total, tax_rate, currency)
            VALUES (%(source)s, %(external_id)s, %(network)s, %(station)s, %(vin)s, %(started_at)s, %(ended_at)s,
                    %(kwh)s, %(total)s, %(tax_rate)s, %(currency)s)
            ON CONFLICT (source, external_id) DO UPDATE
            SET total = EXCLUDED.total, kwh = EXCLUDED.kwh, ended_at = EXCLUDED.ended_at, status = 'pending'
            WHERE bills.total <> EXCLUDED.total
            RETURNING id""", bill)
        if rows:
            log.info("%s: %s, %s kWh, %s %s", bill["source"], bill["station"], bill["kwh"],
                     bill["total"], bill["currency"])

    def collect_tesla(self):
        if not self.cfg.tesla_enabled:
            return
        now = datetime.now(timezone.utc)
        # Each request is metered by Tesla: ask hourly while a recent
        # Supercharger session has no bill, otherwise once a day (late fees).
        since_last = float("inf") if self.last_tesla is None else time.monotonic() - self.last_tesla
        waiting = db.query(self.conn, """
            SELECT 1 FROM charging_processes cp
            WHERE cp.end_date > (now() AT TIME ZONE 'UTC') - interval '7 days'
              AND EXISTS (SELECT 1 FROM charges x WHERE x.charging_process_id = cp.id AND x.fast_charger_present
                          AND (x.fast_charger_type LIKE 'Tesla%' OR x.fast_charger_brand = 'Tesla'))
              AND NOT EXISTS (SELECT 1 FROM charge_costs.bills b WHERE b.charging_process_id = cp.id)
            LIMIT 1""")
        if since_last < (3600 if waiting else 86400):
            return
        self.last_tesla = time.monotonic()
        try:
            tesla = Tesla(self.cfg, db.Secrets(self.cfg))
            days, missing = self.lookback(self.tesla_searched)
            for car in db.query(self.conn, "SELECT vin FROM cars WHERE vin IS NOT NULL"):
                for bill in tesla.history(car["vin"], now - timedelta(days=days)):
                    self.add_bill(bill)
            self.commit()
            self.tesla_searched = missing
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
            self.apply(bill, db.sessions(self.conn, "cp.id = %s", (bill["charging_process_id"],))[0])
            self.commit()

    def match(self, bill):
        def undecided(reason):
            if bill["reason"] != reason:
                db.query(self.conn, "UPDATE charge_costs.bills SET reason = %s WHERE id = %s", (reason, bill["id"]))
                log.info("%s of %s %s not used: %s", bill["source"], bill["total"], bill["currency"], reason)

        if bill["currency"] != self.cfg.currency:
            return undecided(f"it is in {bill['currency']}, not {self.cfg.currency}")
        if bill["charging_process_id"]:
            found = db.sessions(self.conn, "cp.id = %s", (bill["charging_process_id"],))
        else:
            near = db.sessions(self.conn, """
                cp.start_date BETWEEN (%s AT TIME ZONE 'UTC') AND (%s AT TIME ZONE 'UTC')
                AND (%s::text IS NULL OR c.vin = %s)
                AND NOT EXISTS (SELECT 1 FROM charge_costs.bills b WHERE b.charging_process_id = cp.id)""",
                               (bill["started_at"] - START_TOLERANCE, bill["started_at"] + START_TOLERANCE,
                                bill["vin"], bill["vin"]))
            found = [s for s in near if kwh_fits(bill["kwh"], s["kwh"])]
            if near and not found:
                return undecided("a session started then, but its energy does not fit")
        if not found:
            return undecided("no TeslaMate session at that time")
        if len(found) > 1:
            return undecided("more than one session fits")
        self.apply(bill, found[0])

    def apply(self, bill, session):
        detail = f"{bill['network']}, {bill['station']}"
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
