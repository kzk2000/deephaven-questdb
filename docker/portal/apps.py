"""Published apps: a notebook frozen into an always-on Deephaven server that others can open.

The Community edition's answer to Enterprise persistent queries, run by the portal:
- publish = copy the notebook (and helper files it names) into a new version, start `app-<name>`
  from the same image as user servers, in Application Mode with the console disabled, so viewers
  can open and filter its objects without a console
  (console.disable; not a complete sandbox: the shared key is a Deephaven login). Its top-level tables, figures and
  deephaven.ui components become application fields (and query-scope variables for the embed URL).
- viewers: the owner, admins, and the groups / users the owner lists (or every signed-in user).
  Traefik routes app-<name>.<domain> through the same single sign-on + portal /authz check as
  user servers; the portal page /apps/<name> embeds the objects and hands the iframe the app's key.
- the app reads QuestDB as its owner (a token with the owner's groups, refreshed like a server's);
  it stops when the owner loses access (offboarding, no qdb-* group, no sign-in for N days).
- every publish is a version (portal state dir), so rollback = redeploy an older one.
"""

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import tarfile
import threading
import time

import tools
from tools import ToolError

APP_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
APP_DIR = "/qdb-app"  # in the app container: run.py, notebook.py, lib/, qdb.app
STATUS_FILE = "/tmp/qdb-app/status.json"
KEEP_VERSIONS = 20
LABEL = "io.qdb.portal"

# Application Mode script: runs the frozen notebook in the app's scope, exports what it built.
RUNNER = r"""
import json as _qa_json, os as _qa_os, time as _qa_time, traceback as _qa_tb
_qa_status = {"started": _qa_time.time(), "ok": False, "fields": []}

def _qa_kind(v):
    t = type(v)
    mod = getattr(t, "__module__", "") or ""
    name = mod + "." + t.__qualname__
    if mod.startswith("deephaven.table") and name.endswith(".Table"):
        return "table"
    if name.endswith("PartitionedTable"):
        return "partitioned_table"
    if mod.startswith("deephaven.plot") or name.endswith("DeephavenFigure"):
        return "figure"
    if mod.startswith("deephaven.ui"):
        return "ui"
    if mod.startswith("deephaven") and hasattr(v, "j_object"):
        return "widget"
    return None

def _qa_write():
    _qa_os.makedirs(_qa_os.path.dirname(@STATUS@), exist_ok=True)
    with open(@STATUS@ + ".tmp", "w") as f:
        _qa_json.dump(_qa_status, f)
    _qa_os.replace(@STATUS@ + ".tmp", @STATUS@)

try:
    with open("/qdb-app/notebook.py") as _qa_f:
        _qa_src = _qa_f.read()
    exec(compile(_qa_src, @SOURCE@, "exec"), globals())
    from deephaven.appmode import get_app_state as _qa_state
    _qa_app = _qa_state()
    _qa_want = @FIELDS@
    for _qa_k, _qa_v in list(globals().items()):
        if _qa_k.startswith("_") or (_qa_want and _qa_k not in _qa_want):
            continue
        _qa_kd = _qa_kind(_qa_v)
        if _qa_kd is None:
            continue
        _qa_app[_qa_k] = _qa_v
        _qa_d = {"name": _qa_k, "kind": _qa_kd}
        if _qa_kd == "table":
            try:
                _qa_d["rows"], _qa_d["refreshing"] = int(_qa_v.size), bool(_qa_v.is_refreshing)
            except Exception:
                pass
        _qa_status["fields"].append(_qa_d)
    _qa_missing = [f for f in (_qa_want or []) if f not in [d["name"] for d in _qa_status["fields"]]]
    if _qa_missing:
        raise NameError("not created by the notebook (or not a table/figure/ui component): " + ", ".join(_qa_missing))
    if not _qa_status["fields"]:
        raise ValueError("the notebook created no tables, figures or ui components at top level")
    _qa_status["ok"] = True
except BaseException:
    _qa_lines = _qa_tb.format_exc().splitlines(True)
    _qa_status["error"] = "".join(l for l in _qa_lines if "/qdb-app/run.py" not in l)[-8000:]
_qa_status["ready"] = _qa_time.time()
_qa_write()
"""


def runner_script(source_name, fields):
    return (
        RUNNER.replace("@STATUS@", json.dumps(STATUS_FILE))
        .replace("@SOURCE@", json.dumps(source_name))
        .replace("@FIELDS@", repr([str(f) for f in fields] if fields else None))
    )


def app_file(name, title):
    return (
        f"type=script\nscriptType=python\nenabled=true\nid=qdb.app.{name}\nname={title or name}\n"
        "file_0=run.py\n"
    )


def parse_viewers(v):
    """'group:quant, user:bob, all' (or a list) -> normalized list."""
    items = v if isinstance(v, list) else re.split(r"[,\s]+", v or "")
    out = []
    for x in (str(i).strip().lower() for i in items):
        if not x:
            continue
        if x in ("all", "*", "everyone"):
            x = "all"
        elif ":" not in x:
            raise ToolError(f"viewer {x!r}: use group:<name>, user:<name> or all")
        else:
            kind, _, who = x.partition(":")
            if kind not in ("group", "user") or not re.fullmatch(r"[a-z0-9_.-]{1,64}", who):
                raise ToolError(f"viewer {x!r}: use group:<name>, user:<name> or all")
        if x not in out:
            out.append(x)
    return out


def _mem_str(b):
    return f"{b >> 20}m"


class Apps:
    def __init__(self, app, cfg, portal):
        self.app, self.cfg = app, cfg
        self.p = portal  # the running portal module (Docker errors, limits, tokens)
        self.dir = cfg.apps_dir
        self.path = os.path.join(self.dir, "apps.json")
        self.lock = threading.RLock()
        self._wake = threading.Event()
        self._worker = None
        self.db = self._load()
        self._status_cache = {}

    # ---------------------------------------------------------------- state
    def _load(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.path + ".tmp", "w") as f:
            json.dump(self.db, f, indent=1)
        os.replace(self.path + ".tmp", self.path)

    def get(self, name):
        return self.db.get(name)

    @staticmethod
    def container(name):
        return f"app-{name}"

    def host(self, name):
        return f"app-{name}.{self.cfg.domain}"

    def origin(self, name):
        if self.cfg.routing != "subdomain":
            return None
        port = f":{self.cfg.proxy_port}" if self.cfg.proxy_port else ""
        return f"{self.cfg.scheme}://{self.host(name)}{port}"

    def page_url(self, name):
        return f"{self.cfg.public_url}/apps/{name}"

    def name_from_host(self, host):
        suffix = "." + self.cfg.domain
        if host.startswith("app-") and host.endswith(suffix):
            n = host[4 : -len(suffix)]
            return n if APP_RE.match(n) else None
        return None

    # ---------------------------------------------------------------- access
    def is_admin(self, user):
        u = self.app.users.get(user)
        return u is not None and u.is_admin

    def can_view(self, user, name):
        a = self.db.get(name)
        if a is None or not user:
            return False
        u = self.app.users.get(user)
        if u is None:
            return False
        if user == a["owner"] or u.is_admin:
            return True
        if a.get("preview"):
            return False
        for v in a.get("viewers", []):
            if v == "all" or v == f"user:{user}" or (v.startswith("group:") and v[6:] in u.groups):
                return True
        return False

    def can_manage(self, user, name):
        a = self.db.get(name)
        return (
            a is not None
            and self.app.users.get(user) is not None
            and (user == a["owner"] or self.is_admin(user))
        )

    def _need_manage(self, user, name):
        if name not in self.db:
            raise ToolError(f"no app named {name!r} (app_list shows yours)")
        if not self.can_manage(user, name):
            raise ToolError(
                f"{name} belongs to {self.db[name]['owner']}; only the owner or an admin can change it"
            )
        return self.db[name]

    def visible(self, user):
        return [
            n for n in sorted(self.db) if not self.db[n].get("preview") and self.can_view(user, n)
        ]

    # ---------------------------------------------------------------- publish & versions
    def publish(
        self,
        user,
        name,
        notebook,
        title=None,
        description=None,
        viewers=None,
        fields=None,
        include=(),
        notes=None,
        *,
        _snapshot=None,
        _preview_for=None,
        expected_hash=None,
    ):
        """Freeze `notebook` (+ `include`d files) of `user` as the next version of app `name` and deploy it.

        Owner or admin only for an existing name; limits: apps_per_user, apps_groups. `_snapshot`
        (publishing.py) supplies already-frozen source for previews (`_preview_for`: private,
        owner/admin only, expires after 30 minutes, at most 2 per user, no quota slot).
        `expected_hash`: sha256 of the source the caller ran; a mismatch is refused."""
        if not APP_RE.match(name or ""):
            raise ToolError(
                "app name: 3-32 characters, lower case letters, digits and '-', starting with a letter"
            )
        u = self.app.users.get(user)
        if u is None:
            raise ToolError("you have no data access (no qdb-* group)")
        if (
            self.cfg.apps_groups
            and not (set(u.groups) & set(self.cfg.apps_groups))
            and not u.is_admin
        ):
            raise ToolError(
                f"publishing is limited to the groups {', '.join(self.cfg.apps_groups)}"
            )
        with self.lock:
            a = self.db.get(name)
            if a is not None and not self.can_manage(user, name):
                raise ToolError(f"the name {name} is taken (by {a['owner']}); pick another")
            if (
                a is None
                and _preview_for is None
                and sum(1 for x in self.db.values() if x["owner"] == user and not x.get("preview"))
                >= self.cfg.apps_per_user
            ):
                raise ToolError(f"you already have {self.cfg.apps_per_user} apps; delete one first")
        store = self.app.notebooks
        nb = tools.norm_path(notebook, write=True)
        src = _snapshot["source"] if _snapshot is not None else store.read(user, nb)
        if src is None:
            raise ToolError(f"no notebook {nb}")
        if expected_hash and hashlib.sha256(src.encode()).hexdigest() != expected_hash:
            raise ToolError(
                "The saved source differs from the version you ran. Save and run the whole notebook again."
            )
        libs = dict(_snapshot["libs"]) if _snapshot is not None else {}
        for p in include or []:
            rel = tools.norm_path(p, write=True)
            text = store.read(user, rel)
            if text is None:
                raise ToolError(f"no file {rel} (include)")
            libs[rel] = text
        fields = [f for f in (fields or []) if f]
        for f in fields:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", f):
                raise ToolError(f"field {f!r} is not a variable name")
        with self.lock:
            a = self.db.get(name)
            # Notebook reads happen outside the lock. Revalidate before mutating:
            # another publisher may have claimed the name or filled the quota.
            if self.app.users.get(user) is None:
                raise ToolError("you have no data access (no qdb-* group)")
            if a is not None and not self.can_manage(user, name):
                raise ToolError(f"the name {name} is taken (by {a['owner']}); pick another")
            if (
                a is None
                and _preview_for is None
                and sum(1 for x in self.db.values() if x["owner"] == user and not x.get("preview"))
                >= self.cfg.apps_per_user
            ):
                raise ToolError(f"you already have {self.cfg.apps_per_user} apps; delete one first")
            if a is None:
                a = {
                    "name": name,
                    "owner": user,
                    "created": time.time(),
                    "viewers": [],
                    "versions": [],
                    "title": name,
                    "description": "",
                    "desired": "running",
                }
            if _preview_for is not None:
                if sum(1 for x in self.db.values() if x["owner"] == user and x.get("preview")) >= 2:
                    raise ToolError(
                        "Two previews are already active. Discard one before starting another."
                    )
                a["preview"] = _preview_for
                a["expires"] = time.time() + 1800
            if viewers is not None:
                a["viewers"] = parse_viewers(viewers)
            if title is not None:
                a["title"] = str(title)[:80] or name
            if description is not None:
                a["description"] = str(description)[:500]
            n = (a["versions"][-1]["n"] + 1) if a["versions"] else 1
            vdir = os.path.join(self.dir, name, f"v{n}")
            os.makedirs(os.path.join(vdir, "lib"), exist_ok=True)
            with open(os.path.join(vdir, "notebook.py"), "w") as f:
                f.write(src)
            for rel, text in libs.items():
                p = os.path.join(vdir, "lib", rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w") as f:
                    f.write(text)
            sha = hashlib.sha256(
                src.encode() + json.dumps(sorted(libs.items())).encode()
            ).hexdigest()[:10]
            a["versions"].append(
                {
                    "n": n,
                    "created": time.time(),
                    "by": user,
                    "notebook": nb,
                    "sha": sha,
                    "include": sorted(libs),
                    "fields": fields,
                    "notes": (notes or "")[:300],
                }
            )
            a["current"] = n
            a["desired"] = "running"
            a["publisher_groups"] = list(u.groups)
            for old in a["versions"][:-KEEP_VERSIONS]:
                shutil.rmtree(os.path.join(self.dir, name, f"v{old['n']}"), ignore_errors=True)
            a["versions"] = a["versions"][-KEEP_VERSIONS:]
            self.db[name] = a
            self._save()
        try:
            self.deploy(name)
        except Exception:
            if _preview_for is not None:
                # A preview that never started must not hold a quota slot or keep a container around.
                try:
                    self.delete(name)
                except Exception as e:
                    print(f"app {name}: preview cleanup failed: {e}", flush=True)
            raise
        return self.db[name]

    def _version(self, a, n):
        for v in a["versions"]:
            if v["n"] == n:
                return v
        raise ToolError(
            f"{a['name']} has no version {n} (versions: {', '.join(str(v['n']) for v in a['versions'])})"
        )

    def _tar(self, a, v):
        vdir = os.path.join(self.dir, a["name"], f"v{v['n']}")
        buf = io.BytesIO()
        now = int(time.time())

        def add(path, data, mode=0o444):
            ti = tarfile.TarInfo(path)
            ti.size, ti.mode, ti.mtime = len(data), mode, now
            tar.addfile(ti, io.BytesIO(data))

        with tarfile.open(fileobj=buf, mode="w") as tar:
            for d in ("qdb-app", "qdb-app/lib"):
                ti = tarfile.TarInfo(d)
                ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, now
                tar.addfile(ti)
            with open(os.path.join(vdir, "notebook.py"), "rb") as f:
                add("qdb-app/notebook.py", f.read())
            add(
                "qdb-app/run.py",
                runner_script(f"notebooks/{v['notebook']}", v.get("fields")).encode(),
            )
            add("qdb-app/qdb.app", app_file(a["name"], a.get("title")).encode())
            for rel in v.get("include", []):
                with open(os.path.join(vdir, "lib", rel), "rb") as f:
                    parts = rel.split("/")
                    for i in range(1, len(parts)):
                        ti = tarfile.TarInfo("qdb-app/lib/" + "/".join(parts[:i]))
                        ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, now
                        tar.addfile(ti)
                    add("qdb-app/lib/" + rel, f.read())
        return buf.getvalue()

    def _route_labels(self, name):
        if self.cfg.routing != "subdomain":
            return {}
        r = f"app-{name}"
        labels = {
            "traefik.enable": "true",
            "traefik.docker.network": self.cfg.network,
            f"traefik.http.routers.{r}.rule": f"Host(`{self.host(name)}`)",
            f"traefik.http.routers.{r}.entrypoints": self.cfg.traefik_entrypoint,
            f"traefik.http.services.{r}.loadbalancer.server.port": "10000",
        }
        if self.cfg.traefik_certresolver:
            labels[f"traefik.http.routers.{r}.tls.certresolver"] = self.cfg.traefik_certresolver
        if self.cfg.server_middlewares:
            labels[f"traefik.http.routers.{r}.middlewares"] = self.cfg.server_middlewares
        return labels

    def _owner(self, a):
        u = self.app.users.get(a["owner"])
        if u is None:
            raise ToolError(
                f"the owner {a['owner']} has no data access any more; the app cannot run"
            )
        return u

    def deploy(self, name, version=None):
        """(Re)create app-<name> for the current (or given) version and start it."""
        portal = self.p
        with self.lock:
            a = self.db[name]
            v = self._version(a, version or a["current"])
            u = self._owner(a)
            docker, cfg = self.app.docker, self.cfg
            cname = self.container(name)
            try:
                docker.call("DELETE", f"/containers/{cname}?force=true")
            except portal.DockerError as e:
                if e.status != 404:
                    raise
            ncpu, memtotal = self.app.servers._host_limits()
            mem = min(portal.mem_bytes(cfg.app_mem), portal.mem_bytes(u.mem))
            mem = min(mem, memtotal) if memtotal else mem
            cpus = min(cfg.app_cpus, u.cpus, ncpu or cfg.app_cpus)
            heap_mb = max(512, int(mem * 0.75) // (1 << 20))
            psk = secrets.token_urlsafe(24)
            start_opts = " ".join(
                filter(
                    None,
                    [
                        f"-Xmx{heap_mb}m",
                        "-DAuthHandlers=io.deephaven.authentication.psk.PskAuthenticationHandler",
                        f"-Dauthentication.psk={psk}",
                        f"-Ddeephaven.application.dir={APP_DIR}",
                        "-Ddeephaven.console.disable=true",
                        "-DPeriodicUpdateGraph.targetCycleDurationMillis=250",
                        cfg.dh_opts,
                    ],
                )
            )
            binds = []
            if cfg.shared_notebooks:
                binds.append(f"{cfg.shared_notebooks}:/data/storage/notebooks/shared:ro")
            body = {
                "Image": cfg.image,
                "Hostname": cname,
                "Env": [
                    f"START_OPTS={start_opts}",
                    "QDB_TOKEN_FILE=/run/qdb/token",
                    f"QDB_USER={u.name}",
                    f"QDB_HOST={cfg.questdb_host}",
                    f"QDB_APP={name}",
                    f"PYTHONPATH={APP_DIR}/lib:/data/storage/notebooks/shared:/data/storage/notebooks/shared/lib",
                ],
                "Labels": {
                    f"{LABEL}.app": name,
                    f"{LABEL}.owner": u.name,
                    f"{LABEL}.psk": psk,
                    f"{LABEL}.version": str(v["n"]),
                    **self._route_labels(name),
                },
                "ExposedPorts": {"10000/tcp": {}},
                "HostConfig": {
                    "PortBindings": {}
                    if cfg.routing == "subdomain"
                    else {"10000/tcp": [{"HostIp": cfg.bind_ip, "HostPort": ""}]},
                    "Binds": binds,
                    "Memory": mem,
                    "NanoCpus": int(cpus * 1e9),
                    "RestartPolicy": {"Name": "unless-stopped"},
                    "LogConfig": {
                        "Type": "json-file",
                        "Config": {"max-size": "50m", "max-file": "3"},
                    },
                    "NetworkMode": cfg.network,
                    "Init": True,
                    **portal.CONTAINER_CAPS,
                },
            }
            docker.call("POST", f"/containers/create?name={cname}", body)
            docker.put_archive(cname, "/", self._tar(a, v))
            self._push_token(a, u)
            docker.call("POST", f"/containers/{cname}/start")
            a["running_version"] = v["n"]
            a["desired"] = "running"
            a["deployed"] = time.time()
            a.pop("stopped_reason", None)
            a.pop("rotate_pending", None)  # a fresh key was just issued
            self._status_cache.pop(name, None)
            self._save()
            print(
                f"app {name}: v{v['n']} started for {u.name} ({mem >> 20} MiB, {cpus:g} cpu)",
                flush=True,
            )

    def _push_token(self, a, u):
        token, exp = self.p.mint_jwt(self.cfg.jwt_secret, u.name, u.groups, self.cfg.token_ttl)
        self.app.docker.put_file(self.container(a["name"]), "/run/qdb/token", token + "\n")
        a["token_exp"] = exp

    def stop(self, name, reason=None, desired="stopped"):
        portal = self.p
        with self.lock:
            a = self.db[name]
            try:
                self.app.docker.call("POST", f"/containers/{self.container(name)}/stop?t=10")
            except portal.DockerError as e:
                if e.status not in (304, 404):
                    raise
            a["desired"] = desired
            if reason:
                a["stopped_reason"] = reason
            self._status_cache.pop(name, None)
            self._save()

    def delete(self, name):
        portal = self.p
        with self.lock:
            try:
                self.app.docker.call("DELETE", f"/containers/{self.container(name)}?force=true")
            except portal.DockerError as e:
                if e.status != 404:
                    raise
            self.db.pop(name, None)
            shutil.rmtree(os.path.join(self.dir, name), ignore_errors=True)
            self._save()

    def settings(self, name, title=None, description=None, viewers=None):
        with self.lock:
            a = self.db[name]
            rotate = False
            if viewers is not None:
                updated = parse_viewers(viewers)
                rotate = updated != a.get("viewers", []) and a.get("desired") == "running"
                a["viewers"] = updated
            if title is not None:
                a["title"] = str(title)[:80] or name
            if description is not None:
                a["description"] = str(description)[:500]
            self._save()
            if rotate:
                self._rotate_key(name)
            return a

    def _rotate_key(self, name):
        # Viewers know the shared PSK. Stop old sessions before replacing it;
        # if redeployment fails, remain stopped instead of retaining revoked access.
        self.stop(name, "viewer access changed")
        self.deploy(name)

    # Viewers know the shared key, and issued keys are not tracked per recipient. When a user
    # loses viewer access (group change) or leaves, the keys of the apps they could view are
    # rotated. Rotation is best-effort and never raises into a request; an app whose redeploy
    # fails stays stopped.
    def _viewer_match(self, a, user, groups):
        if a.get("preview"):
            return False
        if "admin" in groups:
            return True
        return any(
            v == "all" or v == f"user:{user}" or (v.startswith("group:") and v[6:] in groups)
            for v in a.get("viewers", [])
        )

    def viewable_under(self, user, groups):
        """Names of running, published apps owned by others that `user` could view with `groups`."""
        if not groups:
            return []
        return [
            n
            for n, a in self.db.items()
            if a["owner"] != user
            and not a.get("preview")
            and a.get("desired") == "running"
            and self._viewer_match(a, user, groups)
        ]

    def lost_access(self, user, old_groups):
        """Apps the user could view under old_groups but cannot under their current groups."""
        u = self.app.users.get(user)
        now = list(u.groups) if u is not None else []
        return [
            n
            for n in self.viewable_under(user, old_groups)
            if not self._viewer_match(self.db[n], user, now)
        ]

    def rotate_now(self, names):
        """Rotate each app; returns failure strings, never raises."""
        failures = []
        for name in names:
            try:
                self._rotate_one(name)
            except Exception as e:
                failures.append(f"{name}: {e}")
                print(f"app {name}: key rotation failed: {e}", flush=True)
        return failures

    def _rotate_one(self, name):
        with self.lock:
            a = self.db.get(name)
            if a is None or a.get("preview") or a.get("desired") != "running":
                if a is not None and a.pop("rotate_pending", None):
                    self._save()
                return
        self.stop(
            name, "viewer access changed"
        )  # the old key dies here; a failure keeps it pending
        with self.lock:
            if name in self.db and self.db[name].pop("rotate_pending", None):
                self._save()
        self.deploy(name)

    def queue_rotation(self, names):
        """Mark apps for rotation (persisted, so a restart or the sweep finishes it) and wake the worker."""
        names = [n for n in names if n in self.db]
        if not names:
            return
        with self.lock:
            for n in names:
                self.db[n]["rotate_pending"] = True
            self._save()
        self._wake.set()
        with self.lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._rotation_loop, daemon=True, name="app-rotation"
                )
                self._worker.start()

    def drain_rotations(self):
        names = [n for n, a in list(self.db.items()) if a.get("rotate_pending")]
        return self.rotate_now(names)

    def _rotation_loop(self):
        while True:
            self._wake.wait(30)
            self._wake.clear()
            try:
                self.drain_rotations()
            except Exception as e:
                print(f"app rotation: {e}", flush=True)

    def groups_changed(self, user, old_groups):
        """A user's groups changed. old_groups None = first sign-in: nothing to revoke."""
        if old_groups is None:
            return []
        try:
            lost = self.lost_access(user, old_groups)
            self.queue_rotation(lost)
            return lost
        except Exception as e:
            print(f"app rotation for {user}: {e}", flush=True)
            return []

    # ---------------------------------------------------------------- status & logs
    def status(self, name):
        """dict(state=running|starting|error|stopped|absent, fields, error, version, psk)."""
        a = self.db.get(name)
        if a is None:
            return {"state": "absent"}
        c = self.app.docker.inspect(self.container(name))
        if c is None:
            return {"state": "absent", "reason": a.get("stopped_reason")}
        st = c["State"]
        out = {
            "version": int(c["Config"]["Labels"].get(f"{LABEL}.version", 0)),
            "psk": c["Config"]["Labels"].get(f"{LABEL}.psk"),
            "started": st.get("StartedAt"),
            "restarts": c.get("RestartCount", 0),
        }
        if not st.get("Running"):
            return {
                **out,
                "state": "stopped",
                "exit": st.get("ExitCode"),
                "reason": a.get("stopped_reason"),
            }
        key = (c["Id"], st.get("StartedAt"))
        cached = self._status_cache.get(name)
        if cached and cached[0] == key:
            rs = cached[1]
        else:
            rs = None
            try:
                raw = self.app.docker.get_archive(
                    self.container(name), STATUS_FILE, max_bytes=1 << 20
                )
                with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
                    m = tar.next()
                    rs = json.loads(tar.extractfile(m).read())
                self._status_cache[name] = (key, rs)
            except (FileNotFoundError, ValueError, KeyError, AttributeError, tarfile.TarError):
                rs = None
        if rs is None:
            return {**out, "state": "starting"}
        if not rs.get("ok"):
            return {
                **out,
                "state": "error",
                "error": rs.get("error"),
                "fields": rs.get("fields", []),
            }
        # Traefik excludes containers until their Docker health check passes.
        # The notebook can finish before that, so its receipt alone is not readiness.
        health = (st.get("Health") or {}).get("Status")
        if health == "starting":
            return {**out, "state": "starting"}
        if health == "unhealthy":
            return {**out, "state": "error", "error": "The app server failed its health check."}
        return {**out, "state": "running", "fields": rs.get("fields", [])}

    def logs(self, name, lines=200):
        lines = max(10, min(int(lines or 200), 2000))
        conn = self.p._UnixConn(self.cfg.docker_socket)
        try:
            conn.request(
                "GET", f"/containers/{self.container(name)}/logs?stdout=1&stderr=1&tail={lines}"
            )
            r = conn.getresponse()
            raw = r.read()
            if r.status == 404:
                return "(no container: the app is not deployed)"
        finally:
            conn.close()
        out, i = [], 0
        while i + 8 <= len(raw) and raw[i] in (0, 1, 2):
            n = int.from_bytes(raw[i + 4 : i + 8], "big")
            out.append(raw[i + 8 : i + 8 + n])
            i += 8 + n
        return (b"".join(out) if out else raw).decode(errors="replace")

    # ---------------------------------------------------------------- lifecycle
    def sweep(self):
        """Keep desired-running apps running with fresh tokens; stop apps whose owner lost access."""
        now = time.time()
        self.drain_rotations()
        for name, a in list(self.db.items()):
            try:
                if a.get("preview") and now > a.get("expires", 0):
                    self.delete(name)
                    continue
                if a.get("desired") != "running":
                    continue
                u = self.app.users.get(a["owner"])
                seen = (self.app.servers.state.get(a["owner"]) or {}).get("last_seen") or 0
                if u is None:
                    print(
                        f"app {name}: stopping, owner {a['owner']} has no data access", flush=True
                    )
                    self.stop(name, "the owner has no data access", desired="blocked")
                    continue
                if self.cfg.auth == "proxy" and now - seen > self.cfg.apps_stale_days * 86400:
                    print(
                        f"app {name}: stopping, owner {a['owner']} has not signed in for "
                        f"{self.cfg.apps_stale_days:g} days",
                        flush=True,
                    )
                    self.stop(
                        name,
                        f"the owner has not signed in for {self.cfg.apps_stale_days:g} days",
                        desired="blocked",
                    )
                    continue
                c = self.app.docker.inspect(self.container(name))
                if c is None:
                    self.deploy(name)
                elif not c["State"].get("Running"):
                    if not c["State"].get("Restarting"):
                        with self.lock:
                            self._push_token(a, u)
                            self.app.docker.call(
                                "POST", f"/containers/{self.container(name)}/start"
                            )
                elif a.get("token_exp", 0) - now < self.cfg.token_ttl / 3 or set(u.groups) != set(
                    a.get("token_groups", u.groups)
                ):
                    with self.lock:
                        self._push_token(a, u)
                        a["token_groups"] = list(u.groups)
                        self._save()
            except Exception as e:  # keep sweeping the others
                print(f"app sweep {name}: {e}", flush=True)

    def unblock(self, user):
        """The owner signed in again: restart apps that were stopped because of them."""
        for name, a in list(self.db.items()):
            if (
                a["owner"] == user
                and a.get("desired") == "blocked"
                and self.app.users.get(user) is not None
            ):
                try:
                    self.deploy(name)
                except Exception as e:
                    print(f"app {name}: restart failed: {e}", flush=True)

    def offboard(self, user, groups=None):
        """Stop the user's apps and rotate the keys of apps they could view (groups as they were before
        offboarding; unknown groups rotate every other running app). Returns (stopped, failures)."""
        n, failures = 0, []
        for name, a in list(self.db.items()):
            if a["owner"] == user:
                try:
                    self.stop(name, "the owner was offboarded", desired="blocked")
                    n += 1
                except Exception as e:
                    failures.append(f"{name}: {e}")
        if groups:
            names = self.viewable_under(user, groups)
        else:
            names = [
                m
                for m, a in self.db.items()
                if a["owner"] != user and not a.get("preview") and a.get("desired") == "running"
            ]
        failures += self.rotate_now(names)
        return n, failures

    # ---------------------------------------------------------------- views
    def summary(self, user, name):
        a = self.db[name]
        st = self.status(name)
        st.pop("psk", None)
        cur = next((v for v in a["versions"] if v["n"] == a.get("current")), {})
        return {
            "name": name,
            "title": a.get("title"),
            "owner": a["owner"],
            "viewers": a.get("viewers", []),
            "description": a.get("description", ""),
            "state": st["state"],
            "status": st,
            "version": a.get("current"),
            "notebook": cur.get("notebook"),
            "url": self.page_url(name),
            "can_manage": self.can_manage(user, name),
            "versions": [
                {k: v[k] for k in ("n", "created", "by", "sha", "notebook", "notes")}
                for v in a["versions"]
            ],
        }


# ---------------------------------------------------------------------------------- tools


def _apps(ctx):
    a = getattr(ctx.app, "apps", None)
    if a is None:
        raise ToolError("published apps are turned off on this platform (PORTAL_APPS)")
    ctx.user_obj  # noqa: B018  (data access required)
    return a


def _fmt_summary(s):
    st = s["status"]
    lines = [
        f"{s['name']} ({s['title']}) - {st['state']}"
        + (f", v{st.get('version')}" if st.get("version") else ""),
        f"  owner {s['owner']}; viewers: {', '.join(s['viewers']) or 'owner and admins only'}",
        f"  page: {s['url']}",
    ]
    if s.get("notebook"):
        lines.append(f"  notebook: {s['notebook']} (current version {s['version']})")
    if st.get("fields"):
        lines.append(
            "  shows: "
            + ", ".join(
                f"{f['name']} ({f['kind']}"
                + (f", {f['rows']:,} rows" if f.get("rows") is not None else "")
                + ")"
                for f in st["fields"]
            )
        )
    if st.get("reason"):
        lines.append(f"  stopped: {st['reason']}")
    if st.get("error"):
        lines.append("  error while running the notebook:\n" + st["error"])
    return "\n".join(lines)


def _wait_ready(apps, name, wait):
    deadline = time.time() + max(0, min(float(wait), 240))
    st = apps.status(name)
    while st["state"] == "starting" and time.time() < deadline:
        time.sleep(2)
        st = apps.status(name)
    return st


def t_app_list(ctx, args):
    apps = _apps(ctx)
    names = apps.visible(ctx.user)
    if not names:
        return {
            "text": "No published apps you can see. Publish one with app_publish.",
            "data": {"apps": []},
        }
    sums = [apps.summary(ctx.user, n) for n in names]
    mine = [s for s in sums if s["owner"] == ctx.user]
    others = [s for s in sums if s["owner"] != ctx.user]
    text = []
    if mine:
        text.append("Yours:\n" + "\n".join(_fmt_summary(s) for s in mine))
    if others:
        text.append(
            "Shared with you:\n"
            + "\n".join(
                f"{s['name']} ({s['title']}) by {s['owner']} - {s['state']} - {s['url']}"
                for s in others
            )
        )
    return {"text": "\n\n".join(text), "data": {"apps": sums}}


def t_app_publish(ctx, args):
    apps = _apps(ctx)
    a = apps.publish(
        ctx.user,
        args["name"],
        args["notebook"],
        title=args.get("title"),
        description=args.get("description"),
        viewers=args.get("viewers"),
        fields=args.get("fields"),
        include=args.get("include") or (),
        notes=args.get("notes"),
    )
    st = _wait_ready(apps, a["name"], args.get("wait", 120))
    s = apps.summary(ctx.user, a["name"])
    head = {
        "running": f"Published {a['name']} v{a['current']}.",
        "starting": f"Published {a['name']} v{a['current']}; it is still starting (check app_status).",
        "error": f"Published {a['name']} v{a['current']}, but the notebook failed in the app server. Fix the "
        "notebook and publish again (or app_control rollback).",
    }.get(st["state"], "Published.")
    return {
        "text": head + "\n" + _fmt_summary(s),
        "data": {"app": s},
        "is_error": st["state"] == "error",
    }


def t_app_status(ctx, args):
    apps = _apps(ctx)
    name = args["name"]
    if not apps.can_view(ctx.user, name):
        raise ToolError(f"no app named {name!r} that you can see")
    s = apps.summary(ctx.user, name)
    text = _fmt_summary(s)
    if s["can_manage"]:
        text += "\n  versions: " + ", ".join(
            f"v{v['n']} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(v['created']))}"
            + (f" ({v['notes']})" if v["notes"] else "")
            for v in s["versions"][-8:]
        )
    return {"text": text, "data": {"app": s}}


def t_app_logs(ctx, args):
    apps = _apps(ctx)
    apps._need_manage(ctx.user, args["name"])
    out = apps.logs(args["name"], args.get("lines", 200))
    return out[-20000:] or "(no output yet)"


def t_app_control(ctx, args):
    apps = _apps(ctx)
    name, action = args["name"], args["action"]
    a = apps._need_manage(ctx.user, name)
    if action in ("start", "restart"):
        apps.deploy(name)
    elif action == "stop":
        apps.stop(name, "stopped by its owner")
        return f"{name} stopped. Viewers see it as stopped until it is started again."
    elif action == "rollback":
        n = args.get("version")
        if not n:
            cur = a.get("current")
            older = [v["n"] for v in a["versions"] if v["n"] < cur]
            if not older:
                raise ToolError("no older version to roll back to")
            n = older[-1]
        apps._version(a, int(n))
        with apps.lock:
            a["current"] = int(n)
            apps._save()
        apps.deploy(name)
    else:
        raise ToolError("action: start, stop, restart or rollback")
    st = _wait_ready(apps, name, args.get("wait", 60))
    return {"text": _fmt_summary(apps.summary(ctx.user, name)), "is_error": st["state"] == "error"}


def t_app_settings(ctx, args):
    apps = _apps(ctx)
    apps._need_manage(ctx.user, args["name"])
    apps.settings(args["name"], args.get("title"), args.get("description"), args.get("viewers"))
    return _fmt_summary(apps.summary(ctx.user, args["name"]))


def t_app_delete(ctx, args):
    apps = _apps(ctx)
    apps._need_manage(ctx.user, args["name"])
    apps.delete(args["name"])
    return f"Deleted {args['name']} (its server and every version)."


NAME = {
    "type": "string",
    "description": "app name: lower case letters, digits, '-' (3-32), e.g. btc-desk",
}
VIEWERS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "who may open it besides the owner and admins: 'group:<qdb group>', 'user:<name>' or 'all' "
    "(every signed-in user). Omit to keep the current list (new apps: owner only).",
}

tools.register(
    "app_list",
    "List published apps: yours (state, version, what they show, page URL) and those shared "
    "with you.",
    t_app_list,
    read_only=True,
    requires="apps",
)
tools.register(
    "app_publish",
    """Publish a notebook as an always-on app (like a Deephaven Enterprise persistent
query): its own server runs the notebook and shows its top-level tables, figures and deephaven.ui components to the
viewers you choose, as live pages in the portal. Publishing again creates a new version and restarts the app.
The app reads QuestDB with your access. Run the notebook in your own server first; waits until the app is up and
reports errors from the app server.""",
    t_app_publish,
    properties={
        "name": NAME,
        "notebook": {"type": "string", "description": "notebook path (relative to notebooks/)"},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "viewers": VIEWERS,
        "fields": {
            "type": "array",
            "items": {"type": "string"},
            "description": "variables to show (default: every top-level table/figure/ui component)",
        },
        "include": {
            "type": "array",
            "items": {"type": "string"},
            "description": "other notebook files the notebook imports (copied next to it, importable)",
        },
        "notes": {"type": "string", "description": "what changed in this version"},
        "wait": {
            "type": "integer",
            "description": "seconds to wait for the app to come up (default 120)",
        },
    },
    required=("name", "notebook"),
    requires="apps",
)
tools.register(
    "app_status",
    "State of a published app: running / starting / error (with the traceback from the app "
    "server) / stopped, its version, what it shows, its page and versions.",
    t_app_status,
    properties={"name": NAME},
    required=("name",),
    read_only=True,
    requires="apps",
)
tools.register(
    "app_logs",
    "Recent console output of a published app's server (owner/admin).",
    t_app_logs,
    properties={"name": NAME, "lines": {"type": "integer", "description": "default 200"}},
    required=("name",),
    read_only=True,
    requires="apps",
)
tools.register(
    "app_control",
    "start, stop, restart (picks up a rebuilt image and fresh data) or rollback (to "
    "`version`, default the previous one) a published app.",
    t_app_control,
    properties={
        "name": NAME,
        "action": {"type": "string", "enum": ["start", "stop", "restart", "rollback"]},
        "version": {"type": "integer"},
        "wait": {"type": "integer"},
    },
    required=("name", "action"),
    requires="apps",
)
tools.register(
    "app_settings",
    "Change a published app's title, description or viewers. A changed viewer list restarts a running "
    "app with a new key (old viewer sessions end); title and description do not.",
    t_app_settings,
    properties={
        "name": NAME,
        "title": {"type": "string"},
        "description": {"type": "string"},
        "viewers": VIEWERS,
    },
    required=("name",),
    idempotent=True,
    requires="apps",
)
tools.register(
    "app_delete",
    "Delete a published app: stops its server and removes every version. Ask the user first.",
    t_app_delete,
    properties={"name": NAME},
    required=("name",),
    destructive=True,
    requires="apps",
)
