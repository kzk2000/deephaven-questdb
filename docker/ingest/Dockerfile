# Multi-stage build of the ingest service. Base images are pinned as tag@sha256 digest (the digest is what is
# pulled; the tag is for humans). To bump: docker buildx imagetools inspect <tag>, update both. Rust >= 1.95.

FROM rust:1.95.0-bookworm@sha256:6258907abe69656e41cd992e0b705cdcfabcbbe3db374f92ed2d47121282d4a1 AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src ./src
COPY benches ./benches
# --locked: the build never changes Cargo.lock. The cache mounts keep the registry and the target directory
# between builds; the binary is copied out because the mount is not part of the image.
# touch: cargo compares file dates, and COPY keeps the checkout's. Sources older than the last build in the cache
# (another branch or checkout) would count as unchanged and the image would silently contain the old program.
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/target \
    find src benches -name '*.rs' -exec touch {} + \
    && cargo build --release --locked --bin ingest \
    && install -D target/release/ingest /out/ingest \
    && mkdir -p /out-spool/var/spool/qdb

# glibc, libgcc and CA certificates only: no shell, no package manager, runs as uid 65532.
FROM gcr.io/distroless/cc-debian12:nonroot@sha256:9dac0a79194e45a7da0158a9c6da57b217585af0786db3845d1f0ec1a0dd182f
COPY --from=build /out/ingest /usr/local/bin/ingest
# the spool directory belongs to the service user, so a named volume mounted on it inherits that
COPY --from=build --chown=65532:65532 /out-spool/var/spool/qdb /var/spool/qdb
ENV RUST_LOG=info \
    QUESTDB_SF_DIR=/var/spool/qdb \
    FEEDS_CONFIG_DIR=/config
# `ingest healthcheck` reads the file the service refreshes every 5 s: fresh and `ok`.
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 CMD ["/usr/local/bin/ingest", "healthcheck"]
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/ingest"]
CMD ["run"]
