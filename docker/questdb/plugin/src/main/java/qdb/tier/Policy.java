package qdb.tier;

import qdb.util.Json;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * A table's storage policy, read from the {@code _storage_policy} file QuestDB keeps in the table
 * directory ({@code ALTER TABLE t SET STORAGE POLICY(TO PARQUET 1d, TO REMOTE 7d, DROP REMOTE 1y)}).
 * Thresholds use QuestDB's TTL encoding: positive = hours, negative = months, 0 = not set.
 * A stage is due for a partition once the partition's start is that long before the table's
 * newest row (capped at the wall clock): the rule QuestDB uses for TTL and TO PARQUET.
 */
final class Policy {
    static final String FILE = "_storage_policy";
    final int toParquet;
    final int toRemote;
    final int dropRemote;
    final boolean enabled;

    Policy(int toParquet, int toRemote, int dropRemote, boolean enabled) {
        this.toParquet = toParquet;
        this.toRemote = toRemote;
        this.dropRemote = dropRemote;
        this.enabled = enabled;
    }

    /** null when the table has no policy */
    static Policy read(Path tableDir) throws IOException {
        String text;
        try {
            text = Files.readString(tableDir.resolve(FILE), StandardCharsets.UTF_8);
        } catch (NoSuchFileException e) {
            return null;
        }
        return fromFile(text);
    }

    static Policy fromFile(String text) {
        int p = 0, r = 0, d = 0;
        boolean en = true;
        for (String line : text.split("\n")) {
            line = line.trim();
            int eq = line.indexOf('=');
            if (line.isEmpty() || line.charAt(0) == '#' || eq < 1) {
                continue;
            }
            String k = line.substring(0, eq).trim();
            String v = line.substring(eq + 1).trim();
            try {
                switch (k) {
                    case "to_parquet" -> p = Integer.parseInt(v);
                    case "to_remote" -> r = Integer.parseInt(v);
                    case "drop_remote" -> d = Integer.parseInt(v);
                    case "enabled" -> en = Boolean.parseBoolean(v);
                    default -> {
                    }
                }
            } catch (NumberFormatException e) {
                return null;
            }
        }
        return p == 0 && r == 0 ? null : new Policy(p, r, d, en);
    }

    /** the same format QuestDB writes */
    String toFile() {
        return "# storage policy, managed by ALTER TABLE ... SET/DROP/ENABLE/DISABLE STORAGE POLICY\n"
                + "to_parquet=" + toParquet + '\n'
                + (toRemote != 0 ? "to_remote=" + toRemote + '\n' : "")
                + (dropRemote != 0 ? "drop_remote=" + dropRemote + '\n' : "")
                + "enabled=" + enabled + '\n';
    }

    void write(Path tableDir) throws IOException {
        Path tmp = tableDir.resolve(FILE + ".tmp");
        Files.writeString(tmp, toFile(), StandardCharsets.UTF_8);
        Files.move(tmp, tableDir.resolve(FILE), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
    }

    static void delete(Path tableDir) throws IOException {
        Files.deleteIfExists(tableDir.resolve(FILE));
    }

    /** when conversion is due: TO PARQUET, else TO REMOTE (a remote partition is always Parquet) */
    int convertAfter() {
        return toParquet != 0 ? toParquet : toRemote;
    }

    boolean hasRemote() {
        return toRemote != 0;
    }

    /** is a stage with this threshold due for a partition starting at {@code startMicros}? */
    static boolean due(int ttl, long startMicros, long refMicros) {
        if (ttl == 0) {
            return false;
        }
        if (ttl > 0) {
            return startMicros + ttl * 3_600_000_000L <= refMicros;
        }
        Instant s = Instant.ofEpochSecond(Math.floorDiv(startMicros, 1_000_000L), Math.floorMod(startMicros, 1_000_000L) * 1000);
        Instant d = s.atOffset(ZoneOffset.UTC).plusMonths(-ttl).toInstant();
        return d.getEpochSecond() * 1_000_000L + d.getNano() / 1000 <= refMicros;
    }

    static String fmt(int ttl) {
        if (ttl == 0) {
            return null;
        }
        String unit;
        int n;
        if (ttl > 0) {
            n = ttl;
            unit = "HOUR";
            if (n % 24 == 0) {
                n /= 24;
                unit = "DAY";
                if (n % 7 == 0) {
                    n /= 7;
                    unit = "WEEK";
                }
            }
        } else {
            n = -ttl;
            unit = "MONTH";
            if (n % 12 == 0) {
                n /= 12;
                unit = "YEAR";
            }
        }
        return n + " " + unit + (n != 1 ? "S" : "");
    }

    String text() {
        StringBuilder b = new StringBuilder();
        if (toParquet != 0) {
            b.append("TO PARQUET ").append(fmt(toParquet));
        }
        if (toRemote != 0) {
            b.append(b.length() > 0 ? ", " : "").append("TO REMOTE ").append(fmt(toRemote));
        }
        if (dropRemote != 0) {
            b.append(b.length() > 0 ? ", " : "").append("DROP REMOTE ").append(fmt(dropRemote));
        }
        return b + (enabled ? "" : " (disabled)");
    }

    Map<String, Object> toJson() {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("to_parquet", (long) toParquet);
        m.put("to_remote", (long) toRemote);
        m.put("drop_remote", (long) dropRemote);
        m.put("enabled", enabled);
        return m;
    }

    static Policy fromJson(Map<String, Object> m) {
        return new Policy((int) Json.num(m.get("to_parquet"), 0), (int) Json.num(m.get("to_remote"), 0),
                (int) Json.num(m.get("drop_remote"), 0), !Boolean.FALSE.equals(m.get("enabled")));
    }

    boolean sameAs(Policy o) {
        return o != null && o.toParquet == toParquet && o.toRemote == toRemote && o.dropRemote == dropRemote && o.enabled == enabled;
    }

    @Override
    public String toString() {
        return text();
    }
}
