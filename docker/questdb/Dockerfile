# QuestDB + the qdb.pubsub plugin (push subscriptions on 9010, qdb.acl access control),
# compiled from plugin/src against the exact QuestDB runtime inside the base image.
#
# Upgrade QuestDB: bump QUESTDB_VERSION (and JDK_IMAGE if that release moved to a newer Java,
# see /app/release in the image), then `docker compose build questdb`. A compile error means
# an internal API the plugin uses has moved: plugin/README.md "Upgrading" lists them.
ARG QUESTDB_VERSION=10.0.1
ARG JDK_IMAGE=eclipse-temurin:25-jdk

FROM questdb/questdb:${QUESTDB_VERSION} AS questdb

FROM ${JDK_IMAGE} AS build
# /app is QuestDB's jlinked runtime (io.questdb is a system module there): compile against it
COPY --from=questdb /app /questdb-runtime
COPY plugin/src /src
RUN javac --system /questdb-runtime -nowarn -d /classes $(find /src/main/java -name '*.java') \
 && jar --create --file /questdb-pubsub.jar --main-class qdb.pubsub.PubSubServerMain -C /classes .

FROM questdb/questdb:${QUESTDB_VERSION}
COPY --from=build /questdb-pubsub.jar /app/plugins/questdb-pubsub.jar
EXPOSE 9010/tcp
# The stock docker-entrypoint.sh JVM flags, plus the plugin on the module path and its main
# class (starts QuestDB's ServerMain unchanged, then the pub/sub endpoint). On upgrades, diff
# these flags against the new image's /docker-entrypoint.sh.
CMD ["/app/bin/java", "-ea", "-Dnoebug", "-XX:+UseParallelGC", \
     "--sun-misc-unsafe-memory-access=allow", "--enable-native-access=io.questdb", \
     "--add-opens=java.base/java.lang=io.questdb", "--add-opens=java.base/java.lang.reflect=io.questdb", \
     "--add-opens=java.base/java.nio=io.questdb", "--add-opens=java.base/java.time.zone=io.questdb", \
     "--add-exports=java.base/jdk.internal.vm=io.questdb", \
     "-XX:ErrorFile=/var/lib/questdb/db/hs_err_pid+%p.log", "-Dout=/var/lib/questdb/conf/log.conf", \
     "-p", "/app/plugins/questdb-pubsub.jar", "-m", "qdb.pubsub/qdb.pubsub.PubSubServerMain", \
     "-d", "/var/lib/questdb", "-f"]
