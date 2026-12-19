package qdb.acl;

import java.util.List;

/**
 * Pure-logic checks of {@link Grants#parse}: a malformed line fails at load (with its line number) instead of
 * passing and then throwing for every principal it matches.
 *   test/unit/run.sh <QuestDB runtime dir>
 */
public final class GrantsCheck {
    private static int failures;

    static void eq(String what, Object want, Object got) {
        if (!java.util.Objects.equals(want, got)) {
            failures++;
            System.out.println("FAIL " + what + ": want " + want + " got " + got);
        }
    }

    /** the parse error message, or null when the lines are valid */
    static String err(String... lines) {
        try {
            Grants.parse(List.of(lines));
            return null;
        } catch (IllegalArgumentException e) {
            return e.getMessage();
        }
    }

    public static void main(String[] args) {
        eq("table", null, err("user:a select t"));
        eq("columns", null, err("user:a select t(a, b)", "group:g select T( x )", "* select *", "user:b insert t", "user:c admin"));
        for (String bad : new String[]{"select t(a, b", "select t(a", "select t(", "select t)", "select t(a))", "select t((a)",
                "select (a)", "select t(a)b", "select t(a)(b)", "select t()x("}) {
            String m = err("# ok", "user:a select t", "user:a " + bad);
            eq("rejected: " + bad, true, m != null && m.startsWith("line 3:"));
        }
        eq("insert with columns", true, err("user:a insert t(a)") != null);
        if (failures > 0) {
            System.out.println(failures + " failure(s)");
            System.exit(1);
        }
        System.out.println("GrantsCheck OK");
    }
}
