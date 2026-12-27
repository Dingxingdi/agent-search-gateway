"""Local evidence capture and read-only release migration checks."""

from __future__ import annotations

import argparse
import http.client
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import acceptance, cleanup, history, preparation
from .ledger import Ledger, read_live
from .manifest import load_manifest
from .snapshot import Remote, restore_check, snapshot


def _resume(root: Path) -> int:
    ledger = Ledger(root)
    fresh = root.is_dir() and not ledger.path.exists()
    if not fresh and root.is_dir():
        try:
            events = ledger.resume(read_live)
        except (KeyError, TypeError, ValueError, OSError):
            pass  # Never print a corrupt record, a remote payload or an exception string.
        else:
            report = [
                {
                    "phase": event.intent.phase,
                    "object": f"{event.intent.service}/{event.intent.exact_id}",
                    "state": event.state,
                    "at": event.at,
                    "next_step": event.next_step,
                }
                for event in events
            ]
            print(json.dumps(report))
            return int(any(item.state != "verified" for item in events))
    first = {
        "phase": "protection",
        "object": "rules/repository",
        "state": "not-started" if fresh else "pending",
        "at": datetime.now(UTC).isoformat(),
        "next_step": "verify-effective-rules",
    }
    print(json.dumps([first]))
    return 0 if fresh else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.release_migration")
    commands = parser.add_subparsers(dest="command", required=True)
    resume = commands.add_parser("resume", help="check protection before outstanding requests")
    resume.add_argument("--root", required=True, type=Path)
    for name, help_text in (
        ("gate", "verify formal evidence and list remaining objects (handbook D/E)"),
        ("accept", "verify one exact historical release and installation matrix"),
        ("snapshot", "read and seal the original releases"),
        ("restore-check", "verify a source archive or frozen drill offline"),
        ("archive-run", "verify and archive one successful preparation (read-only remote)"),
        ("history-check", "review one registered historical checkout"),
        ("freeze", "seal the complete local rehearsal"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--root", required=True, type=Path)
        if name == "restore-check":
            command.add_argument("--drill", action="store_true")
        if name in {"accept", "archive-run", "history-check"}:
            command.add_argument("--tag", required=True)
        if name == "archive-run":
            command.add_argument("--run", required=True)
    args = parser.parse_args(argv)
    if args.command == "resume":
        return _resume(args.root)
    try:
        if args.command == "gate":
            print(json.dumps(cleanup.gate(args.root, remote=Remote())))
            return 0
        if args.command in {"history-check", "freeze"}:
            drill = history.is_drill(args.root)
            rows = load_manifest(frozen=not drill)
            result: dict[str, object] = {
                "phase": "drill" if drill else "history",
                "check": args.command,
            }
            if args.command == "freeze":
                history.freeze(args.root, rows)
                result["rows"] = len(rows)
            else:
                history.history_check(args.root, rows, args.tag)
                result["tag"] = args.tag
            print(json.dumps(result))
            return 0
        rows = load_manifest()
        if args.command == "accept":
            report = acceptance.accept(args.root, rows, args.tag, remote=Remote())
            print(json.dumps({"phase": "target", "tag": args.tag, "status": report["status"]}))
            return 0
        if args.command == "archive-run":
            digest = preparation.archive_run(args.root, rows, args.tag, args.run)
            print(json.dumps({"tag": args.tag, "run": args.run, "manifest_sha256": digest}))
            return 0
        if args.command == "restore-check" and args.drill:
            repo = history.restore_drill(args.root, rows)
            print(json.dumps({"phase": "drill", "repository": str(repo), "rows": len(rows)}))
            return 0
        if args.command == "snapshot":
            snapshot(
                args.root,
                rows,
                remote=Remote(),
                accepted=lambda row: acceptance.accepted(args.root, rows, row),
            )
        else:
            restore_check(args.root, rows)
    except cleanup.Blocked as exc:
        print(json.dumps({"phase": "cleanup", "status": "blocked", "next_step": str(exc)}))
        return 1
    except history.HistoryError as exc:
        print(f"{args.command} incomplete. {exc}", file=sys.stderr)
        return 1
    except (
        http.client.HTTPException,
        KeyError,
        AttributeError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ):
        print(
            f"{args.command} incomplete. Check original evidence before proceeding.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"phase": "source", "check": args.command, "rows": len(rows)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
