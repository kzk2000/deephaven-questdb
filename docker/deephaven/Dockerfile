# Deephaven server + the qdb-deephaven plugin jars (common, push, tds: QuestDB push subscriptions as
# ticking tables), compiled from plugin/{common,push,tds} against the Deephaven jars inside the base image and QuestDB's
# Java client from Maven Central.
#
# Upgrade Deephaven: bump DEEPHAVEN_IMAGE; QuestDB client: bump QDB_CLIENT_VERSION; then
# `docker compose build deephaven`. A compile error means an engine API the plugin uses has
# moved: plugin/README.md "Upgrading" lists them.
ARG DEEPHAVEN_IMAGE=ghcr.io/deephaven/server-ui:43.1
ARG JDK_IMAGE=eclipse-temurin:25.0.5.1_2-jdk@sha256:eb239215d8ac266fa3bee3a79b24274dcfb53ce7e762d24d2147685435b1aaec
ARG QDB_CLIENT_VERSION=1.3.12
# sha256 of questdb-client-<QDB_CLIENT_VERSION>.jar on Maven Central: update with the version
# (curl -sL <jar url>.sha256); base images are pinned as exact tag@sha256 digest
ARG QDB_CLIENT_SHA256=bf0ed955b7024c8dd0c1454ecd3e7a2654e5c32609a2113d5ac57c0e8f7991f7

FROM ${DEEPHAVEN_IMAGE} AS deephaven
# the server's jar directory (its path differs between images and versions)
RUN set -e; lib=$(dirname "$(find / -xdev -name 'deephaven-engine-table-*.jar' -print -quit)"); \
    mkdir /dhlib && cp "$lib"/*.jar /dhlib/

FROM ${JDK_IMAGE} AS build
ARG QDB_CLIENT_VERSION
ARG QDB_CLIENT_SHA256
# official build: bundles native libs for every platform
ADD --checksum=sha256:${QDB_CLIENT_SHA256} https://repo1.maven.org/maven2/org/questdb/questdb-client/${QDB_CLIENT_VERSION}/questdb-client-${QDB_CLIENT_VERSION}.jar /qdb/questdb-client.jar
COPY --from=deephaven /dhlib /dhlib
COPY plugin/common /src/common
COPY plugin/push /src/push
COPY plugin/tds /src/tds
# one jar per function, in dependency order: push and tds depend on common, not on each other
# hadolint ignore=SC2046
RUN set -e; mkdir /classes; CP="/dhlib/*:/qdb/questdb-client.jar"; \
    for m in common push tds; do \
      [ -d /src/$m/src/main/java ] || continue; \
      javac --release 25 -nowarn -cp "$CP" -d /classes/$m $(find /src/$m/src/main/java -name '*.java'); \
      jar --create --file /qdb/qdb-deephaven-$m.jar -C /classes/$m .; \
      if [ $m = common ]; then CP="$CP:/qdb/qdb-deephaven-common.jar"; fi; \
    done

FROM ${DEEPHAVEN_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONPATH="${PYTHONPATH}:/data/storage/notebooks:/data/storage/notebooks/lib"

# Only what the notebooks use; exact versions are in constraints.txt so a rebuild cannot
# change behaviour (SQLAlchemy 2.1 silently changed the default postgresql:// driver once).
#   questdb       QWP reads (qdb_qwp.py)
#   connectorx    optional Postgres-wire fallback for static snapshots (qdb.py transport="pg")
#   SQLAlchemy +
#   psycopg2      live-backend queries via get_engine() (postgresql+psycopg2://)
#   tradingview   TradingView charts (trades_chart_live.py)
# pyarrow, pandas, numpy and matplotlib come with the Deephaven base image.
COPY constraints.txt /tmp/constraints.txt
RUN pip install --no-cache-dir -c /tmp/constraints.txt \
    questdb \
    connectorx \
    SQLAlchemy \
    psycopg2-binary \
    deephaven-plugin-tradingview-lightweight

COPY ./config/deephaven.prop /opt/deephaven/config/deephaven.prop

# QuestDB push subscriptions ingested in Java (qdb_java.py): the plugin plus QuestDB's Java client
COPY --from=build /qdb/qdb-deephaven-common.jar /qdb/qdb-deephaven-push.jar /qdb/qdb-deephaven-tds.jar /qdb/questdb-client.jar /opt/qdb/
ENV EXTRA_CLASSPATH=/opt/qdb/qdb-deephaven-common.jar:/opt/qdb/qdb-deephaven-push.jar:/opt/qdb/qdb-deephaven-tds.jar:/opt/qdb/questdb-client.jar
