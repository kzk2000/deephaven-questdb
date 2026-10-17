import io.questdb.client.cutlass.qwp.client.*;
public class Probe {
    static String fmt(RowView r, byte t, int i) {
        if (r.isNull(i)) return "null";
        switch (t) {
            case 0x01: return String.valueOf(r.getBoolValue(i));
            case 0x02: return String.valueOf(r.getByteValue(i)); case 0x03: return String.valueOf(r.getShortValue(i)); case 0x04: return String.valueOf(r.getIntValue(i)); case 0x05: case 0x0A: case 0x0B: case 0x10: return String.valueOf(r.getLongValue(i));
            case 0x06: case 0x07: return String.valueOf(r.getDoubleValue(i));
            case 0x09: return r.getSymbol(i);
            case 0x0F: return r.getString(i);
            default: return "<t" + t + ">";
        }
    }
    public static void main(String[] a) throws Exception {
        String host = a[0]; int port = Integer.parseInt(a[1]); String sql = a[2];
        try (QwpQueryClient c = QwpQueryClient.newPlainText(host, port)) {
            c.connect();
            c.execute(sql, new QwpColumnBatchHandler() {
                public void onBatch(QwpColumnBatch b) {
                    int n = b.getColumnCount();
                    StringBuilder h = new StringBuilder("BATCH rows=" + b.getRowCount() + " cols=");
                    for (int i = 0; i < n; i++) h.append(b.getColumnName(i)).append(':').append(b.getColumnWireType(i)).append(' ');
                    System.out.println(h);
                    b.forEachRow(r -> {
                        StringBuilder s = new StringBuilder("  ");
                        for (int i = 0; i < n; i++) { s.append(fmt(r, b.getColumnWireType(i), i)).append(" | "); }
                        System.out.println(s);
                    });
                    System.out.flush();
                }
                public void onEnd(long total) { System.out.println("END " + total); }
                public void onError(byte st, String m) { System.out.println("ERROR " + st + " " + m); }
            });
        }
    }
}
