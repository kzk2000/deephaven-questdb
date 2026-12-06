package qdb.tier;

import java.io.IOException;
import java.net.InetAddress;
import java.nio.file.Files;
import java.nio.file.Path;

/**
 * Cold-storage settings. Each comes from a system property ({@code -Dtier.s3.bucket=...}) or the
 * environment ({@code QDB_TIER_S3_BUCKET=...}); the property wins. Secrets also accept
 * {@code <NAME>_FILE} (Docker/Kubernetes secrets).
 */
public final class TierConfig {
    /** master switch */
    public final boolean enabled = bool("tier.enabled", false);
    /** S3 endpoint (scheme://host[:port]); AWS: https://s3.<region>.amazonaws.com */
    public final String endpoint = str("tier.s3.endpoint", "https://s3.amazonaws.com");
    public final String region = str("tier.s3.region", "us-east-1");
    public final String bucket = str("tier.s3.bucket", "");
    /** key prefix for everything this cluster writes; one cluster per prefix */
    public final String prefix = normPrefix(str("tier.s3.prefix", "questdb/"));
    public final String accessKey = secret("tier.s3.access.key", "");
    public final String secretKey = secret("tier.s3.secret.key", "");
    /** where the bucket is mounted read-only (rclone mount / mountpoint-s3), same path on every node */
    public final String mount = str("tier.mount", "/mnt/qdb-cold");
    /** this node's name in the cluster (heartbeats, lease, log) */
    public final String node = str("tier.node", hostname());
    /** auto: may take the lease and upload; follower: never uploads, only adopts */
    public final String role = str("tier.role", "auto");
    /** seconds between agent cycles */
    public final long intervalSeconds = num("tier.interval.seconds", 60);
    /** first cycle this long after startup */
    public final long startDelaySeconds = num("tier.start.delay.seconds", 10);
    /** leader lease length; a leader that misses this many seconds of renewals is replaced */
    public final long leaseSeconds = num("tier.lease.seconds", 120);
    /** a partition must be unchanged this long before it is uploaded (late data settles) */
    public final long sealSeconds = num("tier.seal.seconds", 600);
    /**
     * auto: convert native partitions to Parquet only when the server has no storage policy job
     * (QUESTDB_FLAVOR=stock); with it, conversion is the job's (TO PARQUET). true / false force it.
     */
    public final String convert = str("tier.convert", "auto");
    /** an object no node references is deleted this long after it was retired */
    public final long gcGraceSeconds = num("tier.gc.grace.seconds", 86_400);
    /** a node silent this long no longer protects the objects it read from GC (it must re-bootstrap) */
    public final long nodeTimeoutSeconds = num("tier.node.timeout.seconds", 7 * 86_400);
    /** restore an empty node from the newest shared snapshot before QuestDB starts */
    public final boolean bootstrap = bool("tier.bootstrap", false);
    /** seconds to wait for the mount to show a freshly uploaded object */
    public final long mountWaitSeconds = num("tier.mount.wait.seconds", 120);
    /** HTTP timeout for S3 calls */
    public final int s3TimeoutMs = (int) num("tier.s3.timeout.ms", 30_000);
    /** keep the event log table (tier_log) */
    public final boolean eventLog = bool("tier.event.log", true);
    /** tests only: adoption of this partition name fails its read-back check, to exercise the rollback */
    final String testFailVerify = str("tier.test.fail.verify", "");
    /** tests only: the process halts right after switching this partition, before verifying it */
    final String testCrashAfterSwitch = str("tier.test.crash.after.switch", "");

    S3 s3() {
        return new S3(endpoint, bucket, region, accessKey, secretKey, s3TimeoutMs);
    }

    void validate() {
        if (bucket.isEmpty()) {
            throw new IllegalStateException("QDB_TIER_S3_BUCKET is required when QDB_TIER_ENABLED=true");
        }
        if (!role.equals("auto") && !role.equals("follower")) {
            throw new IllegalStateException("QDB_TIER_ROLE must be auto or follower, got " + role);
        }
        if (!node.matches("[A-Za-z0-9_.-]+")) {
            throw new IllegalStateException("QDB_TIER_NODE must be [A-Za-z0-9_.-]+, got " + node);
        }
    }

    private static String normPrefix(String p) {
        p = p.replaceAll("^/+", "");
        return p.isEmpty() || p.endsWith("/") ? p : p + "/";
    }

    private static String hostname() {
        try {
            return InetAddress.getLocalHost().getHostName();
        } catch (Exception e) {
            return "node";
        }
    }

    static String raw(String key) {
        String v = System.getProperty(key);
        if (v == null) {
            v = System.getenv("QDB_" + key.replace('.', '_').toUpperCase());
        }
        return v;
    }

    private static String str(String key, String dflt) {
        String v = raw(key);
        return v == null || v.isBlank() ? dflt : v.trim();
    }

    private static long num(String key, long dflt) {
        String v = raw(key);
        return v == null || v.isBlank() ? dflt : Long.parseLong(v.trim());
    }

    private static boolean bool(String key, boolean dflt) {
        String v = raw(key);
        return v == null || v.isBlank() ? dflt : v.trim().equalsIgnoreCase("true") || v.trim().equals("1");
    }

    private static String secret(String key, String dflt) {
        String file = raw(key + ".file");
        if (file != null && !file.isBlank()) {
            try {
                return Files.readString(Path.of(file.trim())).trim();
            } catch (IOException e) {
                throw new IllegalStateException("cannot read " + file, e);
            }
        }
        return str(key, dflt);
    }
}
