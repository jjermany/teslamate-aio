# TeslaMate all-in-one: PostgreSQL + TeslaMate + Grafana (with the TeslaMate
# dashboards) + TeslaMateApi + a private Mosquitto broker in a single
# container, managed by supervisord.
#
# Everything is copied out of the official images, so updating means
# rebuilding with newer tags. Written to also work with the classic Docker
# builder (no BuildKit-only syntax), so it builds directly on Unraid.

ARG TESLAMATE_TAG=latest
ARG GRAFANA_VERSION=13.3.1
ARG POSTGRES_TAG=19-trixie
ARG TESLAMATE_API_TAG=latest

FROM teslamate/teslamate:${TESLAMATE_TAG} AS teslamate
FROM teslamate/grafana:${TESLAMATE_TAG} AS tm-grafana
# Ubuntu variant on purpose: the default Grafana image is Alpine (musl) and its
# binary would not run on this Debian (glibc) base.
FROM grafana/grafana:${GRAFANA_VERSION}-ubuntu AS grafana
# TeslaMateApi is a static Go binary, so it runs unchanged on this base.
FROM tobiasehlert/teslamateapi:${TESLAMATE_API_TAG} AS teslamateapi

FROM postgres:${POSTGRES_TAG}

# TeslaMate runtime libraries (same set as upstream's runtime image) plus
# supervisord, Mosquitto and the Python modules of the charging cost add-on. dash runs TeslaMate's own entrypoint script.
# The previous Postgres major version's server is installed too, so that the
# entrypoint can pg_upgrade a database folder created by the previous image.
RUN PG_PREVIOUS=$((PG_MAJOR - 1)) \
    && apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
        ca-certificates dash libodbc2 libsctp1 libssl3t64 libstdc++6 mosquitto supervisor tzdata \
        python3-psycopg2 python3-cryptography \
        "postgresql-$PG_PREVIOUS" \
    && test -x "/usr/lib/postgresql/$PG_PREVIOUS/bin/pg_ctl" \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 --system teslamate \
    && useradd --uid 10000 --system --gid teslamate --home-dir /opt/app --shell /usr/sbin/nologin teslamate \
    && groupadd --gid 472 --system grafana \
    && useradd --uid 472 --system --gid grafana --home-dir /usr/share/grafana --shell /usr/sbin/nologin grafana

# --- TeslaMate (release + upstream entrypoint, which waits for the DB and migrates)
COPY --from=teslamate /opt/app /opt/app
COPY --from=teslamate /entrypoint.sh /opt/teslamate-entrypoint.sh
RUN mkdir -p /opt/app/.srtm_cache \
    && chown -R teslamate:teslamate /opt/app \
    && chmod 555 /opt/teslamate-entrypoint.sh

# --- Grafana binary and assets (Ubuntu build), then TeslaMate's provisioning
COPY --from=grafana /usr/share/grafana /usr/share/grafana
COPY --from=grafana /etc/grafana /etc/grafana
COPY --from=tm-grafana /etc/grafana/provisioning/datasources/ /etc/grafana/provisioning/datasources/
COPY --from=tm-grafana /etc/grafana/provisioning/dashboards/ /etc/grafana/provisioning/dashboards/
COPY --from=tm-grafana /dashboards /dashboards
COPY --from=tm-grafana /dashboards_internal /dashboards_internal
COPY --from=tm-grafana /dashboards_reports /dashboards_reports
COPY --from=tm-grafana /usr/share/grafana/public/build/img/fav32.png /usr/share/grafana/public/build/img/fav32.png
COPY --from=tm-grafana /usr/share/grafana/public/build/img/apple-touch-icon.png /usr/share/grafana/public/build/img/apple-touch-icon.png
COPY --from=tm-grafana /usr/share/grafana/public/build/img/grafana_icon.svg /usr/share/grafana/public/build/img/grafana_icon.svg
COPY --from=tm-grafana /usr/share/doc/teslamate/ /usr/share/doc/teslamate/
# Upstream also overwrites the hashed copy of the logo that the UI actually loads.
RUN LOGO_PATH=$(find /usr/share/grafana/public/build/static/img/ -type f -name 'grafana_icon.*.svg' | head -n 1) \
    && if [ -n "$LOGO_PATH" ]; then cp /usr/share/grafana/public/build/img/grafana_icon.svg "$LOGO_PATH"; fi \
    && mkdir -p /var/lib/grafana/plugins /var/log/grafana \
    && chown -R grafana:grafana /var/lib/grafana /var/log/grafana \
    && chmod -R a+rX /usr/share/grafana /etc/grafana /dashboards /dashboards_internal /dashboards_reports

# --- TeslaMateApi (REST API for Home Assistant and others)
COPY --from=teslamateapi /opt/app/app /opt/teslamateapi/teslamateapi
RUN chmod 555 /opt/teslamateapi/teslamateapi

# --- Charging cost add-on (off unless CHARGE_COSTS_ENABLED=true)
COPY rootfs/charge-costs/chargecosts /opt/charge-costs/chargecosts
COPY rootfs/charge-costs/charge-costs /usr/local/bin/charge-costs
COPY rootfs/charge-costs/dashboards/ /dashboards/
RUN chmod 755 /usr/local/bin/charge-costs \
    && chmod -R a+rX /opt/charge-costs /dashboards

COPY rootfs/supervisord.conf /etc/supervisord.conf
COPY rootfs/entrypoint.sh /usr/local/bin/aio-entrypoint.sh
RUN chmod 755 /usr/local/bin/aio-entrypoint.sh

ENV LANG=C.UTF-8 \
    SRTM_CACHE=/opt/app/.srtm_cache \
    DISABLE_MQTT=false     MQTT_HOST=127.0.0.1     TESLAMATE_HOST=127.0.0.1     TESLAMATE_PORT=4000     GIN_MODE=release \
    DATABASE_HOST=127.0.0.1 \
    DATABASE_PORT=5432 \
    DATABASE_SSL_MODE=disable \
    DATABASE_USER=teslamate \
    DATABASE_NAME=teslamate \
    GF_PATHS_CONFIG=/etc/grafana/grafana.ini \
    GF_PATHS_DATA=/var/lib/grafana \
    GF_PATHS_HOME=/usr/share/grafana \
    GF_PATHS_LOGS=/var/log/grafana \
    GF_PATHS_PLUGINS=/var/lib/grafana/plugins \
    GF_PATHS_PROVISIONING=/etc/grafana/provisioning \
    GF_ANALYTICS_REPORTING_ENABLED=false \
    GF_ANALYTICS_CHECK_FOR_UPDATES=false \
    GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false \
    GF_ANALYTICS_FEEDBACK_LINKS_ENABLED=false \
    GF_AUTH_ANONYMOUS_ENABLED=false \
    GF_AUTH_BASIC_ENABLED=false \
    GF_SECURITY_ADMIN_PASSWORD=admin \
    GF_SECURITY_ADMIN_USER=admin \
    GF_SECURITY_ALLOW_EMBEDDING=true \
    GF_SECURITY_DISABLE_GRAVATAR=true \
    GF_DATABASE_HIGH_AVAILABILITY=false \
    GF_USERS_ALLOW_SIGN_UP=false \
    GF_USERS_DEFAULT_LANGUAGE=detect \
    GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/dashboards_internal/home.json \
    GF_DATE_FORMATS_USE_BROWSER_LOCALE=true \
    GF_PLUGINS_PREINSTALL_DISABLED=true \
    GF_UNIFIED_ALERTING_ENABLED=false \
    GF_METRICS_ENABLED=false \
    GF_RECORDING_RULES_ENABLED=false \
    GF_CLOUD_MIGRATION_ENABLED=false \
    GF_FEATURE_TOGGLES_provisioning=false \
    GF_FEATURE_TOGGLES_splashScreen=false \
    GF_FEATURE_TOGGLES_dashboardNewLayouts=false

# PGDATA comes from the postgres image (/var/lib/postgresql/<major>/docker),
# so mount the host folder at /var/lib/postgresql, as upstream's compose does.
VOLUME ["/var/lib/postgresql", "/var/lib/grafana"]
EXPOSE 4000 3000 8080 1883

HEALTHCHECK --interval=60s --timeout=5s --start-period=120s --retries=3 \
    CMD bash -c 'pg_isready -q -h 127.0.0.1 && exec 3<>/dev/tcp/127.0.0.1/4000 && exec 4<>/dev/tcp/127.0.0.1/3000 && exec 5<>/dev/tcp/127.0.0.1/8080'

STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/aio-entrypoint.sh"]
CMD []
