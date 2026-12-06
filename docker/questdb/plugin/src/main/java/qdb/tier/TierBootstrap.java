package qdb.tier;

import io.questdb.Bootstrap;
import io.questdb.BootstrapConfiguration;
import io.questdb.cairo.CairoConfiguration;
import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.wal.QdbrWalLocker;
import io.questdb.griffin.FunctionFactory;

import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;

/**
 * QuestDB's bootstrap with the cold-storage SQL functions registered and, with
 * {@code QDB_TIER_BOOTSTRAP=true}, an empty node restored from the newest shared snapshot before
 * the engine opens the database.
 */
public final class TierBootstrap extends Bootstrap {
    private final TierConfig cfg;

    public TierBootstrap(BootstrapConfiguration bc, TierConfig cfg, String... args) {
        super(bc, args);
        this.cfg = cfg;
    }

    @Override
    public CairoEngine newCairoEngine() {
        CairoConfiguration cc = getConfiguration().getCairoConfiguration();
        if (cfg.enabled && cfg.bootstrap) {
            try {
                TierSnapshots.restoreIfEmpty(cfg, Path.of(cc.getDbRoot()));
            } catch (Exception e) {
                throw new IllegalStateException("tier bootstrap failed: " + e.getMessage(), e);
            }
        }
        return new CairoEngine(cc, new QdbrWalLocker(), true) {
            @Override
            protected Iterable<FunctionFactory> getFunctionFactories() {
                List<FunctionFactory> all = new ArrayList<>();
                for (FunctionFactory f : super.getFunctionFactories()) {
                    all.add(f);
                }
                all.addAll(TierFunctions.all());
                return all;
            }
        };
    }
}
