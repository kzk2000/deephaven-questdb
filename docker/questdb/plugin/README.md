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

**Why.** QuestDB has no way to wait for new rows: a client that wants a live view must poll with
`count()` / range queries (`qdb_feed` does, every ~0.25 s). This plugin instead tails the WAL behind QuestDB's apply job and pushes each applied row
once, a few ms after it becomes visible to SQL. The consumer in this repository is
[`qdb-deephaven-push.jar`](../../deephaven/plugin/README.md) (Deephaven tables); any QWP client works.

**Port and framing.** `:9010` (`pubsub.port`), HTTP upgrade to WebSocket, then QuestDB's QWP egress
frames written by QuestDB's own encoder: `SERVER_INFO` right after the 101, `QUERY_REQUEST` /
`CREDIT` / `CANCEL` from the client, `RESULT_BATCH` / `CACHE_RESET` / `QUERY_ERROR` back
(connection-scoped symbol dictionary, Gorilla timestamps, credit flow control). The query text is
the only thing that differs from `/read/v1`; one subscription per connection.

A separate jar, loaded by `PubSubServerMain` (`-m qdb.pubsub/qdb.pubsub.PubSubServerMain`, the image's
`CMD`) instead of `ServerMain`. Pub/sub and access control don't modify QuestDB's source. Cold storage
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
- **Snapshot, then WAL tail (MVCC).** A snapshot is an ordinary SQL read at a known `seqTxn`; live
  rows start right after it, so there is no gap and no overlap. The `seqTxn` is that of the `TableReader`
  the cursor is pinned to: `PinningContext` (an `SqlExecutionContextImpl` subclass) records the readers
  `getCursor()` acquires and their `getSeqTxn()` is read while the cursor is open, so a snapshot is one scan
  (it used to read the applied txn after streaming and rescan up to 5 times, because at ~30 commits/s it
  always moved, blocking the single pub/sub thread and with it every subscriber: a `SNAPSHOT 15m` of
  ~280k trade rows raised another subscriber's max gap from 65 ms to 0.97-1.4 s). QuestDB's own
  `ResourcePoolSupervisor` hook cannot be used, `QueryProgress` replaces it while a cursor opens. If no reader
  is identified the old compare-and-rescan is the fallback. The hub logs one line per snapshot
  (`rows`, `seqTxn`, `pinned`, `scans`). Only *applied* transactions are
  pushed, so a row is never visible in the stream before it is visible to SQL. SYMBOL keys are
  resolved per transaction (`SymbolMapDiff`), not with WalReader's segment-cumulative map.
- **Snapshot window.** `SNAPSHOT <n>s|m|h|d` is bounded from QuestDB's engine clock and applied like
  `SINCE` (micro or nanosecond ticks per the designated column). It used to use SQL `now()`, which
  is epoch 0 in the plugin's execution context, so every windowed snapshot streamed the whole table
  (on a 4M-row table that hit the 2,000,000 pending-row limit). `pubsub.max.snapshot.rows` caps a snapshot, but a snapshot over `pubsub.max.pending.rows` rows ends with "subscriber too slow" (the snapshot is buffered whole before its first frame): bound large ones with a window or `SINCE`. The scan stops at the row that trips the limit (`Subscriber.accepting()`, checked per row in `TableHub.snapshotWhere`; it used to run to the end of the table on the single pub/sub thread) and the ended connection is never registered with the hub (it used to be re-added and stayed until its client left). Streaming a snapshot in chunks was evaluated and not done: the scan, the hub's live tail and the socket share one thread, so mid-scan frames would either block that thread on a slow client or need a resumable pinned cursor plus per-subscriber buffering of the live rows that arrive meanwhile, i.e. the per-subscriber send path listed under Limits.
- **Events that end a stream.** Only data transactions are streamed. The stream ends with a
  `QUERY_ERROR` naming the cause for: `UPDATE` / `ALTER` (SQL transactions, so every `ALTER`, even
  a no-op `SET TTL`), `TRUNCATE`, materialized-view invalidation or refresh state, `REPLACE_RANGE`
  (a materialized-view refresh rewriting its range), a table schema change, "subscriber too slow"
  (more than `pubsub.max.pending.rows`, 2,000,000, queued for one subscriber), and "hub fell behind
  the WAL purge" (QuestDB purged a WAL segment before the hub read it). Most messages end in
  `resnapshot and resubscribe`.
- **Client recovery.** Resubscribe. A client that kept state resumes with `SUBSCRIBE <t> SINCE
  <max ts seen minus an overlap>` and drops rows it already has (the Deephaven client hashes every
  row); a stateless one takes a fresh `SNAPSHOT`. Materialized views rewrite their open bucket, so
  they cannot be subscribed to as an append stream; poll them (`qdb_feed.feed_query`).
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
SUBSCRIBE <table> ... PROGRESS [<ms>] -- opt-in progress markers (qdb_op = 4), see below
SUBSCRIBE <table> SINCE <ticks>      -- rows with ts >= ticks (table units, micro or nano), then live
HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <width> [WHERE <symbol col> IN ('a','b',...)]   -- finite: exact counts per bucket
```

`HISTOGRAM` counts through a `TableReader` pinned at one WAL transaction (MVCC), by binary
search on the designated timestamp. Its result is exact *as of* the transaction returned in
`seq_txn`, which SQL cannot give under concurrent commits. The last row (bucket NULL) carries
the total and that transaction.

With `WHERE <symbol column> IN ('a', 'b', ...)` (or `= 'a'`; same parser and rules as `SUBSCRIBE`'s
filter) only rows of those symbols are counted, from the same pinned reader: the values are resolved
to symbol keys once through the reader's symbol map (a value the table does not hold counts 0), and
each bucket's rows, located by the same binary search, are counted by scanning the column's int keys
(O(rows in range), unlike the unfiltered O(buckets x log rows)). Same columns and `seq_txn`; buckets
with no matching row are left out, like `GROUP BY`. A non-SYMBOL or unknown column is rejected, and
the filter column must be granted (`select t(cols)` must include it; the unfiltered form still needs
any column). The unfiltered path is unchanged and still runs on the pub/sub thread.

Cost of the filtered form: one int read per row of the range (about 0.1-1 s per 10-50 million rows,
more when the partitions are cold), and anyone with `select` on the column can ask for any range, so
it is bounded two ways. It runs on a small worker pool (`pubsub.histogram.threads`, default 1; 16
queued queries at most, then "too many filtered HISTOGRAMs running") that holds the pinned reader
and releases it itself; the finished result is picked up by the connection's pub/sub thread
(`HistogramJob`: a connection that closed meanwhile cancels the job, the worker stops at its next
bucket and drops the result). A subscriber's latency therefore does not depend on it. And a row cap,
`pubsub.histogram.max.rows` (default 50,000,000, 0 = off) fails the query before the bucket that
would cross it is read ("filtered HISTOGRAM would read more than N rows (pubsub.histogram.max.rows);
narrow FROM/TO or use SQL"). A bitmap index on the symbol column would answer without touching other
rows, but the tables here do not index their symbols and it was not built; a client that needs a
multi-day count per symbol should use a `BUCKET` that keeps each request under the cap.

`SINCE` is how a client that pages older history itself, or reconnects, attaches the stream at a
fixed watermark. Each `SUBSCRIBE` may end with the optional symbol filter below. Keywords are
case-insensitive and a trailing `;` is allowed.

**Symbol filter** (per subscriber): `SUBSCRIBE bbo SNAPSHOT 15m WHERE symbol IN ('BTC-USDT', 'ETH-USDT')`
or `WHERE symbol = 'BTC-USDT'`. The column must be a SYMBOL column; values are single-quoted (`''`
escapes a quote), up to 100,000. The snapshot query gets the same predicate; live rows are matched
before encoding, so a client asking for a few symbols out of thousands receives only those.

**PROGRESS marker** (opt-in): `SUBSCRIBE <table> [SNAPSHOT ...|SINCE ...] [WHERE ...] PROGRESS [<ms>]`.
A stream normally says nothing when transactions produce no rows for the subscriber (filtered out by
`WHERE`, a structural txn that left the schema unchanged, an idle table), so a client cannot tell "caught up" from
"stalled". With `PROGRESS` the hub queues a *marker* in the same stream: an ordinary row of the
published schema with `qdb_op = 4`, `qdb_seq_txn = T` and every table column NULL. Guarantee: once a
marker with `T` is read, every row matching the subscription from transactions `<= T` has already been
delivered (T = the hub's fully processed seqTxn, never below the snapshot's own txn); markers never
overtake queued rows (they are appended to the subscriber's batch after them, so credit/flow control
and ordering are the batch's own) and `T` never decreases. Markers are sent
(a) after a poll that advanced past transactions that yielded nothing for this subscriber, at most
one per `pubsub.progress.min.millis` (100), and (b) as a heartbeat every idle interval
(`pubsub.progress.idle.millis`, default 1000, or the `<ms>` given, 10 to 3,600,000), even when the table is
idle. A marker is not queued while the previous one is still unsent (a blocked client gets one, not a
pile). Clients that do not say `PROGRESS` see no change at all. The marker's NULL cells come from
`MappedRecord.NULL` (QuestDB's NULL of every type): `io.questdb.cairo.sql.NullRecord` overrides no getter on
10.2.0, so encoding the NULL designated timestamp threw `UnsupportedOperationException` in the hub loop ~600
times a second and no marker was ever sent (fixed 2026-12-13; `test/unit/NullRecordCheck.java`). A marker that
still fails to encode is logged once and ends only that subscriber (`progress marker failed`), never the loop.

Why a row and not a new frame type: QWP clients (the Java client 1.3.x used by the Deephaven plugin,
the Python SDK 6.1.0) reject message kinds they do not know, and a zero-row RESULT_BATCH cannot carry
a txn. A row with `qdb_op = 4` is decoded by every client exactly like any other row; opted-in
clients must skip `qdb_op = 4` rows as data (dedup, DataFrames, sinks) and use `qdb_seq_txn` as the
watermark. The applied txn is not in the marker: a client gets it from QuestDB (a reader's seqTxn) and
waits until a marker's `T >= A`.

Clients: the Java TDS (`qdb-deephaven-tds.jar`) always asks for `PROGRESS`: its `PageReader` reads the
applied txn `A` and waits for a marker with `T >= A` instead of timing out on a quiet or filtered table
(it requires a plugin that has `PROGRESS` and `HISTOGRAM ... WHERE`; there is no fallback to an older
plugin). The Deephaven push client (`qdb-deephaven-push.jar`) opts in with `-Dqdb.progress=true`
(`ProgressMarkers` in `common/` drops `qdb_op = 4` rows before the table, dedup and the `SINCE`
bookkeeping and feeds the stall watchdog, so a quiet table is not "stalled"). Any other client adds
` PROGRESS`, skips `qdb_op == 4` rows (check before the row hash/dedup) and uses `T` as a watermark.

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
   or it bypasses grants. The base class also *allows* the admin gates (`authorizeSystemAdmin()`,
   `authorizeSqlEngineAdmin()`, `isSystemAdmin()` is true, `/settings` writable unless constructed read-only):
   `AclSecurityContext` denies them unless the identity holds the `admin` grant (otherwise every token could
   call `files()`, `glob()`, `reload_config()` and see every user's `query_activity()`); grep the new
   `SecurityContext` for any other `authorize*` / `is*` method the read-only base allows. Releases that add `isTableVisible` / `getSelectCacheScope` pick up the
   overrides in `AclSecurityContext` (enabled in QuestDB 10.1.0). 10.1.0 -> 10.2.0: `SecurityContext.java`
   and `cairo/security/` unchanged, nothing to override.
5. Re-run the checks against a disposable container (never the live stack; each script takes
   `QDB_HTTP` / `QDB_PUBSUB`): `test/pubsub_checks.py` (SUBSCRIBE / SNAPSHOT / SINCE / WHERE /
   HISTOGRAM / PROGRESS / end-of-stream events),
   `test/acl_checks.py` (REST, QWP, ILP/HTTP and pub/sub grants, revoke mid-stream, expired and
   forged tokens; header has the `docker run`), the Java TDS checks in `docker/deephaven/plugin/test/tds/`,
   and the portal's access matrix in `docker/portal/README.md`.

10.1.0 -> 10.2.0 needed no plugin source change: every API above still exists with the same
signature (`QwpIngressHttpProcessor` gained `writeResponse` / `responseSize` overloads; the 3-argument
`writeResponse` used here is unchanged; `SeqTxnTracker` gained durable-epoch state for the opt-in
`cairo.commit.mode=adaptive`, while `getWriterTxn` and the dedup signal are unchanged). The patch's
WAL conversion now goes through `PartitionCompactionRequestQueue` (`../STORAGE_POLICY.md`).

10.2.0 -> 10.3.0: everything compiles unchanged (only additions in the classes above:
`QwpEgressMsgKind` query flags / caps, `QwpEgressFrameWriter.writeQueryStats`, `QwpEgressRequestDecoder`
paging fields, `QwpIngressHttpProcessor` owned-by overloads; `WalReader`, `SymbolMapDiff`,
`TransactionLogCursor`, the WebSocket frame classes are identical). `SecurityContext` gained
`authorizeAutoCreateOwner()` (write path: QWP ingestion calls it before auto-creating a table or column)
and `setAutoCreateOwner()` (Enterprise, refuses by default); `AbstractReadOnlySecurityContext` denies the
former, so `AclSecurityContext` overrides it to allow principals with an insert grant (no new read path).
`HttpAuthenticator` gained `isCredentialRequired()` (default true; `AclHttpAuthenticator` keeps it, so the
new DNS-rebinding Host check does not apply to the ACL mode). `qdb.tier` `Partitions.range` handles the new
`5|10|15|20|30 MINUTES` partitions.

## Run

**Docker** (drop-in for `questdb/questdb:<QUESTDB_VERSION>`):

```
docker compose build questdb      # docker/questdb/Dockerfile compiles plugin/src
```

Then in compose:

```yaml
  questdb:
    image: questdb-pubsub:10.3.0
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
| grants | `QDB_ACL_GRANTS_FILE`: `group:quant select trades`, `user:bob select bbo(timestamp, symbol, bid)`, `group:feeds insert trades`, `user:ops admin`; default deny, re-read on change |
| pub/sub | upgrade without valid credentials -> 401; `SUBSCRIBE` needs select on every column, `HISTOGRAM` on any; live streams are re-authorized every 5 s (`QDB_PUBSUB_AUTH_RECHECK_MILLIS`) and end when a grant is revoked (a removed group grant included: grants are re-resolved by identity) or when the bearer JWT's `exp` passes (`token expired; reconnect with a fresh token`, `STATUS_SECURITY_ERROR`; the Deephaven plugin resubscribes with the token file's current content) |

```
QDB_ACL_JWT_HS256_SECRET=...            # or QDB_ACL_JWT_RS256_PUBLIC_KEY_FILE=/path/key.pem
QDB_ACL_GRANTS_FILE=/etc/qdb-acl/acl.conf
QDB_ACL_JWT_ISSUER / QDB_ACL_JWT_AUDIENCE / QDB_ACL_JWT_GROUPS_CLAIM (groups) / QDB_ACL_ADMIN_GROUP (admin)
QDB_ACL_ILP_TCP_TRUSTED=true            # opt in to anonymous ILP over TCP (default: denied), trusted networks only
QDB_HTTP_USER / QDB_HTTP_PASSWORD       # the admin (also QDB_PG_USER / QDB_PG_PASSWORD on 8812)
```

The gateway asks QuestDB's configured authenticator and security context factory, so it
enforces whatever QuestDB enforces -- also with another `FactoryProvider`. Without HTTP
authentication configured, the port stays open as before.

## Settings

Set each as `-Dpubsub.x=` or the environment variable `QDB_PUBSUB_X`.

| key | default | meaning |
|---|---|---|
| `pubsub.bind` | 0.0.0.0 | bind address |
| `pubsub.port` | 9010 | QWP subscription port |
| `pubsub.dedup.window.seconds` | 600 | dedup memory horizon (row-timestamp seconds) |
| `pubsub.max.pending.rows` | 2,000,000 | per subscriber; beyond it the subscriber is cut off |
| `pubsub.histogram.threads` | 1 | worker threads for filtered `HISTOGRAM` scans (off the pub/sub thread) |
| `pubsub.histogram.max.rows` | 50,000,000 | rows one filtered `HISTOGRAM` may read; over it the query fails naming this setting (0 = no cap) |
| `pubsub.histogram.max.buckets` | 1,000,000 | non-empty buckets one `HISTOGRAM` may return; over it the query fails naming this setting |
| `pubsub.max.snapshot.rows` | 5,000,000 | cap per SNAPSHOT; in practice `pubsub.max.pending.rows` (2,000,000) bites first, because the whole snapshot is buffered for the subscriber before the first frame is sent (the scan stops there) |
| `pubsub.max.batch.rows` | 65,536 | rows per RESULT_BATCH frame |
| `pubsub.send.buffer.bytes` | 4 MiB | per connection; one frame must fit |
| `pubsub.max.rows.per.poll` | 262,144 | WAL rows read for one table per loop turn (fairness between tables) |
| `pubsub.spin.micros` / `pubsub.park.millis` | 500 / 1 | spin after activity, then park (latency first: an idle server wakes ~1000 times a second by design) |
| `pubsub.max.pending.handshakes.per.address` | 16 | the same cap per remote IP, so one host cannot fill the global one |
| `pubsub.max.pending.handshakes` | 256 | connections still in the upgrade/auth phase for more than 250 ms (fresh bursts, e.g. every client reconnecting after a restart, do not count); more are closed at accept (they hold only ~18 KB until authenticated, the 1 MiB receive and 4 MiB send buffers come after) |
| `pubsub.handshake.timeout.millis` | 5,000 | a connection that has not completed the upgrade by then is closed (0 = off; checked once a second) |
| `pubsub.progress.idle.millis` / `pubsub.progress.min.millis` | 1,000 / 100 | PROGRESS subscriptions: heartbeat interval when idle / minimum gap between markers caused by row-less transactions |
| `pubsub.hub.idle.millis` | 60,000 | a table hub is dropped this long after its last subscriber left |
| `pubsub.auth.recheck.millis` | 5,000 | with authentication on, how often live subscribers are re-authorized |

## Design notes

- **Dropped or recreated tables.** A hub follows one table directory. Once a second the server compares each
  hub's table (directory and id) with what the name resolves to now; after DROP (+ CREATE) the hub's streams
  end with "table dropped or recreated: resubscribe" and the hub is removed (a poll that throws on a dropped
  table is handled the same way at once). Credential expiry: a JWT's `exp` is honoured also when it came as the
  password of a Basic header; a plain user/password has none. After DROP + CREATE a client that resumes with `SINCE <ticks>` gets only rows of the new table from its `SINCE` on and misses the new table's older rows: after a "table dropped or recreated" error resubscribe with `SNAPSHOT` (not `SINCE`) to read them. A failing re-authorization of one stream (e.g. its
  table vanished) ends that stream only.

- **One thread** runs the socket loop and every table hub. WAL decoding and dedup happen once
  per table, with one `WalReader` per WAL directory rebound incrementally (a single reader rebound
  across WALs re-walked the segment's whole event file per transaction under QuestDB's global
  FdCache lock, fell behind under load and lost the segment to the purge). The hub holds no `TableReader`
  between polls (the one that resolves old symbol keys is released at the end of each `poll()`: pinned
  across polls it kept the table's partitions open, so TTL-dropped partitions stayed on disk while anyone
  was subscribed; check with `SELECT * FROM reader_pool()`: no row of the table with an `owner_thread_id`
  while idle). Each subscriber gets QuestDB's own `QwpResultBatchBuffer` encoding: its
  connection-scoped symbol dictionary, Gorilla timestamps and credit flow control.
- **Snapshots** are one scan stamped with the seqTxn of the `TableReader` its cursor is pinned to
  (`PinningContext` records the readers `getCursor()` acquires); it used to rescan up to 5 times because the
  applied txn always moved, blocking the single hub thread (another subscriber's max gap 1.0-1.4 s per
  `SNAPSHOT 15m` of ~280k trade rows, 2026-12-05; 0.24-0.46 s now, see
  [performance.md](../../../docs/performance.md)). A snapshot is buffered whole, so it is effectively capped by
  `pubsub.max.pending.rows` (2,000,000): over it the subscriber gets "subscriber too slow ... resnapshot and
  resubscribe" (`trades` already holds more, so `SNAPSHOT ALL` on it fails: use a window or `SINCE`). The scan stops
  at the row that trips the limit and the ended connection is not registered with the hub (both used to run on).
  Chunked snapshot streaming was evaluated and not done: one thread shares scan, live tail and sockets.
  `SNAPSHOT <n>s|m|h|d` takes its bound from the engine clock (SQL `now()` is epoch 0 in the plugin's context and
  streamed the whole table). Symbol keys are resolved per transaction (`SymbolMapDiff`), not with WalReader's
  segment-cumulative map. Unauthenticated connections hold ~18 KB until the upgrade succeeds: they are capped
  (`pubsub.max.pending.handshakes` 256, counting only handshakes older than 250 ms; `.per.address` 16) and closed
  after `pubsub.handshake.timeout.millis` (5000). The "hub fell behind the WAL purge" error is the symptom of a hub
  that fell behind (the per-WAL `WalReader` fixed the cause: an mremap per event under the FdCache lock).
- **Wire compatibility.** Frames are written by QuestDB's `QwpEgressFrameWriter` and
  `QwpResultBatchBuffer`. The handshake uses `QwpIngressHttpProcessor.writeResponse`, followed
  by `SERVER_INFO`, the same sequence as the built-in `/read/v1` endpoint.
- **Separate port.** QuestDB's HTTP dispatcher cannot park a query and wake it on an external
  event. A never-ending result would therefore pin a network worker on port 9000.
- **Grants file** (`QDB_ACL_GRANTS_FILE`) is hot-reloaded on change; REST, QWP and the :9010 port share one `AclSecurityContext` through QuestDB's `FactoryProvider` hook, and `/settings` is read-only.
  A change reaches open connections too: :9000 within about a second or two (:8812 uses the same context, not tested), :9010 at the next query (live streams by the
  server's timer). Exception: an `admin` principal keeps its rights on an open :9000 / :8812 connection until it reconnects.
- **Version lock.** The plugin uses internal, unstable APIs. Rebuild for every QuestDB upgrade,
  and compile it against each new tag (`docker compose build questdb`; CI builds the image and runs the pub/sub and ACL checks).

## Limits (v1)

- One subscription per connection. Open more connections for more tables.
- Table auto-create is not table-scoped: QuestDB's create hooks (`authorizeTableCreate()`, 10.3.0's
  `authorizeAutoCreateOwner()`) carry no table name, so a principal holding any `insert` grant can make ILP or
  QWP ingestion create an empty table of any name; its rows are refused (`insert=<table>` denied). Measured on
  10.3.0 by `test/acl_checks.py` (2026-12-14); the same holds for ILP on 10.2.0.
- Resume is by timestamp, not by transaction offset: `SINCE <ticks>` re-sends every row with
  `ts >= ticks`, so a client needs its own dedup (the Deephaven client keeps row hashes). Rows
  arriving later than the overlap behind the newest timestamp are not recovered.
- A stream ends on `ALTER` / `UPDATE` / `TRUNCATE` / `REPLACE_RANGE` (see Semantics); the repository's
  `init_questdb_tables.py` therefore only ALTERs when the state differs.
- `SNAPSHOT` runs on the pub/sub thread, so a very large snapshot still delays other subscribers for the
  length of its one scan (a rescan loop made that several times longer, see Semantics); moving it to
  its own thread would need a per-subscriber send path and is not done.
- `HISTOGRAM` reads native partitions only: a range touching a Parquet partition fails ("count over SQL instead").
- Very high-cardinality SYMBOL columns grow the per-connection dictionary without bound
  (no mid-stream cache reset).

## Tests

All take `QDB_HTTP` / `QDB_PUBSUB` and create and drop throwaway tables; never point them at the live stack.

| Script | Covers |
|---|---|
| `test/pubsub_checks.py` | SUBSCRIBE (SNAPSHOT ALL / `<n>s` / `<n>m`, micro and TIMESTAMP_NS, SINCE), live rows, dedup, WHERE, HISTOGRAM vs SQL, PROGRESS markers (idle heartbeat, filtered-out txns, never ahead of rows, rate limit, opt-in only), stream-ending events |
| `test/snapshot_race.py` | a SNAPSHOT under ~30 commits/s is one pinned scan: every row exactly once (snapshot + live, count equal to QuestDB), a bystander's gap, no reader of the table left in use (`QDB_CONTAINER=<name>` also checks the hub log) |
| `test/hub_multiwal.py` | many concurrent WALs: exactly-once, in order, latency; ALTER ends the stream and `SINCE` resumes |
| `test/snapshot_limit.py` | a 3M-row `SNAPSHOT ALL` over `pubsub.max.pending.rows`: fails fast with the message, scan aborted, bystander gap, the ended subscriber not registered (hub closes idle with its client still connected) |
| `test/acl_checks.py` | `qdb.acl`: REST, QWP, ILP/HTTP and pub/sub grants, column grants, revoke mid-stream, a stream ending at its token's `exp`, a removed group grant, expired and forged tokens, system-admin functions (`files()`, `glob()`, `reload_config()`) denied to non-admins |
| `test/unit/run.sh <QuestDB runtime dir>` | pure logic (`Guards`: dropped-table decision, handshake cap/timeout, JWT `exp` from Bearer/Basic, PROGRESS emit rules and syntax) and `NullRecordCheck` (every getter of an absent column / PROGRESS marker cell returns NULL, run with the runtime's own java); compiles the plugin, no server, JDK 25 on PATH |
| `test/tier/` | cold storage (`tier/README.md`) |
| `test/_qdb.py` | shared REST helper of these scripts (`QDB_HTTP`, or `QDB_HOST` + `QDB_HTTP_PORT`; default localhost:9000) |

## Deephaven

The Deephaven side is [`docker/deephaven/plugin`](../../deephaven/plugin/README.md): push tables
(`qdb_live.push_table`) and the Java TableDataService (`qdb_live.tds_table`, a whole table of any
size paged from QuestDB with a pushed tail). The TDS counts history with `HISTOGRAM` (exact, pinned to one
transaction) and relies on `PROGRESS`; `docs/history/README.md` points to the retired Python hybrid
table.
