package qdb.acl;

import io.questdb.cairo.CairoException;
import io.questdb.cairo.SecurityContext;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.security.AllowAllSecurityContext;
import io.questdb.cairo.security.DenyAllSecurityContext;
import io.questdb.std.ObjList;

import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Set;
import java.util.TreeSet;

/**
 * The access-control contexts against the QuestDB runtime the plugin is compiled for:
 * <ul>
 *   <li>every method of {@link SecurityContext} is forwarded by {@link RevocableSecurityContext} (a method QuestDB
 *       adds in a new release is not silently answered by the interface's default);</li>
 *   <li>a principal without any grant is refused by every {@code authorize*} method, except the three protocol
 *       gates ({@code authorizeHttp}, {@code authorizeLineTcp}, {@code authorizePGWire}); a new read-type
 *       method that the read-only base class allows fails here until {@link AclSecurityContext} overrides it;</li>
 *   <li>an administrator whose {@code admin} line is removed from the grants file is no administrator on the same
 *       context at its next call; a context whose token expired answers like a principal without grants.</li>
 * </ul>
 *   test/unit/run.sh <QuestDB runtime dir>
 */
public final class SecurityContextCheck {
    private static int failures;

    static void eq(String what, Object want, Object got) {
        if (!java.util.Objects.equals(want, got)) {
            failures++;
            System.out.println("FAIL " + what + ": want " + want + " got " + got);
        }
    }

    private static final Set<String> PROTOCOL_GATES = Set.of("authorizeHttp", "authorizeLineTcp", "authorizePGWire");
    private static final TableToken TOKEN = new TableToken("t", "t", null, 0, true, false, false);

    private static Object arg(Class<?> t) {
        if (t == TableToken.class) {
            return TOKEN;
        }
        if (t == ObjList.class) {
            return new ObjList<CharSequence>();
        }
        if (t == SecurityContext.class) {
            return DenyAllSecurityContext.INSTANCE;
        }
        if (t == int.class) {
            return 0;
        }
        return null; // ViewDefinition: authorizeSelect(ViewDefinition) is covered by acl_checks.py
    }

    /** true = refused (CairoException), false = allowed, null = not invokable here */
    private static Boolean refused(SecurityContext c, Method m) throws Exception {
        Object[] args = new Object[m.getParameterCount()];
        for (int i = 0; i < args.length; i++) {
            args[i] = arg(m.getParameterTypes()[i]);
            if (args[i] == null) {
                return null;
            }
        }
        try {
            m.invoke(c, args);
            return false;
        } catch (InvocationTargetException e) {
            return e.getCause() instanceof CairoException;
        }
    }

    public static void main(String[] argv) throws Exception {
        // 1. every method of SecurityContext is forwarded
        Set<String> missing = new TreeSet<>();
        for (Method m : SecurityContext.class.getMethods()) {
            if (Modifier.isStatic(m.getModifiers())) {
                continue;
            }
            try {
                if (RevocableSecurityContext.class.getDeclaredMethod(m.getName(), m.getParameterTypes()) == null) {
                    missing.add(m.toString());
                }
            } catch (NoSuchMethodException e) {
                missing.add(m.toString());
            }
        }
        eq("RevocableSecurityContext forwards every SecurityContext method", Set.of(), missing);

        // 2. no grants: every authorize* refuses (except the protocol gates)
        Path dir = Files.createTempDirectory("secctx");
        Path file = dir.resolve("acl.conf");
        Files.writeString(file, "user:ops admin\n");
        Grants grants = new Grants(file.toString());
        AclSecurityContext nobody = new AclSecurityContext("nobody", List.of(), grants, grants.resolve("nobody", List.of()), Long.MAX_VALUE);
        int checked = 0;
        for (Method m : SecurityContext.class.getMethods()) {
            if (!m.getName().startsWith("authorize") || PROTOCOL_GATES.contains(m.getName())) {
                continue;
            }
            Boolean r = refused(nobody, m);
            if (r == null) {
                continue;
            }
            checked++;
            eq("no grants: " + m.getName() + " refused", true, r);
        }
        eq("authorize methods exercised (more than 40)", true, checked > 40);
        eq("no grants: isSystemAdmin", false, nobody.isSystemAdmin());
        eq("no grants: table invisible", false, nobody.isTableVisible(TOKEN));

        // 3. an admin by the grants file, then revoked, on one context
        AclSecurityContext opsAcl = new AclSecurityContext("ops", List.of(), grants, grants.resolve("ops", List.of()), Long.MAX_VALUE);
        RevocableSecurityContext ops = new RevocableSecurityContext(opsAcl, AllowAllSecurityContext.INSTANCE.forPrincipal("ops"), false);
        eq("admin: isSystemAdmin", true, ops.isSystemAdmin());
        eq("admin: authorizeTableDrop", false, refused(ops, SecurityContext.class.getMethod("authorizeTableDrop", TableToken.class)));
        Files.writeString(file, "user:ops select t\n");
        Thread.sleep(2500); // the file is re-read when it changed, the context re-resolves at most once a second
        eq("revoked admin: isSystemAdmin", false, ops.isSystemAdmin());
        eq("revoked admin: authorizeTableDrop", true, refused(ops, SecurityContext.class.getMethod("authorizeTableDrop", TableToken.class)));
        eq("revoked admin keeps its table grant", false, refused(ops,
                SecurityContext.class.getMethod("authorizeSelectOnAnyColumn", TableToken.class)));
        Files.writeString(file, "user:ops admin\n");
        Thread.sleep(2500);
        eq("admin again", true, ops.isSystemAdmin());

        // 4. an expired token: no grants, not even an admin's or the admin group's
        long past = System.currentTimeMillis() - 1;
        AclSecurityContext expiredAcl = new AclSecurityContext("ops", List.of("admins"), grants, grants.resolve("ops", List.of()), past);
        RevocableSecurityContext expired = new RevocableSecurityContext(expiredAcl, AllowAllSecurityContext.INSTANCE.forPrincipal("ops"), true);
        eq("expired admin: isSystemAdmin", false, expired.isSystemAdmin());
        eq("expired: authorizeSelectOnAnyColumn", true, refused(expired,
                SecurityContext.class.getMethod("authorizeSelectOnAnyColumn", TableToken.class)));
        RevocableSecurityContext live = new RevocableSecurityContext(
                new AclSecurityContext("g", List.of("admins"), grants, grants.resolve("g", List.of()), Long.MAX_VALUE),
                AllowAllSecurityContext.INSTANCE.forPrincipal("g"), true);
        eq("admin group, token valid: isSystemAdmin", true, live.isSystemAdmin());

        Files.deleteIfExists(file);
        Files.deleteIfExists(dir);
        if (failures > 0) {
            System.out.println(failures + " failure(s)");
            System.exit(1);
        }
        System.out.println("SecurityContextCheck OK");
    }
}
