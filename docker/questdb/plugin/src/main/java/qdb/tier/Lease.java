package qdb.tier;

import qdb.util.Json;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;

/**
 * This node's leadership: the lease object in the bucket ({@code _qdb/leader.json}) and the node's
 * heartbeat. Used from the agent thread only, except {@link #isLeader()}.
 */
final class Lease {
    private final TierConfig cfg;
    private final S3 s3;
    private final EventSink events;
    private volatile boolean leader;
    private long leaseUntil; // our lease is valid until then (local clock)

    Lease(TierConfig cfg, S3 s3, EventSink events) {
        this.cfg = cfg;
        this.s3 = s3;
        this.events = events;
    }

    boolean isLeader() {
        return leader;
    }

    /** start of a cycle: try to become (or stay) the leader; a follower never tries. */
    void acquire() throws IOException, InterruptedException {
        try {
            leader = !cfg.role.equals("follower") && tryLease();
        } catch (IOException e) {
            leader = false;
            throw e;
        }
    }

    /**
     * Fencing for leader-only writes: a cycle can run longer than the lease (large uploads), so
     * every upload, manifest change and delete first checks that the lease still has at least half
     * its length to run, renewing it otherwise. A leader that lost it stops leader work at once.
     */
    boolean stillLeader() {
        if (!leader) {
            return false;
        }
        if (System.currentTimeMillis() < leaseUntil - cfg.leaseSeconds * 500) {
            return true;
        }
        try {
            leader = tryLease();
        } catch (Exception e) {
            leader = false;
        }
        if (!leader) {
            events.event(null, null, "lease", "lost during a cycle; leader work stopped");
        }
        return leader;
    }

    private boolean tryLease() throws IOException, InterruptedException {
        String key = cfg.prefix + "_qdb/leader.json";
        S3.Response cur = s3.get(key);
        long now = System.currentTimeMillis();
        leaseUntil = 0;
        Map<String, Object> l = new LinkedHashMap<>();
        l.put("node", cfg.node);
        l.put("until", now + cfg.leaseSeconds * 1000);
        if (cur == null) {
            l.put("since", now);
            try {
                s3.put(key, Json.write(l).getBytes(StandardCharsets.UTF_8), "application/json", null, true);
            } catch (S3.S3Exception e) {
                if (e.status == 412 || e.status == 409) {
                    return false;
                }
                throw e;
            }
        } else {
            Map<String, Object> m = Json.obj(cur.text());
            String holder = Json.str(m.get("node"), "");
            boolean mine = holder.equals(cfg.node);
            if (!mine && Json.num(m.get("until"), 0) > now) {
                return false;
            }
            l.put("since", mine ? Json.num(m.get("since"), now) : now);
            try {
                s3.put(key, Json.write(l).getBytes(StandardCharsets.UTF_8), "application/json", cur.etag, false);
            } catch (S3.S3Exception e) {
                if (e.status == 412 || e.status == 409) {
                    return false;
                }
                throw e;
            }
            if (!mine) {
                events.event(null, null, "lease", "took over from " + (holder.isEmpty() ? "nobody" : holder));
            }
        }
        if (cur == null || !cfg.node.equals(Json.str(Json.obj(cur.text()).get("node"), ""))) {
            // taking over: let a racing writer's PUT land too, then see who won. Stores that ignore
            // conditional headers (rclone serve s3, some gateways) still settle on one leader this way.
            Thread.sleep(2000);
        }
        S3.Response chk = s3.get(key);
        boolean won = chk != null && cfg.node.equals(Json.str(Json.obj(chk.text()).get("node"), ""));
        if (won) {
            leaseUntil = now + cfg.leaseSeconds * 1000;
        }
        return won;
    }

    void heartbeat(Set<String> refs) throws IOException {
        Map<String, Object> h = new LinkedHashMap<>();
        h.put("node", cfg.node);
        h.put("at", System.currentTimeMillis());
        h.put("leader", leader);
        h.put("refs", new ArrayList<>(refs));
        s3.put(cfg.prefix + "_qdb/nodes/" + cfg.node + ".json", Json.write(h).getBytes(StandardCharsets.UTF_8),
                "application/json", null, false);
    }
}
