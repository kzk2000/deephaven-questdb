package qdb.tier;

import io.questdb.cairo.CairoConfiguration;
import io.questdb.cairo.sql.Function;
import io.questdb.cairo.sql.Record;
import io.questdb.cairo.sql.SymbolTableSource;
import io.questdb.griffin.FunctionFactory;
import io.questdb.griffin.PlanSink;
import io.questdb.griffin.SqlException;
import io.questdb.griffin.SqlExecutionContext;
import io.questdb.griffin.engine.functions.StrFunction;
import io.questdb.std.IntList;
import io.questdb.std.ObjList;

import java.util.List;

/**
 * SQL surface of cold storage, next to QuestDB's own
 * {@code ALTER TABLE t SET STORAGE POLICY(TO PARQUET 1d, TO REMOTE 7d, DROP REMOTE 1y)},
 * {@code storage_policies()} and {@code table_partitions()} (isRemotelyServed):
 * <pre>
 *   SELECT tier_status();                       -- this node: leader?, last cycle, per-table counts (JSON)
 *   SELECT tier_run();                          -- run a cycle now, return its summary
 *   SELECT tier_snapshot();                     -- upload a bootstrap snapshot of this node
 *   SELECT tier_rehydrate('trades', '2026-10-02');  -- bring a partition back to local disk, pin it here
 *   SELECT tier_release('trades', '2026-10-02');    -- unpin
 *   SELECT * FROM tier_log;                     -- what the agent did on this node
 * </pre>
 * Everything but {@code tier_status} needs a system admin.
 */
final class TierFunctions {
    private TierFunctions() {
    }

    static List<FunctionFactory> all() {
        return List.of(
                new Factory("tier_status()", false, (a, s) -> a.status()),
                new Factory("tier_run()", true, (a, s) -> a.runNow()),
                new Factory("tier_snapshot()", true, (a, s) -> a.snapshot()),
                new Factory("tier_rehydrate(SS)", true, (a, s) -> a.rehydrate(s[0], s[1])),
                new Factory("tier_release(SS)", true, (a, s) -> a.release(s[0], s[1]))
        );
    }

    interface Op {
        String apply(TierAgent agent, String[] args) throws Exception;
    }

    static final class Factory implements FunctionFactory {
        private final String signature;
        private final boolean admin;
        private final Op op;

        Factory(String signature, boolean admin, Op op) {
            this.signature = signature;
            this.admin = admin;
            this.op = op;
        }

        @Override
        public String getSignature() {
            return signature;
        }

        @Override
        public Function newInstance(int position, ObjList<Function> args, IntList argPositions,
                                    CairoConfiguration configuration, SqlExecutionContext ctx) throws SqlException {
            if (admin) {
                ctx.getSecurityContext().authorizeSystemAdmin();
            }
            String[] s = new String[args == null ? 0 : args.size()];
            for (int i = 0; i < s.length; i++) {
                Function f = args.getQuick(i);
                if (!f.isConstant()) {
                    throw SqlException.$(argPositions.getQuick(i), "constant string expected");
                }
                CharSequence cs = f.getStrA(null);
                if (cs == null) {
                    throw SqlException.$(argPositions.getQuick(i), "NULL is not allowed");
                }
                s[i] = cs.toString();
            }
            String name = signature.substring(0, signature.indexOf('('));
            return new Call(name, position, op, s);
        }
    }

    /** evaluates once per execution, in init(), so errors surface as SQL errors */
    static final class Call extends StrFunction {
        private final String name;
        private final int position;
        private final Op op;
        private final String[] args;
        private String result;

        Call(String name, int position, Op op, String[] args) {
            this.name = name;
            this.position = position;
            this.op = op;
            this.args = args;
        }

        @Override
        public void init(SymbolTableSource symbolTableSource, SqlExecutionContext ctx) throws SqlException {
            result = null;
            result = eval();
        }

        private String eval() throws SqlException {
            TierAgent a = TierAgent.get();
            if (a == null) {
                throw SqlException.$(position, new TierConfig().enabled
                        ? "cold storage is starting on this node; retry in a moment"
                        : "cold storage is not enabled on this node (QDB_TIER_ENABLED=true)");
            }
            try {
                return op.apply(a, args);
            } catch (java.util.concurrent.TimeoutException e) {
                throw SqlException.$(position, "still running in the background; see tier_log");
            } catch (Exception e) {
                throw SqlException.$(position, String.valueOf(e.getMessage()));
            }
        }

        private String value() {
            if (result == null) {
                try {
                    result = eval();
                } catch (SqlException e) {
                    throw io.questdb.cairo.CairoException.nonCritical().put(e.getFlyweightMessage());
                }
            }
            return result;
        }

        @Override
        public CharSequence getStrA(Record rec) {
            return value();
        }

        @Override
        public CharSequence getStrB(Record rec) {
            return value();
        }

        @Override
        public int getStrLen(Record rec) {
            return value().length();
        }

        @Override
        public boolean isNonDeterministic() {
            return true;
        }

        @Override
        public boolean isThreadSafe() {
            return false;
        }

        @Override
        public String getName() {
            return name;
        }

        @Override
        public void toPlan(PlanSink sink) {
            sink.val(name).val("()");
        }
    }
}
