package qdb.acl;

import io.questdb.Bootstrap;
import io.questdb.DefaultBootstrapConfiguration;
import io.questdb.DynamicPropServerConfiguration;
import io.questdb.ServerConfiguration;
import io.questdb.std.FilesFacadeImpl;

/**
 * Stock QuestDB configuration (server.conf + QDB_* env) with {@link AclFactoryProvider} in
 * place of the default factory provider. Use: {@code new ServerMain(new Bootstrap(new AclBootstrapConfiguration(cfg), args))}.
 */
public final class AclBootstrapConfiguration extends DefaultBootstrapConfiguration {
    private final AclConfig cfg;

    public AclBootstrapConfiguration(AclConfig cfg) {
        this.cfg = cfg;
    }

    @Override
    public ServerConfiguration getServerConfiguration(Bootstrap bootstrap) throws Exception {
        return new DynamicPropServerConfiguration(
                bootstrap.getRootDirectory(),
                bootstrap.loadProperties(),
                getEnv(),
                bootstrap.getLog(),
                bootstrap.getBuildInformation(),
                FilesFacadeImpl.INSTANCE,
                bootstrap.getMicrosecondClock(),
                (configuration, engine, freeOnExit) -> new AclFactoryProvider(configuration, cfg)
        );
    }
}
