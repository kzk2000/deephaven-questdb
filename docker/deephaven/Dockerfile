# Deephaven server + the qdb-deephaven plugin (QuestDB push subscriptions as ticking tables),
# compiled from plugin/src against the Deephaven jars inside the base image and QuestDB's
# Java client from Maven Central.
#
# Upgrade Deephaven: bump DEEPHAVEN_IMAGE; QuestDB client: bump QDB_CLIENT_VERSION; then
# `docker compose build deephaven`. A compile error means an engine API the plugin uses has
# moved: plugin/README.md "Upgrading" lists them.
ARG DEEPHAVEN_IMAGE=ghcr.io/deephaven/server-ui:43.1
ARG JDK_IMAGE=eclipse-temurin:25-jdk
ARG QDB_CLIENT_VERSION=1.3.12

FROM ${DEEPHAVEN_IMAGE} AS deephaven
# the server's jar directory (its path differs between images and versions)
RUN set -e; lib=$(dirname "$(find / -xdev -name 'deephaven-engine-table-*.jar' -print -quit)"); \
    mkdir /dhlib && cp "$lib"/*.jar /dhlib/

FROM ${JDK_IMAGE} AS build
ARG QDB_CLIENT_VERSION
# official build: bundles native libs for every platform
ADD https://repo1.maven.org/maven2/org/questdb/questdb-client/${QDB_CLIENT_VERSION}/questdb-client-${QDB_CLIENT_VERSION}.jar /qdb/questdb-client.jar
COPY --from=deephaven /dhlib /dhlib
COPY plugin/src /src
RUN javac --release 25 -nowarn -cp "/dhlib/*:/qdb/questdb-client.jar" -d /classes $(find /src/main/java -name '*.java') \
 && jar --create --file /qdb/qdb-deephaven.jar -C /classes .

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
COPY --from=build /qdb/qdb-deephaven.jar /qdb/questdb-client.jar /opt/qdb/
ENV EXTRA_CLASSPATH=/opt/qdb/qdb-deephaven.jar:/opt/qdb/questdb-client.jar
