package qdb.acl;

import io.questdb.cairo.SecurityContext;
import io.questdb.cairo.security.AllowAllSecurityContext;
import io.questdb.cairo.security.DenyAllSecurityContext;
import io.questdb.cairo.security.PrincipalContext;
import io.questdb.cairo.security.SecurityContextFactory;
import io.questdb.std.ReadOnlyObjList;

import java.util.ArrayList;
import java.util.List;
import java.util.Set;

/**
 * Maps an authenticated principal to a security context: the configured HTTP/PGWire admin user (password
 * login) gets allow-all; everyone else gets a {@link RevocableSecurityContext}: allow-all while they are an
 * administrator (member of the admin group, or {@code admin} in the grants file, checked on every call),
 * otherwise {@link AclSecurityContext} built from their grants, and nothing once their token expired.
 */
public final class AclSecurityContextFactory implements SecurityContextFactory {
    private final AclConfig cfg;
    private final Grants grants;
    private final Set<String> adminUsers;

    public AclSecurityContextFactory(AclConfig cfg, Grants grants, Set<String> adminUsers) {
        this.cfg = cfg;
        this.grants = grants;
        this.adminUsers = adminUsers;
    }

    @Override
    public SecurityContext getInstance(PrincipalContext principalContext, byte interfaceId) {
        CharSequence p = principalContext.getPrincipal();
        if (p == null || p.isEmpty()) {
            return interfaceId == ILP && cfg.ilpTcpTrusted ? AllowAllSecurityContext.INSTANCE : DenyAllSecurityContext.INSTANCE;
        }
        String principal = p.toString();
        List<String> groups = new ArrayList<>();
        ReadOnlyObjList<CharSequence> g = principalContext.getGroups();
        if (g != null) {
            for (int i = 0, n = g.size(); i < n; i++) {
                groups.add(g.getQuick(i).toString());
            }
        }
        boolean configuredAdmin = principalContext.getAuthType() == SecurityContext.AUTH_TYPE_CREDENTIALS
                && adminUsers.contains(principal);
        if (configuredAdmin) {
            return AllowAllSecurityContext.INSTANCE.forPrincipal(principal);
        }
        // a token's lifetime bounds the connection it opened (the same 30 s of clock skew the verifier allows)
        long expiresAt = Long.MAX_VALUE;
        if (principalContext instanceof AclHttpAuthenticator a && a.getAuthType() == SecurityContext.AUTH_TYPE_JWK_TOKEN
                && a.getExpSeconds() >= 0 && a.getExpSeconds() < Long.MAX_VALUE / 1000L - 60) {
            expiresAt = (a.getExpSeconds() + 30) * 1000L;
        }
        AclSecurityContext acl = new AclSecurityContext(principal, groups, grants, grants.resolve(principal, groups), expiresAt);
        // admin (group of the token, or the grants file) is decided on every call: a revoked admin loses it
        // on connections that are already open
        return new RevocableSecurityContext(acl, AllowAllSecurityContext.INSTANCE.forPrincipal(principal),
                groups.contains(cfg.adminGroup));
    }
}
