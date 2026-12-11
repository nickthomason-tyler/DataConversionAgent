"""Harvest a reviewed workbook into the decision ledger as confirmed mappings."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Sequence

from conversion_agent.config import CLIENTS_DIR
from conversion_agent.core.errors import SettingsError
from conversion_agent.core.settings import AppSettings
from conversion_agent.mapping.ledger import DecisionLedger, harvest_confirmed
from conversion_agent.mapping.validation import load_validated_workbook

from .common import render_error
from .mapping import LEDGER_FILENAME


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conversion-learn",
        description="Record every completely filled, valid row of a REVIEWED workbook as a "
        "confirmed mapping. Confirmed mappings outrank every other lane on later runs.",
    )
    parser.add_argument("reviewed")
    parser.add_argument("--project")
    parser.add_argument("--projects-root")
    parser.add_argument("--ledger")
    parser.add_argument("--debug", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except Exception as exc:
        return render_error(exc, debug=args.debug)


def _ledger_path(args: argparse.Namespace) -> Path:
    if args.ledger:
        return Path(args.ledger)
    if not args.project:
        raise SettingsError("Pass --ledger or --project so the confirmed mappings have a home.")
    settings = AppSettings.from_sources(
        projects_root=args.projects_root,
        environ=dict(os.environ),
        development_root=CLIENTS_DIR if CLIENTS_DIR.is_dir() else None,
        require_projects=True,
    )
    assert settings.projects_root is not None
    return settings.projects_root / args.project / LEDGER_FILENAME


def _run(args: argparse.Namespace) -> int:
    path = _ledger_path(args)
    model = load_validated_workbook(args.reviewed)
    report = harvest_confirmed(model, DecisionLedger(path), origin=Path(args.reviewed).name)
    print(
        json.dumps(
            {
                "ledger": str(path),
                "confirmed": report.confirmed,
                "invalid": report.invalid,
                "incomplete": report.incomplete,
                "blank": report.blank,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
