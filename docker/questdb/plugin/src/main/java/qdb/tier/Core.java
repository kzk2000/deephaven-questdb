package qdb.tier;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableToken;

import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;

/**
 * The QuestDB side of cold storage lives in the storage-policy source patch
 * ({@code io.questdb.cairo.policy.RemotePartitions}, {@code StoragePolicy}). Reached reflectively so
 * the plugin still compiles against a released QuestDB (QUESTDB_FLAVOR=stock), where cold storage
 * then refuses to start.
 */
final class Core {
    static final int OK = 0;
    static final int SKIPPED = -2;
    static final int CHANGED = -3;
    static final int BUSY = -4;
    /** shorter than the default lease, so one stuck switch cannot outlive leadership */
    private static final long WRITER_TIMEOUT_MILLIS = 60_000;
    private static final Method STAMP;
    private static final Method IS_REMOTE;
    private static final Method SWITCH_TO_REMOTE;
    private static final Method SWITCH_TO_LOCAL;
    private static final Method ENABLE_REMOTE;

    static {
        Method st = null, ir = null, r = null, l = null, e = null;
        try {
            Class<?> c = Class.forName("io.questdb.cairo.policy.RemotePartitions");
            st = c.getMethod("stamp", CairoEngine.class, TableToken.class, String.class);
            ir = c.getMethod("isRemotelyServed", CairoEngine.class, TableToken.class, String.class);
            r = c.getMethod("switchToRemote", CairoEngine.class, TableToken.class, String.class, String.class, long[].class, long.class);
            l = c.getMethod("switchToLocal", CairoEngine.class, TableToken.class, String.class, String.class, long.class);
            e = Class.forName("io.questdb.cairo.policy.StoragePolicy").getMethod("enableRemoteStages", String.class);
        } catch (ReflectiveOperationException ignored) {
        }
        STAMP = st;
        IS_REMOTE = ir;
        SWITCH_TO_REMOTE = r;
        SWITCH_TO_LOCAL = l;
        ENABLE_REMOTE = e;
    }

    private Core() {
    }

    static boolean isSupported() {
        return STAMP != null && IS_REMOTE != null && SWITCH_TO_REMOTE != null && SWITCH_TO_LOCAL != null && ENABLE_REMOTE != null;
    }

    static void enableRemoteStages() {
        if (!isSupported()) {
            throw new IllegalStateException("cold storage needs QuestDB built with docker/questdb/questdb-patches "
                    + "(QUESTDB_FLAVOR=patched, the default); this QuestDB is a stock release");
        }
        call(ENABLE_REMOTE, "qdb.tier");
    }

    /** {name txn, rows, data version} of a partition, or null: take it before verifying its rows */
    static long[] stamp(CairoEngine engine, TableToken tok, String partition) {
        return (long[]) call(STAMP, engine, tok, partition);
    }

    static boolean isRemotelyServed(CairoEngine engine, TableToken tok, String partition) {
        return (Boolean) call(IS_REMOTE, engine, tok, partition);
    }

    static int switchToRemote(CairoEngine engine, TableToken tok, String partition, String file, long[] stamp) {
        return (Integer) call(SWITCH_TO_REMOTE, engine, tok, partition, file, stamp, WRITER_TIMEOUT_MILLIS);
    }

    /** @param localCopy a full copy of the remote file on the database's file system; moved into place */
    static int switchToLocal(CairoEngine engine, TableToken tok, String partition, String localCopy) {
        return (Integer) call(SWITCH_TO_LOCAL, engine, tok, partition, localCopy, WRITER_TIMEOUT_MILLIS);
    }

    static String describe(int rc) {
        return switch (rc) {
            case OK -> "ok";
            case SKIPPED -> "partition is active, missing, read-only or not remote";
            case CHANGED -> "partition changed since it was verified (late rows?); retrying next cycle";
            case BUSY -> "table writer busy; retrying next cycle";
            default -> "switch failed (" + rc + ")";
        };
    }

    private static Object call(Method m, Object... args) {
        try {
            return m.invoke(null, args);
        } catch (InvocationTargetException e) {
            Throwable c = e.getCause();
            throw c instanceof RuntimeException re ? re : new IllegalStateException(c);
        } catch (IllegalAccessException e) {
            throw new IllegalStateException(e);
        }
    }
}
