package qdb.acl;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;

/**
 * Access control settings, from system properties ({@code -Dacl.grants.file=...}) or environment
 * variables ({@code QDB_ACL_GRANTS_FILE=...}); the property wins.
 * <p>
 * ACL is on when {@code acl.enabled=true}, or when a JWT key or a grants file is configured.
 */
public final class AclConfig {
    /** HS256 shared secret (or {@code acl.jwt.hs256.secret.file}); the portal signs user tokens with it */
    public final String hs256Secret = secret("acl.jwt.hs256.secret");
    /** RS256 public key, PEM (X.509 SubjectPublicKeyInfo), e.g. your OIDC provider's signing key */
    public final String rs256PublicKeyFile = str("acl.jwt.rs256.public.key.file", null);
    /** if set, the token's {@code iss} must equal it */
    public final String issuer = str("acl.jwt.issuer", null);
    /** if set, the token's {@code aud} must equal (or contain) it */
    public final String audience = str("acl.jwt.audience", null);
    /** claim holding the user's groups (array of strings, or space/comma separated string) */
    public final String groupsClaim = str("acl.jwt.groups.claim", "groups");
    /** claim naming the user */
    public final String principalClaim = str("acl.jwt.principal.claim", "sub");
    /** members of this group are administrators (all permissions) */
    public final String adminGroup = str("acl.admin.group", "admin");
    /** grants file; re-read when it changes */
    public final String grantsFile = str("acl.grants.file", null);
    /** ILP over TCP has no bearer tokens: trust it (network-level control) unless an auth db is configured */
    public final boolean ilpTcpTrusted = bool("acl.ilp.tcp.trusted", true);
    public final boolean enabled = bool("acl.enabled", hs256Secret != null || rs256PublicKeyFile != null || grantsFile != null);

    static String raw(String key) {
        String v = System.getProperty(key);
        if (v == null) {
            v = System.getenv("QDB_" + key.replace('.', '_').toUpperCase());
        }
        return v == null || v.isEmpty() ? null : v;
    }

    private static String str(String key, String def) {
        String v = raw(key);
        return v == null ? def : v.trim();
    }

    private static boolean bool(String key, boolean def) {
        String v = raw(key);
        return v == null ? def : Boolean.parseBoolean(v.trim());
    }

    private static String secret(String key) {
        String v = raw(key);
        if (v != null) {
            return v;
        }
        String f = raw(key + ".file");
        if (f == null) {
            return null;
        }
        try {
            return Files.readString(Path.of(f.trim()), StandardCharsets.UTF_8).trim();
        } catch (IOException e) {
            throw new IllegalStateException("cannot read " + key + ".file: " + f, e);
        }
    }

    @Override
    public String toString() {
        return "enabled=" + enabled
                + ", hs256=" + (hs256Secret != null)
                + ", rs256=" + (rs256PublicKeyFile != null)
                + ", issuer=" + issuer
                + ", audience=" + audience
                + ", groupsClaim=" + groupsClaim
                + ", adminGroup=" + adminGroup
                + ", grantsFile=" + grantsFile
                + ", ilpTcpTrusted=" + ilpTcpTrusted;
    }
}
