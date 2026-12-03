"""Create and verify a MangoDrive snapshot of slidex SQLite databases."""
from __future__ import annotations

import argparse
import json
import logging
import sys

from slidex._database_sync import DatabaseSyncError, sync_databases
from slidex._mangodrive import make_client


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote-prefix", default=None)
    parser.add_argument("--snapshot-id", default=None)
    parser.add_argument("--verify-timeout", type=float, default=780.0)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        result = sync_databases(
            client=make_client(),
            remote_prefix=args.remote_prefix,
            snapshot_id=args.snapshot_id,
            verify_timeout_s=args.verify_timeout,
            poll_interval_s=args.poll_interval,
        )
    except DatabaseSyncError as exc:
        print(f"[database-sync] failed: {exc}", file=sys.stderr)
        return 1
    payload = {
        "snapshot_id": result.snapshot_id,
        "files": [
            {
                "name": item.name,
                "sha256": item.sha256,
                "size_bytes": item.size_bytes,
                "user_version": item.user_version,
                "tables": item.tables,
            }
            for item in result.files
        ],
        "retired_snapshots": result.retired_snapshots,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        print(
            f"[database-sync] snapshot={result.snapshot_id} "
            f"files={len(result.files)} retired={len(result.retired_snapshots)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
