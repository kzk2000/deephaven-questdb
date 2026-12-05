"""Tools: list / read / write / edit / history / restore / delete notebooks (see ``notebooks``)."""

from notebooks import norm_path
from tools import ToolError, tool

PATH = {
    "type": "string",
    "description": "Notebook path relative to the notebooks folder, e.g. "
    "'analysis/btc_vwap.py'. 'shared/...' is the read-only repo copy.",
}


@tool(
    "notebook_list",
    "List notebook files (path, size, last modified) in your server's notebook folder, "
    "the same files the Deephaven IDE's File Explorer shows.",
    {"path": {"type": "string", "description": "Sub-folder (default: all)."}},
    read_only=True,
    idempotent=True,
)
def _notebook_list(ctx, args):
    entries = ctx.app.notebooks.list(ctx.user, args.get("path", ""))
    files = [e for e in entries if not e["dir"]]
    if not files:
        return {"text": "No notebooks yet.", "data": {"entries": []}}
    lines = [f"{e['path']}  ({e['size']:,} bytes, {e['modified']} UTC)" for e in files[:500]]
    if len(files) > 500:
        lines.append(f"... and {len(files) - 500} more")
    return {"text": "\n".join(lines), "data": {"entries": files}}


@tool(
    "notebook_read",
    "Read a notebook file.",
    {"path": PATH},
    ["path"],
    read_only=True,
    idempotent=True,
)
def _notebook_read(ctx, args):
    text = ctx.app.notebooks.read(ctx.user, args["path"])
    if text is None:
        raise ToolError(f"no such notebook: {norm_path(args['path'])}")
    return {"text": text if text else "(empty file)", "data": {"path": norm_path(args["path"])}}


@tool(
    "notebook_write",
    "Create or overwrite a notebook file with the full content. The previous content "
    "is kept as a version (notebook_history / notebook_restore). For small changes to an existing "
    "file prefer notebook_edit.",
    {"path": PATH, "content": {"type": "string", "description": "The complete file content."}},
    ["path", "content"],
)
def _notebook_write(ctx, args):
    r = ctx.app.notebooks.write(ctx.user, args["path"], args["content"])
    if not r["changed"]:
        return {"text": f"{r['path']}: unchanged.", "data": r}
    msg = f"{'Created' if r.get('created') else 'Saved'} {r['path']} ({r['bytes']:,} bytes)."
    if r.get("previous_version"):
        msg += f" Previous content kept as version {r['previous_version']}."
    msg += (
        " If it is open in the Deephaven IDE, the user should close and reopen it (an open editor tab "
        "keeps its old text and would save it back)."
    )
    return {"text": msg, "data": r}


@tool(
    "notebook_edit",
    "Replace text in a notebook: old_text must occur exactly once (or set replace_all). "
    "Keeps the previous content as a version.",
    {
        "path": PATH,
        "old_text": {"type": "string"},
        "new_text": {"type": "string"},
        "replace_all": {"type": "boolean", "default": False},
    },
    ["path", "old_text", "new_text"],
)
def _notebook_edit(ctx, args):
    store = ctx.app.notebooks
    text = store.read(ctx.user, args["path"])
    if text is None:
        raise ToolError(f"no such notebook: {norm_path(args['path'])}")
    n = text.count(args["old_text"])
    if n == 0:
        raise ToolError(
            "old_text not found (it must match exactly, whitespace included); read the file first"
        )
    if n > 1 and not args.get("replace_all"):
        raise ToolError(f"old_text occurs {n} times; give more context or set replace_all")
    new = (
        text.replace(args["old_text"], args["new_text"])
        if args.get("replace_all")
        else text.replace(args["old_text"], args["new_text"], 1)
    )
    r = store.write(ctx.user, args["path"], new)
    return {
        "text": f"Edited {r['path']} ({n if args.get('replace_all') else 1} replacement(s)); previous "
        f"content kept as version {r.get('previous_version')}.",
        "data": r,
    }


@tool(
    "notebook_history",
    "Saved versions of a notebook (newest first), kept on every write by these tools.",
    {"path": PATH},
    ["path"],
    read_only=True,
    idempotent=True,
)
def _notebook_history(ctx, args):
    v = ctx.app.notebooks.history(ctx.user, args["path"])
    return {"text": "\n".join(v) if v else "No saved versions.", "data": {"versions": v}}


@tool(
    "notebook_restore",
    "Restore a saved version of a notebook (the current content becomes a version too).",
    {"path": PATH, "version": {"type": "string"}},
    ["path", "version"],
)
def _notebook_restore(ctx, args):
    r = ctx.app.notebooks.restore(ctx.user, args["path"], args["version"])
    return {"text": f"Restored {r['path']} to {args['version']}.", "data": r}


@tool(
    "notebook_delete",
    "Delete a notebook (its content is kept as a version, so notebook_restore can bring "
    "it back). Needs the server running.",
    {"path": PATH},
    ["path"],
    destructive=True,
)
def _notebook_delete(ctx, args):
    r = ctx.app.notebooks.delete(ctx.user, args["path"])
    return {"text": f"Deleted {r['path']} (kept as version {r['kept_as_version']}).", "data": r}
