# TeslaMate all-in-one for Unraid

One container that runs PostgreSQL, TeslaMate, Grafana (with the TeslaMate
dashboards) and [TeslaMateApi](https://github.com/tobiasehlert/teslamateapi)
(a REST API, for example for Home Assistant). It copies the official upstream builds into a single image and
runs them under supervisord, so nothing in TeslaMate itself is modified.

## Image

GitHub Actions builds the image and publishes it as
`ghcr.io/jjermany/teslamate-aio` ([workflow](.github/workflows/build.yml)).
It runs on every push to `main`, whenever a daily check finds something new
upstream, and on demand from the Actions tab ("Run workflow", where you can
also pick a TeslaMate tag). Each build is smoke-tested before it is pushed:
the container must start, TeslaMate, Grafana and TeslaMateApi must answer,
Grafana's TeslaMate datasource must reach the database, and TeslaMate must
connect to MQTT. The charging cost add-on is tested against TeslaMate's tables.

The daily check compares the upstream images with the ones the published image
was built from. If nothing changed, it stops there and you see no update.
Otherwise it builds from scratch (no build cache) and picks up:

- the newest TeslaMate release and its dashboards (`latest` tags);
- the newest TeslaMateApi release (`latest` tag);
- the Grafana release that upstream's Grafana image ships;
- the PostgreSQL version upstream's install guide uses, including new major
  versions (see below), plus minor releases;
- Debian security updates (`apt-get upgrade`). These alone don't trigger a
  build, so the image is also rebuilt every 30 days.

Dependabot opens pull requests when the GitHub Actions used by the workflow
have new versions.

### PostgreSQL major upgrades

When upstream moves to a new PostgreSQL major version, the next image
moves with it (one major version per build, never down), and the container
upgrades your database on its first start:

1. it checks the old database and makes a converted copy with `pg_upgrade`
   in a new folder next to it (for example `20/docker` beside `19/docker`);
2. it starts the copy and checks it: same databases, extensions updated,
   planner statistics refreshed;
3. only then does the copy take over, and the old version's folder is deleted.

Every build tests this: it fills a database on the previous major version,
crashes that container, and checks that the new image upgrades it with the
data intact.

The upgrade needs free space for a second copy of the database while it runs
and adds a minute or so to that first start (watch the container log). If it
fails, the old folder is left exactly as it was, `pg_upgrade`'s logs are kept
in a `pg_upgrade_logs_<date>` folder in the database folder, and the container
stops with the reason; the previous image still works on that data. The image
upgrades from the previous major version only, so update at least once per
PostgreSQL major release (roughly yearly).

Tags: `latest`, the TeslaMate version (for example `4.5.0`), and `sha-<commit>`.

To update on Unraid: Docker tab, "Check for Updates", then apply the update.

### Building it yourself (optional)

    docker build -t teslamate-aio:latest .

Build arguments (all optional): `TESLAMATE_TAG` (default `latest`),
`GRAFANA_VERSION` (default `13.3.1`; the workflow reads it from the released
`teslamate/grafana` image, so set it to match that when building by hand),
`POSTGRES_TAG` (default `19-trixie`; the workflow follows upstream's install
guide).

## Install the container

1. Copy `unraid/teslamate-aio.xml` to `/boot/config/plugins/dockerMan/templates-user/` on the server
   (for example `wget -P /boot/config/plugins/dockerMan/templates-user/ https://raw.githubusercontent.com/jjermany/teslamate-aio/main/unraid/teslamate-aio.xml`).
2. Docker tab, Add Container, choose **TeslaMate-AIO** from the template list.
3. Set `ENCRYPTION_KEY` to a long random string and save a copy of it somewhere.
4. Change the host ports if 4000, 3000, 8080 or 1883 are already used by another container.
5. Apply.

The container uses the server's time zone (Settings, Date and Time); the
template has no `TZ` field.

Unraid stops a container with its own time limit, 10 seconds by default,
whatever the template says. Set Settings, Docker, "Docker stop timeout" to 60
(shown in advanced view, with the Docker service stopped), so that PostgreSQL
has time to shut down cleanly. If it is cut short no data is lost: the
database repairs itself on the next start, which then takes a little longer.

## First use

1. Open `http://<server-ip>:4000` and sign in with a Tesla access and refresh token.
2. Open `http://<server-ip>:3000` (admin / admin), set a new password.
3. In TeslaMate, Settings, URLs: set the Web App and Dashboards URLs.
4. The battery degradation views are the "Battery Health" and "Projected Range" dashboards.

## TeslaMate API

TeslaMateApi answers on port 8080 (or the host port you chose in the
template), for example `http://<server-ip>:8080/api/v1/cars`. Inside the
container TeslaMate publishes to an MQTT broker for the API.

- **Read endpoints need no token.** Anyone who can reach the port can read the
  car's status, location and history, so keep it on your home network. If you
  expose it (for example through a Cloudflare tunnel), put an access check
  such as Cloudflare Access in front of it.
- **Commands are off.** To use them, set `API_TOKEN` (32+ characters) and
  `ENABLE_COMMANDS=true`, then add a variable for each command group you want,
  for example `COMMANDS_CLIMATE=true`, `COMMANDS_CHARGING=true`,
  `COMMANDS_WAKE=true` (full list in the
  [TeslaMateApi README](https://github.com/tobiasehlert/teslamateapi#environment-variables)).
  Send the token as `Authorization: Bearer <token>`.
- `/api/v1/globalsettings` returns an error until TeslaMate's Settings → URLs
  are filled in (an upstream quirk).

## MQTT (HedgieMate notifications, Home Assistant)

By default the MQTT broker is private to the container. To let other devices
use it, for example HedgieMate's notifier or Home Assistant's MQTT
integration, set `MQTT_USERNAME` and `MQTT_PASSWORD` in the template. The
broker then answers on port 1883 (or the host port you chose) and every
client must log in with that username and password; TeslaMate and the API use
it automatically. Leave both empty to keep MQTT private.

MQTT on port 1883 is not encrypted: use it on your home network only, not
through a public tunnel. TeslaMate publishes under `teslamate/cars/<id>/...`.

## Charging costs

TeslaMate cannot know what a public fast charger billed you. This add-on fills
in the cost for you. It is off until you set `CHARGE_COSTS_ENABLED=true`.

For every finished fast charging session it uses the best cost it has:

1. **A cost you entered yourself.** Never changed.
2. **The real bill:** the network's receipt email, or Tesla's billing history
   for Superchargers. Idle and congestion fees and tax are included.
3. **An estimate** from the price posted for that charger at that hour, so
   there is a number until the bill arrives.

### Setup

1. Back up the database, then set `CHARGE_COSTS_ENABLED=true`. Estimates need
   nothing else.
2. **Receipts (optional).** Set `RECEIPT_IMAP_USER` and `RECEIPT_IMAP_PASSWORD`
   to the mailbox your receipts arrive in, then run `charge-costs mail-test`
   in the container's console. Gmail needs an
   [app password](https://myaccount.google.com/apppasswords), which needs
   2-Step Verification. The password opens the whole mailbox to this
   container; a separate mailbox that only gets forwarded receipts avoids that.
3. **Supercharger bills (optional).** On
   [developer.tesla.com](https://developer.tesla.com) create an app (free)
   with the grant type "Authorization Code and Machine-to-Machine", allowed
   origin `https://<domain>`, redirect URI `https://<domain>/callback` (the
   page does not have to exist), the scopes Vehicle Information and Vehicle
   Charging Management, and a low billing limit. Set `TESLA_CLIENT_ID` and
   `TESLA_CLIENT_SECRET`. Run `charge-costs tesla-key <domain>`, publish the
   key as it shows, then run `charge-costs tesla-setup <domain>`.
4. Run `charge-costs run --dry-run` to see what it would do, and
   `charge-costs status` to see where each cost came from.

### How it works

A price TeslaMate calculated from a geofence counts as an estimate. If a cost
is wrong, type the right one in TeslaMate; to let the add-on fill it in again,
clear the field. A bill is only used if one session fits it: started within 10
minutes, with a matching amount of energy. While a session that started at
that time is still charging, the bill waits for it (for up to 3 days, in case
TeslaMate never closes the session). Anything doubtful is left alone and
listed in the "Charge Cost Sources" dashboard in Grafana. The dashboard is
installed even while the add-on is off; it is then empty.

Each time the container starts, and every few minutes after that, it looks for
all fast charging sessions without a cost and fills in what it can.

Bills are only looked for while a session still needs one: a finished fast
charge with no matched bill and no cost entered by hand. A missing cost, an
estimate and a geofence price all count as needing one. When no session needs
a bill, the mailbox is not opened and Tesla is not asked.

- **Mailbox:** searched only from 1 day before to 3 days after each such
  session at another network, and an email that was dealt with is not
  downloaded again.
- **Tesla:** asked only for cars with a Supercharger session that needs a
  bill, and only as far back as the oldest one. A session that has its bill is
  checked again once a day (and after a restart) for 7 days, because Tesla
  adds idle and congestion fees later.
- **How often:** for the first 24 hours after a session at the normal pace
  (the mailbox every few minutes; Tesla every 10 minutes in the first hour,
  because its bill can be a few minutes late, then hourly), then once a day until 14 days
  after it, then not at all. Sessions that were already older when you turned
  the add-on on are searched for once, up to 2 years back. This is remembered
  in the database, so a restart does not start over. A search that failed or
  was incomplete does not count and is repeated.
- **To try again now:** `charge-costs run` in the container's console searches
  for every bill that is still needed, whatever its age.

### Estimates

By default prices come from [ev-price-feed](https://github.com/mjyousse/ev-price-feed),
a free list of US fast chargers that is updated daily. It has one price for
most stations, often without the hours of cheaper periods, and only the
non-Tesla rate for Superchargers, so Superchargers are not estimated from it.

With `DCFC_API_KEY` (a [DCFC Tracker](https://dcfctracker.com/developers) Pro
key) estimates use the station's hour-by-hour schedule where the network
publishes one, and the Tesla rate at Superchargers.

Sales tax is added to estimates, except at Superchargers. The rate comes from
your newest receipt, or from `CHARGE_COSTS_TAX_PERCENT`. Sessions
older than 3 days get the price of the day they happened, if the feed has it
(it keeps about 120 days), plus the station's session fee of today. Older Supercharger sessions wait for Tesla's bill.

### Receipt emails

**Walmart** and **IONNA** have their own parser. It reads labels with the same
tolerance as the general parser below ("Start time:" or "Session started" for
"Start time", the value on the same line or the next) and checks the figures
the same way where they are printed. It also knows what is theirs: Walmart
prints the month first and the year in two figures, and the cost is for the
energy billed, not the energy delivered. Their receipts print times
without a time zone, so the zone is worked out from when the email was sent.
An email that took an hour to arrive looks like one sent at once from the
next time zone: then the start is tried both ways, first as if the email was
quick, and the other way only if no session at all started at that time.

A receipt from any other
network is read by a general parser, and its cost is labelled
"receipt (general)" with the sender's domain in the dashboard and in
`charge-costs status`.

The general parser never guesses. It uses a receipt only if all of this holds:

- It has a total, the energy in kWh, and a start time or at least a date,
  each under a label it knows (for example "Start time", "Started" or
  "Session start"; case, spacing and a trailing colon do not matter, and the
  value may be on the same line or the next).
- Dates and times can be read one way only. `03/04/2026` or `7:30` without
  AM/PM are refused.
- No field has two different values, and the figures agree: subtotal plus tax
  gives the total and kWh times price gives the subtotal, within a few cents
  and allowing for listed fees and discounts. A subtotal, tax, discount or
  unit price is never taken for the total.
- It is not a refund, a monthly statement, an account top-up or an email that
  lists more than one session. A receipt that is only in an attached PDF is
  skipped.
- Exactly one session fits it: a fast charge, not at a Supercharger, without
  a bill or a cost entered by hand, started within 10 minutes of the receipt's
  start time and with matching energy. If the receipt only has a date, exactly
  one such session on that day, and none that day still charging.

Anything else is left alone. The log says which field was missing, and
unmatched receipts are listed in the dashboard with the reason. After an
update that changes the parsers, emails that could not be read are tried once
more.

The add-on reads a mailbox over IMAP. It never marks, moves or deletes mail,
and it only connects to a server whose certificate is valid. Within the days
it searches, it looks at emails from Walmart and IONNA, emails with "charging"
in the subject and emails with "kWh" in the text, except those from Tesla.
Of an email that is not a charging receipt, nothing is logged or stored: not
its subject, its sender or its text, only a hash so that it is not downloaded
again.

At Gmail it reads "All Mail", so a receipt that a filter archived is found too
(INBOX if that folder cannot be opened, and at other mail servers).
`RECEIPT_IMAP_FOLDER` names another folder or Gmail label, and
`RECEIPT_IMAP_HOST` another server than `imap.gmail.com`.

A receipt that the search does not reach, for example one that arrived more
than 3 days after its session or in another mailbox, can be added by hand:
"Download message" in Gmail, then `charge-costs import-receipt <file>`.

### Supercharger bills

These come from Tesla's Fleet API, through your own app (step 3 of the setup).

`charge-costs tesla-setup <domain>` checks that the public key is online at
your domain, registers the domain with Tesla and signs you in. Any valid key
that is already online is fine, and the command can be run again at any time.

`charge-costs tesla-key <domain>` creates a key and prints a Caddy site that
publishes it; any web server works. **That Caddy example answers 404 for every
other page on the domain.** Use it as it is only for a domain that serves
nothing else; for a domain that already has a site, add only its first
`handle` block to that site.

The sign-in comes back to `https://<domain>/callback`. Set
`TESLA_REDIRECT_URI` only if your app uses another redirect URI.

The sign-in is stored in the database, encrypted with `ENCRYPTION_KEY`. Tesla
is asked at most once an hour (every 10 minutes in the hour after a
Supercharger session), and only as described under "Charging costs".

### Commands

Run these in the container's console: `charge-costs status` (where each cost
came from), `run` (also searches again for every bill that is still needed),
`run --dry-run`, `mail-test`, `import-receipt` (waits up to a minute if a
check is running, then asks you to try again), `tesla-key`, `tesla-setup`.
`tesla-register` and `tesla-login` do one step of `tesla-setup` each.

Less common variables: `CHARGE_COSTS_INTERVAL` (seconds between checks,
default 180), `CHARGE_COSTS_LOOKBACK_DAYS` (90, how far back `mail-test`
lists receipts),
`CHARGE_COSTS_ESTIMATE_DAYS` (3), `CHARGE_COSTS_CURRENCY` (USD).

To run the tests: `python3 -m pytest tests` (needs PostgreSQL, psycopg2 and
cryptography).

## Home Assistant

In Home Assistant, the REST integration can poll for example
`/api/v1/cars/1/status`:

```yaml
rest:
  - resource: http://<server-ip>:8080/api/v1/cars/1/status
    scan_interval: 60
    sensor:
      - name: Tesla battery level
        value_template: "{{ value_json.data.status.battery_details.battery_level }}"
        unit_of_measurement: "%"
        device_class: battery
```

## Notes

- Back up the two appdata folders and your `ENCRYPTION_KEY`.
- Database data newer than the image's PostgreSQL, or more than one major
  version older, is never touched: the container stops with a message.

## License

The files in this repository are released under the [MIT License](LICENSE).

The image also contains other projects under their own licenses,
including [TeslaMate](https://github.com/teslamate-org/teslamate) (AGPL-3.0),
[Grafana](https://github.com/grafana/grafana) (AGPL-3.0),
[TeslaMateApi](https://github.com/tobiasehlert/teslamateapi) (MIT) and
[PostgreSQL](https://www.postgresql.org/about/licence/) (PostgreSQL License).
