"""Runs the add-on against a throwaway PostgreSQL and fake web services."""
import http.server
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone

import psycopg2
import pytest

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "rootfs/charge-costs"))
PG_BIN = sorted(pathlib.Path("/usr/lib/postgresql").glob("*/bin"))[-1]
VIN = "5YJ3E1EA0LF000001"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(scope="session")
def pg(tmp_path_factory):
    base = pathlib.Path("/tmp/charge-costs-pg")
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir()
    as_pg = []
    if os.getuid() == 0:
        shutil.chown(base, "postgres")
        as_pg = ["runuser", "-u", "postgres", "--"]
    run = lambda *a: subprocess.run([*as_pg, *map(str, a)], check=True, stdout=subprocess.DEVNULL, cwd="/tmp")
    run(PG_BIN / "initdb", "-D", base / "d", "-U", "teslamate", "-A", "trust")
    run(PG_BIN / "pg_ctl", "-D", base / "d", "-w", "-l", base / "log",
        "-o", f"-p 54329 -k {base} -c timezone=America/Chicago", "start")
    yield
    run(PG_BIN / "pg_ctl", "-D", base / "d", "-m", "immediate", "stop")


class Web(http.server.BaseHTTPRequestHandler):
    routes, calls = {}, []

    def handle_any(self):
        url = urllib.parse.urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        call = dict(path=url.path, query=dict(urllib.parse.parse_qsl(url.query)),
                    form=dict(urllib.parse.parse_qsl(body)), auth=self.headers.get("Authorization"))
        self.calls.append(call)
        answer = self.routes.get(url.path, (404, {}))
        if callable(answer):
            answer = answer(call)
        code, data = answer if isinstance(answer, tuple) else (200, answer)
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    do_GET = do_POST = handle_any

    def log_message(self, *a):
        pass


@pytest.fixture(scope="session")
def web_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Web)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


class World:
    def __init__(self, conn, url):
        self.conn, self.url, self.web = conn, url, Web

    def sql(self, q, *args):
        with self.conn.cursor() as c:
            c.execute(q, args)
            return c.fetchall() if c.description else None

    def session(self, start=None, minutes=22, kwh=18.0, lat=33.03, lon=-96.51, state="Texas",
                tesla=False, dc=True, cost=None, geofence=None, vin=VIN):
        start = start or NOW - timedelta(hours=2)
        car = self.sql("SELECT id FROM cars WHERE vin = %s", vin)
        car = car[0][0] if car else self.sql("INSERT INTO cars (vin) VALUES (%s) RETURNING id", vin)[0][0]
        pos = self.sql("INSERT INTO positions (latitude, longitude) VALUES (%s, %s) RETURNING id", lat, lon)[0][0]
        adr = self.sql("INSERT INTO addresses (name, state) VALUES ('Somewhere', %s) RETURNING id", state)[0][0]
        naive = start.astimezone(timezone.utc).replace(tzinfo=None)
        sid = self.sql("""INSERT INTO charging_processes (car_id, position_id, address_id, geofence_id, start_date,
            end_date, charge_energy_added, charge_energy_used, duration_min, cost)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""", car, pos, adr, geofence, naive,
                       naive + timedelta(minutes=minutes), kwh, None, minutes, cost)[0][0]
        self.sql("INSERT INTO charges (charging_process_id, date, charger_power, fast_charger_present, "
                 "fast_charger_brand, fast_charger_type) VALUES (%s,%s,50,%s,%s,%s)", sid, naive, dc,
                 "Tesla" if tesla else "<invalid>", "Tesla" if tesla else "Combo")
        return sid

    def cost(self, sid):
        value = self.sql("SELECT cost FROM charging_processes WHERE id = %s", sid)[0][0]
        return None if value is None else float(value)

    def source(self, sid):
        rows = self.sql("SELECT source FROM charge_costs.costs WHERE charging_process_id = %s", sid)
        return rows[0][0] if rows else None


@pytest.fixture
def world(pg, web_server, monkeypatch):
    for k, v in dict(DATABASE_HOST="127.0.0.1", DATABASE_PORT="54329", DATABASE_USER="teslamate",
                     DATABASE_NAME="teslamate", TZ="America/Chicago", ENCRYPTION_KEY="k",
                     PRICE_FEED_URL=web_server + "/feed", DCFC_API_URL=web_server + "/dcfc",
                     TESLA_FLEET_API_URL=web_server, TESLA_REDIRECT_URI="https://car.example.com/callback").items():
        monkeypatch.setenv(k, v)
    for k in ("DCFC_API_KEY", "RECEIPT_IMAP_USER", "RECEIPT_IMAP_PASSWORD", "TESLA_CLIENT_ID",
              "CHARGE_COSTS_TAX_PERCENT"):
        monkeypatch.delenv(k, raising=False)
    from chargecosts import db, tesla
    from chargecosts.config import Config
    monkeypatch.setattr(tesla, "TOKEN_URL", web_server + "/token")
    admin = psycopg2.connect(host="127.0.0.1", port=54329, user="teslamate", dbname="postgres")
    admin.autocommit = True
    admin.cursor().execute("DROP DATABASE IF EXISTS teslamate WITH (FORCE)")
    admin.cursor().execute("CREATE DATABASE teslamate")
    admin.close()
    conn = psycopg2.connect(host="127.0.0.1", port=54329, user="teslamate", dbname="teslamate")
    conn.autocommit = True
    conn.cursor().execute((HERE / "schema.sql").read_text())
    c = db.connect(Config())
    db.prepare(c)
    db.prepare(c)  # must be repeatable
    c.close()
    Web.routes, Web.calls = {}, []
    yield World(conn, web_server)
    conn.close()
