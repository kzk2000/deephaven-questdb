"""One Deephaven container per user: create, token refresh, idle reaping."""

import http.client
import json
import os
import threading
import time
import urllib.parse

from config import mem_bytes
from containers import (
    clamp_to_host,
    container_body,
    host_label,
    traefik_labels,
    write_token,
)
from dockerapi import LABEL, DockerError
from httputil import load_json


class Servers:
    """One Deephaven container per user."""

    def __init__(self, cfg, users, docker):
        self.cfg, self.users, self.docker = cfg, users, docker
        self._locks, self._locks_lock = {}, threading.Lock()
        self.state = self._load_state()

    # state: last login and token expiry per user (survives portal restarts)
    def _load_state(self):
        d = load_json(self.cfg.state_file, {})
        return d if isinstance(d, dict) else {}

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(self.cfg.state_file), exist_ok=True)
            tmp = self.cfg.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.cfg.state_file)
        except OSError as e:
            print(f"cannot save state: {e}", flush=True)

    def lock(self, user):
        with self._locks_lock:
            return self._locks.setdefault(user, threading.Lock())

    @staticmethod
    def name(user):
        return f"dh-{user}"

    def status(self, user):
        """dict(state=absent|stopped|starting|ready|error, url=..., ...)"""
        c = self.docker.inspect(self.name(user))
        if c is None:
            return {"state": "absent"}
        st = c["State"]
        if not st.get("Running"):
            return {"state": "stopped", "exit": st.get("ExitCode"), "error": st.get("Error")}
        ports = (c["NetworkSettings"].get("Ports") or {}).get("10000/tcp") or []
        host_port = ports[0]["HostPort"] if ports else None
        psk = c["Config"]["Labels"].get(f"{LABEL}.psk")
        ready = self._probe(c)
        return {
            "state": "ready" if ready else "starting",
            "port": host_port,
            "psk": psk,
            "started": st.get("StartedAt"),
            "token_exp": self.state.get(user, {}).get("token_exp"),
        }

    def _probe(self, c):
        nets = c["NetworkSettings"].get("Networks") or {}
        ip = (nets.get(self.cfg.network) or {}).get("IPAddress")
        if not ip:
            return False
        try:
            conn = http.client.HTTPConnection(ip, 10000, timeout=1.5)
            conn.request("GET", "/ide/")
            ok = conn.getresponse().status < 500
            conn.close()
            return ok
        except OSError:
            return False

    def ensure(self, user):
        """Create/start the user's server and give it a fresh token. Idempotent."""
        u = self.users.get(user)
        if u is None:
            raise PermissionError("unknown user")
        with self.lock(user):
            name = self.name(user)
            c = self.docker.inspect(name)
            image_id = self._image_id()
            stale = c is not None and (
                (image_id is not None and c["Image"] != image_id)
                or c["Config"]["Labels"].get(f"{LABEL}.route") != self._route_key(user)
            )
            if c is not None and not stale and not c["State"].get("Running"):
                stale = True  # a restart gets a new server key (README), so replace the container
            if stale:
                # image rebuilt, routing changed or restart: replace the container (notebooks live in the volume)
                self.docker.remove_managed(name)
                c = None
            if c is None:
                self._create(u)
            self.push_token(u)
            c = self.docker.inspect(name)
            if not c["State"].get("Running"):
                self.docker.call("POST", f"/containers/{name}/start")
            self.state.setdefault(user, {})["last_login"] = time.time()
            self._save_state()

    def _create(self, u):
        mem, cpus = clamp_to_host(self.docker, mem_bytes(u.mem), u.cpus)
        body, _ = container_body(
            self.cfg,
            name=self.name(u.name),
            user=u.name,
            mem=mem,
            cpus=cpus,
            labels={
                f"{LABEL}.user": u.name,
                f"{LABEL}.route": self._route_key(u.name),
                **traefik_labels(self.cfg, f"dh-{host_label(u.name)}", self.host_of(u.name)),
            },
            binds=[f"dhdata-{u.name}:/data/storage"],
            env=[
                "PYTHONPATH=/data/storage/notebooks:/data/storage/notebooks/shared:/data/storage/notebooks/shared/lib"
            ],
        )
        try:
            self.docker.call("POST", f"/containers/create?name={self.name(u.name)}", body)
        except DockerError as e:
            if e.status == 404 and "image" in str(e).lower():
                raise DockerError(
                    404, f"image {self.cfg.image} not found: build it (docker/portal/setup.sh)"
                ) from e
            raise
        print(f"created server for {u.name} ({mem >> 20} MiB, {cpus:g} cpu)", flush=True)

    def _image_id(self):
        try:
            return self.docker.call("GET", f"/images/{self.cfg.image}/json")["Id"]
        except DockerError:
            return None  # missing image: _create reports it

    def _route_key(self, user):
        if self.cfg.routing != "subdomain":
            return "port"
        return f"subdomain:{self.host_of(user)}:{self.cfg.server_middlewares}"

    def host_of(self, user):
        return f"{host_label(user)}.{self.cfg.domain}"

    def url(self, user, st, request_host=None):
        """Browser URL of a running server, PSK included (the link logs straight in)."""
        q = f"/ide/?psk={urllib.parse.quote(st['psk'])}"
        if self.cfg.routing == "subdomain":
            return f"{self.cfg.origin_of(self.host_of(user))}{q}"
        host = self.cfg.public_host or (request_host or "localhost").split(":")[0]
        return f"http://{host}:{st['port']}{q}"

    def public_url(self, user):
        """The server's address for people (no key in it)."""
        if self.cfg.routing == "subdomain":
            return f"{self.cfg.origin_of(self.host_of(user))}/ide/"
        return f"{self.cfg.public_url}/open"

    def origin(self, user):
        return (
            self.public_url(user).rsplit("/ide/", 1)[0] if self.cfg.routing == "subdomain" else None
        )

    def push_token(self, u):
        exp = write_token(self.docker, self.cfg, self.name(u.name), u)
        self.state.setdefault(u.name, {})["token_exp"] = exp

    def stop(self, user):
        with self.lock(user):
            self.docker.stop(self.name(user))

    def sweep(self):
        """Refresh tokens of active users; stop servers of idle or removed users."""
        now = time.time()
        for c in self.docker.managed():
            user = c["Labels"].get(f"{LABEL}.user")
            if c.get("State") != "running" or not user:
                continue
            u = self.users.get(user)
            st = self.state.setdefault(user, {})
            last = max(
                st.get("last_login") or 0, st.get("last_seen") or 0, st.get("last_tool") or 0
            ) or c.get("Created", now)
            try:
                if u is None:
                    print(
                        f"stopping {user}: no longer a user (or no {self.cfg.group_prefix}* group)",
                        flush=True,
                    )
                    self.stop(user)
                elif now - last > self.cfg.session_hours * 3600:
                    print(f"stopping {user}: idle for {(now - last) / 3600:.1f} h", flush=True)
                    self.stop(user)
                elif st.get("token_exp", 0) - now < self.cfg.token_ttl / 3:
                    with self.lock(user):
                        self.push_token(u)
            except Exception as e:  # keep sweeping the others
                print(f"sweep {user}: {e}", flush=True)
        self._save_state()

    def all_servers(self):
        out = []
        for c in self.docker.managed():
            out.append(
                {
                    "user": c["Labels"].get(f"{LABEL}.user"),
                    "state": c.get("State"),
                    "status": c.get("Status"),
                }
            )
        return sorted(out, key=lambda r: r["user"] or "")
