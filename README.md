# TeslaMate all-in-one for Unraid

One container that runs PostgreSQL, TeslaMate, Grafana (with the TeslaMate
dashboards) and [TeslaMateApi](https://github.com/tobiasehlert/teslamateapi)
(a REST API, for example for Home Assistant). It copies the official upstream builds into a single image and
runs them under supervisord, so nothing in TeslaMate itself is modified.

## Image

GitHub Actions builds the image and publishes it as
`ghcr.io/jjermany/teslamate-aio` ([workflow](.github/workflows/build.yml)).
It runs on every push to `main`, every Monday (to pick up new upstream
releases), and on demand from the Actions tab ("Run workflow", where you can
also pick a TeslaMate tag). Each build is smoke-tested before it is pushed:
the container must start, TeslaMate, Grafana and TeslaMateApi must answer,
Grafana's TeslaMate datasource must reach the database, and TeslaMate must
connect to MQTT.

The Monday build starts from scratch (no build cache) and picks up:

- the newest TeslaMate release and its dashboards (`latest` tags);
- the newest TeslaMateApi release (`latest` tag);
- the Grafana release that upstream's Grafana image ships;
- the PostgreSQL version upstream's install guide uses, including new major
  versions (see below), plus minor releases;
- Debian security updates (`apt-get upgrade`).

Dependabot opens pull requests when the GitHub Actions used by the workflow
have new versions.

### PostgreSQL major upgrades

When upstream moves to a new PostgreSQL major version, the next weekly image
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
