// A QuestDB table twice, side by side: Java TDS (settle 0) and the blink push table, each with a listener
// that measures now - row timestamp when the rows are visible; the TDS also records per-hop stamps.
//   -Dtds.host=questdb  -Dtds.table=test_tds_trades  -Dtds.settle.ms=0  -Dqdb.work=/work
import qdb.deephaven.tds.QuestDbTds
import qdb.deephaven.QuestDb
import qdb.deephaven.common.LatencyProbe

def host = System.getProperty("tds.host", "questdb")
def table = System.getProperty("tds.table", "test_tds_trades")
def work = System.getProperty("qdb.work", "/work")
def opts = [history_seconds: Long.getLong("tds.history.s", 120L), settle_ms: Long.getLong("tds.settle.ms", 0L),
            hot_rows: Long.getLong("tds.hot.rows", 200000L)] as Map<String, Object>

push = QuestDb.blink(host, 9010, table, null)
tds = QuestDbTds.live(host, 9000, 9010, table, opts)
tdsHandle = QuestDbTds.of(table)
hops = tdsHandle.attachHops()
probeTds = LatencyProbe.attach(tds, "timestamp")
probePush = LatencyProbe.attach(push, "timestamp")
// books carry the client's receipt time too (the designated timestamp is the server's): client -> visible
def hasRx = tds.hasColumns("receipt_timestamp")
probeTdsRx = hasRx ? LatencyProbe.attach(tds, "receipt_timestamp") : null
probePushRx = hasRx ? LatencyProbe.attach(push, "receipt_timestamp") : null

def out = new File(work + "/tds_report.txt")
Thread.startDaemon("tds-report") {
    while (true) { try {
        Thread.sleep(500)
        def f = new File(out.path + ".cmd")
        if (f.exists()) {
            def cmd = f.text.trim(); f.delete()
            if (cmd == "reset") { hops.reset(); probeTds.reset(); probePush.reset(); probeTdsRx?.reset(); probePushRx?.reset() }
            if (cmd == "report") {
                out.text = probeTds.report("tds e2e") + "\n" + probePush.report("push e2e") + "\n" +
                    (hasRx ? probeTdsRx.report("tds e2e (client receipt_timestamp)") + "\n" + probePushRx.report("push e2e (client receipt_timestamp)") + "\n" : "") + hops.report() + "\n" +
                    tdsHandle.stats() + "\ntds_rows=" + tds.size() + "\n"
            }
        }
    } catch (Throwable t) { t.printStackTrace() } }
}
println "TDS-READY " + tdsHandle.stats()
