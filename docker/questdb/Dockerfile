# QuestDB 10.0.1 + qdb.pubsub, as a drop-in for questdb/questdb:10.0.1.
# The plugin is compiled against QuestDB internals: keep this tag and the jar's build in lockstep.
#
#   docker build -t questdb-pubsub:10.0.1 -f docker/Dockerfile target/
#
FROM questdb/questdb:10.0.1
COPY questdb-pubsub.jar /app/plugins/questdb-pubsub.jar
EXPOSE 9010/tcp
# Same JVM flags as the stock docker-entrypoint.sh, plus the plugin on the module path and
# its main class (which starts QuestDB's ServerMain unchanged, then the pub/sub endpoint).
CMD ["/app/bin/java", "-ea", "-Dnoebug", "-XX:+UseParallelGC", \
     "--sun-misc-unsafe-memory-access=allow", "--enable-native-access=io.questdb", \
     "--add-opens=java.base/java.lang=io.questdb", "--add-opens=java.base/java.lang.reflect=io.questdb", \
     "--add-opens=java.base/java.nio=io.questdb", "--add-opens=java.base/java.time.zone=io.questdb", \
     "--add-exports=java.base/jdk.internal.vm=io.questdb", \
     "-XX:ErrorFile=/var/lib/questdb/db/hs_err_pid+%p.log", "-Dout=/var/lib/questdb/conf/log.conf", \
     "-p", "/app/plugins/questdb-pubsub.jar", "-m", "qdb.pubsub/qdb.pubsub.PubSubServerMain", \
     "-d", "/var/lib/questdb", "-f"]
