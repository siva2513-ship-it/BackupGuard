"""Command-line interface for BackupGuard.

Thin dispatcher. Each subcommand lives in its own module so the CLI can be
built incrementally, one MVP block at a time.
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backupguard",
        description="BackupGuard - Silent-Corruption Backup Verifier",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_backup = sub.add_parser("backup", help="Back up a folder to a store")
    p_backup.add_argument("source", help="Source folder path")
    p_backup.add_argument("store", help="Store: local directory or s3://bucket/prefix")
    p_backup.add_argument("--dataset", help="Dataset id (default: derived from source)")
    p_backup.add_argument(
        "--force-file",
        metavar="PATH",
        help="Copy one unchanged file again, after checking it against its recorded hash",
    )

    p_verify = sub.add_parser("verify", help="Run a verification level")
    p_verify.add_argument("dataset", help="Dataset id")
    p_verify.add_argument(
        "--level",
        choices=["L1", "L2", "L3"],
        default="L1",
        help="Verification level (default: L1)",
    )

    p_verify.add_argument(
        "--strict",
        action="store_true",
        help="Exit with 2 if the source is not available to compare",
    )

    p_restore = sub.add_parser("restore", help="Restore to an empty directory")
    p_restore.add_argument("dataset", help="Dataset id")
    p_restore.add_argument("target", help="Restore target (must be empty or not exist)")
    p_restore.add_argument("--cold", action="store_true", help="Cold restore")

    p_bench = sub.add_parser("benchmark", help="Run the reproducible evaluation suite")
    p_bench.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")

    sub.add_parser("dashboard", help="Start the local web dashboard")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        return _dispatch(args)
    except ModuleNotFoundError as exc:
        # Only a missing subcommand module means "not built yet"; a missing
        # dependency inside a real module must still surface.
        if exc.name != f"{__package__}.{args.command}":
            raise
        print(f"backupguard: '{args.command}' is not implemented yet", file=sys.stderr)
        return 2


def _dispatch(args: argparse.Namespace) -> int:
    command = args.command
    if command == "backup":
        from .backup import run_backup

        return int(run_backup(args))
    if command == "verify":
        from .verify import run_verify

        return int(run_verify(args))
    if command == "restore":
        from .restore import run_restore

        return int(run_restore(args))
    if command == "benchmark":
        from .benchmark import run_benchmark

        return int(run_benchmark(args))
    if command == "dashboard":
        from .dashboard import run_dashboard

        return int(run_dashboard(args))

    raise AssertionError(f"unhandled command: {command}")


if __name__ == "__main__":
    raise SystemExit(main())
