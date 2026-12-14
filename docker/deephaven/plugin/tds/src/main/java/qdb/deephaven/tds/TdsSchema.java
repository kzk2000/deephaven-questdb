package qdb.deephaven.tds;

import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** What {@code table_columns()} says: designated timestamp, DEDUP keys, array dimensions. Read over REST. */
final class TdsSchema {
    final String tsColumn;
    final List<String> upsertKeys = new ArrayList<>();
    final Map<String, Integer> arrayDims = new LinkedHashMap<>();
    final List<String> columns = new ArrayList<>();

    private TdsSchema(String ts) {
        this.tsColumn = ts;
    }

    static TdsSchema read(String host, int httpPort, String table) throws IOException, InterruptedException {
        String q = "select \"column\", type, upsertKey, designated from table_columns('" + table.replace("'", "''") + "')";
        HttpRequest rq = HttpRequest.newBuilder(URI.create("http://" + host + ":" + httpPort + "/exec?query="
                + URLEncoder.encode(q, StandardCharsets.UTF_8))).GET().build();
        String body = HttpClient.newHttpClient().send(rq, HttpResponse.BodyHandlers.ofString()).body();
        int d = body.indexOf("\"dataset\":");
        if (d < 0) {
            throw new IOException("table_columns(" + table + "): " + body);
        }
        Matcher m = Pattern.compile("\\[\"((?:[^\"\\\\]|\\\\.)*)\",\"([^\"]*)\",(true|false),(true|false)\\]").matcher(body.substring(d));
        String ts = null;
        Map<String, String> types = new HashMap<>();
        List<String> keys = new ArrayList<>();
        List<String> cols = new ArrayList<>();
        while (m.find()) {
            String name = m.group(1).replace("\\\"", "\"").replace("\\\\", "\\");
            cols.add(name);
            types.put(name, m.group(2));
            if (m.group(3).equals("true")) {
                keys.add(name);
            }
            if (m.group(4).equals("true")) {
                ts = name;
            }
        }
        if (ts == null) {
            throw new IOException("table " + table + " has no designated timestamp");
        }
        TdsSchema s = new TdsSchema(ts);
        s.columns.addAll(cols);
        s.upsertKeys.addAll(keys);
        for (var e : types.entrySet()) {
            String t = e.getValue();
            int dims = 0;
            for (int i = t.indexOf("[]"); i >= 0; i = t.indexOf("[]", i + 2)) {
                dims++;
            }
            if (dims > 0) {
                s.arrayDims.put(e.getKey(), dims);
            }
        }
        return s;
    }
}
