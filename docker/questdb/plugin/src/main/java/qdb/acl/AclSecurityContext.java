package qdb.acl;

import io.questdb.cairo.CairoException;
import io.questdb.cairo.SecurityContext;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.security.AbstractReadOnlySecurityContext;
import io.questdb.cairo.view.ViewDefinition;
import io.questdb.std.ObjList;

import java.util.ArrayList;
import java.util.List;

/**
 * A non-admin principal: reads only what {@link Grants} allows (tables, views, columns), writes
 * only tables with an insert grant, and nothing administrative. The read-only base class denies
 * DDL, WAL and backups, but allows the system and SQL-engine admin gates (files(), glob(),
 * reload_config(), every user's query_activity()) and reports {@code isSystemAdmin()} true, so those
 * are overridden here to require the {@code admin} grant. On QuestDB releases with catalogue hiding
 * ({@code isTableVisible}), objects without a grant also disappear from catalogues.
 */
public final class AclSecurityContext extends AbstractReadOnlySecurityContext {
    /** how long a resolved {@link Grants.Perms} is reused: the grants file itself is re-read at most once a second */
    private static final long REFRESH_NANOS = 1_000_000_000L;
    private final String principal;
    private final List<String> groups;
    private final Grants grants;
    private volatile Grants.Perms perms;
    private volatile long resolvedAt;
    private final long expiresAtMillis;

    /**
     * QuestDB keeps one context for the life of a WebSocket / PG connection, so the context re-resolves the
     * principal's grants (at most once a second) instead of freezing the ones it was created with: a revoke
     * reaches connections that are already open.
     */
    public AclSecurityContext(String principal, List<String> groups, Grants grants, Grants.Perms perms) {
        this(principal, groups, grants, perms, Long.MAX_VALUE);
    }

    /** @param expiresAtMillis from then on the principal has no grants at all (its token expired; Long.MAX_VALUE = never) */
    public AclSecurityContext(String principal, List<String> groups, Grants grants, Grants.Perms perms, long expiresAtMillis) {
        super(true, principal); // true: /settings is read-only
        this.expiresAtMillis = expiresAtMillis;
        this.principal = principal;
        this.groups = groups;
        this.grants = grants;
        this.perms = perms;
        this.resolvedAt = System.nanoTime();
    }

    /** true once the token this connection was opened with expired */
    boolean expired() {
        return System.currentTimeMillis() >= expiresAtMillis;
    }

    public Grants.Perms perms() {
        if (expired()) {
            return Grants.Perms.NONE;
        }
        long now = System.nanoTime();
        if (now - resolvedAt > REFRESH_NANOS) {
            perms = grants.resolve(principal, groups);
            resolvedAt = now;
        }
        return perms;
    }

    private CairoException denied(String what, String object) {
        return CairoException.authorization().put(expired() ? "token expired, permission denied [principal="
                : "permission denied [principal=").put(principal)
                .put(", ").put(what).put('=').put(object).put(']');
    }

    @Override
    public void authorizeSelect(TableToken tableToken, ObjList<CharSequence> columnNames) {
        List<CharSequence> cols = new ArrayList<>(columnNames.size());
        for (int i = 0, n = columnNames.size(); i < n; i++) {
            cols.add(columnNames.getQuick(i));
        }
        String bad = perms().deniedColumn(tableToken.getTableName(), cols);
        if (bad != null) {
            throw bad.isEmpty()
                    ? denied("select", tableToken.getTableName())
                    : denied("select", tableToken.getTableName() + "." + bad);
        }
    }

    @Override
    public void authorizeSelect(ViewDefinition viewDefinition) {
        String v = viewDefinition.getViewToken().getTableName();
        if (!perms().canSelectAny(v)) {
            throw denied("select", v);
        }
    }

    @Override
    public void authorizeSelectOnAnyColumn(TableToken tableToken) {
        if (!perms().canSelectAny(tableToken.getTableName())) {
            throw denied("select", tableToken.getTableName());
        }
    }

    @Override
    public void authorizeInsert(TableToken tableToken) {
        if (!perms().canInsert(tableToken.getTableName())) {
            throw denied("insert", tableToken.getTableName());
        }
    }

    // ILP creates tables and adds columns on the fly; allow it to principals that may write.

    @Override
    public void authorizeTableCreate() {
        if (!perms().canInsertAny()) {
            throw denied("create", "table");
        }
    }

    @Override
    public void authorizeAlterTableAddColumn(TableToken tableToken) {
        if (!perms().canInsert(tableToken.getTableName())) {
            throw denied("alter", tableToken.getTableName());
        }
    }

    // QuestDB 10.3.0: QWP ingestion calls this right after authorizeTableCreate() /
    // authorizeAlterTableAddColumn(), before it auto-creates a table or adds a column (the owner the
    // DDL listener grants the new object to). The read-only base denies it, which would refuse every
    // QWP auto-create of a writer. There is no object ownership here (grants come from the grants file),
    // so accept whoever may write, like authorizeTableCreate().
    @Override
    public void authorizeAutoCreateOwner() {
        if (!perms().canInsertAny()) {
            throw denied("create", "table");
        }
    }

    // AbstractReadOnlySecurityContext allows these (isSystemAdmin() is true, the authorize* return):
    // that let every token run files(), glob(), query_activity(), reload_config() and the like.
    // The identity must hold the admin grant (the factory normally hands admins AllowAll anyway).

    @Override
    public void authorizeSystemAdmin() {
        if (!perms().isAdmin()) {
            throw denied("system admin", "required");
        }
    }

    @Override
    public void authorizeSqlEngineAdmin() {
        if (!perms().isAdmin()) {
            throw denied("sql engine admin", "required");
        }
    }

    @Override
    public boolean isSystemAdmin() {
        return perms().isAdmin();
    }

    @Override
    public boolean isTableVisible(TableToken tableToken) {
        return perms().canSee(tableToken.getTableName());
    }

    @Override
    public CharSequence getSelectCacheScope() {
        // principals see different objects: never share compiled statements across them
        return principal;
    }

    @Override
    protected SecurityContext newPrincipalContext(CharSequence principal) {
        return this; // identity is fixed at authentication
    }
}
