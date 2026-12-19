package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.sql.Record;
import io.questdb.cutlass.qwp.codec.QwpEgressColumnDef;
import io.questdb.cutlass.qwp.codec.QwpEgressConnSymbolDict;
import io.questdb.cutlass.qwp.codec.QwpEgressFrameWriter;
import io.questdb.cutlass.qwp.codec.QwpEgressMsgKind;
import io.questdb.cutlass.qwp.codec.QwpResultBatchBuffer;
import io.questdb.cutlass.qwp.codec.QwpServerInfoProvider;
import io.questdb.cutlass.qwp.protocol.QwpConstants;
import io.questdb.cutlass.qwp.server.QwpIngressHttpProcessor;
import io.questdb.cutlass.qwp.server.egress.QwpEgressRequestDecoder;
import io.questdb.cutlass.qwp.websocket.WebSocketCloseCode;
import io.questdb.cutlass.qwp.websocket.WebSocketFrameParser;
import io.questdb.cutlass.qwp.websocket.WebSocketFrameWriter;
import io.questdb.cutlass.qwp.websocket.WebSocketOpcode;
import io.questdb.griffin.engine.functions.bind.BindVariableServiceImpl;
import io.questdb.log.Log;
import io.questdb.log.LogFactory;
import io.questdb.std.ObjList;
import io.questdb.std.Unsafe;
import io.questdb.std.str.Utf8String;

import java.io.IOException;
import java.nio.channels.SelectionKey;
import java.nio.channels.SocketChannel;
import java.nio.charset.StandardCharsets;

/**
 * One client connection speaking QWP egress (QuestDB's WebSocket read protocol):
 * HTTP upgrade, SERVER_INFO, QUERY_REQUEST / CREDIT / CANCEL in, CACHE_RESET /
 * RESULT_BATCH / QUERY_ERROR out. The accepted "queries" are
 * {@code SUBSCRIBE <table> [SNAPSHOT <n>(s|m|h|d) | SNAPSHOT ALL | SINCE <ticks>] [WHERE ...]}, whose
 * result never ends, and the finite {@code HISTOGRAM} (see {@link Subscribe}). A snapshot is buffered
 * whole in {@code batch} before the first frame is sent, so one over {@code pubsub.max.pending.rows}
 * rows ends with "subscriber too slow" (see {@link #onRow}).
 * Frames are encoded by QuestDB's own {@link QwpResultBatchBuffer} and {@link QwpEgressFrameWriter},
 * so any stock QWP client reads the stream.
 */
final class QwpConn implements Subscriber, SnapshotBuffer {
    private static final Log LOG = LogFactory.getLog(QwpConn.class);
    private static final int IN_CAP = 1 << 20;

    final SocketChannel ch;
    final SelectionKey key;
    private final PubSubServer server;
    private final PubSubConfig cfg;
    // Before the upgrade (unauthenticated) only small buffers are held; the full ones are allocated
    // once the upgrade and authentication succeeded.
    private static final int HANDSHAKE_CAP = 16 << 10;
    private NativeBuf in = new NativeBuf(HANDSHAKE_CAP);
    private NativeBuf out = new NativeBuf(2 << 10);
    final long acceptedMillis = System.currentTimeMillis();
    final String host;
    private final WebSocketFrameParser parser = new WebSocketFrameParser();
    private final QwpEgressRequestDecoder decoder = new QwpEgressRequestDecoder();
    private final BindVariableServiceImpl binds;
    private final QwpEgressConnSymbolDict dict = new QwpEgressConnSymbolDict();
    private final QwpResultBatchBuffer batch = new QwpResultBatchBuffer();
    private int inLen;
    private int outStart, outEnd;
    private boolean upgraded;
    private byte version = 1;
    private int maxBatchRows;
    private boolean closeAfterFlush;
    private boolean closed;
    // subscription
    TableHub hub;
    private boolean streaming;
    private long requestId;
    private long batchSeq;
    private long startSeq = Long.MAX_VALUE;
    private ObjList<QwpEgressColumnDef> defs;
    private boolean firstBatchPending;
    private HistogramJob histogramJob; // a filtered HISTOGRAM running on a worker thread
    private boolean finite;          // a finite result (HISTOGRAM): RESULT_END once drained
    private long finiteRows;
    private boolean cacheResetPending;
    private boolean creditLimited;
    private long credit;
    private byte errStatus;
    private String errMessage;
    private long errRequestId;
    boolean detachFromHub;
    // PROGRESS option (see Guards.progressDue): markers are ordinary rows with qdb_op = OP_PROGRESS
    private boolean progress;
    private long progressIdleMs;
    private long queuedTxn;           // seqTxn of the newest row or marker queued
    private long lastRowMs, lastProgressMs;
    private boolean lastQueuedProgress; // the newest queued row is a marker (cleared when a batch is sent)
    private final MappedRecord progressRow = new MappedRecord();
    // per-subscriber row filter (SUBSCRIBE ... WHERE sym IN (...)): SYMBOL column index, values
    private int filterCol = -1;
    private final io.questdb.std.CharSequenceHashSet filterValues = new io.questdb.std.CharSequenceHashSet();
    /** what this connection's principal may read; set at the upgrade */
    io.questdb.cairo.SecurityContext securityContext;
    /** who authenticated at the upgrade (null when authentication is off) */
    GatewayAuth.Identity identity;

    QwpConn(PubSubServer server, CairoEngine engine, PubSubConfig cfg, SocketChannel ch, SelectionKey key) {
        this.server = server;
        this.cfg = cfg;
        this.ch = ch;
        this.key = key;
        this.host = hostOf(ch);
        this.binds = new BindVariableServiceImpl(engine.getConfiguration());
        this.maxBatchRows = cfg.maxBatchRows;
    }

    // ------------------------------------------------------------------ input

    /** @return false if the connection is gone */
    boolean onReadable() {
        try {
            in.bb.limit(in.cap).position(inLen);
            int n = ch.read(in.bb);
            if (n < 0) {
                close("peer closed");
                return false;
            }
            inLen += n;
            if (!upgraded) {
                handshake();
            }
            if (upgraded && !closed) {
                processFrames();
            }
            if (inLen >= in.cap) {
                close("frame exceeds receive buffer");
                return false;
            }
            return !closed;
        } catch (IOException e) {
            close("read failed: " + e.getMessage());
            return false;
        } catch (Throwable t) {
            LOG.error().$("pubsub connection error [error=").$(t).I$();
            close("internal error");
            return false;
        }
    }

    private void handshake() {
        int end = -1;
        for (int i = 3; i < inLen; i++) {
            if (Unsafe.getByte(in.addr + i - 3) == '\r' && Unsafe.getByte(in.addr + i - 2) == '\n'
                    && Unsafe.getByte(in.addr + i - 1) == '\r' && Unsafe.getByte(in.addr + i) == '\n') {
                end = i + 1;
                break;
            }
        }
        if (end < 0) {
            return; // need more bytes
        }
        byte[] raw = new byte[end];
        for (int i = 0; i < end; i++) {
            raw[i] = Unsafe.getByte(in.addr + i);
        }
        HttpUpgrade req = HttpUpgrade.parse(raw);
        consumeIn(end);
        if (!req.isWebSocketUpgrade()) {
            rejectHttp("HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
            return;
        }
        identity = server.auth.identify(req.header("authorization"));
        securityContext = server.auth.required && identity == null ? null : server.auth.reauthorize(identity);
        if (securityContext == null) {
            rejectHttp("HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Bearer realm=\"questdb-pubsub\"\r\n"
                    + "Content-Length: 0\r\nConnection: close\r\n\r\n");
            LOG.info().$("pubsub client rejected: authentication failed [remote=").$(remote()).I$();
            return;
        }
        // authenticated: now the full buffers (the handshake left nothing in `out`, `in` keeps its tail)
        NativeBuf bigIn = new NativeBuf(IN_CAP);
        Unsafe.copyMemory(in.addr, bigIn.addr, inLen);
        in = bigIn;
        out = new NativeBuf(cfg.sendBufferBytes + (64 << 10));
        int clientMax = req.intHeader("x-qwp-max-version", 1);
        version = (byte) Math.max(1, Math.min(clientMax, QwpConstants.VERSION));
        int mbr = req.intHeader("x-qwp-max-batch-rows", 0);
        if (mbr > 0) {
            maxBatchRows = Math.min(mbr, cfg.maxBatchRows);
        }
        byte[] accept = QwpIngressHttpProcessor.computeAcceptKey(new Utf8String(req.webSocketKey()));
        int respLen = QwpIngressHttpProcessor.writeResponse(out.addr + outEnd, accept, version);
        outEnd += respLen;
        // Unsolicited SERVER_INFO frame right after the 101, exactly like the built-in egress endpoint.
        QwpServerInfoProvider p = server.engine.getQwpServerInfoProvider();
        long qwpStart = out.addr + outEnd + QwpEgressFrameWriter.WS_HEADER_RESERVATION;
        long bodyStart = QwpEgressFrameWriter.writeMessageHeader(qwpStart, version, (byte) 0, 0, 0);
        long bodyEnd = QwpEgressFrameWriter.writeServerInfo(bodyStart, 4096, p.role(), p.getEpoch(), p.getCapabilities(),
                System.currentTimeMillis() * 1_000_000L, p.getClusterId(), p.getNodeId(), p.getZoneId());
        placeFrame(qwpStart, (int) (bodyEnd - qwpStart));
        upgraded = true;
        LOG.info().$("pubsub client connected [remote=").$(remote()).$(", principal=").$(securityContext.getPrincipal())
                .$(", qwpVersion=").$(version).I$();
    }

    /** answer the upgrade request with a plain HTTP error and close once it is written */
    private void rejectHttp(String response) {
        byte[] r = response.getBytes(StandardCharsets.ISO_8859_1);
        for (int i = 0; i < r.length; i++) {
            Unsafe.putByte(out.addr + outEnd + i, r[i]);
        }
        outEnd += r.length;
        closeAfterFlush = true;
    }

    private void consumeIn(int n) {
        int rest = inLen - n;
        if (rest > 0) {
            Unsafe.copyMemory(in.addr + n, in.addr, rest);
        }
        inLen = rest;
    }

    private void processFrames() {
        long pos = in.addr;
        final long end = in.addr + inLen;
        while (pos < end && !closed) {
            parser.reset();
            int consumed = parser.parse(pos, end);
            int state = parser.getState();
            if (state == WebSocketFrameParser.STATE_ERROR) {
                close("websocket frame error " + parser.getErrorCode());
                return;
            }
            if (state == WebSocketFrameParser.STATE_NEED_PAYLOAD || state == WebSocketFrameParser.STATE_NEED_MORE || consumed == 0) {
                break;
            }
            long payload = pos + parser.getHeaderSize();
            int len = (int) parser.getPayloadLength();
            if (parser.isMasked()) {
                parser.unmaskPayload(payload, len);
            }
            pos += consumed;
            onFrame(parser.getOpcode(), parser.isFin(), payload, len);
        }
        if (!closed) {
            consumeIn((int) (pos - in.addr));
        }
    }

    private void onFrame(int opcode, boolean fin, long payload, int len) {
        switch (opcode) {
            case WebSocketOpcode.BINARY -> {
                if (!fin || len < 1) {
                    close("fragmented or empty binary frame");
                    return;
                }
                onMessage(payload, len);
            }
            case WebSocketOpcode.PING -> {
                if (room(len + 16)) {
                    outEnd += WebSocketFrameWriter.writePongFrame(out.addr + outEnd, payload, len);
                }
            }
            case WebSocketOpcode.PONG -> {
            }
            case WebSocketOpcode.CLOSE -> {
                if (room(64)) {
                    outEnd += WebSocketFrameWriter.writeCloseFrame(out.addr + outEnd, 64, WebSocketCloseCode.NORMAL_CLOSURE, null);
                }
                stopSubscription();
                closeAfterFlush = true;
            }
            default -> close("unsupported websocket opcode " + opcode);
        }
    }

    private boolean room(int bytes) {
        return outEnd + bytes <= out.cap;
    }

    private void onMessage(long payload, int len) {
        byte kind = decoder.peekMsgKind(payload);
        try {
            switch (kind) {
                case QwpEgressMsgKind.QUERY_REQUEST -> onQuery(payload, len);
                case QwpEgressMsgKind.CREDIT -> {
                    long add = decoder.decodeCredit(payload, len);
                    long target = Unsafe.getLong(payload + 1);
                    if (streaming && target == requestId && add > 0) {
                        credit += add;
                    }
                }
                case QwpEgressMsgKind.CANCEL -> {
                    long target = decoder.decodeCancel(payload, len);
                    if (streaming && target == requestId) {
                        endWithError(QwpConstants.STATUS_CANCELLED, "cancelled by client");
                        detachFromHub = true;
                    }
                }
                default -> close("unknown QWP message kind 0x" + Integer.toHexString(kind & 0xFF));
            }
        } catch (Throwable t) {
            close("bad QWP message: " + t.getMessage());
        }
    }

    private void onQuery(long payload, int len) {
        long rid = len >= 9 ? Unsafe.getLong(payload + 1) : 0;
        if (streaming || errMessage != null || histogramJob != null) {
            queueError(rid, QwpConstants.STATUS_PARSE_ERROR, "one subscription per connection; open another connection");
            return;
        }
        try {
            decoder.decodeQueryRequest(payload, len, binds);
        } catch (Throwable t) {
            queueError(rid, QwpConstants.STATUS_PARSE_ERROR, "malformed QUERY_REQUEST: " + t.getMessage());
            return;
        }
        rid = decoder.requestId;
        String stale = server.auth.required ? recheckCredentials() : null;
        if (stale != null) {
            queueError(rid, QwpConstants.STATUS_SECURITY_ERROR, stale);
            return;
        }
        if ((decoder.queryFlags & QwpEgressMsgKind.QUERY_FLAG_RESET_DICT) != 0 && dict.size() > 0) {
            dict.clear();
            batch.clearConnKeyMaps();
            cacheResetPending = true;
        }
        if (HistogramQuery.matches(decoder.sql)) {
            requestId = rid;
            histogramJob = HistogramQuery.run(server.engine, securityContext, decoder.sql.toString(), rid,
                    decoder.initialCredit, finiteSink, server.histogramPool, cfg.histogramMaxRows, cfg.histogramMaxBuckets);
            return;
        }
        Subscribe req;
        try {
            req = Subscribe.parse(decoder.sql);
        } catch (IllegalArgumentException e) {
            queueError(rid, QwpConstants.STATUS_PARSE_ERROR, e.getMessage());
            return;
        }
        requestId = rid;
        String err = server.subscribe(this, req, decoder.initialCredit);
        if (err != null) {
            streaming = false;
            queueError(rid, QwpConstants.STATUS_PARSE_ERROR, err);
        }
    }

    /**
     * Every new query on an open connection is checked against the token's expiry and the principal's
     * current grants (a live stream is rechecked by the server's timer instead), and runs with the
     * fresh security context.
     * @return an error message, or null when the connection may go on
     */
    private String recheckCredentials() {
        if (GatewayAuth.expired(identity, System.currentTimeMillis())) {
            return "token expired; reconnect with a fresh token";
        }
        io.questdb.cairo.SecurityContext sc = server.auth.reauthorize(identity);
        if (sc == null) {
            return "principal no longer authorized";
        }
        securityContext = sc;
        return null;
    }

    /** The connection's side of a finite query result (see {@link HistogramQuery}). */
    private final HistogramQuery.Sink finiteSink = new HistogramQuery.Sink() {
        @Override
        public void error(long rid, byte status, String message) {
            queueError(rid, status, message);
        }

        @Override
        public void beginFinite(ObjList<QwpEgressColumnDef> d, long initialCredit) {
            defs = d;
            batchSeq = 0;
            streaming = true;
            finite = true;
            firstBatchPending = true;
            creditLimited = initialCredit > 0;
            credit = initialCredit;
            batch.resetForNewQuery();
            batch.beginBatch(defs, null, dict);
        }

        @Override
        public void appendRow(Record row) {
            batch.appendRow(row);
        }

        @Override
        public void endFinite(long rows) {
            finiteRows = rows;
        }
    };

    // ------------------------------------------------------- subscription API

    /** Called by the server once the hub is resolved, before any row arrives. */
    void setFilter(int col, java.util.List<String> values) {
        filterValues.clear();
        for (String v : values) {
            filterValues.add(v);
        }
        filterCol = col;
    }

    void beginStream(TableHub hub, long initialCredit) {
        this.hub = hub;
        this.filterCol = -1;
        this.defs = hub.schema().columnDefs();
        this.batchSeq = 0;
        this.streaming = true;
        this.firstBatchPending = true;
        this.creditLimited = initialCredit > 0;
        this.credit = initialCredit;
        this.startSeq = Long.MAX_VALUE;
        batch.resetForNewQuery();
        batch.beginBatch(defs, null, dict);
    }

    void setStartSeq(long seq) {
        this.startSeq = seq;
        this.queuedTxn = seq; // the snapshot (or the start position) already covers everything up to it
        this.lastRowMs = this.lastProgressMs = System.currentTimeMillis();
    }

    /** Enables progress markers; {@code idleMs} <= 0 = the server default. Call before the snapshot rows arrive. */
    void enableProgress(long idleMs) {
        progress = true;
        progressIdleMs = idleMs > 0 ? idleMs : cfg.progressIdleMillis;
        int n = defs.size() - 2; // table columns; the last two are qdb_op and qdb_seq_txn
        int[] nulls = new int[n];
        java.util.Arrays.fill(nulls, -1);
        progressRow.of(MappedRecord.NULL, nulls, n); // every data column absent = NULL
    }

    @Override
    public void onProgress(long publishedSeqTxn, long nowMillis) {
        if (!progress || !streaming || finite || startSeq == Long.MAX_VALUE) {
            return;
        }
        final long covered = Math.max(publishedSeqTxn, startSeq);
        if (!Guards.progressDue(covered, queuedTxn, lastQueuedProgress && batch.getRowCount() > 0, nowMillis,
                lastRowMs, lastProgressMs, cfg.progressMinMillis, progressIdleMs)) {
            return;
        }
        if (batch.getRowCount() == 0) {
            batch.beginBatch(defs, null, dict);
        }
        progressRow.stream(TableHub.OP_PROGRESS, covered);
        batch.appendRow(progressRow);
        queuedTxn = covered;
        lastRowMs = lastProgressMs = nowMillis;
        lastQueuedProgress = true;
    }

    @Override
    public long startSeqTxn() {
        return startSeq;
    }

    @Override
    public void onRow(Record row) {
        if (!streaming) {
            return;
        }
        if (filterCol >= 0) {
            CharSequence v = row.getSymA(filterCol);
            if (v == null || !filterValues.contains(v)) {
                return;
            }
        }
        if (batch.getRowCount() == 0) {
            batch.beginBatch(defs, null, dict);
        }
        batch.appendRow(row);
        if (progress) {
            // rows of one transaction share its seqTxn; a snapshot row carries the snapshot's
            queuedTxn = Math.max(queuedTxn, row.getLong(defs.size() - 1));
            lastRowMs = System.currentTimeMillis();
            lastQueuedProgress = false;
        }
        if (batch.getRowCount() > cfg.maxPendingRows) {
            endWithError(QwpConstants.STATUS_LIMIT_EXCEEDED,
                    "subscriber too slow: more than " + cfg.maxPendingRows + " rows pending; resnapshot and resubscribe");
            detachFromHub = true;
        }
    }

    @Override
    public boolean accepting() {
        return streaming;
    }

    @Override
    public void onFailure(byte status, String message) {
        hub = null; // the hub already dropped us
        endWithError(status, message);
    }

    @Override
    public void mark() {
    }

    @Override
    public void rollback() {
        batch.rollbackCurrentBatch();
        batch.beginBatch(defs, null, dict);
    }

    boolean isStreamingLive() {
        return streaming && !finite && hub != null;
    }

    /** Ends the subscription with a security error (token expired, grant revoked). */
    void revoke(String message) {
        endWithError(QwpConstants.STATUS_SECURITY_ERROR, message);
        detachFromHub = true;
    }

    private void endWithError(byte status, String message) {
        if (!streaming) {
            return;
        }
        streaming = false;
        batch.rollbackCurrentBatch();
        queueError(requestId, status, message);
    }

    private void queueError(long rid, byte status, String message) {
        errRequestId = rid;
        errStatus = status;
        errMessage = message;
    }

    /** True while a subscription is open (false once it ended with an error). */
    boolean isStreaming() {
        return streaming;
    }

    /** Drops the rows buffered for a stream that ended (a snapshot over the pending limit held millions). */
    void releaseBuffered() {
        batch.rollbackCurrentBatch();
        batch.resetForNewQuery();
    }

    void stopSubscription() {
        if (streaming) {
            streaming = false;
            batch.rollbackCurrentBatch();
        }
        detachFromHub = true;
    }

    // ----------------------------------------------------------------- output

    /** Writes WS header in front of the QWP message at qwpStart and slides the frame down to outEnd. */
    private void placeFrame(long qwpStart, int qwpSize) {
        QwpEgressFrameWriter.patchPayloadLength(qwpStart, qwpSize - QwpConstants.HEADER_SIZE);
        int hdr = WebSocketFrameWriter.headerSize(qwpSize, false);
        long frameStart = qwpStart - hdr;
        WebSocketFrameWriter.writeBinaryFrameHeader(frameStart, qwpSize);
        long dst = out.addr + outEnd;
        if (frameStart != dst) {
            Unsafe.copyMemory(frameStart, dst, hdr + qwpSize);
        }
        outEnd += hdr + qwpSize;
    }

    private boolean writeOut() throws IOException {
        if (outStart < outEnd) {
            out.bb.limit(outEnd).position(outStart);
            outStart += ch.write(out.bb);
        }
        if (outStart == outEnd) {
            outStart = outEnd = 0;
            return true;
        }
        return false;
    }

    /** Pub/sub thread, once per loop turn: takes the result of a filtered HISTOGRAM a worker finished. */
    void pollHistogram() {
        HistogramJob j = histogramJob;
        if (j != null && !closed && j.isDone()) {
            histogramJob = null;
            HistogramQuery.deliver(j, finiteSink);
        }
    }

    boolean hasPendingOutput() {
        return outStart < outEnd;
    }

    /**
     * Pushes as much as the socket and credit allow.
     *
     * @return true when bytes moved
     */
    boolean flush() {
        if (closed) {
            return false;
        }
        boolean moved = false;
        try {
            int before = outStart;
            if (!writeOut()) {
                return outStart != before;
            }
            moved = outStart != before;
            if (errMessage != null && room(4096 + 64)) {
                long qwpStart = out.addr + outEnd + QwpEgressFrameWriter.WS_HEADER_RESERVATION;
                long bodyStart = QwpEgressFrameWriter.writeMessageHeader(qwpStart, version, (byte) 0, 0, 0);
                long bodyEnd = QwpEgressFrameWriter.writeQueryError(bodyStart, errRequestId, errStatus, errMessage, 4000);
                placeFrame(qwpStart, (int) (bodyEnd - qwpStart));
                LOG.info().$("pubsub subscription ended [remote=").$(remote()).$(", status=").$(errStatus)
                        .$(", reason=").$(errMessage).I$();
                errMessage = null;
                moved = true;
                if (!writeOut()) {
                    return true;
                }
            }
            while (streaming && (firstBatchPending || batch.getRowCount() > 0) && (!creditLimited || credit > 0)) {
                if (cacheResetPending) {
                    long qwpStart = out.addr + outEnd + QwpEgressFrameWriter.WS_HEADER_RESERVATION;
                    long bodyStart = QwpEgressFrameWriter.writeMessageHeader(qwpStart, version, (byte) 0, 0, 0);
                    long bodyEnd = QwpEgressFrameWriter.writeCacheReset(bodyStart, QwpEgressMsgKind.RESET_MASK_DICT);
                    placeFrame(qwpStart, (int) (bodyEnd - qwpStart));
                    cacheResetPending = false;
                }
                if (!emitBatch()) {
                    break;
                }
                moved = true;
                if (!writeOut()) {
                    return true;
                }
            }
            if (streaming && finite && !firstBatchPending && batch.getRowCount() == 0) {
                long qwpStart = out.addr + outEnd + QwpEgressFrameWriter.WS_HEADER_RESERVATION;
                long bodyStart = QwpEgressFrameWriter.writeMessageHeader(qwpStart, version, (byte) 0, 0, 0);
                long bodyEnd = QwpEgressFrameWriter.writeResultEnd(bodyStart, requestId, batchSeq - 1, finiteRows);
                placeFrame(qwpStart, (int) (bodyEnd - qwpStart));
                streaming = false;
                finite = false;
                moved = true;
                writeOut();
            }
            if (closeAfterFlush && outStart == outEnd) {
                close("closing");
            }
        } catch (IOException e) {
            close("write failed: " + e.getMessage());
        } catch (Throwable t) {
            LOG.error().$("pubsub emit failed [remote=").$(remote()).$(", error=").$(t).I$();
            endWithError(QwpConstants.STATUS_INTERNAL_ERROR, "internal error: " + t.getMessage());
            detachFromHub = true;
        }
        return moved;
    }

    /** Encodes one RESULT_BATCH frame (QuestDB's own encoder) into the out buffer. */
    private boolean emitBatch() {
        final long qwpStart = out.addr + outEnd + QwpEgressFrameWriter.WS_HEADER_RESERVATION;
        final long limit = out.addr + out.cap;
        final long bodyStart = QwpEgressFrameWriter.writeMessageHeader(qwpStart, version,
                (byte) (QwpConstants.FLAG_DELTA_SYMBOL_DICT | QwpConstants.FLAG_GORILLA), 1, 0);
        final long preludeEnd = QwpEgressFrameWriter.writeResultBatchPrelude(bodyStart, requestId, batchSeq);
        final int delta = batch.emitDeltaSection(preludeEnd, limit);
        if (delta < 0) {
            throw new IllegalStateException("symbol dictionary delta exceeds pubsub.send.buffer.bytes");
        }
        final boolean first = batchSeq == 0;
        final int rows = batch.getRowCount();
        final long budget = limit - (preludeEnd + delta);
        int k = Math.min(rows, maxBatchRows);
        if (k > 0 && batch.computeTableBlockSize(k, first) > budget) {
            k = Math.min(batch.findLargestEmittablePrefix(budget, first), maxBatchRows);
            if (k <= 0) {
                throw new IllegalStateException("a single row exceeds pubsub.send.buffer.bytes");
            }
        }
        final int tb = batch.emitTableBlockPrefix(preludeEnd + delta, limit, k, first);
        if (tb < 0) {
            throw new IllegalStateException("table block exceeds send buffer");
        }
        final int qwpSize = (int) (preludeEnd + delta + tb - qwpStart);
        placeFrame(qwpStart, qwpSize);
        // QuestDB 10.1 advances the symbol delta watermark with the shipped rows.
        batch.advanceStartRow(k);
        batchSeq++;
        firstBatchPending = false;
        if (creditLimited) {
            credit -= qwpSize;
        }
        return true;
    }

    /** the remote IP without port ("?" when unknown): the key of the per-address handshake cap */
    static String hostOf(SocketChannel ch) {
        try {
            return ch.getRemoteAddress() instanceof java.net.InetSocketAddress a && a.getAddress() != null
                    ? a.getAddress().getHostAddress() : "?";
        } catch (IOException e) {
            return "?";
        }
    }

    String remote() {
        try {
            return String.valueOf(ch.getRemoteAddress());
        } catch (IOException e) {
            return "?";
        }
    }

    boolean isUpgraded() {
        return upgraded;
    }

    boolean isClosed() {
        return closed;
    }

    void close(String why) {
        if (closed) {
            return;
        }
        closed = true;
        streaming = false;
        detachFromHub = true;
        if (histogramJob != null) {
            histogramJob.cancel(); // the worker stops at its next bucket and drops the result
            histogramJob = null;
        }
        LOG.info().$("pubsub client disconnected [remote=").$(remote()).$(", reason=").$(why).I$();
        try {
            key.cancel();
            ch.close();
        } catch (IOException ignored) {
        }
        server.onClosed(this);
        batch.close();
        dict.close();
        binds.clear();
    }
}
