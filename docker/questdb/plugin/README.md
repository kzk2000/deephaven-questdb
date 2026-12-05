# questdb-pubsub

Push subscriptions for QuestDB, served over **QuestDB's own wire protocol** (QWP over WebSocket),
so a stock QuestDB client subscribes with an ordinary query:

```python
import questdb
db = questdb.connect("ws::addr=questdb:9010;")
with db.query("SUBSCRIBE trades SNAPSHOT 15m") as result:
    for batch in result.iter_arrow():        # never ends: one Arrow batch per push
        ...
```

A separate jar. Pub/sub and access control don't modify QuestDB's source. Cold storage
(`qdb.tier`, see below) needs the QuestDB built from `../questdb-patches` (the image's default).

## Semantics

- **Applied mode.** A row is pushed after QuestDB's WAL apply makes it visible to SQL. The plugin
  tails each subscribed table's WAL behind the apply job and adds ~0 ms to apply latency.
- **Dedup before publish.** For tables with `DEDUP UPSERT KEYS`, the stream matches what the
  table kept. An exact re-send is dropped, a changed value is sent once as an update, and
  several rows with one key in one transaction collapse to the last one.
  - When QuestDB's apply job reports that a batch removed nothing (`SeqTxnTracker`'s dedup
    signal), rows go straight through.
  - Otherwise each row is checked against the last value published for its key. The plugin
    keeps that as a 64-bit hash per key, for keys within `pubsub.dedup.window.seconds` of the
    newest timestamp. It seeds the hashes from the table at start-up, so dedup also holds
    across restarts.
- **Data events only.** `UPDATE`, `TRUNCATE`, `ALTER`, `REPLACE_RANGE` and schema changes end
  the stream with a `QUERY_ERROR` that says so. Clients resnapshot and resubscribe.
- **Two extra columns** on every row:
  - `qdb_op`: 0 insert, 1 update, 2 upsert (key older than the dedup window), 3 snapshot
  - `qdb_seq_txn`: the WAL transaction the row came from

## Query syntax (the only statement this port accepts)

```
SUBSCRIBE <table>                    -- live from the current applied position
SUBSCRIBE <table> SNAPSHOT 15m       -- rows with ts >= now-15m, then live (s|m|h|d)
SUBSCRIBE <table> SNAPSHOT ALL       -- whole table, then live
```

```
SUBSCRIBE <table> SINCE <ticks>      -- rows with ts >= ticks (table units), then live
HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <width>   -- finite: exact counts per bucket
```

`HISTOGRAM` counts through a `TableReader` pinned at one WAL transaction (MVCC), by binary
search on the designated timestamp. Its result is exact *as of* the transaction returned in
`seq_txn`, which SQL cannot give under concurrent commits. The last row (bucket NULL) carries
the total and that transaction.

The snapshot and the live rows that follow it are seamless. The snapshot is taken at a
known `seqTxn`, and live rows start right after it.


**Symbol filter** (per subscriber): `SUBSCRIBE quotes SNAPSHOT 15m WHERE symbol IN ('BTC-USDT', 'ETH-USDT')`
or `WHERE symbol = 'BTC-USDT'`. The column must be a SYMBOL column; values are single-quoted (`''`
escapes a quote), up to 100,000. The snapshot query gets the same predicate; live rows are matched
before encoding, so a client asking for a few symbols out of thousands receives only those.

## Build

The QuestDB image compiles this from source (`docker/questdb/Dockerfile`: `javac --system`
against the jlinked QuestDB runtime inside the base image, so it always matches the exact
QuestDB it runs in). Outside Docker:

```
./build.sh /path/to/questdb-runtime      # or /path/to/questdb.jar  -> target/questdb-pubsub.jar
```

## Upgrading QuestDB

1. Bump `QUESTDB_VERSION` in `docker/questdb/Dockerfile` (and `JDK_IMAGE` if the new release runs
   on a newer Java: `docker run --rm --entrypoint cat questdb/questdb:<v> /app/release`).
2. Diff the new image's `/docker-entrypoint.sh` JVM flags against the Dockerfile's `CMD`.
3. `docker compose build questdb`. Compile errors point at moved internals; the plugin uses:
   - **WAL tailing**: `TableSequencerAPI` (`getCursor`, `getTxnTracker`), `SeqTxnTracker`
     (`getWriterTxn`, dedup signal), `TransactionLogCursor`, `WalReader`, `WalEventCursor.DataInfo`,
     `SymbolMapDiff` / `SymbolMapDiffEntry` (per-transaction symbol keys), `TableReader`.
   - **QWP egress**: `QwpResultBatchBuffer`, `QwpEgressFrameWriter`, `QwpEgressConnSymbolDict`,
     `QwpEgressRequestDecoder`, `QwpEgressMsgKind`, `QwpIngressHttpProcessor.writeResponse` /
     `computeAcceptKey`, `WebSocketFrameParser` / `WebSocketFrameWriter`, `QwpServerInfoProvider`,
     `QwpColumnTypeMapper`.
   - **Cold storage** (`qdb.tier`): `Bootstrap.newCairoEngine` / `CairoEngine.getFunctionFactories`
     (function registration), `QdbrWalLocker`, `FunctionFactory` / `StrFunction`, `TableReader`
     (`getSymbolMapReader`, metadata `getWriterIndex`), `CairoEngine.awaitTable`, the
     `table_partitions()` / `wal_tables()` columns, and, by reflection, the patch's
     `io.questdb.cairo.policy.RemotePartitions` / `StoragePolicy.enableRemoteStages`.
   - **Startup / access control**: `ServerMain`, `Bootstrap`, `DefaultBootstrapConfiguration`,
     `DynamicPropServerConfiguration` (constructor), `FactoryProvider` / `FactoryProviderImpl`,
     `HttpAuthenticator` / `HttpRequestHeader`, `SecurityContextFactory`, `PrincipalContext`,
     `AbstractReadOnlySecurityContext`.
4. **Security review, every upgrade**: diff `io/questdb/cairo/SecurityContext.java` between the
   two versions. New `authorize*` methods inherit `AbstractReadOnlySecurityContext`'s defaults
   (writes denied, reads allowed): a new *read* path must be overridden in `AclSecurityContext`
   or it bypasses grants. Releases that add `isTableVisible` / `getSelectCacheScope` pick up the
   overrides in `AclSecurityContext` (enabled in QuestDB 10.1.0). 10.1.0 -> 10.2.0: `SecurityContext.java`
   and `cairo/security/` unchanged, nothing to override.
5. Re-run the checks against a disposable container (never the live stack; each script takes
   `QDB_HTTP` / `QDB_PUBSUB`): `test/pubsub_checks.py` (SUBSCRIBE / SNAPSHOT / SINCE / WHERE /
   HISTOGRAM / end-of-stream events), `test/e2e_live.py 60` (exactness under ingest),
   `test/acl_checks.py` (REST, QWP, ILP/HTTP and pub/sub grants, revoke mid-stream, expired and
   forged tokens; header has the `docker run`), `docker/cryptofeed/tests/unit/test_hybrid_core.py`,
   and the portal's access matrix in `docker/portal/README.md`.

10.1.0 -> 10.2.0 needed no plugin source change: every API above still exists with the same
signature (`QwpIngressHttpProcessor` gained `writeResponse` / `responseSize` overloads; the 3-argument
`writeResponse` used here is unchanged; `SeqTxnTracker` gained durable-epoch state for the opt-in
`cairo.commit.mode=adaptive`, while `getWriterTxn` and the dedup signal are unchanged). The patch's
WAL conversion now goes through `PartitionCompactionRequestQueue` (`../STORAGE_POLICY.md`).

## Run

**Docker** (drop-in for `questdb/questdb:<QUESTDB_VERSION>`):

```
docker compose build questdb      # docker/questdb/Dockerfile compiles plugin/src
```

Then in compose:

```yaml
  questdb:
    image: questdb-pubsub:10.2.0
    ports: ["9000:9000", "8812:8812", "9009:9009", "9010:9010"]
```

**Bare JVM:** use the usual QuestDB flags, then:

```
-p questdb.jar:questdb-pubsub.jar -m qdb.pubsub/qdb.pubsub.PubSubServerMain -d <root>
```

## Cold storage (optional): `qdb.tier`

With `QDB_TIER_ENABLED=true`, partitions past a table's `TO REMOTE` age move to an S3 bucket that
every node serves them from. Policies use QuestDB's syntax:
`ALTER TABLE t SET STORAGE POLICY(TO PARQUET 1d, TO REMOTE 7d, DROP REMOTE 1y)`.
See [../COLD_STORAGE.md](../COLD_STORAGE.md) for design, settings and tests.
Code: `src/main/java/qdb/tier/`. Tests (two or three nodes, outside Docker): `test/tier/README.md`.

## Access control (optional)

Set a JWT key and QuestDB starts with the bundled `qdb.acl` plugin (open-source QuestDB's own
`FactoryProvider` hook, no fork). It applies to REST, QWP and ILP over HTTP, **and to this port**:

| | |
|---|---|
| authentication | `Authorization: Bearer <JWT>` (HS256 shared secret or RS256 public key, e.g. your IdP's); `Basic user:<JWT>` for Basic-only tools; the `http.user` admin |
| grants | `QDB_ACL_GRANTS_FILE`: `group:quant select trades`, `user:bob select quotes(ts, sym, bid)`, `group:feeds insert trades`, `user:ops admin`; default deny, re-read on change |
| pub/sub | upgrade without valid credentials -> 401; `SUBSCRIBE` needs select on every column, `HISTOGRAM` on any; live streams are re-authorized every 5 s (`QDB_PUBSUB_AUTH_RECHECK_MILLIS`) and end when a grant is revoked |

```
QDB_ACL_JWT_HS256_SECRET=...            # or QDB_ACL_JWT_RS256_PUBLIC_KEY_FILE=/path/key.pem
QDB_ACL_GRANTS_FILE=/etc/qdb-acl/acl.conf
QDB_ACL_JWT_ISSUER / QDB_ACL_JWT_AUDIENCE / QDB_ACL_JWT_GROUPS_CLAIM (groups) / QDB_ACL_ADMIN_GROUP (admin)
QDB_HTTP_USER / QDB_HTTP_PASSWORD       # the admin (also QDB_PG_USER / QDB_PG_PASSWORD on 8812)
```

The gateway asks QuestDB's configured authenticator and security context factory, so it
enforces whatever QuestDB enforces -- also with another `FactoryProvider`. Without HTTP
authentication configured, the port stays open as before.

## Settings

Set each as `-Dpubsub.x=` or the environment variable `QDB_PUBSUB_X`.

| key | default | meaning |
|---|---|---|
| `pubsub.port` | 9010 | QWP subscription port |
| `pubsub.dedup.window.seconds` | 600 | dedup memory horizon (row-timestamp seconds) |
| `pubsub.max.pending.rows` | 2,000,000 | per subscriber; beyond it the subscriber is cut off |
| `pubsub.max.snapshot.rows` | 5,000,000 | cap per SNAPSHOT |
| `pubsub.max.batch.rows` | 65,536 | rows per RESULT_BATCH frame |
| `pubsub.send.buffer.bytes` | 4 MiB | per connection; one frame must fit |
| `pubsub.spin.micros` / `pubsub.park.millis` | 500 / 1 | spin after activity, then park |

## Design notes

- **One thread** runs the socket loop and every table hub. WAL decoding and dedup happen once
  per table. Each subscriber gets QuestDB's own `QwpResultBatchBuffer` encoding: its
  connection-scoped symbol dictionary, Gorilla timestamps and credit flow control.
- **Wire compatibility.** Frames are written by QuestDB's `QwpEgressFrameWriter` and
  `QwpResultBatchBuffer`. The handshake uses `QwpIngressHttpProcessor.writeResponse`, followed
  by `SERVER_INFO`, the same sequence as the built-in `/read/v1` endpoint.
- **Separate port.** QuestDB's HTTP dispatcher cannot park a query and wake it on an external
  event. A never-ending result would therefore pin a network worker on port 9000.
- **Version lock.** The plugin uses internal, unstable APIs. Rebuild for every QuestDB upgrade,
  and let CI compile it against each new tag.

## Limits (v1)

- One subscription per connection. Open more connections for more tables.
- No resume from an arbitrary offset. Reconnecting clients resnapshot. The Deephaven backend
  in `data/deephaven/notebooks/` covers the gap with a short snapshot and drops rows it already has.
- `SNAPSHOT` runs on the pub/sub thread, so a very large snapshot briefly delays other
  subscribers.
- Very high-cardinality SYMBOL columns grow the per-connection dictionary without bound
  (no mid-stream cache reset).

## Deephaven

`data/deephaven/notebooks/lib/qdb_hybrid.py` (`create_hybrid_table`) gives an exact, pushed Deephaven
TableDataService table over a QuestDB table of any size. RAM holds only the live tail and
the late rows, and everything else is re-read from QuestDB on demand. The logic lives in
`qdb_hybrid_core.py`, which is unit tested in `docker/cryptofeed/tests/unit/test_hybrid_core.py`. `test/e2e_live.py` checks it
end to end against a live server.

`data/deephaven/notebooks/lib/qdb_pubsub.py` is the simple variant: an append-only in-RAM log of everything pushed.
