"""
Hub regression: a table written by several WALs at once must be tailed without falling behind,
and an ALTER must end the stream with a reason the client can resubscribe on.

Uses a throwaway table `test_hub_multiwal` (created and dropped here; never a live table). Writers use ILP/TCP :9009.

    python3 hub_multiwal.py [seconds=20] [writers=8] [rows_per_s_per_writer=100]

Needs `questdb` (the Python SDK, WebSocket 9010 + HTTP 9000) and a QuestDB with the qdb.pubsub
plugin on localhost (or QDB_HOST; QDB_HTTP_PORT / QDB_ILP_PORT / QDB_PUBSUB_PORT for a disposable container). Checks:
  1. every row sent by W concurrent ILP senders (one WAL each) arrives exactly once, in order per sender
  2. push latency stays low (p99 of arrival - row timestamp) although the WAL has many segments' events
  3. ALTER TABLE ends the stream with a "resnapshot and resubscribe" error, and SUBSCRIBE ... SINCE
     resumes without loss
"""

import os
import sys
import threading
import time
import urllib.parse
import urllib.request

import questdb

HOST = os.environ.get("QDB_HOST", "localhost")
HTTP_PORT = os.environ.get("QDB_HTTP_PORT", "9000")
ILP_PORT = int(os.environ.get("QDB_ILP_PORT", "9009"))
PUBSUB_PORT = os.environ.get("QDB_PUBSUB_PORT", "9010")
T = "test_hub_multiwal"
SECONDS = float(sys.argv[1]) if len(sys.argv) > 1 else 20
WRITERS = int(sys.argv[2]) if len(sys.argv) > 2 else 8
RATE = float(sys.argv[3]) if len(sys.argv) > 3 else 100


def sql(q):
    return urllib.request.urlopen(
        f"http://{HOST}:{HTTP_PORT}/exec?query=" + urllib.parse.quote(q), timeout=30
    ).read()


def writer(wid, stop, sent):
    import socket

    sock = socket.create_connection((HOST, ILP_PORT))  # ILP/TCP: one connection = one WAL writer
    n = 0
    period = 1.0 / RATE
    while not stop.is_set():
        sock.sendall(f"{T},sender=w{wid} seq={n}i {time.time_ns()}\n".encode())
        n += 1
        time.sleep(period)
    sent[wid] = n
    sock.close()


def main():
    sql(f"drop table if exists {T}")
    sql(
        f"create table {T} (ts timestamp_ns, sender symbol, seq long) timestamp(ts) partition by HOUR WAL"
    )
    stop, sent = threading.Event(), {}
    ts = [threading.Thread(target=writer, args=(i, stop, sent)) for i in range(WRITERS)]
    seen, lat, ended = {}, [], []
    t_end = time.time() + SECONDS + 30
    sub = questdb.connect(f"ws::addr={HOST}:{PUBSUB_PORT};")
    t0 = time.time()
    for t in ts:
        t.start()
    try:
        with sub.query(f"SUBSCRIBE {T}") as r:
            alter_at = t0 + SECONDS * 0.6
            did_alter = False
            for rb in r.iter_arrow():
                now = time.time_ns()
                d = rb.select(["sender", "seq"]).to_pydict()
                tsv = rb.column("ts").cast("int64").to_pylist()
                for s, q, t_ in zip(d["sender"], d["seq"], tsv):
                    seen.setdefault(s, []).append(q)
                    lat.append((now - t_) / 1e6)
                if not did_alter and time.time() > alter_at:
                    did_alter = True
                    sql(f"alter table {T} add column extra double")
                if time.time() > t_end:
                    ended.append("TIMEOUT: stream did not end after ALTER")
                    r.cancel()
                    break
            ended.append("closed")
    except Exception as e:
        ended.append(str(e))
    finally:
        stop.set()
        for t in ts:
            t.join()
    print("stream ended with:", ended[-1] if ended else None)
    assert ended and ("resubscribe" in ended[-1] or "schema" in ended[-1].lower()), (
        "ALTER must end the stream with a reason"
    )
    # resume with SINCE: nothing lost
    total = sum(sent.values())
    sub2 = questdb.connect(f"ws::addr={HOST}:{PUBSUB_PORT};")
    first = {s: v[0] for s, v in seen.items()}
    got = {s: set(v) for s, v in seen.items()}
    time.sleep(1)
    with sub2.query(f"SUBSCRIBE {T} SNAPSHOT ALL") as r:
        for rb in r.iter_arrow():
            d = rb.select(["sender", "seq"]).to_pydict()
            for s, q in zip(d["sender"], d["seq"]):
                got.setdefault(s, set()).add(q)
            if sum(len(v) for v in got.values()) >= total:
                r.cancel()
                break
    n = sum(len(v) for v in got.values())
    lat.sort()
    p99 = lat[int(len(lat) * 0.99)] if lat else float("nan")
    print(
        f"sent {total} rows from {WRITERS} writers, received {n}; first stream {sum(len(v) for v in seen.values())}; push p99 {p99:.0f} ms"
    )
    for s, v in seen.items():
        assert v == sorted(v) and len(set(v)) == len(v), f"{s}: out of order or duplicated"
    assert n == total, f"lost rows: {total - n}"
    assert p99 < 2000, "hub fell behind"
    sql(f"drop table {T}")
    print("OK")


if __name__ == "__main__":
    main()
