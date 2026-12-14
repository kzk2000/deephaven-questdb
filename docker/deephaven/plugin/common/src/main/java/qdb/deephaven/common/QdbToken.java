package qdb.deephaven.common;

import io.deephaven.internal.log.LoggerFactory;
import io.deephaven.io.logger.Logger;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;

/** Where the bearer token for QuestDB comes from (access control, see the plugin README). */
public final class QdbToken {
    private static final Logger log = LoggerFactory.getLogger(QdbToken.class);

    private QdbToken() {
    }

    /**
     * The bearer token for QuestDB, or null: system property {@code qdb.token.file} / env
     * {@code QDB_TOKEN_FILE} (re-read on every call, so a file refreshed before expiry keeps long-lived
     * subscriptions going), else {@code qdb.token} / {@code QDB_TOKEN}.
     */
    public static String get() {
        String file = prop("qdb.token.file", "QDB_TOKEN_FILE");
        if (file != null) {
            try {
                String t = Files.readString(Path.of(file)).trim();
                if (!t.isEmpty()) {
                    return t;
                }
            } catch (IOException e) {
                log.warn().append("cannot read token file ").append(file).append(": ").append(e.getMessage()).endl();
            }
        }
        return prop("qdb.token", "QDB_TOKEN");
    }

    private static String prop(String key, String env) {
        String v = System.getProperty(key);
        if (v == null || v.isBlank()) {
            v = System.getenv(env);
        }
        return v == null || v.isBlank() ? null : v.trim();
    }
}
