"""Chat with Claude about your Deephaven server, in the portal.

The portal runs the agent loop server-side: Claude's Messages API (streamed) with the tools of
tools.py, acting as the signed-in user. A turn runs in a background job, so it survives a page
reload or a closed tab; the browser follows it over server-sent events and can stop it.

* Conversations: /var/lib/portal/chats/<user>/<id>.json (API messages + what the page shows).
* Spend: a daily token budget per user (PORTAL_CHAT_DAILY_TOKENS; cache reads count 1/10).
* Prompt caching: one top-level cache_control, so the tools, system prompt and earlier turns are
  read from cache on every step of the loop.
* Thinking blocks (with their signatures) are kept in the history unchanged, as the API requires
  for tool use.
"""

import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request

import tools

API_VERSION = "2023-06-01"
MAX_STEPS = 30  # model calls per user turn
MAX_TOKENS = 16000


def guide(app, user):
    """System prompt (chat) and MCP server instructions: how this platform works."""
    u = app.users.get(user)
    groups = ", ".join(u.groups) if u else "none"
    url = app.servers.public_url(user)
    apps_part = ""
    if getattr(app, "apps", None) is not None:
        apps_part = """
Published apps (like Deephaven Enterprise persistent queries): app_publish turns a notebook into an
always-on app with its own server (app-<name>), shared with chosen groups or users, who open its
tables, figures and ui components as live pages in the portal. Each publish is a new version;
app_control starts/stops/restarts/rolls back; app_logs shows its console. An app runs with the
owner's QuestDB access. Its top-level tables, figures and ui components are what viewers see, so
publish a notebook that builds exactly those (bounded tables: ring tables / capacity). Consume a
published table from a notebook: `from qdb_apps import published; t = published("<app>", "<name>")`.
"""
    return f"""You are working in {user}'s personal Deephaven server (Deephaven Community 43.1, Python),
in a platform where QuestDB stores all market data and pushes it live. You act as {user}, with
{user}'s QuestDB access (groups: {groups}). Their server: {url}

How to work:
- Code you run (run_code, run_notebook) executes in the same console scope as the user's IDE:
  variables you create appear in their Panels and they can open them. Name results clearly.
- Prefer durable work: write or edit a notebook, then run it, so the user keeps it. Notebook paths
  are relative to the notebooks folder; shared/ holds the main dashboards and live views; shared/examples/ holds alternative demos.
  shared/lib/ holds the platform's read-only helper modules
  (importable by name: qdb_live, qdb, qdb_auth, ...). Every write keeps the
  previous content as a version. A notebook open in the IDE keeps its old text until reopened (and
  would save it back on close): tell the user to reopen files you changed.
- Look before you build: questdb_tables lists what the user may read (with columns),
  questdb_query runs read-only SQL (QuestDB dialect: SAMPLE BY, LATEST ON, ASOF JOIN), and
  list_variables / peek_table show the server's state. Check results after running code.
- Restarting the server loses every variable; do it only if needed or asked.

Platform APIs (in the server):
- Live QuestDB table, pushed in milliseconds (bounded ring table):
    from qdb_live import push_table
    trades = push_table("trades", snapshot="15m", capacity=200_000, symbols=["BTC-USD"])
  capacity=None -> append-only, 0 -> blink. QuestDB already de-duplicates; updates of a key arrive
  as new rows (qdb_op=1): use .last_by(keys) for current values. symbols= filters in QuestDB.
- A whole table of any size (history paged from QuestDB + pushed live tail):
    from qdb_live import tds_table
    books = tds_table("orderbooks", history_seconds=900)
- Static SQL into Deephaven: from qdb import run_query, to_table; t = to_table(run_query(sql))
- QuestDB tables: trades (exchange, symbol, side, price, size, trade_id, notional_usd, ...), bbo (top of book:
  spot and perps, columns bid/ask/bid_size/ask_size, kept 1 day), orderbooks (bids/asks double[][] = [[prices],[sizes]], kept 1 h).
  Every one of trades, orderbooks, bbo and perps_liquidity has three timestamps: timestamp = the ingest writer's
  stamp (strictly increasing, commit order: use it for ordering and "newest row"), receipt_timestamp = when the
  feed received it (use it for as-of joins and latency), exchange_timestamp = the venue's own time.
  views such as perps_trades_10s (closed 10 s buckets only: the open one is in trades), perps_liquidity_1m, ingest_health. Check with
  questdb_tables; the user may not be granted all of them.
- Deephaven: table operations (update_view, agg_by, last_by, rolling ops via update_by,
  natural_join, aj), plotting (deephaven.plot.express as dx), deephaven.ui for dashboards
  (@ui.component, ui.dashboard, ui.table, use_state). Keep compute in QuestDB views where a view
  fits; keep Deephaven tables bounded.
{apps_part}
Be concise. After building something, say what you created and how to open it (Panels in the IDE,
or the live view links the portal shows under your messages)."""


class Budget:
    _locks, _locks_lock = {}, threading.Lock()

    def __init__(self, path, daily):
        self.path, self.daily = path, daily
        # one lock per file, not per object: ChatService.budget() makes a new Budget for every call
        with Budget._locks_lock:
            self.lock = Budget._locks.setdefault(path, threading.Lock())

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if d.get("day") != today:
            d = {"day": today, "tokens": 0}
        return d

    def used(self):
        with self.lock:
            return self._load()["tokens"]

    def add(self, usage):
        n = (
            usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("output_tokens", 0)
            + usage.get("cache_read_input_tokens", 0) // 10
        )
        with self.lock:
            d = self._load()
            d["tokens"] += n
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, self.path)

    def left(self):
        return max(0, self.daily - self.used()) if self.daily else None


class ApiError(Exception):
    def __init__(self, msg, retry=False):
        super().__init__(msg)
        self.retry = retry


def stream_message(cfg, body, on_delta, cancelled):
    """One streamed Messages API call. Returns (content blocks, stop_reason, usage)."""
    req = urllib.request.Request(
        cfg.anthropic_url.rstrip("/") + "/v1/messages",
        data=json.dumps({**body, "stream": True}).encode(),
        headers={
            "x-api-key": cfg.anthropic_key,
            "anthropic-version": API_VERSION,
            "content-type": "application/json",
            "accept": "text/event-stream",
        },
    )
    try:
        resp = urllib.request.urlopen(req, timeout=600)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        try:
            detail = json.loads(detail)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        raise ApiError(
            f"Claude API {e.code}: {detail}", retry=e.code in (408, 429, 500, 502, 503, 529)
        ) from None
    except OSError as e:
        raise ApiError(f"Claude API unreachable: {e}", retry=True) from None
    blocks, partial, stop, usage = {}, {}, None, {}
    event, data = None, []
    with resp:
        for raw in resp:
            if cancelled():
                raise InterruptedError
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("event:"):
                event = line[6:].strip()
                continue
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
                continue
            if line or not data:
                continue
            msg = json.loads("\n".join(data))
            data = []
            t = msg.get("type") or event
            if t == "message_start":
                usage.update(msg["message"].get("usage") or {})
            elif t == "content_block_start":
                b = dict(msg["content_block"])
                if b["type"] == "tool_use":
                    b["input"] = {}
                    partial[msg["index"]] = ""
                blocks[msg["index"]] = b
                on_delta("block_start", msg["index"], b)
            elif t == "content_block_delta":
                b, d = blocks[msg["index"]], msg["delta"]
                if d["type"] == "text_delta":
                    b["text"] = b.get("text", "") + d["text"]
                    on_delta("text", msg["index"], d["text"])
                elif d["type"] == "input_json_delta":
                    partial[msg["index"]] += d.get("partial_json", "")
                elif d["type"] == "thinking_delta":
                    b["thinking"] = b.get("thinking", "") + d["thinking"]
                    on_delta("thinking", msg["index"], d["thinking"])
                elif d["type"] == "signature_delta":
                    b["signature"] = d["signature"]
                elif d["type"] == "citations_delta":
                    b.setdefault("citations", []).append(d["citation"])
            elif t == "content_block_stop":
                i = msg["index"]
                if i in partial:
                    try:
                        blocks[i]["input"] = json.loads(partial.pop(i) or "{}")
                    except ValueError:
                        blocks[i]["input"] = {}
            elif t == "message_delta":
                stop = (msg.get("delta") or {}).get("stop_reason") or stop
                usage.update(msg.get("usage") or {})
            elif t == "error":
                err = msg.get("error") or {}
                raise ApiError(
                    f"Claude API: {err.get('message') or err}",
                    retry=err.get("type") in ("overloaded_error", "api_error"),
                )
    return [blocks[i] for i in sorted(blocks)], stop, usage


class Job:
    def __init__(self, conv_id):
        self.conv_id = conv_id
        self.events = []
        self.cond = threading.Condition()
        self.done = False
        self.cancel = False

    def emit(self, **ev):
        with self.cond:
            ev["seq"] = len(self.events)
            self.events.append(ev)
            self.cond.notify_all()

    def finish(self):
        with self.cond:
            self.done = True
            self.cond.notify_all()

    def wait(self, since, timeout=15):
        with self.cond:
            if len(self.events) <= since and not self.done:
                self.cond.wait(timeout)
            return self.events[since:], self.done


class ChatService:
    def __init__(self, app, cfg):
        self.app, self.cfg = app, cfg
        self.dir = cfg.chat_dir
        self.jobs = {}  # (user, conv) -> Job
        self.finished = {}  # (user, conv) -> (Job, ended): late SSE clients still get the whole turn
        self.lock = threading.Lock()

    @property
    def enabled(self):
        return bool(self.cfg.anthropic_key)

    # ---------------------------------------------------------------- storage
    def _path(self, user, cid):
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,40}", cid or ""):
            raise ValueError("bad conversation id")
        return os.path.join(self.dir, user, cid + ".json")

    def load(self, user, cid):
        try:
            with open(self._path(user, cid)) as f:
                return json.load(f)
        except OSError:
            return None

    def save(self, conv):
        p = self._path(conv["user"], conv["id"])
        os.makedirs(os.path.dirname(p), exist_ok=True)
        conv["updated"] = time.time()
        with open(p + ".tmp", "w") as f:
            json.dump(conv, f)
        os.replace(p + ".tmp", p)

    def list(self, user):
        d = os.path.join(self.dir, user)
        out = []
        for f in os.listdir(d) if os.path.isdir(d) else []:
            if f.endswith(".json") and f != "usage.json":
                try:
                    with open(os.path.join(d, f)) as fh:
                        c = json.load(fh)
                    out.append(
                        {
                            "id": c["id"],
                            "title": c.get("title") or "New chat",
                            "updated": c.get("updated", 0),
                            "running": (user, c["id"]) in self.jobs,
                        }
                    )
                except (OSError, ValueError, KeyError):
                    continue
        return sorted(out, key=lambda c: -c["updated"])[:200]

    def delete(self, user, cid):
        if (user, cid) in self.jobs:
            raise ValueError("a reply is still running; stop it first")
        try:
            os.remove(self._path(user, cid))
        except OSError:
            pass

    def budget(self, user):
        return Budget(os.path.join(self.dir, user, "usage.json"), self.cfg.chat_daily_tokens)

    # ---------------------------------------------------------------- turns
    def send(self, user, cid, text, model=None):
        if not self.enabled:
            raise ValueError("chat is not configured (PORTAL_ANTHROPIC_API_KEY)")
        text = (text or "").strip()
        if not text:
            raise ValueError("empty message")
        model = model if model in self.cfg.claude_models else self.cfg.claude_models[0]
        left = self.budget(user).left()
        if left is not None and left <= 0:
            raise ValueError("today's chat budget is used up; it resets at 00:00 UTC")
        with self.lock:
            conv = self.load(user, cid) if cid else None
            if conv is None:
                cid = secrets.token_urlsafe(9)
                conv = {
                    "id": cid,
                    "user": user,
                    "title": text[:70],
                    "created": time.time(),
                    "messages": [],
                    "display": [],
                    "model": model,
                }
            if (user, cid) in self.jobs:
                raise ValueError("a reply is still running in this chat")
            job = Job(cid)
            self.jobs[(user, cid)] = job
        conv["model"] = model
        msgs = conv["messages"]
        if msgs and msgs[-1]["role"] == "user":  # a stopped turn ended with tool results
            msgs[-1]["content"].append({"type": "text", "text": text})
        else:
            msgs.append({"role": "user", "content": [{"type": "text", "text": text}]})
        job.emit(type="user", text=text)
        self.save(conv)
        threading.Thread(
            target=self._run, args=(user, conv, job), daemon=True, name=f"chat-{user}"
        ).start()
        return cid

    def running(self, user, cid):
        return (user, cid) in self.jobs

    def stop(self, user, cid):
        job = self.jobs.get((user, cid))
        if job:
            job.cancel = True

    def _run(self, user, conv, job):
        ctx = tools.Context(self.app, user, "chat")
        budget = self.budget(user)
        tool_defs = [
            {"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
            for t in tools.available(self.app)
        ]
        msgs = conv["messages"]
        try:
            for _step in range(MAX_STEPS):
                left = budget.left()
                if left is not None and left <= 0:
                    job.emit(
                        type="error", text="Today's chat budget is used up (resets 00:00 UTC)."
                    )
                    break
                body = {
                    "model": conv["model"],
                    "max_tokens": MAX_TOKENS,
                    "system": guide(self.app, user),
                    "tools": tool_defs,
                    "messages": msgs,
                    "cache_control": {"type": "ephemeral"},
                }
                blocks, stop, usage = self._call(body, job)
                budget.add(usage)
                blocks = clean_blocks(blocks)
                msgs.append({"role": "assistant", "content": blocks})
                uses = [b for b in blocks if b["type"] == "tool_use"]
                if stop == "tool_use" and uses:
                    results = []
                    for b in uses:
                        if job.cancel:
                            results.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": b["id"],
                                    "content": "stopped by the user",
                                    "is_error": True,
                                }
                            )
                            continue
                        job.emit(type="tool_start", id=b["id"], name=b["name"], input=b["input"])
                        t0 = time.time()
                        r = tools.call(ctx, b["name"], b["input"])
                        job.emit(
                            type="tool_end",
                            id=b["id"],
                            name=b["name"],
                            text=r["text"][:20000],
                            is_error=r["is_error"],
                            data=r.get("data") or {},
                            seconds=round(time.time() - t0, 2),
                        )
                        results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": b["id"],
                                "content": r["text"],
                                **({"is_error": True} if r["is_error"] else {}),
                            }
                        )
                    msgs.append({"role": "user", "content": results})
                    self.save(conv)
                    if job.cancel:
                        job.emit(type="error", text="Stopped.")
                        break
                    continue
                if stop == "max_tokens":
                    job.emit(type="error", text="The reply hit the length limit.")
                elif stop == "refusal":
                    job.emit(type="error", text="Claude declined this request.")
                break
            else:
                job.emit(
                    type="error", text=f"Stopped after {MAX_STEPS} steps; say 'continue' to go on."
                )
        except InterruptedError:
            job.emit(type="error", text="Stopped.")
        except ApiError as e:
            job.emit(type="error", text=str(e))
        except Exception as e:  # keep the conversation consistent whatever happened
            job.emit(type="error", text=f"{type(e).__name__}: {e}")
        finally:
            conv["display"].append(consolidate(job.events))
            self.save(conv)
            job.emit(type="end", usage_today=budget.used())
            job.finish()
            with self.lock:
                self.jobs.pop((user, conv["id"]), None)
                now = time.time()
                self.finished = {k: v for k, v in self.finished.items() if now - v[1] < 120}
                self.finished[(user, conv["id"])] = (job, now)

    def _call(self, body, job):
        """A streamed call with retries for overload/rate limits before any output arrived."""
        for attempt in range(4):
            got = [False]

            def on_delta(kind, index, payload):
                got[0] = True
                if kind == "text":
                    job.emit(type="text", index=index, text=payload)
                elif kind == "thinking":
                    job.emit(type="thinking", index=index, text=payload)
                elif kind == "block_start":
                    job.emit(type="block", index=index, kind=payload["type"])

            try:
                return stream_message(self.cfg, body, on_delta, lambda: job.cancel)
            except ApiError as e:
                if not e.retry or got[0] or attempt == 3:
                    raise
                job.emit(type="notice", text=f"{e} - retrying")
                time.sleep(2**attempt * 2)
        raise ApiError("unreachable")

    def events(self, user, cid, since):
        job = self.jobs.get((user, cid)) or (self.finished.get((user, cid)) or (None,))[0]
        if job is None:
            return [], True
        return job.wait(since)


def clean_blocks(blocks):
    """Assistant content as the API accepts it back: no empty text blocks, no null fields."""
    out = []
    for b in blocks:
        b = {k: v for k, v in b.items() if v is not None}
        if b["type"] == "text" and not b.get("text"):
            continue
        out.append(b)
    return out or [{"type": "text", "text": "(no reply)"}]


def consolidate(events):
    """A finished turn as display items: user text, assistant text, thinking, tools, errors."""
    out = []
    texts = {}
    for e in events:
        t = e["type"]
        if t == "user":
            out.append({"type": "user", "text": e["text"]})
        elif t in ("text", "thinking"):
            key = (t, e["index"], sum(1 for x in out if x["type"] == "tool"))
            if key not in texts:
                texts[key] = {"type": "assistant" if t == "text" else "thinking", "text": ""}
                out.append(texts[key])
            texts[key]["text"] += e["text"]
        elif t == "tool_start":
            out.append({"type": "tool", "id": e["id"], "name": e["name"], "input": e["input"]})
        elif t == "tool_end":
            for x in out:
                if x.get("id") == e["id"]:
                    x.update(
                        result=e["text"],
                        is_error=e["is_error"],
                        data=e["data"],
                        seconds=e["seconds"],
                    )
        elif t == "error":
            out.append({"type": "error", "text": e["text"]})
    return out
