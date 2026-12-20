"""Command line access to a log directory.

    python -m wal append  --dir data --key user:1 --value alice
    python -m wal dump    --dir data
    python -m wal verify  --dir data
    python -m wal compact --dir data
"""

import argparse
import json
import sys

from .log import WriteAheadLog


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m wal")
    parser.add_argument("--dir", required=True, help="log directory")
    parser.add_argument("--segment-bytes", type=int, default=1 << 20)
    sub = parser.add_subparsers(dest="command", required=True)

    append = sub.add_parser("append", help="append one key/value record")
    append.add_argument("--key", required=True)
    append.add_argument("--value", required=True)
    append.add_argument("--sync", action="store_true", help="fsync after the append")

    sub.add_parser("dump", help="print every record in order")
    sub.add_parser("verify", help="check every segment and report damage")
    sub.add_parser("compact", help="rewrite the log with only the latest values")
    sub.add_parser("stats", help="print segment and size information")

    args = parser.parse_args(argv)
    log = WriteAheadLog(args.dir, max_segment_bytes=args.segment_bytes, sync=getattr(args, "sync", False))

    if log.recovery["error"]:
        print(f"error: {log.recovery['error']}", file=sys.stderr)
        return 1

    if args.command == "append":
        log.append(args.key, args.value)
        print(json.dumps({"appended": args.key, "stats": log.stats()}))
        return 0

    if args.command == "dump":
        for key, value in log.replay():
            print(json.dumps({"key": key, "value": value.decode("utf-8", "replace")}))
        return 0

    if args.command == "verify":
        latest = log.snapshot()
        print(json.dumps({
            "records": log.recovery["records"],
            "keys": len(latest),
            "truncated_bytes": log.recovery["truncated_bytes"],
            "problem": log.recovery["problem"],
            "stats": log.stats(),
        }, indent=2))
        return 0

    if args.command == "compact":
        print(json.dumps(log.compact()))
        return 0

    print(json.dumps(log.stats(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
