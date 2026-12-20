package qdb.pubsub;

import io.questdb.FactoryProvider;
import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.SecurityContext;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.security.AllowAllSecurityContext;
import io.questdb.cairo.security.SecurityContextFactory;
import io.questdb.cairo.sql.TableMetadata;
import io.questdb.cutlass.http.DefaultHttpAuthenticatorFactory;
import io.questdb.cutlass.http.HttpAuthenticator;
import io.questdb.cutlass.http.HttpRequestHeader;
import io.questdb.std.ObjList;
import io.questdb.std.str.DirectUtf8Sequence;
import io.questdb.std.str.DirectUtf8Sink;
import io.questdb.std.str.DirectUtf8String;
import io.questdb.std.str.Utf8Sequence;
import io.questdb.std.str.Utf8s;

/**
 * Authentication and authorization for subscriptions, delegated to whatever QuestDB itself is
 * configured with: the server's own HTTP authenticator checks the WebSocket upgrade's
 * {@code Authorization} header, and the server's own {@link SecurityContextFactory} decides what
 * the principal may read. So the gateway enforces exactly the grants SQL over HTTP enforces --
 * with the open-source ACL plugin ({@code qdb.acl}) or any other factory provider.
 * <p>
 * When QuestDB runs without HTTP authentication, the gateway is open too (as before).
 */
final class GatewayAuth {
    private final FactoryProvider fp;
    final boolean required;

    GatewayAuth(FactoryProvider fp) {
        this.fp = fp;
        this.required = fp != null && fp.getHttpAuthenticatorFactory() != DefaultHttpAuthenticatorFactory.INSTANCE;
    }

    /** Who authenticated: principal and groups, frozen at connect (the authenticator is reused). */
    record Identity(String principal, io.questdb.std.ObjList<CharSequence> groups, byte authType, long expiresAtMillis)
            implements io.questdb.cairo.security.PrincipalContext {
        @Override
        public byte getAuthType() {
            return authType;
        }

        @Override
        public io.questdb.std.ReadOnlyObjList<CharSequence> getGroups() {
            return groups;
        }

        @Override
        public CharSequence getPrincipal() {
            return principal;
        }
    }

    /**
     * The principal's current security context, from the identity established at connect.
     * Grants are re-resolved (a revoked grant takes effect, group removal included). The token
     * itself is not re-validated here: {@link #expired} ends the stream when its {@code exp} passes,
     * and the next (re)connect needs a valid one.
     */
    SecurityContext reauthorize(Identity id) {
        if (!required || id == null) {
            return AllowAllSecurityContext.INSTANCE;
        }
        try {
            SecurityContext sc = fp.getSecurityContextFactory().getInstance(id, SecurityContextFactory.HTTP);
            sc.authorizeHttp();
            sc.checkEntityEnabled();
            return sc;
        } catch (Throwable t) {
            return null;
        }
    }

    /** Has the token this identity connected with expired? (A stream must not outlive it.) */
    static boolean expired(Identity id, long nowMillis) {
        return id != null && nowMillis >= id.expiresAtMillis();
    }

    /** @return the identity, or null when the credentials are missing or rejected */
    Identity identify(String authorization) {
        if (!required) {
            return null;
        }
        if (authorization == null || authorization.isBlank()) {
            return null;
        }
        HttpAuthenticator a = fp.getHttpAuthenticatorFactory().getHttpAuthenticator();
        try (DirectUtf8Sink v = new DirectUtf8Sink(authorization.length() + 8)) {
            v.put(authorization);
            if (!a.authenticate(new AuthHeader(v)) || a.getPrincipal() == null) {
                return null;
            }
            io.questdb.std.ObjList<CharSequence> groups = new io.questdb.std.ObjList<>();
            io.questdb.std.ReadOnlyObjList<CharSequence> g = a.getGroups();
            if (g != null) {
                for (int i = 0, n = g.size(); i < n; i++) {
                    groups.add(g.getQuick(i).toString());
                }
            }
            return new Identity(a.getPrincipal().toString(), groups, a.getAuthType(),
                    a.getAuthType() == SecurityContext.AUTH_TYPE_CREDENTIALS || !(a instanceof qdb.acl.AclHttpAuthenticator acl)
                            ? Long.MAX_VALUE : Guards.expiryMillis(acl.getExpSeconds()));
        } catch (Throwable t) {
            return null;
        } finally {
            a.clear();
        }
    }

    /**
     * May this principal stream the whole table (every column)?
     * @return null if allowed, else the error for the client
     */
    static String authorizeSubscribe(CairoEngine engine, SecurityContext sc, TableToken token, String asked) {
        ObjList<CharSequence> cols = new ObjList<>();
        try (TableMetadata m = engine.getTableMetadata(token)) {
            for (int i = 0, n = m.getColumnCount(); i < n; i++) {
                if (m.getColumnType(i) > 0) {
                    cols.add(m.getColumnName(i));
                }
            }
        }
        try {
            sc.authorizeSelect(token, cols);
            return null;
        } catch (Throwable t) {
            return "permission denied: " + t.getMessage();
        }
    }

    /**
     * The answer for a table that does not exist. The grant check comes first: a principal that may not read
     * a table of that name gets the very text it gets for an existing table it may not read (names are not
     * disclosed to it); only one with a grant that covers the name (an admin, {@code *}) hears that there is none.
     */
    static String missingTable(SecurityContext sc, String name) {
        try {
            sc.authorizeSelectOnAnyColumn(new TableToken(name, name, null, 0, true, false, false));
        } catch (Throwable t) {
            return "permission denied: " + t.getMessage();
        }
        return "table does not exist: " + name;
    }

    /** HISTOGRAM discloses row counts only: any column grant suffices. */
    static String authorizeCounts(SecurityContext sc, TableToken token, String asked) {
        try {
            sc.authorizeSelectOnAnyColumn(token);
            return null;
        } catch (Throwable t) {
            return "permission denied: " + t.getMessage();
        }
    }

    /** HISTOGRAM ... WHERE: counts filtered by a column disclose that column, so it must be granted. */
    static String authorizeColumn(SecurityContext sc, TableToken token, String column) {
        try {
            ObjList<CharSequence> cols = new ObjList<>();
            cols.add(column);
            sc.authorizeSelect(token, cols);
            return null;
        } catch (Throwable t) {
            return "permission denied: " + t.getMessage();
        }
    }

    /** Just enough of a request header for an authenticator: the Authorization value. */
    private record AuthHeader(DirectUtf8Sink value) implements HttpRequestHeader {
        @Override
        public DirectUtf8Sequence getHeader(Utf8Sequence name) {
            return Utf8s.equalsIgnoreCaseAscii(name, io.questdb.cutlass.http.HttpConstants.HEADER_AUTHORIZATION) ? value : null;
        }

        @Override
        public DirectUtf8Sequence getBoundary() {
            return null;
        }

        @Override
        public DirectUtf8Sequence getCharset() {
            return null;
        }

        @Override
        public DirectUtf8Sequence getContentDisposition() {
            return null;
        }

        @Override
        public DirectUtf8Sequence getContentDispositionFilename() {
            return null;
        }

        @Override
        public DirectUtf8Sequence getContentDispositionName() {
            return null;
        }

        @Override
        public long getContentLength() {
            return 0;
        }

        @Override
        public DirectUtf8Sequence getContentType() {
            return null;
        }

        @Override
        public ObjList<? extends Utf8Sequence> getHeaderNames() {
            return new ObjList<>();
        }

        @Override
        public DirectUtf8Sequence getMethod() {
            return null;
        }

        @Override
        public DirectUtf8Sequence getMethodLine() {
            return null;
        }

        @Override
        public DirectUtf8String getQuery() {
            return null;
        }

        @Override
        public long getStatementTimeout() {
            return 0;
        }

        @Override
        public DirectUtf8String getUrl() {
            return null;
        }

        @Override
        public DirectUtf8Sequence getUrlParam(Utf8Sequence name) {
            return null;
        }

        @Override
        public boolean isGetRequest() {
            return true;
        }

        @Override
        public boolean isPostRequest() {
            return false;
        }

        @Override
        public boolean isPutRequest() {
            return false;
        }
    }
}
