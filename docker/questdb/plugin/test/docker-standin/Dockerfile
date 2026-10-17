# Stand-in for questdb/questdb:10.0.1 (registry unreachable here). Mirrors the final stage of
# QuestDB 10.0.1's core/Dockerfile: official rt tarball at /app, official docker-entrypoint.sh,
# gosu, questdb user 10001. Only the base OS differs (minimal glibc rootfs instead of fedora-minimal).
FROM local/minbase:1
WORKDIR /app
COPY rt/ /app/
COPY gosu /usr/local/bin/gosu
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh /usr/local/bin/gosu && chown -R 10001:10001 /var/lib/questdb
WORKDIR /var/lib/questdb
EXPOSE 9000/tcp 8812/tcp 9009/tcp
ENTRYPOINT ["/docker-entrypoint.sh"]
