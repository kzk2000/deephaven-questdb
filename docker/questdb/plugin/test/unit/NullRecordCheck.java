package qdb.pubsub;

import io.questdb.cairo.sql.Record;
import io.questdb.std.Decimal128;
import io.questdb.std.Decimal256;
import io.questdb.std.Numbers;

import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;

/**
 * Regression check for the PROGRESS marker row: every data column is absent, so every getter the QWP encoder
 * may call must return the type's NULL instead of throwing (io.questdb.cairo.sql.NullRecord throws
 * UnsupportedOperationException on 10.2.0, which made the hub loop throw ~600 times a second).
 * Needs QuestDB's classes at run time: test/unit/run.sh runs it with the runtime's own java.
 */
public final class NullRecordCheck {
    public static void main(String[] args) throws Exception {
        int failures = 0;
        int n = 5;
        int[] map = new int[n];
        java.util.Arrays.fill(map, -1);
        MappedRecord marker = new MappedRecord().of(MappedRecord.NULL, map, n);
        marker.stream((byte) 4, 42L);
        int called = 0;
        for (Method m : Record.class.getMethods()) {
            if (!m.isDefault() || !m.getName().startsWith("get")) {
                continue;
            }
            Class<?>[] p = m.getParameterTypes();
            Object[] a;
            if (p.length == 1 && p[0] == int.class) {
                a = new Object[]{0};
            } else if (p.length == 2 && p[0] == int.class && p[1] == int.class) {
                a = new Object[]{0, 0};
            } else if (p.length == 2 && p[1] == Decimal128.class) {
                a = new Object[]{0, new Decimal128()};
            } else if (p.length == 2 && p[1] == Decimal256.class) {
                a = new Object[]{0, new Decimal256()};
            } else {
                continue; // getRecord, getInterval, sinks, array element helpers: never used by the encoder
            }
            if (m.getName().equals("getRecord") || m.getName().equals("getInterval")
                    || m.getName().equals("getLongIPv4") || m.getName().startsWith("getArrayD")) {
                continue;
            }
            called++;
            try {
                m.invoke(marker, a);
            } catch (InvocationTargetException e) {
                failures++;
                System.out.println("FAIL absent column " + m.getName() + " throws " + e.getCause());
            }
        }
        if (marker.getTimestamp(0) != Numbers.LONG_NULL) {
            failures++;
            System.out.println("FAIL designated timestamp of a marker is not NULL");
        }
        if (marker.getByte(n) != 4 || marker.getLong(n + 1) != 42L) {
            failures++;
            System.out.println("FAIL qdb_op / qdb_seq_txn of a marker");
        }
        if (!Double.isNaN(marker.getDouble(1)) || marker.getSymA(2) != null || marker.getArray(3, 0) != null) {
            failures++;
            System.out.println("FAIL double / symbol / array of a marker are not NULL");
        }
        if (called < 30) {
            failures++;
            System.out.println("FAIL only " + called + " getters checked");
        }
        if (failures > 0) {
            System.out.println(failures + " failure(s)");
            System.exit(1);
        }
        System.out.println("NullRecordCheck OK (" + called + " getters)");
    }
}
