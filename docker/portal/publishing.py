"""IDE publishing: provenance hints, isolated private previews, immutable version promotion."""

import hashlib
import io
import json
import mimetypes
import re
import secrets
import tarfile
import time
from pathlib import Path

import apps as apps_mod
import notebooks
import tools
from auth import may_publish

ROOT = Path(__file__).resolve().parent


def can_publish(app, user):
    u = app.users.get(user)
    return bool(app.apps is not None and u and may_publish(app.cfg, u))


def run_sources(app, user):
    try:
        raw = app.docker.get_archive(
            app.servers.name(user), "/data/storage/.portal-publish-runs.json", max_bytes=1 << 20
        )
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            data = json.load(tar.extractfile(tar.next()))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, TypeError, AttributeError, tarfile.TarError):
        return {}


def context(app, user, widget, notebook=""):
    """Prefill for the publish dialog: the source notebook (the one the full run recorded for
    `widget`, else the user's own app that shows it), its sha256, whether that matches the run
    hint, and the user's existing app of that source (name, title, viewers). Never reads
    `shared/` or another owner's app."""
    if not can_publish(app, user):
        raise tools.ToolError("Publishing is not enabled for your account.")
    hint = run_sources(app, user).get(widget, {})
    source = notebook or hint.get("notebook") or ""
    choices = [
        x["path"]
        for x in app.notebooks.list(user)
        if not x["dir"] and x["path"].endswith(".py") and not x["path"].startswith("shared/")
    ]
    # Match only the current user's own published app. Admins never implicitly publish another owner's source.
    owned = [a for a in app.apps.db.values() if a["owner"] == user and not a.get("preview")]
    previous = None
    for a in owned:
        version = app.apps.get_version(a, a["current"])
        if source and version["notebook"] == notebooks.norm_path(source):
            previous = a
            break
    if not source:
        matches = [
            a for a in owned if widget in app.apps.get_version(a, a["current"]).get("fields", [])
        ]
        if len(matches) == 1:
            previous = matches[0]
            source = app.apps.get_version(previous, previous["current"])["notebook"]
    normalized = notebooks.norm_path(source, write=True) if source else ""
    if normalized and normalized not in choices:
        choices.append(normalized)
    text = app.notebooks.read(user, normalized) if normalized else None
    digest = hashlib.sha256(text.encode()).hexdigest() if text is not None else None
    matched_run = bool(
        hint and normalized and notebooks.norm_path(hint.get("notebook", "")) == normalized
    )
    mismatch = matched_run and hint.get("sha256") != digest
    name = re.sub("[^a-z0-9-]+", "-", Path(normalized).stem.lower()).strip("-")[:32]
    if not re.match("^[a-z]", name):
        name = "app-" + name
    if len(name) < 3:
        name = "app-" + name
    return {
        "user": user,
        "widget": widget,
        "notebook": normalized,
        "notebooks": choices,
        "source_hash": digest,
        "source_matches_run": matched_run and not mismatch,
        "source_mismatch": mismatch,
        "name": previous["name"] if previous else name,
        "title": previous["title"]
        if previous
        else (Path(normalized).stem.replace("_", " ").title() if normalized else ""),
        "viewers": ", ".join(previous.get("viewers", [])) if previous else "",
        "version": previous.get("current") if previous else None,
        "include": app.apps.get_version(previous, previous["current"]).get("include", [])
        if previous
        else [],
    }


def _text(body, key, default=""):
    value = body.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise tools.ToolError(f'"{key}" must be a string.')
    return value


def _checked(body):
    if not isinstance(body, dict):
        raise tools.ToolError("The request body must be a JSON object.")
    for key in ("name", "widget", "source_hash", "notebook", "title", "id"):
        _text(body, key)
    viewers = body.get("viewers", "")
    if (
        viewers is not None
        and not isinstance(viewers, str)
        and not (isinstance(viewers, list) and all(isinstance(v, str) for v in viewers))
    ):
        raise tools.ToolError('"viewers" must be a string or a list of strings.')
    include = body.get("include")
    if include is not None and not (
        isinstance(include, list) and all(isinstance(p, str) for p in include)
    ):
        raise tools.ToolError('"include" must be a list of file path strings.')
    return body


def prepare(app, user, body):
    """Validate the dialog and start a private preview app (`preview-<hex>`, owner/admin only,
    30 minutes, max 2 per user) from the saved source; refused when its sha256 differs from
    `source_hash` or from the full run the IDE recorded. Returns {"id": preview name}."""
    if not can_publish(app, user):
        raise tools.ToolError("Publishing is not enabled for your account.")
    body = _checked(body)
    name = body.get("name", "")
    if not apps_mod.APP_RE.fullmatch(name):
        raise tools.ToolError(
            "Use an app name of 3–32 lowercase letters, digits, or hyphens, starting with a letter."
        )
    field = body.get("widget", "")
    if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", field):
        raise tools.ToolError("Choose the Python variable that holds the dashboard.")
    digest = body.get("source_hash", "")
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise tools.ToolError("Select a saved notebook before previewing.")
    notebook = notebooks.norm_path(body.get("notebook"), write=True)
    hint = run_sources(app, user).get(field)
    if (
        hint
        and notebooks.norm_path(hint.get("notebook", "")) == notebook
        and hint.get("sha256") != digest
    ):
        raise tools.ToolError("Save and run the whole source notebook again before previewing.")
    viewers = apps_mod.parse_viewers(body.get("viewers", ""))
    with app.apps.lock:
        target = app.apps.db.get(name)
        if target and target["owner"] != user:
            raise tools.ToolError("That app name belongs to another user. Choose a different name.")
        if target and target.get("preview"):
            raise tools.ToolError("Choose a published app name, not a preview name.")
        destination = {
            "name": name,
            "base_version": target.get("current") if target else None,
            "viewers": viewers,
            "title": str(body.get("title") or name)[:80],
        }
    draft = "preview-" + secrets.token_hex(8)
    app.apps.publish(
        user,
        draft,
        notebook,
        title="Preview · " + destination["title"],
        viewers=[],
        fields=[field],
        include=body.get("include") or [],
        expected_hash=digest,
        _preview_for=destination,
    )
    return {"id": draft}


def own_preview(app, user, name, allow_expired=False):
    a = app.apps.db.get(name)
    if not a or not a.get("preview") or a["owner"] != user:
        raise tools.ToolError("No preview belongs to you with that id.")
    if not allow_expired and time.time() > a["expires"]:
        raise tools.ToolError("This preview expired. Run a new preview.")
    return a


def promote(app, user, name):
    """Publish the frozen source of a running preview as the next version of its destination app
    (same owner; refused if that app changed or was deleted since the preview), then delete the
    preview. Briefly restarts the destination app."""
    if not can_publish(app, user):
        raise tools.ToolError("Publishing is not enabled for your account.")
    # Serialize promotions with registry updates and quota/ownership checks.
    with app.apps.lock:
        a = own_preview(app, user, name)
        if app.apps.status(name)["state"] != "running":
            raise tools.ToolError("The fresh preview must finish successfully before publishing.")
        dest = a["preview"]
        current = app.apps.db.get(dest["name"])
        if current and (current["owner"] != user or current.get("current") != dest["base_version"]):
            raise tools.ToolError(
                "The published app changed since this preview. Start a new preview."
            )
        if not current and dest["base_version"] is not None:
            raise tools.ToolError("The published app was deleted. Start a new preview.")
        v = app.apps.get_version(a, a["current"])
        folder = Path(app.apps.dir) / name / f"v{v['n']}"
        snapshot = {
            "source": (folder / "notebook.py").read_text(),
            "libs": {p: (folder / "lib" / p).read_text() for p in v.get("include", [])},
        }
        out = app.apps.publish(
            user,
            dest["name"],
            v["notebook"],
            title=dest["title"],
            viewers=dest["viewers"],
            fields=v["fields"],
            notes="Published from a successful IDE preview",
            _snapshot=snapshot,
        )
        result = {
            "name": out["name"],
            "version": out["current"],
            "url": app.apps.page_url(out["name"]),
        }
        app.apps.delete(name)
        return result


def get(h, path, user, login_page):
    if path != "/publish" and not path.startswith("/api/publish/") and not path.startswith("/ide/"):
        return False
    if not user:
        h.reply_json(401, {"error": "Sign in to the portal to publish."})
        return True
    if path.startswith("/ide/"):
        if path == "/ide/portal-config.json":
            own = (h.headers.get("Host") or "").split(":")[0] == h.app.servers.host_of(user)
            h.reply_json(
                200,
                {"portal": h.app.cfg.public_url, "can_publish": own and can_publish(h.app, user)},
            )
            return True
        rel = path[len("/ide/") :]
        if rel.startswith("notebooks/"):
            rel = ""  # Preserve Deephaven notebook deep links.
        root = ROOT / "ide_dist"
        target = (root / (rel or "index.html")).resolve()
        if not target.is_relative_to(root.resolve()) or not target.is_file():
            h.reply(404, b"IDE asset not found", "text/plain")
        else:
            content = target.read_bytes()
            if target.name == "index.html":
                content = content.replace(b'<base href="./" />', b'<base href="/ide/" />')
            h.reply(
                200, content, mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            )
        return True
    if path == "/publish":
        h.reply(
            200,
            (ROOT / "frontend/dist/index.html").read_bytes(),
            frame_origin=h.app.servers.origin(user),
        )
        return True
    try:
        if not can_publish(h.app, user):
            raise tools.ToolError("Publishing is not enabled for your account.")
        q = h._query()
        if path == "/api/publish/context":
            h.reply_json(200, context(h.app, user, q.get("widget", ""), q.get("notebook", "")))
        elif path == "/api/publish/status":
            name = q.get("id", "")
            own_preview(h.app, user, name)
            st = h.app.apps.status(name)
            h.reply_json(
                200,
                {k: st[k] for k in ("state", "error", "fields") if k in st}
                | {"url": h.app.apps.page_url(name)},
            )
        else:
            h.reply_json(404, {"error": "Not found"})
    except (tools.ToolError, ValueError) as e:
        h.reply_json(400, {"error": str(e)})
    return True


def post(h, path, user):
    if not path.startswith("/api/publish/"):
        return False
    if not user or h.headers.get("X-Qdb-Publish") != "1":
        h.reply_json(403, {"error": "Request not allowed"})
        return True
    try:
        body = _checked(h.read_json())
        if path == "/api/publish/prepare":
            h.reply_json(200, prepare(h.app, user, body))
        elif path == "/api/publish/promote":
            h.reply_json(200, promote(h.app, user, body.get("id", "")))
        elif path == "/api/publish/discard":
            own_preview(h.app, user, body.get("id", ""), allow_expired=True)
            h.app.apps.delete(body["id"])
            h.reply_json(200, {})
        else:
            h.reply_json(404, {"error": "Not found"})
    except (tools.ToolError, ValueError, TypeError) as e:
        h.reply_json(400, {"error": str(e)})
    except Exception:
        h.reply_json(
            503,
            {
                "error": "The app server could not complete this operation. Check the portal logs and retry."
            },
        )
    return True
