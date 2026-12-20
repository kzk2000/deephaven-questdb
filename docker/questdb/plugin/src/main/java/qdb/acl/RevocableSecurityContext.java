package qdb.acl;

import io.questdb.cairo.SecurityContext;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.view.ViewDefinition;
import io.questdb.std.ObjList;

/**
 * The security context of a principal that may be an administrator. QuestDB keeps one context for the life
 * of a WebSocket / PG connection, so what it answers is decided on every call: an admin gets everything
 * ({@code allowAll}); a principal whose {@code admin} line was removed from the grants file is held to its
 * table grants ({@link AclSecurityContext}, which re-resolves them at most once a second); a token that
 * expired ends in the same context, whose grants are then empty. Every method of {@link SecurityContext}
 * is forwarded (SecurityContextCheck fails if QuestDB adds one that is not).
 * <p>
 * Pure forwarder, written from the method list of QuestDB 10.3.0's SecurityContext.
 */
final class RevocableSecurityContext implements SecurityContext {
    private final AclSecurityContext acl;
    private final SecurityContext allowAll;
    private final boolean adminByGroup;

    /**
     * @param acl the grants-based context (also the answer once the token expired)
     * @param allowAll the all-allowing context of this principal
     * @param adminByGroup an admin by the admin group of its token: an admin until that token expires
     */
    RevocableSecurityContext(AclSecurityContext acl, SecurityContext allowAll, boolean adminByGroup) {
        this.acl = acl;
        this.allowAll = allowAll;
        this.adminByGroup = adminByGroup;
    }

    /** the context that answers now */
    SecurityContext current() {
        if (acl.expired()) {
            return acl;
        }
        return adminByGroup || acl.perms().isAdmin() ? allowAll : acl;
    }

    @Override
    public SecurityContext asValidationContext() {
        return current().asValidationContext();
    }

    @Override
    public void authorizeAlterMatViewSetRefreshLimit(TableToken a0) {
        current().authorizeAlterMatViewSetRefreshLimit(a0);
    }

    @Override
    public void authorizeAlterMatViewSetRefreshType(TableToken a0) {
        current().authorizeAlterMatViewSetRefreshType(a0);
    }

    @Override
    public void authorizeAlterTableAddColumn(TableToken a0) {
        current().authorizeAlterTableAddColumn(a0);
    }

    @Override
    public void authorizeAlterTableAddIndex(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeAlterTableAddIndex(a0, a1);
    }

    @Override
    public void authorizeAlterTableAlterColumnCache(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeAlterTableAlterColumnCache(a0, a1);
    }

    @Override
    public void authorizeAlterTableAlterColumnType(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeAlterTableAlterColumnType(a0, a1);
    }

    @Override
    public void authorizeAlterTableAlterSymbolCapacity(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeAlterTableAlterSymbolCapacity(a0, a1);
    }

    @Override
    public void authorizeAlterTableAttachPartition(TableToken a0) {
        current().authorizeAlterTableAttachPartition(a0);
    }

    @Override
    public void authorizeAlterTableConvertPartitionToNative(TableToken a0) {
        current().authorizeAlterTableConvertPartitionToNative(a0);
    }

    @Override
    public void authorizeAlterTableConvertPartitionToParquet(TableToken a0) {
        current().authorizeAlterTableConvertPartitionToParquet(a0);
    }

    @Override
    public void authorizeAlterTableDedupDisable(TableToken a0) {
        current().authorizeAlterTableDedupDisable(a0);
    }

    @Override
    public void authorizeAlterTableDedupEnable(TableToken a0) {
        current().authorizeAlterTableDedupEnable(a0);
    }

    @Override
    public void authorizeAlterTableDetachPartition(TableToken a0) {
        current().authorizeAlterTableDetachPartition(a0);
    }

    @Override
    public void authorizeAlterTableDropColumn(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeAlterTableDropColumn(a0, a1);
    }

    @Override
    public void authorizeAlterTableDropIndex(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeAlterTableDropIndex(a0, a1);
    }

    @Override
    public void authorizeAlterTableDropPartition(TableToken a0) {
        current().authorizeAlterTableDropPartition(a0);
    }

    @Override
    public void authorizeAlterTableRenameColumn(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeAlterTableRenameColumn(a0, a1);
    }

    @Override
    public void authorizeAlterTableSetFormat(TableToken a0) {
        current().authorizeAlterTableSetFormat(a0);
    }

    @Override
    public void authorizeAlterTableSetParam(TableToken a0) {
        current().authorizeAlterTableSetParam(a0);
    }

    @Override
    public void authorizeAlterTableSetParquetSettings(TableToken a0) {
        current().authorizeAlterTableSetParquetSettings(a0);
    }

    @Override
    public void authorizeAlterTableSetType(TableToken a0) {
        current().authorizeAlterTableSetType(a0);
    }

    @Override
    public void authorizeAlterView(TableToken a0) {
        current().authorizeAlterView(a0);
    }

    @Override
    public void authorizeAuditView() {
        current().authorizeAuditView();
    }

    @Override
    public void authorizeAutoCreateOwner() {
        current().authorizeAutoCreateOwner();
    }

    @Override
    public void authorizeCopyCancel(SecurityContext a0) {
        current().authorizeCopyCancel(a0);
    }

    @Override
    public void authorizeDatabaseBackup() {
        current().authorizeDatabaseBackup();
    }

    @Override
    public void authorizeDatabaseSnapshot() {
        current().authorizeDatabaseSnapshot();
    }

    @Override
    public void authorizeHttp() {
        current().authorizeHttp();
    }

    @Override
    public void authorizeInsert(TableToken a0) {
        current().authorizeInsert(a0);
    }

    @Override
    public void authorizeLineTcp() {
        current().authorizeLineTcp();
    }

    @Override
    public void authorizeLiveViewCreate() {
        current().authorizeLiveViewCreate();
    }

    @Override
    public void authorizeLiveViewDrop(TableToken a0) {
        current().authorizeLiveViewDrop(a0);
    }

    @Override
    public void authorizeMatViewCreate() {
        current().authorizeMatViewCreate();
    }

    @Override
    public void authorizeMatViewDrop(TableToken a0) {
        current().authorizeMatViewDrop(a0);
    }

    @Override
    public void authorizeMatViewRefresh(TableToken a0) {
        current().authorizeMatViewRefresh(a0);
    }

    @Override
    public void authorizePGWire() {
        current().authorizePGWire();
    }

    @Override
    public void authorizeRebaseWal(TableToken a0) {
        current().authorizeRebaseWal(a0);
    }

    @Override
    public void authorizeResumeWal(TableToken a0) {
        current().authorizeResumeWal(a0);
    }

    @Override
    public void authorizeSelect(ViewDefinition a0) {
        current().authorizeSelect(a0);
    }

    @Override
    public void authorizeSelect(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeSelect(a0, a1);
    }

    @Override
    public void authorizeSelectOnAnyColumn(TableToken a0) {
        current().authorizeSelectOnAnyColumn(a0);
    }

    @Override
    public void authorizeSettings() {
        current().authorizeSettings();
    }

    @Override
    public void authorizeSqlEngineAdmin() {
        current().authorizeSqlEngineAdmin();
    }

    @Override
    public void authorizeSuspendWal(TableToken a0) {
        current().authorizeSuspendWal(a0);
    }

    @Override
    public void authorizeSystemAdmin() {
        current().authorizeSystemAdmin();
    }

    @Override
    public void authorizeTableCreate() {
        current().authorizeTableCreate();
    }

    @Override
    public void authorizeTableCreate(int a0) {
        current().authorizeTableCreate(a0);
    }

    @Override
    public void authorizeTableDrop(TableToken a0) {
        current().authorizeTableDrop(a0);
    }

    @Override
    public void authorizeTableReindex(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeTableReindex(a0, a1);
    }

    @Override
    public void authorizeTableRename(TableToken a0) {
        current().authorizeTableRename(a0);
    }

    @Override
    public void authorizeTableTruncate(TableToken a0) {
        current().authorizeTableTruncate(a0);
    }

    @Override
    public void authorizeTableUpdate(TableToken a0, ObjList<CharSequence> a1) {
        current().authorizeTableUpdate(a0, a1);
    }

    @Override
    public void authorizeTableVacuum(TableToken a0) {
        current().authorizeTableVacuum(a0);
    }

    @Override
    public void authorizeViewCompile(TableToken a0) {
        current().authorizeViewCompile(a0);
    }

    @Override
    public void authorizeViewCreate() {
        current().authorizeViewCreate();
    }

    @Override
    public void authorizeViewDrop(TableToken a0) {
        current().authorizeViewDrop(a0);
    }

    @Override
    public void checkEntityEnabled() {
        current().checkEntityEnabled();
    }

    @Override
    public void clear() {
        acl.clear();
        allowAll.clear();
    }

    @Override
    public CharSequence getAssumedServiceAccount() {
        return current().getAssumedServiceAccount();
    }

    @Override
    public CharSequence getAutoCreateOwner() {
        return current().getAutoCreateOwner();
    }

    @Override
    public CharSequence getPrincipal() {
        return current().getPrincipal();
    }

    @Override
    public CharSequence getSelectCacheScope() {
        return current().getSelectCacheScope();
    }

    @Override
    public CharSequence getSessionPrincipal() {
        return current().getSessionPrincipal();
    }

    @Override
    public boolean isExternal() {
        return current().isExternal();
    }

    @Override
    public boolean isQueryCancellationAllowed() {
        return current().isQueryCancellationAllowed();
    }

    @Override
    public boolean isSystemAdmin() {
        return current().isSystemAdmin();
    }

    @Override
    public boolean isTableVisible(TableToken a0) {
        return current().isTableVisible(a0);
    }

    @Override
    public boolean isWalTableVisible(TableToken a0) {
        return current().isWalTableVisible(a0);
    }

    @Override
    public void setAutoCreateOwner(CharSequence a0) {
        current().setAutoCreateOwner(a0);
    }
}
