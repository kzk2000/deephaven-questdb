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
- the app reads QuestDB as its own identity `app-<name>` (grants.py: only the tables it uses, never more
  than its owner may read; the owner's token is never put in the container; refreshed like a server's);
  it stops when the owner loses access (offboarding, no qdb-* group, no sign-in for N days).
- every publish is a version (portal state dir), so rollback = redeploy an older one.
"""

import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import threading
import time

import grants
import notebooks
from apprunner import STATUS_FILE, app_file, runner_script
from auth import may_publish
from config import mem_bytes
from types import SimpleNamespace

from containers import clamp_to_host, container_body, traefik_labels, write_token
from dockerapi import LABEL
from tools import ToolError

APP_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
APP_DIR = "/qdb-app"  # in the app container: run.py, notebook.py, lib/, qdb.app
KEEP_VERSIONS = 20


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


class Apps:
    def __init__(self, app, cfg):
        self.app, self.cfg = app, cfg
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
        return self.cfg.origin_of(self.host(name))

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

    def need_manage(self, user, name):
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
        tables=None,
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
        if not may_publish(self.cfg, u):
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
        nb = notebooks.norm_path(notebook, write=True)
        src = _snapshot["source"] if _snapshot is not None else store.read(user, nb)
        if src is None:
            raise ToolError(f"no notebook {nb}")
        if expected_hash and hashlib.sha256(src.encode()).hexdigest() != expected_hash:
            raise ToolError(
                "The saved source differs from the version you ran. Save and run the whole notebook again."
            )
        libs = dict(_snapshot["libs"]) if _snapshot is not None else {}
        for p in include or []:
            rel = notebooks.norm_path(p, write=True)
            text = store.read(user, rel)
            if text is None:
                raise ToolError(f"no file {rel} (include)")
            libs[rel] = text
        fields = [f for f in (fields or []) if f]
        for f in fields:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", f):
                raise ToolError(f"field {f!r} is not a variable name")
        tables = [str(t).strip().lower() for t in (tables or []) if str(t).strip()]
        tables = self._scope_tables(
            name, u, tables or None, [src, *libs.values()]
        )  # ToolError when the owner may not read one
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
                    "tables": tables,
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

    def _owner_grants(self, u):
        try:
            with open(self.cfg.acl_file) as f:
                text = f.read()
        except (OSError, TypeError, AttributeError):
            text = ""
        return grants.owner_select(
            grants.parse(text), getattr(u, "name", ""), getattr(u, "groups", ())
        )

    def _scope_tables(self, name, u, declared, sources):
        """The QuestDB tables the app may read: declared (or detected in the source), all readable by `u`."""
        everything, allowed = self._owner_grants(u)
        tables = (
            declared if declared is not None else grants.detect_tables(sources, everything, allowed)
        )
        try:
            grants.app_lines(name, tables, everything, allowed)
        except ValueError as e:
            raise ToolError(f"tables: {e}") from None
        return sorted(set(tables))

    def _app_lines(self, a):
        """Grant lines of one app now: its current version's tables the owner may still read."""
        u = self.app.users.get(a["owner"])
        if u is None or a.get("desired") == "blocked":
            return []
        try:
            v = self.get_version(a, a["current"])
        except ToolError:
            return []
        everything, allowed = self._owner_grants(u)
        ok = [t for t in v.get("tables", []) if everything or t in allowed]
        return grants.app_lines(a["name"], ok, everything, allowed)

    def write_grants(self):
        """Regenerate QuestDB's grants file for apps (hot reload; only rewritten when it changed)."""
        lines = ["# generated by the portal: one group per published app"]
        for a in self.db.values():
            try:
                lines += self._app_lines(a)
            except Exception as e:
                print(f"app {a.get('name')}: grants: {e}", flush=True)
        text = "\n".join(lines) + "\n"
        path = getattr(self.cfg, "apps_acl_file", None)
        if not path:
            return
        try:
            with open(path) as f:
                if f.read() == text:
                    return
        except OSError:
            pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            f.write(text)
        os.replace(path + ".tmp", path)

    def app_identity(self, name):
        """Who the app's container is for QuestDB: `app-<name>` in the group `app-<name>`."""
        return SimpleNamespace(name=grants.app_group(name), groups=[grants.app_group(name)])

    def get_version(self, a, n):
        for v in a["versions"]:
            if v["n"] == n:
                return v
        raise ToolError(
            f"{a['name']} has no version {n} (versions: {', '.join(str(v['n']) for v in a['versions'])})"
        )

    def rollback(self, name, version=None):
        """Redeploy an older version (default: the one before the current) as the current one."""
        with self.lock:
            a = self.db[name]
            if version is None:
                older = [v["n"] for v in a["versions"] if v["n"] < a["current"]]
                if not older:
                    raise ToolError("no older version to roll back to")
                version = older[-1]
            self.get_version(a, version)
            a["current"] = version
            self._save()
        self.deploy(name)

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

    def _owner(self, a):
        u = self.app.users.get(a["owner"])
        if u is None:
            raise ToolError(
                f"the owner {a['owner']} has no data access any more; the app cannot run"
            )
        return u

    def deploy(self, name, version=None):
        """(Re)create app-<name> for the current (or given) version and start it."""
        with self.lock:
            a = self.db[name]
            v = self.get_version(a, version or a["current"])
            u = self._owner(a)
            docker, cfg = self.app.docker, self.cfg
            cname = self.container(name)
            docker.remove(cname)
            mem, cpus = clamp_to_host(
                docker, min(mem_bytes(cfg.app_mem), mem_bytes(u.mem)), min(cfg.app_cpus, u.cpus)
            )
            body, _ = container_body(
                cfg,
                name=cname,
                user=u.name,
                mem=mem,
                cpus=cpus,
                labels={
                    f"{LABEL}.app": name,
                    f"{LABEL}.owner": u.name,
                    f"{LABEL}.version": str(v["n"]),
                    **traefik_labels(cfg, f"app-{name}", self.host(name)),
                },
                binds=[],
                env=[
                    f"QDB_APP={name}",
                    f"PYTHONPATH={APP_DIR}/lib:/data/storage/notebooks/shared:/data/storage/notebooks/shared/lib",
                ],
                extra_opts=[
                    f"-Ddeephaven.application.dir={APP_DIR}",
                    "-Ddeephaven.console.disable=true",
                ],
            )
            docker.call("POST", f"/containers/create?name={cname}", body)
            docker.put_archive(cname, "/", self._tar(a, v))
            self.write_grants()
            self._push_token(a)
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

    def _push_token(self, a, u=None):
        """Write the app's own QuestDB token (never the owner's) into its container."""
        a["token_exp"] = write_token(
            self.app.docker, self.cfg, self.container(a["name"]), self.app_identity(a["name"])
        )

    def stop(self, name, reason=None, desired="stopped"):
        with self.lock:
            a = self.db[name]
            self.app.docker.stop(self.container(name))
            a["desired"] = desired
            if reason:
                a["stopped_reason"] = reason
            self._status_cache.pop(name, None)
            self._save()

    def delete(self, name):
        with self.lock:
            self.app.docker.remove(self.container(name))
            self.db.pop(name, None)
            shutil.rmtree(os.path.join(self.dir, name), ignore_errors=True)
            self._save()
            self.write_grants()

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
        out = self.app.docker.logs(self.container(name), lines)
        return "(no container: the app is not deployed)" if out is None else out

    # ---------------------------------------------------------------- lifecycle
    def sweep(self):
        """Keep desired-running apps running with fresh tokens; stop apps whose owner lost access."""
        now = time.time()
        self.drain_rotations()
        try:
            self.write_grants()  # an owner's grants may have changed
        except OSError as e:
            print(f"app grants: {e}", flush=True)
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
                            self._push_token(a)
                            self.app.docker.call(
                                "POST", f"/containers/{self.container(name)}/start"
                            )
                elif a.get("token_exp", 0) - now < self.cfg.token_ttl / 3:
                    with self.lock:
                        self._push_token(a)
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
