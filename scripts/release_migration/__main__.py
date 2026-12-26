"""Read-only entry points for release migration checks."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from .ledger import Ledger, read_live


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
    args = parser.parse_args(argv)
    return _resume(args.root)


if __name__ == "__main__":
    raise SystemExit(main())
