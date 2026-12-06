package qdb.pubsub;

import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;

/** The parsed HTTP request that opens a pub/sub WebSocket: request line and lower-cased headers. */
record HttpUpgrade(String requestLine, Map<String, String> headers) {

    /** @param raw the request bytes up to and including the blank line */
    static HttpUpgrade parse(byte[] raw) {
        String[] lines = new String(raw, StandardCharsets.ISO_8859_1).split("\r\n");
        Map<String, String> h = new HashMap<>();
        for (int i = 1; i < lines.length; i++) {
            int c = lines[i].indexOf(':');
            if (c > 0) {
                h.put(lines[i].substring(0, c).trim().toLowerCase(Locale.ROOT), lines[i].substring(c + 1).trim());
            }
        }
        return new HttpUpgrade(lines[0], h);
    }

    String header(String lowerCaseName) {
        return headers.get(lowerCaseName);
    }

    String webSocketKey() {
        return headers.get("sec-websocket-key");
    }

    boolean isWebSocketUpgrade() {
        return requestLine.startsWith("GET ") && webSocketKey() != null
                && "websocket".equalsIgnoreCase(headers.get("upgrade"));
    }

    int intHeader(String lowerCaseName, int def) {
        String s = headers.get(lowerCaseName);
        if (s == null) {
            return def;
        }
        try {
            return Integer.parseInt(s.trim());
        } catch (NumberFormatException e) {
            return def;
        }
    }
}
