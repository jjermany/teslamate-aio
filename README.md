# TeslaMate all-in-one for Unraid

One container that runs PostgreSQL, TeslaMate and Grafana (with the TeslaMate
dashboards). It copies the official upstream builds into a single image and
runs them under supervisord, so nothing in TeslaMate itself is modified.

## Image

GitHub Actions builds the image and publishes it as
`ghcr.io/jjermany/teslamate-aio` ([workflow](.github/workflows/build.yml)).
It runs on every push to `main`, every Monday (to pick up new upstream
releases), and on demand from the Actions tab ("Run workflow", where you can
also pick a TeslaMate tag). Each build is smoke-tested before it is pushed:
the container must start, TeslaMate and Grafana must answer, and Grafana's
TeslaMate datasource must reach the database.

The Monday build starts from scratch (no build cache) and picks up:

- the newest TeslaMate release and its dashboards (`latest` tags);
- the Grafana release that upstream's Grafana image ships;
- PostgreSQL minor releases within the current major version;
- Debian security updates (`apt-get upgrade`).

A new PostgreSQL *major* version is not switched automatically, because the
new version cannot read the existing data. When upstream's install guide moves
to one, the workflow opens a GitHub issue with the migration steps. Dependabot
opens pull requests when the GitHub Actions used by the workflow have new
versions.

Tags: `latest`, the TeslaMate version (for example `4.5.0`), and `sha-<commit>`.

To update on Unraid: Docker tab, "Check for Updates", then apply the update.

### Building it yourself (optional)

    docker build -t teslamate-aio:latest .

Build arguments (all optional): `TESLAMATE_TAG` (default `latest`),
`GRAFANA_VERSION` (default `13.3.1`; the workflow reads it from the released
`teslamate/grafana` image, so set it to match that when building by hand),
`POSTGRES_TAG` (default `19-trixie`, match upstream's install docs).

## Install the container

1. Copy `unraid/teslamate-aio.xml` to `/boot/config/plugins/dockerMan/templates-user/` on the server
   (for example `wget -P /boot/config/plugins/dockerMan/templates-user/ https://raw.githubusercontent.com/jjermany/teslamate-aio/main/unraid/teslamate-aio.xml`).
2. Docker tab, Add Container, choose **TeslaMate-AIO** from the template list.
3. Set `ENCRYPTION_KEY` to a long random string and save a copy of it somewhere.
4. Change the host ports if 4000 or 3000 are already used by another container.
5. Apply.

## First use

1. Open `http://<server-ip>:4000` and sign in with a Tesla access and refresh token.
2. Open `http://<server-ip>:3000` (admin / admin), set a new password.
3. In TeslaMate, Settings, URLs: set the Web App and Dashboards URLs.
4. The battery degradation views are the "Battery Health" and "Projected Range" dashboards.

## Notes

- Back up the two appdata folders and your `ENCRYPTION_KEY`.
- The Postgres major version is fixed by the image. If you rebuild with a different
  `POSTGRES_TAG`, the container stops with a message instead of touching the data.
