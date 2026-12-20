package qdb.tier;

import qdb.util.Json;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.util.LinkedHashMap;
import java.util.Map;

/** The agent's small JSON state files under {@code <root>/.tier} (pins, pending adoptions, ...). */
final class StateFiles {
    private final Path dir;

    StateFiles(Path dir) {
        this.dir = dir;
    }

    Map<String, Object> read(String f) throws IOException {
        Path p = dir.resolve(f);
        return Files.exists(p) ? Json.obj(Files.readString(p)) : new LinkedHashMap<>();
    }

    void write(String f, Map<String, Object> m) throws IOException {
        Path p = dir.resolve(f);
        Path tmp = dir.resolve(f + ".tmp");
        Files.writeString(tmp, Json.write(m));
        Files.move(tmp, p, StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
    }
}
