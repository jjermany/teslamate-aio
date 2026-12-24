"""Our own tables (schema charge_costs) and the few TeslaMate columns we use.

TeslaMate's tables are only read, except charging_processes.cost.
"""
import base64
import hashlib

import psycopg2
import psycopg2.extras

GENERAL = "receipt (general)"  # a receipt read by the general parser

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS charge_costs;
-- Where each cost we wrote came from. A TeslaMate cost that differs from
-- `amount` was typed in by the user and is never touched.
CREATE TABLE IF NOT EXISTS charge_costs.costs (
    charging_process_id integer PRIMARY KEY,
    source text NOT NULL,              -- receipt | receipt (general) | tesla | estimate | none
    amount numeric(14, 2),
    detail text,
    updated_at timestamptz NOT NULL DEFAULT now()
);
-- Receipts and Tesla billing records.
CREATE TABLE IF NOT EXISTS charge_costs.bills (
    id serial PRIMARY KEY,
    source text NOT NULL,              -- receipt | receipt (general) | tesla
    external_id text NOT NULL,
    network text NOT NULL,
    station text,
    vin text,
    started_at timestamptz NOT NULL,
    ended_at timestamptz,
    kwh numeric(10, 3),
    total numeric(14, 2) NOT NULL,
    tax_rate numeric(7, 5),
    currency text NOT NULL,
    charging_process_id integer UNIQUE,
    status text NOT NULL DEFAULT 'pending',  -- pending | matched | kept_manual
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, external_id)
);
-- A receipt that only prints a day: started_at is then that day's first minute.
ALTER TABLE charge_costs.bills ADD COLUMN IF NOT EXISTS date_only boolean NOT NULL DEFAULT false;
-- A receipt without a time zone that reads as well in a neighbouring one: the
-- start in those zones. Tried when no session started at started_at.
ALTER TABLE charge_costs.bills ADD COLUMN IF NOT EXISTS other_starts timestamptz[];
-- Emails that were looked at. Only one from a network with its own parser is
-- kept under its Message-ID; any other under a hash, with no word of it.
CREATE TABLE IF NOT EXISTS charge_costs.mail_seen (
    message_key text PRIMARY KEY,
    result text NOT NULL,              -- read | ignored | unsupported | failed: why
    seen_at timestamptz NOT NULL DEFAULT now()
);
-- The parser version that read it: failed and unsupported ones get one more
-- try when the parsers change.
ALTER TABLE charge_costs.mail_seen ADD COLUMN IF NOT EXISTS parser integer NOT NULL DEFAULT 0;
-- When bills were last searched for, per session and service (mail | tesla),
-- so that the back-off survives a restart.
CREATE TABLE IF NOT EXISTS charge_costs.searches (
    charging_process_id integer NOT NULL,
    service text NOT NULL,
    searched_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (charging_process_id, service)
);
-- Emails that need no second look, by IMAP UID; `mailbox` is a hash of the
-- server, user, folder and UIDVALIDITY.
CREATE TABLE IF NOT EXISTS charge_costs.mail_uids (
    mailbox text NOT NULL,
    uid bigint NOT NULL,
    parser integer NOT NULL DEFAULT 0,
    final boolean NOT NULL DEFAULT true,  -- false: read again when the parsers change
    PRIMARY KEY (mailbox, uid)
);
ALTER TABLE charge_costs.mail_uids ADD COLUMN IF NOT EXISTS parser integer NOT NULL DEFAULT 0;
ALTER TABLE charge_costs.mail_uids ADD COLUMN IF NOT EXISTS final boolean NOT NULL DEFAULT true;
-- Tesla sign-in, encrypted with ENCRYPTION_KEY (Grafana can read this database).
CREATE TABLE IF NOT EXISTS charge_costs.secrets (
    name text PRIMARY KEY,
    value text NOT NULL
);
"""

# Finished sessions. TeslaMate stores UTC in columns without a time zone.
SESSIONS = """
SELECT cp.id, c.vin, cp.cost,
       cp.start_date AT TIME ZONE 'UTC' AS started_at,
       cp.end_date AT TIME ZONE 'UTC' AS ended_at,
       cp.duration_min,
       GREATEST(cp.charge_energy_used, cp.charge_energy_added) AS kwh,
       p.latitude::float AS lat, p.longitude::float AS lon,
       a.state, COALESCE(g.name, a.name, a.road, a.display_name) AS place,
       COALESCE(ch.dc, false) AS dc, COALESCE(ch.tesla, false) AS tesla,
       round(CASE
           WHEN g.session_fee IS NULL AND g.cost_per_unit IS NULL THEN NULL
           WHEN g.billing_type = 'per_minute'
               THEN COALESCE(g.session_fee, 0) + COALESCE(g.cost_per_unit * cp.duration_min, 0)
           ELSE COALESCE(g.session_fee, 0) + COALESCE(
               g.cost_per_unit * GREATEST(cp.charge_energy_used, cp.charge_energy_added), 0)
       END, 2) AS geofence_cost,
       l.source AS our_source, l.amount AS our_amount
FROM charging_processes cp
JOIN cars c ON c.id = cp.car_id
LEFT JOIN positions p ON p.id = cp.position_id
LEFT JOIN addresses a ON a.id = cp.address_id
LEFT JOIN geofences g ON g.id = cp.geofence_id
LEFT JOIN charge_costs.costs l ON l.charging_process_id = cp.id
LEFT JOIN LATERAL (
    SELECT bool_or(x.fast_charger_present) AS dc,
           bool_or(x.fast_charger_present
                   AND (x.fast_charger_type LIKE 'Tesla{pc}' OR x.fast_charger_brand = 'Tesla')) AS tesla
    FROM charges x WHERE x.charging_process_id = cp.id AND x.charger_power > 0
) ch ON true
WHERE cp.end_date IS NOT NULL AND {where}
ORDER BY cp.start_date
"""


def connect(cfg):
    conn = psycopg2.connect(**cfg.db)
    conn.cursor_factory = psycopg2.extras.RealDictCursor
    return conn


def prepare(conn):
    with conn.cursor() as cur:
        cur.execute(SCHEMA)
    conn.commit()


def query(conn, sql, args=()):
    with conn.cursor() as cur:
        cur.execute(sql, args or None)
        return cur.fetchall() if cur.description else cur.rowcount


def sessions(conn, where, args=()):
    # psycopg2 only unescapes %% when there are arguments.
    return query(conn, SESSIONS.format(where=where, pc="%%" if args else "%"), args)


def owner(session):
    """Who set the current cost: 'empty', 'user', or the source we wrote."""
    cost = session["cost"]
    if cost is None:
        return "empty"
    if session["our_amount"] is not None and cost == session["our_amount"]:
        return session["our_source"]
    # A price TeslaMate worked out from a geofence is an estimate too.
    if session["geofence_cost"] is not None and cost == session["geofence_cost"]:
        return "geofence"
    return "user"


def set_cost(conn, session, amount, source, detail):
    """Write a cost unless it changed since we looked. Returns True if written."""
    changed = query(
        conn, "UPDATE charging_processes SET cost = %s WHERE id = %s AND cost IS NOT DISTINCT FROM %s",
        (amount, session["id"], session["cost"]))
    if changed:
        note_cost(conn, session["id"], amount, source, detail)
    return bool(changed)


def note_cost(conn, process_id, amount, source, detail):
    query(conn, """
        INSERT INTO charge_costs.costs (charging_process_id, source, amount, detail)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (charging_process_id) DO UPDATE
        SET source = EXCLUDED.source, amount = EXCLUDED.amount,
            detail = EXCLUDED.detail, updated_at = now()""",
          (process_id, source, amount, detail))


class Secrets:
    """Encrypted key/value store on its own connection.

    Tesla replaces the refresh token on every use, so a new one must be saved
    at once, even during a dry run that rolls everything else back.
    """

    def __init__(self, cfg):
        from cryptography.fernet import Fernet
        if not cfg.encryption_key:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        key = hashlib.sha256(b"charge-costs:" + cfg.encryption_key.encode()).digest()
        self.fernet = Fernet(base64.urlsafe_b64encode(key))
        self.cfg = cfg

    def _run(self, sql, args):
        conn = connect(self.cfg)
        try:
            result = query(conn, sql, args)
            conn.commit()
            return result
        finally:
            conn.close()

    def get(self, name):
        from cryptography.fernet import InvalidToken
        rows = self._run("SELECT value FROM charge_costs.secrets WHERE name = %s", (name,))
        if not rows:
            return None
        try:
            return self.fernet.decrypt(rows[0]["value"].encode()).decode()
        except InvalidToken:
            raise RuntimeError("the saved Tesla sign-in does not match ENCRYPTION_KEY; run: charge-costs tesla-login")

    def set(self, name, value):
        self._run("""INSERT INTO charge_costs.secrets VALUES (%s, %s)
                     ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value""",
                  (name, self.fernet.encrypt(value.encode()).decode()))
