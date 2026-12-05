package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.security.AllowAllSecurityContext;
import io.questdb.griffin.SqlExecutionContextImpl;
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
                for (TableHub h : hubs.values()) {
                    if (!h.isEmpty()) {
                        work |= h.poll();
                    }
                }
                for (int i = 0; i < conns.size(); i++) {
                    QwpConn c = conns.get(i);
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
        while ((sc = acceptor.accept()) != null) {
            sc.configureBlocking(false);
            sc.setOption(StandardSocketOptions.TCP_NODELAY, true);
            SelectionKey k = sc.register(selector, SelectionKey.OP_READ);
            QwpConn c = new QwpConn(this, engine, cfg, sc, k);
            k.attach(c);
            conns.add(c);
        }
    }

    /** @return null on success, else an error message for the client */
    String subscribe(QwpConn c, Subscribe req, long initialCredit) {
        if (c.hub != null) {
            detach(c);
        }
        TableToken token = engine.getTableTokenIfExists(req.table);
        if (token == null) {
            return "table does not exist: " + req.table;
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
            if (GatewayAuth.expired(c.identity, System.currentTimeMillis())) {
                LOG.info().$("pubsub subscription ended: token expired [remote=").$(c.remote()).$(", principal=")
                        .$(c.securityContext.getPrincipal()).I$();
                c.revoke("token expired; reconnect with a fresh token");
                continue;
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
        try {
            acceptor.close();
            selector.close();
        } catch (IOException ignored) {
        }
        sqlCtx.close();
    }
}
