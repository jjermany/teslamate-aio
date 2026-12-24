"""charge-costs command."""
import argparse
import logging
import sys
import time

from . import db, web
from .config import Config

log = logging.getLogger("charge-costs")
IMPORT_WAIT = 60  # seconds that import-receipt waits for a pass that is running


def serve(cfg):
    if cfg.enabled:
        log.info("on; receipts: %s, Tesla billing: %s, hourly prices: %s",
                 cfg.mail_user if cfg.mail_enabled else "off", "on" if cfg.tesla_enabled else "off",
                 "on" if cfg.dcfc_key else "off (free daily feed)")
    else:
        log.info("off (set CHARGE_COSTS_ENABLED=true to fill in charging costs)")
    from .engine import Engine
    engine, problem = None, None
    while True:
        try:
            if engine is None:
                conn = db.connect(cfg)
                ready = db.query(conn, "SELECT to_regclass('public.charging_processes') AS t")[0]["t"]
                if ready:
                    db.prepare(conn)
                conn.close()
                if not ready:
                    raise RuntimeError("waiting for TeslaMate to create its tables")
                if not cfg.enabled:
                    # Its tables are there, empty, for the "Charge Cost
                    # Sources" dashboard, which is installed either way.
                    return 0
                engine = Engine(cfg)
            engine.run()
            problem = None
        except Exception as e:
            if str(e) != problem:
                problem = str(e)
                log.warning("%s; trying again", problem.strip())
            if engine:
                # Only the database connection is replaced. The engine knows
                # when Tesla, the mailbox and each price were last asked, so
                # an error that lasts does not make it ask them more often.
                engine.close()
            time.sleep(15)
            continue
        time.sleep(cfg.interval)


def run_once(cfg, dry_run):
    from .engine import Engine
    # Typed in by the user: every bill that is still needed is searched for
    # again now, whatever the back-off says.
    engine = Engine(cfg, dry_run, by_hand=True)
    try:
        engine.run()
    finally:
        engine.close()


def status(cfg):
    conn = db.connect(cfg)
    print("Recent sessions")
    for s in db.query(conn, """
            SELECT cp.id, to_char(cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %s, 'YYYY-MM-DD HH24:MI') AS at,
                   cp.cost, l.source, l.amount, l.detail
            FROM charging_processes cp LEFT JOIN charge_costs.costs l ON l.charging_process_id = cp.id
            WHERE cp.end_date IS NOT NULL ORDER BY cp.start_date DESC LIMIT 15""", (str(cfg.tz),)):
        ours = s["source"] and s["amount"] == s["cost"]
        source = s["source"] if ours else ("-" if s["cost"] is None else "entered by hand or geofence")
        cost = "" if s["cost"] is None else f"{s['cost']:.2f}"
        print(f"  {s['id']:>6}  {s['at']}  {cost:>8}  {source:<12} {(s['detail'] or '') if ours or s['cost'] is None else ''}")
    pending = db.query(conn, "SELECT * FROM charge_costs.bills WHERE status = 'pending' ORDER BY started_at DESC LIMIT 20")
    if pending:
        print("Bills without a session")
        for b in pending:
            print(f"  {b['started_at'].astimezone(cfg.tz):%Y-%m-%d %H:%M}  {b['total']:>8}  {b['source']}, "
                  f"{b['station']}: {b['reason']}")
    odd = db.query(conn, "SELECT * FROM charge_costs.mail_seen WHERE result LIKE 'failed%' "
                         "ORDER BY seen_at DESC LIMIT 10")
    for m in odd:
        print(f"  email {m['message_key']}: {m['result']}")
    other = db.query(conn, "SELECT count(*) AS n FROM charge_costs.mail_seen WHERE result = 'unsupported'")[0]["n"]
    if other:
        print(f"  {other} email(s) that look like charging receipts could not be used; the log says why")
    conn.close()


def import_receipt(cfg, path):
    from .engine import Engine
    from .mailbox import parse_bytes
    raw = sys.stdin.buffer.read() if path == "-" else open(path, "rb").read()
    engine = Engine(cfg)
    try:
        # Not while a pass is matching bills: both would work on the same ones.
        if not engine.lock(IMPORT_WAIT):
            raise RuntimeError("another run is in progress; try again in a minute")
    except BaseException:
        engine.close()
        raise
    try:
        r = engine.add_receipt(parse_bytes(raw))
        engine.commit()
        print(f"{', '.join(filter(None, (r.network, r.station)))}: {r.kwh} kWh, {r.total} {r.currency or cfg.currency}, "
              + (f"on {r.started_at.astimezone(cfg.tz):%Y-%m-%d}" if r.date_only else
                 f"started {r.started_at.astimezone(cfg.tz):%Y-%m-%d %H:%M}"))
        engine.match_bills()
    finally:
        try:
            engine.unlock()
        finally:
            engine.close()


def mail_test(cfg):
    from datetime import datetime, timedelta, timezone
    from . import receipts
    from .mailbox import Mailbox
    if not cfg.mail_enabled:
        raise RuntimeError("set RECEIPT_IMAP_USER and RECEIPT_IMAP_PASSWORD first")
    with Mailbox(cfg) as box:
        first = datetime.now(timezone.utc).date() - timedelta(days=cfg.lookback_days)
        found = list(box.candidates([(first, None)]))
    known = [h for _, _, h, _ in found if receipts.find_parser(h["From"], h["Subject"])]
    print(f"Signed in to {cfg.mail_host} as {cfg.mail_user}, folder {box.folder}.")
    print(f"{len(known)} receipt(s) from Walmart or IONNA in the last {cfg.lookback_days} days:")
    for h in known:
        print(f"  {h['Date']}  {h['From']}  {h['Subject']}")
    # Other mail is not listed: most of it has nothing to do with charging.
    print(f"{len(found) - len(known)} other email(s) mention charging or kWh. They are read only while a session "
          "needs a receipt, and used only if they are the receipt of one charging session.")


def _tesla(cfg):
    from .tesla import Tesla
    if not (cfg.tesla_client_id and cfg.tesla_client_secret):
        raise RuntimeError("set TESLA_CLIENT_ID and TESLA_CLIENT_SECRET first")
    return Tesla(cfg, db.Secrets(cfg))


def _domain(domain):
    import re
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", domain, re.I):
        raise RuntimeError(f"{domain!r} is not a domain name such as car.example.com")
    return domain.lower()


def _remember(store, domain):
    """The sign-in comes back to https://<domain>/callback."""
    store.set("tesla_domain", domain)


def tesla_key(cfg, domain):
    """Creates the key pair Tesla asks every app for, and shows how to host it."""
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import ec
    from .tesla import KEY_PATH
    store = db.Secrets(cfg)
    domain = _domain(domain)
    _remember(store, domain)
    pem = store.get("tesla_private_key")
    if pem:
        key = s.load_pem_private_key(pem.encode(), None)
    else:
        key = ec.generate_private_key(ec.SECP256R1())
        store.set("tesla_private_key", key.private_bytes(
            s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()).decode())
    public = key.public_key().public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo).decode().strip()
    print(f"""Publish this public key at https://{domain}{KEY_PATH}
Any web server works. With Caddy, add this to your Caddyfile and reload Caddy:

{domain} {{
handle {KEY_PATH} {{
header Content-Type application/x-pem-file
respond <<PEM
{public}
PEM 200
}}
handle {{
respond 404
}}
}}

WARNING: this example answers 404 for every other page on {domain}. Use it as it is only for a
domain that serves nothing else. If {domain} already has a site in your Caddyfile, add only the
first "handle" block to that site.

Then run: charge-costs tesla-setup {domain}""")


def public_key_online(domain):
    """Tesla fetches the app's public key from the domain. Any valid key there will do."""
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import ec
    from .tesla import KEY_PATH
    url = f"https://{domain}{KEY_PATH}"
    how = f"charge-costs tesla-key {domain} creates a key and shows how to publish it"
    try:
        pem = web.request(url, raw=True)
    except web.HttpError as e:
        raise RuntimeError(f"the public key is not online yet ({e}); {how}") from None
    try:
        key = s.load_pem_public_key(pem.encode())
    except Exception:
        raise RuntimeError(f"{url} does not show a public key; {how}") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise RuntimeError(f"the key at {url} is not the kind Tesla asks for (EC, prime256v1); {how}")
    return url


def tesla_register(cfg, domain):
    tesla = _tesla(cfg)
    domain = _domain(domain)
    public_key_online(domain)
    tesla.register(domain)
    _remember(tesla.store, domain)
    print("Registered. Next: charge-costs tesla-login")


def _login(tesla):
    state, url = tesla.login_url()
    print(f"""Open this address and sign in to Tesla:

{url}

Your browser then goes to {tesla.redirect_uri}, which shows an error. That is expected.
Copy the whole address from the address bar and paste it here.
""")
    tesla.finish_login(input("Address: "), state)
    print("Signed in. Test it with: charge-costs run --dry-run")


def tesla_login(cfg):
    _login(_tesla(cfg))


def tesla_setup(cfg, domain):
    """Key online, domain registered, signed in: each step is checked, and all can be done again."""
    tesla = _tesla(cfg)
    domain = _domain(domain)
    print(f"1. Public key: found at {public_key_online(domain)}")
    tesla.register(domain)
    _remember(tesla.store, domain)  # not before: a mistyped domain fails above
    print(f"2. Registered {domain} with Tesla.")
    if tesla.signed_in():
        print("3. Already signed in to Tesla. To sign in again: charge-costs tesla-login")
        return
    print("3. Sign in:\n")
    _login(tesla)


def main(argv=None):
    p = argparse.ArgumentParser(prog="charge-costs", description="Fills in TeslaMate charging costs.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="keep running (used by the container)")
    r = sub.add_parser("run", help="run once now, and search again for every bill that is still needed")
    r.add_argument("--dry-run", action="store_true", help="show what would change, save nothing")
    sub.add_parser("status", help="where each cost came from")
    sub.add_parser("mail-test", help="check the mailbox sign-in and list receipts")
    i = sub.add_parser("import-receipt", help="read one saved email (.eml)")
    i.add_argument("file", help="path, or - for standard input")
    for name, text in (("tesla-key", "create the key Tesla asks for and show how to publish it"),
                       ("tesla-setup", "check the published key, register your domain and sign in to Tesla"),
                       ("tesla-register", "only register your domain")):
        sub.add_parser(name, help=text).add_argument("domain")
    sub.add_parser("tesla-login", help="only sign in to Tesla")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="[charge-costs] %(message)s", stream=sys.stdout)
    cfg = Config()
    if args.cmd == "serve":
        return serve(cfg)
    try:
        conn = db.connect(cfg)
        if not db.query(conn, "SELECT to_regclass('public.charging_processes') AS t")[0]["t"]:
            raise RuntimeError("TeslaMate has not created its tables yet")
        db.prepare(conn)
        conn.close()
        domain = getattr(args, "domain", "").removeprefix("https://").strip("/")
        {"run": lambda: run_once(cfg, args.dry_run), "status": lambda: status(cfg),
         "mail-test": lambda: mail_test(cfg), "import-receipt": lambda: import_receipt(cfg, args.file),
         "tesla-key": lambda: tesla_key(cfg, domain), "tesla-register": lambda: tesla_register(cfg, domain),
         "tesla-setup": lambda: tesla_setup(cfg, domain),
         "tesla-login": lambda: tesla_login(cfg)}[args.cmd]()
    except (KeyboardInterrupt, EOFError):
        return 130
    except Exception as e:
        print(f"ERROR: {str(e).strip()}", file=sys.stderr)
        return 1
    return 0
