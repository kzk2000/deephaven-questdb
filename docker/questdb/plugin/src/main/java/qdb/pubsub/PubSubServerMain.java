package qdb.pubsub;

import io.questdb.ServerMain;
import io.questdb.log.LogFactory;

/**
 * Drop-in replacement for {@code io.questdb.ServerMain}: starts QuestDB unchanged,
 * then the pub/sub endpoint next to it. Same command-line arguments as ServerMain.
 * With {@code QDB_ACL_*} settings (see {@link qdb.acl.AclConfig}) QuestDB starts with the
 * open-source ACL plugin: bearer-token authentication and per-table/column grants on HTTP,
 * which the pub/sub endpoint enforces too.
 * With {@code QDB_TIER_*} settings (see {@link qdb.tier.TierConfig}) old partitions move to shared
 * object storage under per-table storage policies, read by every node from there.
 */
public final class PubSubServerMain {
    public static void main(String[] args) {
        final ServerMain qdb;
        final PubSubServer pubsub;
        final qdb.tier.TierAgent tier;
        try {
            qdb.acl.AclConfig acl = new qdb.acl.AclConfig();
            qdb.tier.TierConfig tierCfg = new qdb.tier.TierConfig();
            io.questdb.BootstrapConfiguration bc = acl.enabled
                    ? new qdb.acl.AclBootstrapConfiguration(acl)
                    : new io.questdb.DefaultBootstrapConfiguration();
            qdb = new ServerMain(new qdb.tier.TierBootstrap(bc, tierCfg, args));
            qdb.start(false);
            qdb.awaitStartup();
            pubsub = new PubSubServer(qdb.getEngine(), new PubSubConfig(), qdb.getConfiguration().getFactoryProvider());
            pubsub.start();
            tier = tierCfg.enabled ? new qdb.tier.TierAgent(qdb.getEngine(), tierCfg) : null;
            if (tier != null) {
                tier.start();
            }
        } catch (Throwable t) {
            //noinspection CallToPrintStackTrace
            t.printStackTrace();
            LogFactory.closeInstance();
            System.exit(55);
            return;
        }
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            System.err.println("SIGTERM received");
            if (tier != null) {
                tier.close();
            }
            try {
                pubsub.close();
            } catch (Throwable ignored) {
            }
            try {
                qdb.close();
            } catch (Throwable ignored) {
            }
            LogFactory.closeInstance();
            System.err.println("QuestDB is shutdown.");
        }, "questdb-shutdown"));
    }
}
