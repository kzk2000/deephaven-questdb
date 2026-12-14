"""Container entry point: create the tables, plan the shards, run and supervise the processes.

    FEEDS_CONFIG=/cryptofeed/feeds.yaml python -m src.ingest.supervisor

Each worker (src/ingest/worker.py) and each legacy feed (feeds.yaml `legacy:`) is a child
process; a child that exits is restarted after a backoff (1 s doubling to 60 s, reset after a
minute of uptime). SIGTERM stops everything: producers get 10 s to flush, then the books writer
its own 10 s to read what they sent and flush (it drains for BOOKS_DRAIN_SECONDS, default 8).
"""

import os
import signal
import subprocess
import sys
import time

from src.ingest.books_channel import DEFAULT_SOCKET
from src.ingest.config import BOOKS_WRITER_MODES, LEGACY_SCRIPTS, build_plan, load
from src.questdb_writer import default_host

PLAN_PATH = os.environ.get("INGEST_PLAN", "/tmp/ingest-plan.json")


class Child:
    def __init__(self, name, argv, env=None):
        self.name, self.argv, self.env = name, argv, env
        self.proc = None
        self.started = 0.0
        self.failures = 0
        self.next_start = 0.0

    def start(self):
        self.proc = subprocess.Popen(self.argv, env=self.env)
        self.started = time.time()
        print(f"[supervisor] started {self.name} (pid {self.proc.pid})", flush=True)

    def poll(self, now):
        if self.proc is None:
            if now >= self.next_start:
                self.start()
            return
        code = self.proc.poll()
        if code is None:
            if now - self.started > 60:
                self.failures = 0
            return
        self.failures += 1
        delay = min(60, 2 ** (self.failures - 1))
        print(f"[supervisor] {self.name} exited with {code}; restart in {delay}s", flush=True)
        self.proc = None
        self.next_start = now + delay


def books_writer_env(settings):
    """The books writer's environment: it takes the plan's `flush_ms` and `stats_seconds`
    (feeds.yaml `defaults`), like the workers, not just whatever the container env says."""
    env = dict(os.environ)
    if settings.get("flush_ms") is not None:
        env["QUESTDB_AUTO_FLUSH_MS"] = str(settings["flush_ms"])
    if settings.get("stats_seconds") is not None:
        env["STATS_SECONDS"] = str(settings["stats_seconds"])
    return env


def per_worker_env(env=None):
    """books_writer: per_worker: several processes stamp orderbooks / bbo from their own
    clocks, so commits interleave out of order and readers (TDS settle, `LATEST ON`) that
    assume commit-ordered stamps see late rows. Unless QUESTDB_SERVER_TS is set explicitly,
    those two tables then use QuestDB's server stamp (commit order; trades never do)."""
    env = os.environ if env is None else env
    if not env.get("QUESTDB_SERVER_TS"):
        env["QUESTDB_SERVER_TS"] = "1"
    return env


def init_tables():
    host = default_host()
    subprocess.run([sys.executable, "src/init_questdb_tables.py", host], check=False)


def main():
    cfg_path = os.environ.get("FEEDS_CONFIG", "/cryptofeed/feeds.yaml")
    plan = build_plan(load(cfg_path))
    with open(PLAN_PATH, "w") as f:
        f.write(plan.to_json())
    print(f"[supervisor] {cfg_path}: {len(plan.workers)} workers\n{plan.summary()}", flush=True)
    if os.environ.get("INGEST_SKIP_INIT") != "1":
        init_tables()
    # every child (workers, books writer, perps) inherits the flush mode; the env var wins
    os.environ["QUESTDB_FLUSH_MODE"] = os.environ.get("QUESTDB_FLUSH_MODE") or plan.settings.get(
        "flush_mode", "adaptive"
    )
    mode = (os.environ.get("BOOKS_WRITER") or plan.settings.get("books_writer", "shared")).lower()
    if mode not in BOOKS_WRITER_MODES:
        sys.exit(f"BOOKS_WRITER must be one of {BOOKS_WRITER_MODES}, got {mode!r}")
    shared = []
    if mode == "shared":
        # children inherit the socket path: workers and the perps feed route orderbooks / bbo
        # rows to the books writer; it is started first and stopped last
        os.environ["BOOKS_SOCKET"] = os.environ.get("BOOKS_SOCKET") or DEFAULT_SOCKET
        shared = [
            Child(
                "books-writer",
                [sys.executable, "-m", "src.ingest.books_writer"],
                env=books_writer_env(plan.settings),
            )
        ]
    else:
        os.environ.pop("BOOKS_SOCKET", None)
        per_worker_env()
        print(f"[supervisor] QUESTDB_SERVER_TS={os.environ['QUESTDB_SERVER_TS']}", flush=True)
    print(f"[supervisor] books_writer: {mode}", flush=True)
    children = (
        shared
        + [
            Child(
                f"worker {i}",
                [
                    sys.executable,
                    "-m",
                    "src.ingest.worker",
                    "--plan",
                    PLAN_PATH,
                    "--worker",
                    str(i),
                ],
            )
            for i in range(len(plan.workers))
        ]
        + [Child(f"legacy {x}", [sys.executable, LEGACY_SCRIPTS[x]]) for x in plan.legacy]
    )

    stopping = []

    def stop(signum, _frame):
        stopping.append(signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        now = time.time()
        for c in children:
            c.poll(now)
        time.sleep(0.5)
    print("[supervisor] stopping", flush=True)
    # producers first (they hand their last rows to the books writer and close their side),
    # then the books writer, which reads those connections to EOF and flushes: its own deadline
    for group in ([c for c in children if c not in shared], shared):
        deadline = time.time() + 10
        for c in group:
            if c.proc and c.proc.poll() is None:
                c.proc.send_signal(signal.SIGTERM)
        for c in group:
            if c.proc:
                try:
                    c.proc.wait(max(0.1, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    c.proc.kill()
    print("[supervisor] stopped", flush=True)


if __name__ == "__main__":
    main()
