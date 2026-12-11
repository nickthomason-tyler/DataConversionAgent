"""Public command-line compatibility tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conversion_agent.core.errors import (
    BackendError,
    OutputError,
    ProjectValidationError,
    SettingsError,
    WorkbookError,
)


def test_guidance_keeps_project_positional_argument() -> None:
    from conversion_agent.cli.guidance import build_parser

    args = build_parser().parse_args(["example-client"])

    assert args.project == "example-client"


def test_mapping_keeps_existing_positional_and_flags() -> None:
    from conversion_agent.cli.mapping import build_parser

    args = build_parser().parse_args(["in.xlsx", "out.xlsx", "--rules", "rules.yaml", "--llm"])

    assert args.input == "in.xlsx"
    assert args.output == "out.xlsx"
    assert args.rules == "rules.yaml"
    assert args.llm is True


def test_mapping_accepts_codex_and_five_pass_limit() -> None:
    from conversion_agent.cli.mapping import build_parser

    args = build_parser().parse_args(
        [
            "in.xlsx",
            "out.xlsx",
            "--llm",
            "--backend",
            "codex",
            "--model",
            "gpt-5.6-sol",
            "--max-passes",
            "5",
        ]
    )

    assert args.backend == "codex"
    assert args.max_passes == 5


@pytest.mark.parametrize("value", ["0", "6"])
def test_mapping_rejects_pass_limit_outside_one_through_five(value: str) -> None:
    from conversion_agent.cli.mapping import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["in.xlsx", "out.xlsx", "--max-passes", value])


def test_mapping_llm_uses_mapping_backend_factory_and_pass_limit(monkeypatch) -> None:
    from conversion_agent.cli import mapping

    settings = SimpleNamespace(projects_root=None)
    backend_factory = object()
    seen: dict[str, object] = {}
    args = SimpleNamespace(
        input="in.xlsx",
        output="out.xlsx",
        rules=None,
        llm=True,
        project=None,
        projects_root=None,
        backend="codex",
        model="gpt-5.6-sol",
        max_passes=4,
    )

    monkeypatch.setattr(mapping.AppSettings, "from_sources", lambda **_: settings)
    monkeypatch.setattr(
        mapping,
        "SettingsMappingBackendFactory",
        lambda actual: seen.setdefault("factory_settings", actual) and backend_factory,
        raising=False,
    )
    monkeypatch.setattr(
        mapping,
        "AnthropicBackendFactory",
        lambda _: pytest.fail("mapping CLI must use the provider-neutral backend factory"),
        raising=False,
    )

    class FakeService:
        def __init__(self, *, repository, backend_factory) -> None:
            seen["repository"] = repository
            seen["backend_factory"] = backend_factory

        def run(self, request):
            seen["request"] = request
            return object()

    monkeypatch.setattr(mapping, "MappingService", FakeService)
    monkeypatch.setattr(mapping, "format_mapping_report", lambda _: "report")

    assert mapping._run(args) == 0
    assert seen["factory_settings"] is settings
    assert seen["backend_factory"] is backend_factory
    assert seen["request"].max_passes == 4


def test_mapping_without_llm_does_not_construct_backend(monkeypatch) -> None:
    from conversion_agent.cli import mapping

    settings = SimpleNamespace(projects_root=None)
    seen: dict[str, object] = {}
    args = SimpleNamespace(
        input="in.xlsx",
        output="out.xlsx",
        rules=None,
        llm=False,
        project=None,
        projects_root=None,
        backend=None,
        model=None,
        max_passes=5,
    )

    monkeypatch.setattr(mapping.AppSettings, "from_sources", lambda **_: settings)
    monkeypatch.setattr(
        mapping,
        "SettingsMappingBackendFactory",
        lambda _: pytest.fail("no-LLM mapping must not construct a backend factory"),
        raising=False,
    )

    class FakeService:
        def __init__(self, *, repository, backend_factory) -> None:
            seen["backend_factory"] = backend_factory

        def run(self, request):
            seen["request"] = request
            return object()

    monkeypatch.setattr(mapping, "MappingService", FakeService)
    monkeypatch.setattr(mapping, "format_mapping_report", lambda _: "report")

    assert mapping._run(args) == 0
    assert seen["backend_factory"] is None
    assert seen["request"].max_passes == 5


def test_mapping_report_renders_pass_and_final_resolution_totals() -> None:
    from conversion_agent.cli.mapping import format_mapping_report
    from conversion_agent.mapping.model import PassReport
    from conversion_agent.mapping.service import MappingReport

    rendered = format_mapping_report(
        MappingReport(
            rows=4,
            premapped=1,
            deterministic=1,
            model_proposed=1,
            remaining=1,
            pass_reports=(PassReport(1, 2, 1, 2, 3),),
            fully_mapped=2,
            partially_mapped=1,
            unresolved=1,
            stopped_early=True,
        )
    )

    assert "pass 1" in rendered
    assert "resolved cells: 2" in rendered
    assert "newly completed rows: 1" in rendered
    assert "backend requests: 3" in rendered
    assert "fully mapped: 2" in rendered
    assert "partially mapped: 1" in rendered
    assert "unresolved: 1" in rendered
    assert "stopped early: yes" in rendered


def test_new_project_root_flag_is_additive() -> None:
    from conversion_agent.cli.guidance import build_parser

    args = build_parser().parse_args(["alpha", "--projects-root", "/projects"])

    assert args.projects_root == "/projects"


def test_project_error_uses_stable_exit_code(capsys) -> None:
    from conversion_agent.cli.common import render_error

    code = render_error(ProjectValidationError("bad project"))

    assert code == 3
    assert "bad project" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (SettingsError("bad settings"), 2),
        (ProjectValidationError("bad project"), 3),
        (WorkbookError("bad workbook"), 4),
        (BackendError("bad backend"), 5),
        (OutputError("bad output"), 6),
    ],
)
def test_shared_cli_errors_use_exact_stable_exit_codes(error, exit_code, capsys) -> None:
    from conversion_agent.cli.common import render_error

    assert render_error(error) == exit_code
    assert "Traceback" not in capsys.readouterr().err


def test_non_debug_error_hides_cause_while_debug_keeps_traceback(capsys) -> None:
    from conversion_agent.cli.common import render_error

    try:
        raise RuntimeError("underlying detail")
    except RuntimeError as cause:
        error = BackendError("backend unavailable")
        error.__cause__ = cause

    assert render_error(error) == 5
    concise = capsys.readouterr().err
    assert "backend unavailable" in concise
    assert "underlying detail" not in concise
    assert "Traceback" not in concise

    assert render_error(error, debug=True) == 5
    debug = capsys.readouterr().err
    assert "underlying detail" in debug
    assert "Traceback" in debug


@pytest.mark.parametrize("entrypoint", ["new", "legacy"])
def test_malformed_apply_json_uses_validation_exit_four(
    monkeypatch, tmp_path: Path, entrypoint: str
) -> None:
    from conversion_agent.cli import apply as new_apply
    from conversion_agent.mapping import apply as legacy_apply

    proposals = tmp_path / "proposals.json"
    proposals.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(new_apply, "load_validated_workbook", lambda _: object())
    main = new_apply.main if entrypoint == "new" else legacy_apply.main

    assert main(["input.xlsx", str(proposals), "output.xlsx"]) == 4


@pytest.mark.parametrize("entrypoint", ["new", "legacy"])
def test_invalid_mapping_rules_use_config_exit_two(tmp_path: Path, entrypoint: str) -> None:
    from conversion_agent.cli import mapping as new_mapping
    from conversion_agent.mapping import cli as legacy_mapping

    rules = tmp_path / "rules.yaml"
    rules.write_text("token_map: [not, an, object]", encoding="utf-8")
    main = new_mapping.main if entrypoint == "new" else legacy_mapping.main

    assert main(["input.xlsx", "output.xlsx", "--rules", str(rules)]) == 2


@pytest.mark.parametrize(
    ("module", "usage"),
    [
        ("conversion_agent.cli", "usage: conversion-agent"),
        ("conversion_agent.cli.mapping", "usage: conversion-map"),
        ("conversion_agent.mapping.cli", "usage: conversion-map"),
        ("conversion_agent.mapping.apply", "usage: conversion-apply"),
    ],
)
def test_module_help_requires_no_project_configuration(module: str, usage: str) -> None:
    agent_root = Path(__file__).parents[2]
    environment = {**os.environ, "PYTHONPATH": str(agent_root / "src")}

    completed = subprocess.run(
        [sys.executable, "-m", module, "--help"],
        cwd=agent_root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert usage in completed.stdout
