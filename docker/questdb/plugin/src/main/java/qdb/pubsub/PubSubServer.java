package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.security.AllowAllSecurityContext;
import io.questdb.log.Log;
import io.questdb.log.LogFactory;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.StandardSocketOptions;
import java.nio.channels.SelectionKey;
import java.nio.channels.Selector;
import java.nio.channels.ServerSocketChannel;
import java.nio.channels.SocketChannel;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;

/**
 * The pub/sub engine: one thread runs the socket loop, tails every subscribed table's
 * WAL, and pushes RESULT_BATCH frames. One thread keeps hub state lock-free and
 * delivery ordered; the expensive part (WAL decode + dedup) is shared per table.
 */
public final class PubSubServer implements AutoCloseable {
    private static final Log LOG = LogFactory.getLog(PubSubServer.class);
    final CairoEngine engine;
    final GatewayAuth auth;
    private final PubSubConfig cfg;
    private final Selector selector;
    private final ServerSocketChannel acceptor;
    private final List<QwpConn> conns = new ArrayList<>();
    private final Map<String, TableHub> hubs = new HashMap<>();
    private final PinningContext sqlCtx;
    private final Thread thread;
    /** filtered HISTOGRAM scans (off the pub/sub thread); a full queue rejects the query */
    final java.util.concurrent.ThreadPoolExecutor histogramPool;
    private volatile boolean running = true;

    public PubSubServer(CairoEngine engine, PubSubConfig cfg) throws IOException {
        this(engine, cfg, null);
    }

    /**
     * @param fp the server's factory provider ({@code ServerMain.getConfiguration().getFactoryProvider()}):
     *           subscriptions are authenticated and authorized exactly like QuestDB's HTTP endpoints.
     *           null = no authentication.
     */
    public PubSubServer(CairoEngine engine, PubSubConfig cfg, io.questdb.FactoryProvider fp) throws IOException {
        this.engine = engine;
        this.auth = new GatewayAuth(fp);
        this.cfg = cfg;
        java.util.concurrent.atomic.AtomicInteger tid = new java.util.concurrent.atomic.AtomicInteger();
        this.histogramPool = new java.util.concurrent.ThreadPoolExecutor(cfg.histogramThreads, cfg.histogramThreads,
                0L, java.util.concurrent.TimeUnit.MILLISECONDS, new java.util.concurrent.ArrayBlockingQueue<>(16),
                r -> {
                    Thread t = new Thread(r, "questdb-pubsub-histogram-" + tid.incrementAndGet());
                    t.setDaemon(true);
                    return t;
                });
        this.sqlCtx = new PinningContext(engine, 1);
        this.sqlCtx.with(AllowAllSecurityContext.INSTANCE);
        this.selector = Selector.open();
        this.acceptor = ServerSocketChannel.open();
        acceptor.setOption(StandardSocketOptions.SO_REUSEADDR, true);
        acceptor.bind(new InetSocketAddress(cfg.bindAddress, cfg.port), 128);
        acceptor.configureBlocking(false);
        acceptor.register(selector, SelectionKey.OP_ACCEPT);
        thread = new Thread(this::loop, "questdb-pubsub");
        thread.setDaemon(true);
    }

    public void start() {
        thread.start();
        LOG.advisory().$("pubsub listening [").$(cfg.toString()).$(", auth=").$(auth.required ? "required" : "none").$(']').$();
    }

    private void loop() {
        long lastWork = System.nanoTime();
        long lastSweep = System.currentTimeMillis();
        final long spinNanos = cfg.spinMicros * 1000L;
        while (running) {
            try {
                boolean spin = System.nanoTime() - lastWork < spinNanos;
                // Latency first, deliberately: busy-spin (selectNow) for pubsub.spin.micros after the last work, then
                // park in select() for pubsub.park.millis (1 ms), so an idle server wakes ~1000 times a second.
                int ready = spin ? selector.selectNow() : selector.select(Math.max(1, cfg.parkMillis));
                boolean work = ready > 0;
                if (ready > 0) {
                    Iterator<SelectionKey> it = selector.selectedKeys().iterator();
                    while (it.hasNext()) {
                        SelectionKey k = it.next();
                        it.remove();
                        if (!k.isValid()) {
                            continue;
                        }
                        if (k.isAcceptable()) {
                            accept();
                            continue;
                        }
                        QwpConn c = (QwpConn) k.attachment();
                        if (k.isReadable()) {
                            c.onReadable();
                        }
                    }
                }
                for (Iterator<TableHub> hi = hubs.values().iterator(); hi.hasNext(); ) {
                    TableHub h = hi.next();
                    if (!h.isEmpty()) {
                        try {
                            work |= h.poll();
                            h.tickProgress(System.currentTimeMillis());
                        } catch (Throwable t) {
                            if (!tableChanged(h)) {
                                throw t;
                            }
                            endHub(h); // polling a dropped table fails: end it now, not once per loop turn
                            hi.remove();
                        }
                    }
                }
                for (int i = 0; i < conns.size(); i++) {
                    QwpConn c = conns.get(i);
                    c.pollHistogram();
                    work |= c.flush();
                    if (c.detachFromHub) {
                        detach(c);
                    }
                    if (!c.isClosed() && c.key.isValid()) {
                        int want = SelectionKey.OP_READ | (c.hasPendingOutput() ? SelectionKey.OP_WRITE : 0);
                        if (c.key.interestOps() != want) {
                            c.key.interestOps(want);
                        }
                    }
                }
                conns.removeIf(QwpConn::isClosed);
                long now = System.currentTimeMillis();
                if (now - lastSweep > 1000) {
                    lastSweep = now;
                    sweepIdleHubs(now);
                    sweepChangedTables();
                    sweepHandshakes(now);
                    if (auth.required && now - lastAuthCheck >= cfg.authRecheckMillis) {
                        lastAuthCheck = now;
                        recheckAuth();
                    }
                }
                if (work) {
                    lastWork = System.nanoTime();
                }
            } catch (Throwable t) {
                LOG.error().$("pubsub loop error [error=").$(t).I$();
            }
        }
    }

    private void accept() throws IOException {
        SocketChannel sc;
        java.util.Map<String, Integer> perHost = null;
        int[] total = null;
        while ((sc = acceptor.accept()) != null) {
            if (perHost == null) {
                perHost = new java.util.HashMap<>();
                total = new int[]{pendingHandshakes(System.currentTimeMillis(), perHost)};
            }
            String host = QwpConn.hostOf(sc);
            if (!Guards.admitPending(total[0], perHost.getOrDefault(host, 0), cfg.maxPendingHandshakes,
                    cfg.maxPendingHandshakesPerAddress)) {
                LOG.info().$("pubsub connection refused: too many pending handshakes [limit=").$(cfg.maxPendingHandshakes)
                        .$(", perAddress=").$(cfg.maxPendingHandshakesPerAddress).$(", address=").$(host).I$();
                try {
                    sc.close();
                } catch (IOException ignored) {
                }
                continue;
            }
            sc.configureBlocking(false);
            sc.setOption(StandardSocketOptions.TCP_NODELAY, true);
            SelectionKey k = sc.register(selector, SelectionKey.OP_READ);
            QwpConn c = new QwpConn(this, engine, cfg, sc, k);
            k.attach(c);
            conns.add(c);
        }
    }

    /**
     * Handshakes that have been pending longer than {@link Guards#PENDING_GRACE_MILLIS}, in total and per
     * remote address (into {@code perHost}). A burst of fresh connections (all clients reconnecting after a
     * restart) does not count: those complete in milliseconds. Only connections that linger fill the caps.
     */
    private int pendingHandshakes(long now, java.util.Map<String, Integer> perHost) {
        int n = 0;
        for (int i = 0, m = conns.size(); i < m; i++) {
            QwpConn c = conns.get(i);
            if (!c.isUpgraded() && !c.isClosed() && now - c.acceptedMillis >= Guards.PENDING_GRACE_MILLIS) {
                n++;
                perHost.merge(c.host, 1, Integer::sum);
            }
        }
        return n;
    }

    /** closes connections that did not finish the upgrade and authentication within the handshake timeout */
    private void sweepHandshakes(long now) {
        for (int i = 0, n = conns.size(); i < n; i++) {
            QwpConn c = conns.get(i);
            if (!c.isUpgraded() && !c.isClosed() && Guards.handshakeExpired(c.acceptedMillis, now, cfg.handshakeTimeoutMillis)) {
                c.close("handshake timeout");
            }
        }
    }

    /**
     * A hub follows one table directory. After DROP (+ CREATE) the name maps to a new directory or to
     * nothing, and the old WAL never advances again: end the hub's streams so clients resubscribe.
     */
    private void sweepChangedTables() {
        Iterator<Map.Entry<String, TableHub>> it = hubs.entrySet().iterator();
        while (it.hasNext()) {
            TableHub h = it.next().getValue();
            if (tableChanged(h)) {
                endHub(h);
                it.remove();
            }
        }
    }

    private boolean tableChanged(TableHub h) {
        TableToken cur = engine.getTableTokenIfExists(h.token.getTableName());
        return Guards.tableChanged(h.token.getDirName(), h.token.getTableId(),
                cur == null ? null : cur.getDirName(), cur == null ? -1 : cur.getTableId());
    }

    private void endHub(TableHub h) {
        LOG.info().$("pubsub hub closed (table dropped or recreated) [table=").$(h.token.getTableName()).I$();
        h.failAll(io.questdb.cutlass.qwp.protocol.QwpConstants.STATUS_SCHEMA_MISMATCH,
                "table dropped or recreated: resubscribe");
        h.close();
    }

    /** @return null on success, else an error message for the client */
    String subscribe(QwpConn c, Subscribe req, long initialCredit) {
        if (c.hub != null) {
            detach(c);
        }
        TableToken token = engine.getTableTokenIfExists(req.table);
        if (token == null) {
            return GatewayAuth.missingTable(c.securityContext, req.table);
        }
        String denied = GatewayAuth.authorizeSubscribe(engine, c.securityContext, token, req.table);
        if (denied != null) {
            LOG.info().$("pubsub subscribe denied [remote=").$(c.remote()).$(", principal=").$(c.securityContext.getPrincipal())
                    .$(", table=").$(req.table).I$();
            return denied;
        }
        if (!token.isWal()) {
            return "table is not a WAL table: " + req.table;
        }
        TableHub hub = hubs.get(token.getDirName());
        try {
            if (hub == null) {
                hub = new TableHub(engine, token, cfg, sqlCtx);
                hubs.put(token.getDirName(), hub);
            } else {
                hub.poll(); // bring existing subscribers up to date first
            }
            c.beginStream(hub, initialCredit);
            if (req.filterColumn != null) {
                int col = hub.schema().indexOf(req.filterColumn);
                if (col < 0 || io.questdb.cairo.ColumnType.tagOf(hub.schema().type(col)) != io.questdb.cairo.ColumnType.SYMBOL) {
                    c.stopSubscription();
                    c.hub = null;
                    return "WHERE needs a SYMBOL column of " + req.table + ": " + req.filterColumn;
                }
                c.setFilter(col, req.filterValues);
            }
            final String and = req.filterSql();
            long start;
            if (req.sinceTicks != Long.MIN_VALUE) {
                start = hub.snapshotSince(req.sinceTicks, c, c, and);
            } else if (req.snapshotSeconds >= 0) {
                start = hub.snapshot(req.snapshotSeconds == Long.MAX_VALUE ? -1 : req.snapshotSeconds, c, c, and);
            } else {
                start = Math.max(hub.published(), hub.appliedSeqTxn());
            }
            if (!c.isStreaming()) {
                // the snapshot overran this subscriber's pending-row limit (it queued its own
                // error): never register an ended stream with the hub
                c.releaseBuffered();
                c.hub = null;
                return null;
            }
            c.setStartSeq(start);
            if (req.progressMillis >= 0) {
                c.enableProgress(req.progressMillis);
            }
            hub.add(c);
            c.detachFromHub = false;
            LOG.info().$("pubsub subscribed [remote=").$(c.remote()).$(", table=").$(req.table)
                    .$(", filter=").$(req.filterColumn == null ? "none" : req.filterColumn + " in " + req.filterValues.size() + " values").$(", snapshotSeconds=").$(req.snapshotSeconds).$(", since=").$(req.sinceTicks).$(", fromSeqTxn=").$(start).I$();
            return null;
        } catch (TableHub.SnapshotAborted t) {
            c.releaseBuffered();
            c.hub = null;
            return null; // the subscriber's own error ("subscriber too slow") is already queued
        } catch (Throwable t) {
            c.stopSubscription();
            c.hub = null;
            LOG.error().$("pubsub subscribe failed [table=").$(req.table).$(", error=").$(t).I$();
            return "subscribe failed: " + t.getMessage();
        }
    }

    private long lastAuthCheck;

    /**
     * Re-authorize every live subscriber's table with the principal's current grants, ending the
     * stream when a grant was revoked (the token's `exp` is enforced too).
     */
    private void recheckAuth() {
        for (int i = 0, n = conns.size(); i < n; i++) {
            QwpConn c = conns.get(i);
            if (c.isClosed() || !c.isStreamingLive()) {
                continue;
            }
            try {
                recheckOne(c);
            } catch (Throwable t) {
                // one connection's failing check (e.g. its table was dropped) must not abort the loop for the rest
                LOG.error().$("pubsub auth recheck failed, ending the connection's stream [remote=").$(c.remote())
                        .$(", error=").$(t).I$();
                try {
                    c.revoke("authorization check failed: " + t.getMessage());
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private void recheckOne(QwpConn c) {
        if (GatewayAuth.expired(c.identity, System.currentTimeMillis())) {
            LOG.info().$("pubsub subscription ended: token expired [remote=").$(c.remote()).$(", principal=")
                    .$(c.securityContext.getPrincipal()).I$();
            c.revoke("token expired; reconnect with a fresh token");
            return;
        }
        io.questdb.cairo.SecurityContext sc = auth.reauthorize(c.identity);
        String err = sc == null ? "principal no longer authorized"
                : GatewayAuth.authorizeSubscribe(engine, sc, c.hub.token, c.hub.token.getTableName());
        if (err != null) {
            LOG.info().$("pubsub subscription revoked [remote=").$(c.remote()).$(", principal=")
                    .$(c.securityContext.getPrincipal()).$(", table=").$(c.hub.token.getTableName())
                    .$(", reason=").$(err).I$();
            c.revoke(err);
        } else {
            c.securityContext = sc;
        }
    }

    private void detach(QwpConn c) {
        if (c.hub != null) {
            c.hub.remove(c);
            c.hub = null;
        }
        c.detachFromHub = false;
    }

    void onClosed(QwpConn c) {
        if (c.hub != null) {
            c.hub.remove(c);
            c.hub = null;
        }
    }

    private void sweepIdleHubs(long now) {
        Iterator<Map.Entry<String, TableHub>> it = hubs.entrySet().iterator();
        while (it.hasNext()) {
            TableHub h = it.next().getValue();
            if (h.isEmpty() && now - h.idleSince() > cfg.hubIdleMillis) {
                LOG.info().$("pubsub hub closed (idle) [table=").$(h.token.getTableName())
                        .$(", rowsIn=").$(h.rowsIn).$(", rowsOut=").$(h.rowsOut).$(", rowsDropped=").$(h.rowsDropped).I$();
                h.close();
                it.remove();
            }
        }
    }

    @Override
    public void close() {
        running = false;
        selector.wakeup();
        try {
            thread.join(5000);
        } catch (InterruptedException ignored) {
        }
        for (QwpConn c : new ArrayList<>(conns)) {
            c.close("server shutdown");
        }
        for (TableHub h : hubs.values()) {
            h.close();
        }
        hubs.clear();
        histogramPool.shutdownNow();
        try {
            acceptor.close();
            selector.close();
        } catch (IOException ignored) {
        }
        sqlCtx.close();
    }
}
