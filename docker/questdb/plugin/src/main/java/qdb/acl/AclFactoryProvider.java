package qdb.acl;

import io.questdb.FactoryProviderImpl;
import io.questdb.ServerConfiguration;
import io.questdb.cairo.security.SecurityContextFactory;
import io.questdb.cutlass.http.HttpAuthenticatorFactory;
import io.questdb.log.Log;
import io.questdb.log.LogFactory;

import java.util.HashSet;
import java.util.Set;

/**
 * QuestDB's stock factory provider with two parts swapped: HTTP authentication (bearer JWTs)
 * and the security context factory (grants). Everything else -- PGWire users, ILP auth db,
 * cookies, sessions -- stays stock.
 */
public final class AclFactoryProvider extends FactoryProviderImpl {
    private static final Log LOG = LogFactory.getLog(AclFactoryProvider.class);
    private final HttpAuthenticatorFactory http;
    private final SecurityContextFactory scf;

    public AclFactoryProvider(ServerConfiguration configuration, AclConfig cfg) {
        super(configuration);
        Jwt jwt = new Jwt(cfg);
        String httpUser = configuration.getHttpServerConfiguration().getUsername();
        String httpPassword = configuration.getHttpServerConfiguration().getPassword();
        Set<String> admins = new HashSet<>();
        if (httpUser != null && !httpUser.isEmpty()) {
            admins.add(httpUser);
        }
        String pgUser = configuration.getPGWireConfiguration().getDefaultUsername();
        if (pgUser != null && !pgUser.isEmpty()) {
            admins.add(pgUser);
        }
        this.http = () -> new AclHttpAuthenticator(jwt, httpUser, httpPassword);
        this.scf = new AclSecurityContextFactory(cfg, new Grants(cfg.grantsFile), admins);
        LOG.advisory().$("acl enabled [").$(cfg.toString()).$(", admins=").$(admins.toString()).I$();
        if (cfg.hs256Secret == null && cfg.rs256PublicKeyFile == null) {
            LOG.critical().$("acl: no JWT key configured; only the admin user can log in over HTTP").$();
        }
    }

    @Override
    public HttpAuthenticatorFactory getHttpAuthenticatorFactory() {
        return http;
    }

    @Override
    public SecurityContextFactory getSecurityContextFactory() {
        return scf;
    }
}
