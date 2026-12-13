package qdb.acl;

import io.questdb.log.Log;
import io.questdb.log.LogFactory;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collection;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

/**
 * Grants file, one grant per line, default deny:
 * <pre>
 * # subject     permission  object
 * group:quant   select      trades
 * group:quant   select      book(ts, venue, bid_px, ask_px)   # these columns only
 * user:alice    select      *                                  # every table and view
 * group:feeds   insert      trades                             # ILP writes, incl. auto-create / new columns
 * user:ops      admin                                          # everything
 * *             select      ohlc_1m                            # any authenticated principal
 * </pre>
 * Names are case-insensitive. Views are granted by the view's name; a view grant does not
 * require a grant on its base tables (QuestDB checks the view, not what it reads), which is how
 * row-level filters work: grant the filtered view, not the table. The file is re-read when it changes.
 */
public final class Grants {
    private static final Log LOG = LogFactory.getLog(Grants.class);
    private final Path file;
    /** optional further files (comma separated in the setting), e.g. generated per-app grants; may be missing */
    private final List<Path> extra = new ArrayList<>();
    private volatile Map<String, List<String[]>> bySubject = Map.of();
    private volatile long mtime = Long.MIN_VALUE;
    private volatile long nextCheck;

    public Grants(String file) {
        String[] parts = file == null ? new String[0] : file.split(",");
        this.file = parts.length == 0 ? null : Path.of(parts[0].trim());
        for (int i = 1; i < parts.length; i++) {
            if (!parts[i].isBlank()) {
                extra.add(Path.of(parts[i].trim()));
            }
        }
        refresh(true);
    }

    /** Effective permissions of one principal. Immutable. */
    public static final class Perms {
        public static final Perms NONE = new Perms();
        boolean admin;
        boolean selectAll;
        boolean insertAll;
        /** table (lower case) -> allowed columns (lower case), or null = all columns */
        final Map<String, Set<String>> select = new HashMap<>();
        final Set<String> insert = new HashSet<>();

        public boolean isAdmin() {
            return admin;
        }

        public boolean canSee(String table) {
            return admin || selectAll || insertAll || select.containsKey(lc(table)) || insert.contains(lc(table));
        }

        /** @return null if allowed, else the first column that is not granted ("" = the table itself) */
        public String deniedColumn(String table, Collection<? extends CharSequence> columns) {
            if (admin || selectAll) {
                return null;
            }
            String t = lc(table);
            if (!select.containsKey(t)) {
                return "";
            }
            Set<String> cols = select.get(t);
            if (cols == null) {
                return null;
            }
            for (CharSequence c : columns) {
                if (!cols.contains(lc(c.toString()))) {
                    return c.toString();
                }
            }
            return null;
        }

        public boolean canSelectAny(String table) {
            return admin || selectAll || select.containsKey(lc(table));
        }

        public boolean canInsert(String table) {
            return admin || insertAll || insert.contains(lc(table));
        }

        public boolean canInsertAny() {
            return admin || insertAll || !insert.isEmpty();
        }
    }

    public Perms resolve(CharSequence principal, Collection<? extends CharSequence> groups) {
        refresh(false);
        Map<String, List<String[]>> m = bySubject;
        Perms p = new Perms();
        apply(p, m.get("*"));
        if (principal != null) {
            apply(p, m.get("user:" + lc(principal.toString())));
        }
        if (groups != null) {
            for (CharSequence g : groups) {
                apply(p, m.get("group:" + lc(g.toString())));
            }
        }
        return p;
    }

    private static void apply(Perms p, List<String[]> lines) {
        if (lines == null) {
            return;
        }
        for (String[] g : lines) {
            String perm = g[0];
            String obj = g[1];
            switch (perm) {
                case "admin" -> p.admin = true;
                case "select" -> {
                    if (obj.equals("*")) {
                        p.selectAll = true;
                        break;
                    }
                    int paren = obj.indexOf('(');
                    if (paren < 0) {
                        p.select.put(obj, null);
                    } else {
                        String t = obj.substring(0, paren).trim();
                        if (p.select.containsKey(t) && p.select.get(t) == null) {
                            break; // already all columns
                        }
                        Set<String> cols = p.select.computeIfAbsent(t, k -> new HashSet<>());
                        for (String c : obj.substring(paren + 1, obj.lastIndexOf(')')).split(",")) {
                            if (!c.isBlank()) {
                                cols.add(c.trim());
                            }
                        }
                    }
                }
                case "insert" -> {
                    if (obj.equals("*")) {
                        p.insertAll = true;
                    } else {
                        p.insert.add(obj);
                    }
                }
                default -> {
                }
            }
        }
    }

    private void refresh(boolean force) {
        if (file == null) {
            return;
        }
        long now = System.currentTimeMillis();
        if (!force && now < nextCheck) {
            return;
        }
        nextCheck = now + 1000;
        try {
            long mt = Files.getLastModifiedTime(file).toMillis();
            for (Path x : extra) {
                if (Files.exists(x)) {
                    mt += Files.getLastModifiedTime(x).toMillis() + 1;
                }
            }
            if (!force && mt == mtime) {
                return;
            }
            List<String> all = new ArrayList<>(Files.readAllLines(file, StandardCharsets.UTF_8));
            for (Path x : extra) {
                if (Files.exists(x)) {
                    all.addAll(Files.readAllLines(x, StandardCharsets.UTF_8));
                }
            }
            Map<String, List<String[]>> m = parse(all);
            bySubject = m;
            mtime = mt;
            LOG.advisory().$("acl grants loaded [file=").$(file.toString()).$(", subjects=").$(m.size()).I$();
        } catch (IOException e) {
            if (force) {
                LOG.critical().$("acl grants file unreadable, denying all [file=").$(file.toString()).$(", error=").$(e.getMessage()).I$();
            }
        } catch (RuntimeException e) {
            // keep the previous grants: a typo must not lock everyone out (or let everyone in)
            LOG.critical().$("acl grants file invalid, keeping previous grants [file=").$(file.toString()).$(", error=").$(e.getMessage()).I$();
        }
    }

    static Map<String, List<String[]>> parse(List<String> lines) {
        Map<String, List<String[]>> m = new HashMap<>();
        int ln = 0;
        for (String raw : lines) {
            ln++;
            int hash = raw.indexOf('#');
            String line = (hash >= 0 ? raw.substring(0, hash) : raw).trim();
            if (line.isEmpty()) {
                continue;
            }
            String[] t = line.split("\\s+", 3);
            if (t.length < 2) {
                throw new IllegalArgumentException("line " + ln + ": expected '<subject> <permission> [object]'");
            }
            String subject = lc(t[0]);
            String perm = lc(t[1]);
            String obj = t.length > 2 ? lc(t[2].replaceAll("\\s+", "")) : "";
            if (!subject.equals("*") && !subject.startsWith("user:") && !subject.startsWith("group:")) {
                throw new IllegalArgumentException("line " + ln + ": subject must be user:<name>, group:<name> or *");
            }
            switch (perm) {
                case "admin" -> {
                }
                case "select", "insert" -> {
                    if (obj.isEmpty()) {
                        throw new IllegalArgumentException("line " + ln + ": " + perm + " needs a table name or *");
                    }
                    if (perm.equals("insert") && obj.contains("(")) {
                        throw new IllegalArgumentException("line " + ln + ": insert grants are per table");
                    }
                }
                default -> throw new IllegalArgumentException("line " + ln + ": unknown permission " + perm);
            }
            m.computeIfAbsent(subject, k -> new ArrayList<>()).add(new String[]{perm, obj});
        }
        return m;
    }

    static String lc(String s) {
        return s.toLowerCase(Locale.ROOT);
    }
}
