"""The Docker Engine API over its unix socket: the few calls the portal needs."""

import http.client
import io
import json
import os
import socket
import tarfile
import time
import urllib.parse

LABEL = "io.qdb.portal"


# Owner code runs as root in the user and app containers: drop every capability but the few a
# root process needs to manage its own files and processes. Docker's default set also has NET_RAW
# (ARP/ICMP spoofing on the shared network), NET_BIND_SERVICE, MKNOD, SETFCAP, SETPCAP,
# SYS_CHROOT and AUDIT_WRITE, none of which Deephaven needs.
CONTAINER_CAPS = {
    "CapDrop": ["ALL"],
    "CapAdd": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID"],
    "SecurityOpt": ["no-new-privileges"],
}


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(60)
        self.sock.connect(self._path)


class DockerError(Exception):
    def __init__(self, status, msg):
        super().__init__(f"docker {status}: {msg}")
        self.status = status


class Docker:
    """The few Docker Engine API calls the portal needs."""

    def __init__(self, socket_path):
        self.socket_path = socket_path

    def call(
        self, method, path, body=None, raw=None, ctype="application/json", ok=(200, 201, 204, 304)
    ):
        conn = UnixConn(self.socket_path)
        try:
            data = (
                raw
                if raw is not None
                else (json.dumps(body).encode() if body is not None else None)
            )
            headers = {"Content-Type": ctype} if data is not None else {}
            conn.request(method, path, body=data, headers=headers)
            r = conn.getresponse()
            payload = r.read()
            if r.status not in ok:
                try:
                    msg = json.loads(payload).get("message", payload.decode())
                except ValueError:
                    msg = payload.decode(errors="replace")
                raise DockerError(r.status, msg)
            return (
                json.loads(payload)
                if payload and r.getheader("Content-Type", "").startswith("application/json")
                else None
            )
        finally:
            conn.close()

    def inspect(self, name):
        try:
            return self.call("GET", f"/containers/{name}/json")
        except DockerError as e:
            if e.status == 404:
                return None
            raise

    def host_limits(self):
        """(CPU count, memory bytes) of the Docker host; (0, 0) if it does not say."""
        try:
            info = self.call("GET", "/info")
            return info.get("NCPU") or 0, info.get("MemTotal") or 0
        except DockerError:
            return 0, 0

    def managed(self):
        flt = urllib.parse.quote(json.dumps({"label": [f"{LABEL}.user"]}))
        return self.call("GET", f"/containers/json?all=true&filters={flt}")

    def put_file(self, name, path, content, mode=0o444):
        """Write one file into a container (works before and after start)."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            d = tarfile.TarInfo(os.path.dirname(path).lstrip("/"))
            d.type, d.mode, d.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
            tar.addfile(d)
            ti = tarfile.TarInfo(path.lstrip("/"))
            data = content.encode()
            ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
            tar.addfile(ti, io.BytesIO(data))
        self.call(
            "PUT",
            f"/containers/{name}/archive?path=/",
            raw=buf.getvalue(),
            ctype="application/x-tar",
        )

    def put_archive(self, name, dir_path, tar_bytes):
        """Extract a tar into an existing directory of a container (running or not)."""
        q = urllib.parse.quote(dir_path)
        self.call(
            "PUT", f"/containers/{name}/archive?path={q}", raw=tar_bytes, ctype="application/x-tar"
        )

    def get_archive(self, name, path, max_bytes=16 << 20):
        """A tar of one file or directory of a container. FileNotFoundError if absent."""
        with self.archive_stream(name, path) as r:
            data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"{path}: larger than {max_bytes} bytes")
        return data

    def archive_stream(self, name, path):
        """Context manager: the HTTP response streaming a tar of path (for large directories)."""
        docker = self

        class _Stream:
            def __enter__(self):
                self.conn = UnixConn(docker.socket_path)
                self.conn.request(
                    "GET", f"/containers/{name}/archive?path={urllib.parse.quote(path)}"
                )
                r = self.conn.getresponse()
                if r.status == 404:
                    r.read()
                    self.conn.close()
                    raise FileNotFoundError(path)
                if r.status != 200:
                    msg = r.read().decode(errors="replace")
                    self.conn.close()
                    raise DockerError(r.status, msg)
                return r

            def __exit__(self, *exc):
                self.conn.close()

        return _Stream()

    def exec_run(self, name, cmd, timeout=30):
        """Run a command in a running container: (exit code, combined output)."""
        ex = self.call(
            "POST",
            f"/containers/{name}/exec",
            {"Cmd": list(cmd), "AttachStdout": True, "AttachStderr": True},
        )
        conn = UnixConn(self.socket_path)
        conn.timeout = timeout
        try:
            conn.request(
                "POST",
                f"/exec/{ex['Id']}/start",
                body=json.dumps({"Detach": False, "Tty": False}),
                headers={"Content-Type": "application/json"},
            )
            r = conn.getresponse()
            raw = r.read()
        finally:
            conn.close()
        code = (self.call("GET", f"/exec/{ex['Id']}/json") or {}).get("ExitCode")
        return code, (_demux(raw) or b"").decode(errors="replace")

    def remove(self, name):
        """Force-remove a container; already gone is fine."""
        try:
            self.call("DELETE", f"/containers/{name}?force=true")
        except DockerError as e:
            if e.status != 404:
                raise

    def remove_managed(self, name):
        """Force-remove a container the portal created (it carries our labels). One that someone else
        created under the same name is left alone: PermissionError."""
        c = self.inspect(name)
        if c is None:
            return
        labels = (c.get("Config") or {}).get("Labels") or {}
        if not any(k.startswith(LABEL + ".") for k in labels):
            raise PermissionError(f"a container named {name} exists that the portal did not create")
        self.remove(name)

    def stop(self, name):
        """Stop a container (10 s grace); already stopped or gone is fine."""
        try:
            self.call("POST", f"/containers/{name}/stop?t=10")
        except DockerError as e:
            if e.status not in (304, 404):
                raise

    def logs(self, name, lines):
        """The last `lines` log lines (stdout + stderr) of a container, or None if it is absent."""
        conn = UnixConn(self.socket_path)
        try:
            conn.request("GET", f"/containers/{name}/logs?stdout=1&stderr=1&tail={lines}")
            r = conn.getresponse()
            raw = r.read()
            if r.status == 404:
                return None
        finally:
            conn.close()
        return (_demux(raw) or raw).decode(errors="replace")


def _demux(raw):
    """Payload of Docker's multiplexed stream (an 8-byte header per frame); b"" if not framed."""
    out, i = [], 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2):
        n = int.from_bytes(raw[i + 4 : i + 8], "big")
        out.append(raw[i + 8 : i + 8 + n])
        i += 8 + n
    return b"".join(out)
