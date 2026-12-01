#!/usr/bin/env python3
"""slidex 产物保留清理脚本（0.16.8）。

用法::

    # 预演：不删任何文件，只报将要归档什么
    python -m slidex.scripts.cleanup_artifacts --dry-run

    # 真跑：超热窗口的产物先传 mango-drive，传成功才删本地
    python -m slidex.scripts.cleanup_artifacts

站点上由 systemd timer 每日调用（见 ``deploy/slidex-retention.service``
与 ``deploy/slidex-retention.timer``）。**不在求解主链路上**——清理出
问题绝不能影响验证码求解。

退出码：
    0 —— 全部成功（或仅保留/跳过，无错误）
    1 —— 有批次出错（上传失败保留本地 / 删文件失败）
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

# 允许以脚本方式直接跑（python slidex/scripts/cleanup_artifacts.py）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from slidex._mangodrive import make_client
from slidex._retention import RetentionManager


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="slidex artifact retention cleanup")
    parser.add_argument("--dry-run", action="store_true",
                        help="只报告不删除（不传也不删）")
    parser.add_argument("--hot-days", type=int, default=None,
                        help="热窗口天数（默认读 SLIDEX_RETENTION_HOT_DAYS=7）")
    parser.add_argument("--no-upload", action="store_true",
                        help="不上传只保留本地（默认会先传后删）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    client = None
    if not args.no_upload and not args.dry_run:
        client = make_client()

    mgr = RetentionManager(
        client=client,
        hot_days=args.hot_days,
        upload=False if args.no_upload else None,
        dry_run=args.dry_run,
    )
    report = mgr.run()

    if args.json:
        print(json.dumps({
            "dry_run": args.dry_run,
            "hot_days": mgr.hot_days,
            **report.as_dict(),
            "archived_list": report.archived,
            "kept_local_list": report.kept_local,
            "errors_list": report.errors,
        }, ensure_ascii=False, indent=2))
    else:
        print(
            f"[retention] dry_run={args.dry_run} hot_days={mgr.hot_days} "
            f"archived={len(report.archived)} kept_local={len(report.kept_local)} "
            f"skipped={len(report.skipped)} freed={report.bytes_freed}B "
            f"errors={len(report.errors)}"
        )
        for err in report.errors:
            print(f"[retention][error] {err}", file=sys.stderr)

    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
