#!/usr/bin/env python3
"""Cut a committed `venue.jsonl` out of a full recording (`frames.jsonl`, one `{"text": ..}` frame per line).

Two parts of at most LIMIT characters each: from the start, and from the first frame that contains RESUME (the
answer to the recorder's resubscribe), so a replay sees both snapshots. Frames that contain a DROP text are left out.

  OKX      make_venue_excerpt.py okx/frames.jsonl okx/venue.jsonl 90000 \\
               --resume '"event":"unsubscribe"' --drop '"bbo-tbt"' --drop-exact pong
  Deribit  make_venue_excerpt.py deribit/frames.jsonl deribit/venue.jsonl 90000 \\
               --resume '"id":3,"result":["book.' --drop '"channel":"ticker.'
"""

import argparse
import json


def head(lines, limit):
    """The leading lines that fit into `limit` characters."""
    out, size = [], 0
    for line in lines:
        if size + len(line) > limit:
            break
        out.append(line)
        size += len(line)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("source")
    p.add_argument("target")
    p.add_argument("limit", type=int)
    p.add_argument("--resume", required=True, help="text of the frame the second part starts at")
    p.add_argument("--drop", action="append", default=[], help="leave out frames containing this")
    p.add_argument(
        "--drop-exact", action="append", default=[], help="leave out frames equal to this"
    )
    args = p.parse_args()

    keep = []
    with open(args.source) as source:
        for line in source:
            text = json.loads(line)["text"]
            if text not in args.drop_exact and not any(d in text for d in args.drop):
                keep.append((line, text))
    lines = [line for line, _ in keep]
    resume = next(i for i, (_, text) in enumerate(keep) if args.resume in text)
    out = head(lines, args.limit) + head(lines[resume:], args.limit)
    with open(args.target, "w") as target:
        target.writelines(out)
    print(f"{len(out)} frames, {sum(map(len, out))} characters")


if __name__ == "__main__":
    main()
