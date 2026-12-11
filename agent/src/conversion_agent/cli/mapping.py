"""Mapping pipeline command adapter."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Sequence

import yaml

from conversion_agent.config import CLIENTS_DIR
from conversion_agent.core.errors import SettingsError
from conversion_agent.core.settings import AppSettings
from conversion_agent.mapping.answers import AnswerFileBackendFactory
from conversion_agent.mapping.backends import SettingsMappingBackendFactory
from conversion_agent.mapping.service import MappingReport, MappingRequest, MappingService
from conversion_agent.projects.filesystem import FilesystemProjectRepository

from .common import render_error


def _pass_limit(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("max passes must be an integer from 1 through 5") from exc
    if not 1 <= parsed <= 5:
        raise argparse.ArgumentTypeError("max passes must be from 1 through 5")
    return parsed


def _confidence_floor(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("min confidence must be a number") from exc
    if not 0 < parsed <= 1:
        raise argparse.ArgumentTypeError("min confidence must be above 0 and at most 1")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build the mapping parser while retaining its established arguments."""
    parser = argparse.ArgumentParser(prog="conversion-map")
    parser.add_argument("input")
    parser.add_argument("output")
    parser.add_argument("--rules")
    parser.add_argument("--llm", action="store_true")
    parser.add_argument("--project")
    parser.add_argument("--projects-root")
    parser.add_argument("--backend", choices=("anthropic", "bedrock", "codex"))
    parser.add_argument("--model")
    parser.add_argument("--max-passes", type=_pass_limit)
    parser.add_argument(
        "--min-confidence",
        type=_confidence_floor,
        default=0.5,
        metavar="FLOOR",
        help="leave model proposals below this confidence blank, with the best candidate "
        "named in the note (default 0.5). Re-run with a lower floor to accept more; stored "
        "decisions are reused, so lowering it costs no model calls",
    )
    parser.add_argument(
        "--answers",
        metavar="FILE",
        help="take model decisions from a JSON Lines answers file instead of a live backend; "
        "rows it does not cover are listed in <FILE stem>.pending.jsonl",
    )
    parser.add_argument(
        "--ledger",
        help="decision ledger file (default: the project's mapping_decisions.jsonl, "
        "or <input>.decisions.jsonl beside the input workbook)",
    )
    parser.add_argument(
        "--no-ledger", action="store_true", help="neither reuse nor record model decisions"
    )
    parser.add_argument(
        "--sections",
        action="append",
        default=[],
        metavar="PATTERN",
        help='map only sections matching "Tab::Title" patterns (wildcards allowed, '
        "comma-separated or repeated)",
    )
    parser.add_argument("--debug", action="store_true")
    return parser


LEDGER_FILENAME = "mapping_decisions.jsonl"


def ledger_path(args: argparse.Namespace, projects_root: Path | None) -> Path | None:
    """Choose where decisions persist: explicit path, then project folder, then input sidecar."""
    if getattr(args, "no_ledger", False):
        return None
    explicit = getattr(args, "ledger", None)
    if explicit:
        return Path(explicit)
    if args.project and projects_root is not None:
        return projects_root / args.project / LEDGER_FILENAME
    source = Path(args.input)
    return source.with_name(source.name + ".decisions.jsonl")


def section_filters(args: argparse.Namespace) -> tuple[str, ...]:
    return tuple(
        pattern.strip()
        for value in getattr(args, "sections", ())
        for pattern in value.split(",")
        if pattern.strip()
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except Exception as exc:
        return render_error(exc, debug=args.debug)


def _run(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    if args.backend:
        env["CONVERSION_AGENT_BACKEND"] = args.backend
    if args.model:
        env["CONVERSION_AGENT_MODEL"] = args.model
    settings = AppSettings.from_sources(
        projects_root=args.projects_root,
        environ=env,
        development_root=CLIENTS_DIR if CLIENTS_DIR.is_dir() else None,
        require_projects=bool(args.project),
    )
    repository = (
        FilesystemProjectRepository(settings.projects_root)
        if args.project and settings.projects_root is not None
        else None
    )
    rules = _load_rules(args.rules)
    answers = getattr(args, "answers", None)
    backend_factory: AnswerFileBackendFactory | SettingsMappingBackendFactory | None = None
    if answers:
        backend_factory = AnswerFileBackendFactory(Path(answers))
    elif args.llm:
        backend_factory = SettingsMappingBackendFactory(settings)
    service = MappingService(repository=repository, backend_factory=backend_factory)
    report = service.run(
        MappingRequest(
            input_path=Path(args.input),
            output_path=Path(args.output),
            token_map=rules.get("token_map", {}),
            use_llm=backend_factory is not None,
            min_confidence=getattr(args, "min_confidence", 0.5),
            project_id=args.project,
            max_passes=(
                args.max_passes if args.max_passes is not None else settings.mapping_max_passes
            ),
            ledger_path=(ledger := ledger_path(args, settings.projects_root)),
            sections=section_filters(args),
        )
    )
    print(format_mapping_report(report))
    if ledger is not None:
        print(f"  ledger: {ledger}")
    return 0


def _load_rules(path: str | None) -> dict:
    if path is None:
        return {}
    rules_path = Path(path)
    try:
        rules = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise SettingsError(f"Invalid mapping rules {rules_path}: {exc}") from exc
    if rules is None:
        return {}
    if not isinstance(rules, dict):
        raise SettingsError("Mapping rules must be a YAML object.")
    token_map = rules.get("token_map", {})
    if not isinstance(token_map, dict):
        raise SettingsError("Mapping rules token_map must be an object.")
    if any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in token_map.items()
    ):
        raise SettingsError("Mapping rules token_map keys and values must be strings.")
    return rules


def format_mapping_report(report: MappingReport) -> str:
    """Render the typed report produced by ``MappingService``."""
    lines = [
        "Mapping complete:",
        f"  rows: {report.rows}",
        f"  pre-mapped: {report.premapped}",
        f"  confirmed: {report.confirmed}",
        f"  deterministic: {report.deterministic}",
        f"  model-proposed: {report.model_proposed}",
        f"  remaining: {report.remaining}",
    ]
    lines.extend(
        (
            f"  pass {item.number}: resolved cells: {item.resolved_cells}; "
            f"newly completed rows: {item.completed_rows}; "
            f"deferred rows: {item.deferred_rows}; backend requests: {item.backend_requests}"
            + (f"; waiting on a related row: {item.held_rows}" if item.held_rows else "")
        )
        for item in report.pass_reports
    )
    lines.extend(f"  linked: {section} uses {related}" for section, related in report.links)
    lines.extend(
        (
            f"  fully mapped: {report.fully_mapped}",
            f"  partially mapped: {report.partially_mapped}",
            f"  unresolved: {report.unresolved}",
            f"  stopped early: {'yes' if report.stopped_early else 'no'}",
            f"  ledger reused: {report.ledger_hits}",
            f"  new model decisions: {report.live_decisions}",
            f"  not evaluated: {report.failed_decisions}",
        )
    )
    lines.extend(f"  warning: {warning}" for warning in report.warnings)
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
