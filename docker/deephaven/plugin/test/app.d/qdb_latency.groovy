import qdb.deephaven.QuestDb
import qdb.deephaven.common.LatencyProbe

def host = System.getProperty("qdb.host", "localhost")
def table = System.getProperty("qdb.table", "trades_dh")
def work = System.getProperty("qdb.work", "/tmp")
def minRefresh = Long.getLong("qdb.minRefreshMillis", 0L)

def pubsubPort = Integer.getInteger("qdb.pubsub.port", 9010)
def sub = QuestDb.subscription(host, pubsubPort, table, "1m", minRefresh)
trades_blink = sub.table()
trades = io.deephaven.engine.table.impl.sources.ring.RingTableTools.of(trades_blink, 200_000)
latest = trades.lastBy("timestamp", "exchange", "symbol", "trade_id")
notional = latest.view("notional = size * price").sumBy()

probe = LatencyProbe.attach(trades_blink, "timestamp")
probeDownstream = LatencyProbe.attach(latest, "timestamp")

def ctx = io.deephaven.engine.context.ExecutionContext.getContext()
def out = new File(System.getProperty("qdb.report", work + "/qdb_report.txt"))
Thread.startDaemon("qdb-report") {
    while (true) { try {
        Thread.sleep(1000)
        def f = new File(out.path + ".cmd")
        if (f.exists()) {
            def cmd = f.text.trim(); f.delete()
            if (cmd == "reset") { probe.reset(); probeDownstream.reset(); sub.resetArrival() }
            if (cmd == "dump") { ctx.apply({
                io.deephaven.csv.CsvTools.writeCsv(trades.updateView("ts_nanos = epochNanos(timestamp)").dropColumns("timestamp").snapshot(), work + "/qdb_dump.csv")
                new File(work + "/qdb_dump.done").text = "ok"
            } as Runnable) }
            if (cmd.startsWith("report")) {
                out.text = sub.arrivalReport() + "\n" + probe.report("blink") + "\n" + probeDownstream.report("last_by") + "\n" + QuestDb.stats() +
                    "latest_rows=" + latest.size() + " ring_rows=" + trades.size() + "\n"
            }
        }
    } catch (Throwable t) { t.printStackTrace() } }
}
println "QDB-LATENCY-READY " + sub
