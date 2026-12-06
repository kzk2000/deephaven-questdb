"""A user's notebook folder (``/data/storage/notebooks`` in their server, the IDE's File Explorer),
read and written through the Docker archive API, so it works whether the server runs or not.
Every overwrite keeps the previous content in ``/data/storage/.qdb-history`` (outside the File
Explorer); restore brings it back."""

import hashlib
import io
import posixpath
import re
import tarfile
import time

from tools import ToolError

ROOT = "/data/storage/notebooks"
HISTORY = "/data/storage/.qdb-history/notebooks"
KEEP_VERSIONS = 30
MAX_FILE = 1 << 20  # notebooks the tools read or write: 1 MiB


def norm_path(path, write=False):
    p = (path or "").strip().replace("\\", "/").lstrip("/")
    if p.startswith("notebooks/"):
        p = p[len("notebooks/") :]
    p = posixpath.normpath(p) if p else ""
    if p in (".", ""):
        if write:
            raise ToolError("give a file name, e.g. analysis/btc_vwap.py")
        return ""
    parts = p.split("/")
    if any(x in ("..", "") or x.startswith(".") for x in parts):
        raise ToolError(
            f"bad path {path!r}: relative to the notebooks folder, no '..' or hidden parts"
        )
    if write and parts[0] == "shared":
        raise ToolError(
            "notebooks/shared is the read-only repo copy; write your own file (e.g. "
            f"{parts[-1]}) instead"
        )
    return p


class NotebookStore:
    def __init__(self, docker, servers):
        self.docker, self.servers = docker, servers

    def _container(self, user):
        name = self.servers.name(user)
        if self.docker.inspect(name) is None:
            raise ToolError(
                "your Deephaven server does not exist yet: start it first (server_control start)"
            )
        return name

    def _members(self, container, path, limit=5000):
        """(TarInfo, ...) of a directory tree, contents skipped (streamed)."""
        out = []
        with self.docker.archive_stream(container, path) as r:
            with tarfile.open(fileobj=r, mode="r|") as tar:
                for m in tar:
                    out.append(m)
                    if len(out) >= limit:
                        break
        return out

    def _owner(self, container):
        try:
            with self.docker.archive_stream(container, ROOT) as r:
                with tarfile.open(fileobj=r, mode="r|") as tar:
                    m = tar.next()
                    return (m.uid, m.gid) if m else (0, 0)
        except FileNotFoundError:
            return 0, 0

    def list(self, user, path=""):
        c = self._container(user)
        rel = norm_path(path)
        try:
            members = self._members(c, posixpath.join(ROOT, rel) if rel else ROOT)
        except FileNotFoundError:
            if rel:
                raise ToolError(f"no such folder: {rel}") from None
            return []
        base = posixpath.basename(ROOT if not rel else rel)
        entries = []
        for m in members:
            name = m.name
            name = name[len(base) :].lstrip("/") if name.startswith(base) else name
            if not name or any(x.startswith(".") for x in name.split("/")):
                continue
            entries.append(
                {
                    "path": posixpath.join(rel, name) if rel else name,
                    "dir": m.isdir(),
                    "size": m.size if m.isfile() else None,
                    "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(m.mtime)),
                }
            )
        return sorted(entries, key=lambda e: e["path"])

    def read(self, user, path, container=None):
        c = container or self._container(user)
        rel = norm_path(path, write=False)
        if not rel:
            raise ToolError("give a file name")
        try:
            raw = self.docker.get_archive(c, posixpath.join(ROOT, rel), max_bytes=MAX_FILE + 65536)
        except FileNotFoundError:
            return None
        except ValueError:
            raise ToolError(f"{rel} is larger than {MAX_FILE >> 10} KiB") from None
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            m = tar.next()
            if m is None or not m.isfile():
                raise ToolError(f"{rel} is a folder")
            data = tar.extractfile(m).read()
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"{rel} is not a text file") from None

    def _put(self, c, rel_paths_and_bytes, base=ROOT):
        uid, gid = self._owner(c)
        buf = io.BytesIO()
        now = int(time.time())
        made = set()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for rel, data in rel_paths_and_bytes:
                parts = rel.split("/")
                for i in range(1, len(parts)):
                    d = "/".join(parts[:i])
                    if d not in made:
                        made.add(d)
                        ti = tarfile.TarInfo(d)
                        ti.type, ti.mode, ti.mtime, ti.uid, ti.gid = (
                            tarfile.DIRTYPE,
                            0o755,
                            now,
                            uid,
                            gid,
                        )
                        tar.addfile(ti)
                ti = tarfile.TarInfo(rel)
                ti.size, ti.mode, ti.mtime, ti.uid, ti.gid = len(data), 0o644, now, uid, gid
                tar.addfile(ti, io.BytesIO(data))
        try:
            self.docker.put_archive(c, base, buf.getvalue())
        except Exception as e:
            if getattr(e, "status", None) != 404 or base in ("/", ""):
                raise
            # the folder does not exist yet (server never started): create it from its parent
            parent, leaf = posixpath.split(base)
            self._put(c, [(leaf + "/" + r, d) for r, d in rel_paths_and_bytes], base=parent)

    def write(self, user, path, content, via="claude"):
        c = self._container(user)
        rel = norm_path(path, write=True)
        data = content.encode("utf-8")
        if len(data) > MAX_FILE:
            raise ToolError(f"notebook too large ({len(data)} bytes; limit {MAX_FILE})")
        old = self.read(user, rel, container=c)
        if old is not None and old.encode("utf-8") == data:
            return {"path": rel, "changed": False, "previous_version": None}
        version = None
        files = [(rel, data)]
        if old is not None:
            version = (
                time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                + "-"
                + hashlib.sha256(old.encode()).hexdigest()[:8]
            )
            self._put(c, [(f"{rel}/{version}", old.encode("utf-8"))], base=HISTORY)
        self._put(c, files)
        self._prune(c, rel)
        return {
            "path": rel,
            "changed": True,
            "created": old is None,
            "previous_version": version,
            "bytes": len(data),
        }

    def history(self, user, path):
        c = self._container(user)
        rel = norm_path(path)
        try:
            members = self._members(c, posixpath.join(HISTORY, rel))
        except FileNotFoundError:
            return []
        return sorted((posixpath.basename(m.name) for m in members if m.isfile()), reverse=True)

    def restore(self, user, path, version):
        c = self._container(user)
        rel = norm_path(path, write=True)
        if not re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", version or ""):
            raise ToolError("version: one of the names notebook_history lists")
        try:
            raw = self.docker.get_archive(
                c, posixpath.join(HISTORY, rel, version), max_bytes=MAX_FILE + 65536
            )
        except FileNotFoundError:
            raise ToolError(f"no version {version} of {rel}") from None
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            m = tar.next()
            data = tar.extractfile(m).read().decode("utf-8")
        return self.write(user, rel, data)

    def delete(self, user, path):
        c = self._container(user)
        rel = norm_path(path, write=True)
        old = self.read(user, rel, container=c)
        if old is None:
            raise ToolError(f"no such notebook: {rel}")
        version = (
            time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            + "-"
            + hashlib.sha256(old.encode()).hexdigest()[:8]
        )
        self._put(c, [(f"{rel}/{version}", old.encode("utf-8"))], base=HISTORY)
        code, out = self.docker.exec_run(c, ["rm", "-f", "--", posixpath.join(ROOT, rel)])
        if code != 0:
            raise ToolError(f"could not delete {rel} (is your server running?): {out.strip()}")
        return {"path": rel, "kept_as_version": version}

    def _prune(self, c, rel):
        try:
            members = self._members(c, posixpath.join(HISTORY, rel))
        except FileNotFoundError:
            return
        versions = sorted(posixpath.basename(m.name) for m in members if m.isfile())
        old = versions[:-KEEP_VERSIONS]
        if old:
            try:
                self.docker.exec_run(
                    c, ["rm", "-f", "--"] + [posixpath.join(HISTORY, rel, v) for v in old]
                )
            except Exception:
                pass  # server stopped: pruned next time
