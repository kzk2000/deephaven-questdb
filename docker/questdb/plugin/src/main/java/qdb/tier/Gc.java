package qdb.tier;

import qdb.util.Json;

import java.io.IOException;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** Garbage collection of the bucket: retired partition files, orphaned uploads, old snapshot tars. */
final class Gc {
    private final TierConfig cfg;
    private final S3 s3;
    private final Lease lease;
    private final EventSink events;

    Gc(TierConfig cfg, S3 s3, Lease lease, EventSink events) {
        this.cfg = cfg;
        this.s3 = s3;
        this.lease = lease;
        this.events = events;
    }

    /** Delete retired objects (and orphans) no live node reads, after the grace period. Leader only. */
    void run() throws IOException {
        long now = System.currentTimeMillis();
        Set<String> inUse = new HashSet<>();
        for (String k : s3.list(cfg.prefix + "_qdb/nodes/")) {
            S3.Response r = s3.get(k);
            if (r == null) {
                continue;
            }
            Map<String, Object> h = Json.obj(r.text());
            if (now - Json.num(h.get("at"), 0) > cfg.nodeTimeoutSeconds * 1000) {
                continue; // gone too long: on return it finds its missing objects (checkRefs) and must re-bootstrap
            }
            if (h.get("refs") instanceof List<?> l) {
                for (Object o : l) {
                    inUse.add(String.valueOf(o));
                }
            }
        }
        // the newest snapshot's partitions point at objects too: a node bootstrapped from it needs them
        S3.Response snap = s3.get(cfg.prefix + "_qdb/snapshots/latest.json");
        String latestTar = null;
        if (snap != null) {
            Map<String, Object> l = Json.obj(snap.text());
            latestTar = Json.str(l.get("key"), null);
            if (l.get("refs") instanceof List<?> refs) {
                for (Object o : refs) {
                    inUse.add(String.valueOf(o));
                }
            }
        }
        // older snapshot tars are superseded once the grace period is over
        for (String k : s3.list(cfg.prefix + "_qdb/snapshots/")) {
            String rel = k.substring(cfg.prefix.length());
            if (rel.endsWith(".tar") && !rel.equals(latestTar) && snap != null
                    && now - Json.num(Json.obj(snap.text()).get("atMillis"), now) >= cfg.gcGraceSeconds * 1000 && lease.stillLeader()) {
                s3.delete(k);
                events.event(null, null, "gc", rel);
            }
        }
        Set<String> tablesSeen = new HashSet<>();
        for (String k : s3.list(cfg.prefix)) {
            String rel = k.substring(cfg.prefix.length());
            int slash = rel.indexOf('/');
            if (slash < 0 || rel.startsWith("_qdb/")) {
                continue;
            }
            tablesSeen.add(rel.substring(0, slash));
        }
        for (String table : tablesSeen) {
            Manifest man = Manifest.load(s3, Manifest.key(cfg, table));
            Set<String> live = new HashSet<>();
            for (Map<String, Object> e : man.parts.values()) {
                live.add(Json.str(e.get("key"), ""));
            }
            Set<String> retired = new HashSet<>(man.retired.keySet());
            List<String> orphans = new ArrayList<>();
            for (String k : s3.list(cfg.prefix + table + "/")) {
                String rel = k.substring(cfg.prefix.length());
                if (rel.contains("/_qdb/") || live.contains(rel) || retired.contains(rel)) {
                    continue;
                }
                orphans.add(rel);
            }
            List<String> delete = new ArrayList<>();
            for (Map.Entry<String, Long> e : man.retired.entrySet()) {
                if (now - e.getValue() >= cfg.gcGraceSeconds * 1000 && !inUse.contains(e.getKey()) && !live.contains(e.getKey())) {
                    delete.add(e.getKey());
                }
            }
            if (delete.isEmpty() && orphans.isEmpty()) {
                continue;
            }
            if (!lease.stillLeader()) {
                return;
            }
            for (String k : delete) {
                s3.delete(cfg.prefix + k);
                events.event(table, null, "gc", k);
            }
            man.update(s3, m -> {
                for (String k : delete) {
                    m.retired.remove(k);
                }
                for (String k : orphans) {
                    m.retired.putIfAbsent(k, now);
                }
            });
        }
    }
}
