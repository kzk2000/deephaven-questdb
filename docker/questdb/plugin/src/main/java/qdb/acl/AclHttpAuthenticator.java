package qdb.acl;

import io.questdb.cairo.SecurityContext;
import io.questdb.cutlass.http.HttpAuthenticator;
import io.questdb.cutlass.http.HttpConstants;
import io.questdb.cutlass.http.HttpRequestHeader;
import io.questdb.std.ObjList;
import io.questdb.std.ReadOnlyObjList;
import io.questdb.std.str.DirectUtf8Sequence;
import io.questdb.std.str.Utf8s;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Base64;

/**
 * One per HTTP connection (stateful). Accepts:
 * <ul>
 *   <li>{@code Authorization: Bearer <jwt>} -- principal = {@code sub}, groups from the token</li>
 *   <li>{@code Authorization: Basic <user>:<jwt>} -- the same token as a password, for tools that only
 *       do Basic auth; the user name must match the token's principal</li>
 *   <li>{@code Authorization: Basic <http.user>:<http.password>} -- the configured admin, if any</li>
 * </ul>
 */
public final class AclHttpAuthenticator implements HttpAuthenticator {
    private final Jwt jwt;
    private final String adminUser;
    private final byte[] adminPassword;
    private final ObjList<CharSequence> groups = new ObjList<>();
    private long expSeconds = -1;
    private String principal;
    private byte authType = SecurityContext.AUTH_TYPE_NONE;

    public AclHttpAuthenticator(Jwt jwt, String adminUser, String adminPassword) {
        this.jwt = jwt;
        this.adminUser = adminUser == null || adminUser.isEmpty() ? null : adminUser;
        this.adminPassword = adminPassword == null ? null : adminPassword.getBytes(StandardCharsets.UTF_8);
    }

    @Override
    public boolean authenticate(HttpRequestHeader headers) {
        principal = null;
        groups.clear();
        DirectUtf8Sequence h = headers.getHeader(HttpConstants.HEADER_AUTHORIZATION);
        return h != null && authenticate(Utf8s.toString(h));
    }

    /** Same as {@link #authenticate(HttpRequestHeader)} for a raw Authorization header value. */
    public boolean authenticate(String authorization) {
        principal = null;
        expSeconds = -1;
        authType = SecurityContext.AUTH_TYPE_NONE;
        groups.clear();
        if (authorization == null) {
            return false;
        }
        String v = authorization.trim();
        if (v.regionMatches(true, 0, "Bearer ", 0, 7)) {
            return token(v.substring(7).trim(), null);
        }
        if (v.regionMatches(true, 0, "Basic ", 0, 6)) {
            String up;
            try {
                up = new String(Base64.getDecoder().decode(v.substring(6).trim()), StandardCharsets.UTF_8);
            } catch (IllegalArgumentException e) {
                return false;
            }
            int c = up.indexOf(':');
            if (c <= 0) {
                return false;
            }
            String user = up.substring(0, c);
            String pass = up.substring(c + 1);
            if (adminUser != null && adminPassword != null && adminUser.equals(user)
                    && MessageDigest.isEqual(adminPassword, pass.getBytes(StandardCharsets.UTF_8))) {
                principal = user;
                authType = SecurityContext.AUTH_TYPE_CREDENTIALS;
                return true;
            }
            return token(pass, user);
        }
        return false;
    }

    private boolean token(String token, String expectedPrincipal) {
        Jwt.Claims c = jwt.verify(token);
        if (c == null || (expectedPrincipal != null && !expectedPrincipal.equals(c.principal()))) {
            return false;
        }
        principal = c.principal();
        expSeconds = c.expSeconds();
        authType = SecurityContext.AUTH_TYPE_JWK_TOKEN;
        for (String g : c.groups()) {
            groups.add(g);
        }
        return true;
    }

    /** {@code exp} (epoch seconds) of the token accepted by the last authenticate, -1 when none */
    public long getExpSeconds() {
        return expSeconds;
    }

    @Override
    public byte getAuthType() {
        return authType;
    }

    @Override
    public ReadOnlyObjList<CharSequence> getGroups() {
        return groups;
    }

    @Override
    public CharSequence getPrincipal() {
        return principal;
    }

    @Override
    public void clear() {
        principal = null;
        expSeconds = -1;
        authType = SecurityContext.AUTH_TYPE_NONE;
        groups.clear();
    }
}
