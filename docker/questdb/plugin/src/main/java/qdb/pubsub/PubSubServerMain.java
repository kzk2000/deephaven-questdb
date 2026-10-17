package qdb.pubsub;

import io.questdb.ServerMain;
import io.questdb.log.LogFactory;

/**
 * Drop-in replacement for {@code io.questdb.ServerMain}: starts QuestDB unchanged,
 * then the pub/sub endpoint next to it. Same command-line arguments as ServerMain.
 * With {@code QDB_ACL_*} settings (see {@link qdb.acl.AclConfig}) QuestDB starts with the
 * open-source ACL plugin: bearer-token authentication and per-table/column grants on HTTP,
 * which the pub/sub endpoint enforces too.
 */
public final class PubSubServerMain {
    public static void main(String[] args) {
        final ServerMain qdb;
        final PubSubServer pubsub;
        try {
            qdb.acl.AclConfig acl = new qdb.acl.AclConfig();
            qdb = acl.enabled
                    ? new ServerMain(new io.questdb.Bootstrap(new qdb.acl.AclBootstrapConfiguration(acl), args))
                    : new ServerMain(args);
            qdb.start(false);
            qdb.awaitStartup();
            pubsub = new PubSubServer(qdb.getEngine(), new PubSubConfig(), qdb.getConfiguration().getFactoryProvider());
            pubsub.start();
        } catch (Throwable t) {
            //noinspection CallToPrintStackTrace
            t.printStackTrace();
            LogFactory.closeInstance();
            System.exit(55);
            return;
        }
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            System.err.println("SIGTERM received");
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
