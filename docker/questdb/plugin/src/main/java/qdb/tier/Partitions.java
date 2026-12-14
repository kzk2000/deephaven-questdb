package qdb.tier;

import java.io.IOException;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.time.temporal.IsoFields;
import java.time.temporal.TemporalAdjusters;

/** Partition names, time ranges and directories. */
final class Partitions {
    private Partitions() {
    }

    /** [floor, ceil) of a partition in epoch micros, from its name and the table's PARTITION BY. */
    static long[] range(String name, String partitionBy) {
        LocalDateTime lo;
        LocalDateTime hi;
        switch (partitionBy) {
            case "HOUR" -> {
                lo = LocalDateTime.parse(name.substring(0, 13) + ":00:00");
                hi = lo.plusHours(1);
            }
            case "DAY" -> {
                lo = LocalDate.parse(name.substring(0, 10)).atStartOfDay();
                hi = lo.plusDays(1);
            }
            case "WEEK" -> { // 2026-W40
                int y = Integer.parseInt(name.substring(0, 4));
                int w = Integer.parseInt(name.substring(6, 8));
                LocalDate d = LocalDate.of(y, 6, 1).with(IsoFields.WEEK_OF_WEEK_BASED_YEAR, w)
                        .with(TemporalAdjusters.previousOrSame(java.time.DayOfWeek.MONDAY));
                lo = d.atStartOfDay();
                hi = lo.plusWeeks(1);
            }
            case "MONTH" -> {
                lo = LocalDate.parse(name.substring(0, 7) + "-01").atStartOfDay();
                hi = lo.plusMonths(1);
            }
            case "YEAR" -> {
                lo = LocalDate.parse(name.substring(0, 4) + "-01-01").atStartOfDay();
                hi = lo.plusYears(1);
            }
            default -> {
                // QuestDB 10.3.0: "5 MINUTES" .. "30 MINUTES", directory names yyyy-MM-ddTHHmm
                int minutes = minutePartitionSize(partitionBy);
                if (minutes < 0) {
                    throw new IllegalArgumentException("table is not partitioned by time: " + partitionBy);
                }
                lo = LocalDateTime.parse(name.substring(0, 13) + ":" + name.substring(13, 15) + ":00");
                hi = lo.plusMinutes(minutes);
            }
        }
        return new long[]{micros(lo), micros(hi)};
    }

    /** the minutes of a sub-hour PARTITION BY ("15 MINUTES" -> 15), -1 for anything else */
    static int minutePartitionSize(String partitionBy) {
        String[] parts = partitionBy.trim().split("\\s+");
        if (parts.length != 2 || !parts[1].equalsIgnoreCase("MINUTES") && !parts[1].equalsIgnoreCase("MINUTE")) {
            return -1;
        }
        return switch (parts[0]) {
            case "5", "10", "15", "20", "30" -> Integer.parseInt(parts[0]);
            default -> -1;
        };
    }

    private static long micros(LocalDateTime t) {
        Instant i = t.toInstant(ZoneOffset.UTC);
        return i.getEpochSecond() * 1_000_000L + i.getNano() / 1000;
    }

    static String iso(long micros) {
        return Instant.ofEpochSecond(Math.floorDiv(micros, 1_000_000L), Math.floorMod(micros, 1_000_000L) * 1000L).toString();
    }

    /**
     * The live directory of a partition: {@code name} or {@code name.<txn>} (highest txn wins; older
     * versions wait for the purge job). Null if there is none.
     */
    static Path liveDir(Path tableDir, String name) throws IOException {
        Path best = null;
        long bestTxn = -2;
        try (DirectoryStream<Path> ds = Files.newDirectoryStream(tableDir, name + "*")) {
            for (Path p : ds) {
                String f = p.getFileName().toString();
                long txn;
                if (f.equals(name)) {
                    txn = -1;
                } else if (f.length() > name.length() + 1 && f.charAt(name.length()) == '.'
                        && f.substring(name.length() + 1).chars().allMatch(Character::isDigit)) {
                    txn = Long.parseLong(f.substring(name.length() + 1));
                } else {
                    continue;
                }
                if (Files.isDirectory(p) && txn > bestTxn) {
                    best = p;
                    bestTxn = txn;
                }
            }
        }
        return best;
    }

    /** the name txn of a partition directory ({@code name} is -1, {@code name.<txn>} is txn) */
    static long nameTxn(Path dir, String name) {
        String f = dir.getFileName().toString();
        return f.equals(name) ? -1 : Long.parseLong(f.substring(name.length() + 1));
    }

    /** hard-link every file of a partition directory into a new directory */
    static void linkTree(Path src, Path dst) throws IOException {
        Files.createDirectories(dst);
        try (DirectoryStream<Path> ds = Files.newDirectoryStream(src)) {
            for (Path f : ds) {
                Path t = dst.resolve(f.getFileName().toString());
                if (Files.isSymbolicLink(f)) {
                    Files.createSymbolicLink(t, Files.readSymbolicLink(f));
                } else if (Files.isDirectory(f, java.nio.file.LinkOption.NOFOLLOW_LINKS)) {
                    linkTree(f, t);
                } else {
                    Files.createLink(t, f);
                }
            }
        }
    }

    static void deleteTree(Path p) throws IOException {
        if (!Files.exists(p, java.nio.file.LinkOption.NOFOLLOW_LINKS)) {
            return;
        }
        if (Files.isDirectory(p, java.nio.file.LinkOption.NOFOLLOW_LINKS)) {
            try (DirectoryStream<Path> ds = Files.newDirectoryStream(p)) {
                for (Path c : ds) {
                    deleteTree(c);
                }
            }
        }
        Files.delete(p);
    }
}
