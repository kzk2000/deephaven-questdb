# QuestDB + the qdb.pubsub plugin (push subscriptions on 9010, qdb.acl access control, qdb.tier
# cold storage), compiled from plugin/src against the exact QuestDB runtime the image runs.
#
# QuestDB itself is built from source at QUESTDB_VERSION with the patches in questdb-patches/
# (storage policies: old partitions move to Parquet and, with cold storage, to an object store;
# see STORAGE_POLICY.md and COLD_STORAGE.md).
# QUESTDB_FLAVOR=stock uses the released image unchanged (no storage policies, no cold storage), e.g.
#   docker compose build --build-arg QUESTDB_FLAVOR=stock questdb
#
# Upgrade QuestDB: bump QUESTDB_VERSION (and JDK_IMAGE if that release moved to a newer Java,
# see /app/release in the image), then `docker compose build questdb`. A patch that no longer
# applies stops the build: rebase it onto the new tag (CLAUDE.md runbook). A compile error in
# the plugin means an internal API it uses has moved: plugin/README.md "Upgrading" lists them.
ARG QUESTDB_VERSION=10.2.0
ARG JDK_IMAGE=eclipse-temurin:25.0.5.1_2-jdk@sha256:eb239215d8ac266fa3bee3a79b24274dcfb53ce7e762d24d2147685435b1aaec
ARG QUESTDB_FLAVOR=patched

FROM questdb/questdb:${QUESTDB_VERSION} AS questdb-stock

# QuestDB from source + questdb-patches/*.patch -> jlinked runtime (what the official image has at /app)
FROM ${JDK_IMAGE} AS questdb-source
ARG QUESTDB_VERSION
RUN apt-get update && apt-get install -y --no-install-recommends git maven \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch ${QUESTDB_VERSION} https://github.com/questdb/questdb.git /build/questdb
COPY questdb-patches/ /patches/
WORKDIR /build/questdb
RUN for p in /patches/*.patch; do \
      git apply --whitespace=nowarn "$p" \
      || { echo "$p does not apply to QuestDB ${QUESTDB_VERSION}: rebase it (CLAUDE.md runbook)"; exit 1; }; \
    done
# libquestdb (C) is prebuilt in the source tree. Since 10.2.0 the Rust library (libquestdbr) is
# not: Maven would build it with cargo. The patches touch no Rust, so take the released
# library of the same tag from the stock image's runtime and build with -DskipNative.
COPY --from=questdb-stock /app/lib/modules /tmp/stock-modules
RUN jimage extract --dir /tmp/stock --include 'regex:/io.questdb/io/questdb/bin/linux-x86-64/.*questdbr.*' /tmp/stock-modules \
 && cp /tmp/stock/io.questdb/io/questdb/bin/linux-x86-64/libquestdbr.so core/src/main/resources/io/questdb/bin/linux-x86-64/ \
 && rm -rf /tmp/stock /tmp/stock-modules
# compiles Java, fetches the web console, jlinks
RUN --mount=type=cache,target=/root/.m2 \
    mvn -B -q clean package -pl core -am -DskipTests -DskipNative -Djdk.lang.Process.launchMechanism=vfork \
      -P build-web-console,build-binaries
RUN mkdir /questdb-runtime \
 && tar xzf core/target/questdb-*-rt-*.tar.gz --strip-components=1 -C /questdb-runtime \
 && /questdb-runtime/bin/java --list-modules | grep -q '^io.questdb' \
 && jimage list /questdb-runtime/lib/modules | grep -q 'linux-x86-64/libquestdbr.so'

# the official image (entrypoint, gosu, user) with the patched runtime in /app
FROM questdb-stock AS questdb-patched
RUN rm -rf /app/*
COPY --from=questdb-source /questdb-runtime/ /app/

FROM questdb-${QUESTDB_FLAVOR} AS questdb

FROM ${JDK_IMAGE} AS build
# /app is QuestDB's jlinked runtime (io.questdb is a system module there): compile against it
COPY --from=questdb /app /questdb-runtime
COPY plugin/src /src
# hadolint ignore=SC2046
RUN javac --system /questdb-runtime -nowarn -d /classes $(find /src/main/java -name '*.java') \
 && jar --create --file /questdb-pubsub.jar --main-class qdb.pubsub.PubSubServerMain -C /classes .

FROM questdb
# cold storage (qdb.tier, see COLD_STORAGE.md): rclone mounts the bucket read-only, tar packs
# bootstrap snapshots. Unused unless QDB_TIER_ENABLED=true.
# (the QuestDB image is Fedora minimal)
RUN microdnf install -y rclone fuse3 tar util-linux && microdnf clean all
COPY tier-entrypoint.sh /tier-entrypoint.sh
COPY --from=build /questdb-pubsub.jar /app/plugins/questdb-pubsub.jar
EXPOSE 9010/tcp
ENTRYPOINT ["/tier-entrypoint.sh"]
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
