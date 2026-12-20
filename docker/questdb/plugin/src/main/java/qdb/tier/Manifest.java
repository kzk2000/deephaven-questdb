package qdb.tier;

import qdb.util.Json;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.TreeMap;
import java.util.function.Consumer;

/** A table's manifest in the bucket, with the ETag it was read at. */
final class Manifest {
    final Map<String, Map<String, Object>> parts = new TreeMap<>();
    final Map<String, Long> retired = new TreeMap<>();
    private final String key;
    private final String etag;

    static String key(TierConfig cfg, String table) {
        return cfg.prefix + table + "/_qdb/manifest.json";
    }

    private Manifest(String key, String etag) {
        this.key = key;
        this.etag = etag;
    }

    @SuppressWarnings("unchecked")
    static Manifest load(S3 s3, String key) throws IOException {
        S3.Response r = s3.get(key);
        Manifest m = new Manifest(key, r == null ? null : r.etag);
        if (r != null) {
            Map<String, Object> o = Json.obj(r.text());
            if (o.get("partitions") instanceof Map<?, ?> p) {
                for (Map.Entry<?, ?> e : p.entrySet()) {
                    m.parts.put((String) e.getKey(), (Map<String, Object>) e.getValue());
                }
            }
            if (o.get("retired") instanceof Map<?, ?> p) {
                for (Map.Entry<?, ?> e : p.entrySet()) {
                    m.retired.put((String) e.getKey(), Json.num(e.getValue(), 0));
                }
            }
        }
        return m;
    }

    void put(String part, Map<String, Object> entry, long now) {
        Map<String, Object> old = parts.put(part, entry);
        if (old != null && !Json.str(old.get("key"), "").equals(entry.get("key"))) {
            retired.put(Json.str(old.get("key"), ""), now);
        }
    }

    void retire(String part, long now) {
        Map<String, Object> old = parts.remove(part);
        if (old != null) {
            retired.put(Json.str(old.get("key"), ""), now);
        }
    }

    /** apply a change and write it conditionally; on a race reload and re-apply */
    Manifest update(S3 s3, Consumer<Manifest> change) throws IOException {
        Manifest cur = this;
        for (int attempt = 0; ; attempt++) {
            change.accept(cur);
            Map<String, Object> o = new LinkedHashMap<>();
            o.put("format", 1);
            o.put("partitions", cur.parts);
            o.put("retired", cur.retired);
            try {
                s3.put(key, Json.write(o).getBytes(StandardCharsets.UTF_8), "application/json", cur.etag, cur.etag == null);
                return load(s3, key);
            } catch (S3.S3Exception e) {
                if ((e.status != 412 && e.status != 409) || attempt > 8) {
                    throw e;
                }
                cur = load(s3, key);
            }
        }
    }
}
