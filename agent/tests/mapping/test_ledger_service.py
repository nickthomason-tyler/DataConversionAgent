"""End-to-end ledger behavior through the service and command adapters."""

import json
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

from conversion_agent.cli import learn
from conversion_agent.cli import mapping as mapping_cli
from conversion_agent.core.errors import BackendError
from conversion_agent.mapping.backends import MappingBatchRequest, MappingDecision
from conversion_agent.mapping.ledger import DecisionLedger
from conversion_agent.mapping.service import MappingReport, MappingRequest, MappingService


def build_workbook(path: Path, *, filled: dict[str, str] | None = None) -> None:
    """Two single-destination sections on one tab, as the conversion tool emits them."""
    filled = filled or {}
    book = openpyxl.Workbook()
    visible = book.active
    visible.title = "Permits"
    for title, sources in (("Type", ["Alpha", "Beta", "Allowed"]), ("Status", ["Gamma"])):
        visible.append([title])
        visible.append(["Source DB", "Destination DB"])
        visible.append(["Legacy Value", "EPL Value", "Notes on mapping"])
        for source in sources:
            visible.append([source, filled.get(source)])
        visible.append([None])
    hidden = book.create_sheet("Permits Hidden")
    hidden.sheet_state = "hidden"
    for title in ("Type", "Status"):
        hidden.append([title, 1, 1])
        hidden.append([f"{title}.head", None, None, "Allowed", "Other"])
    lookup = book.create_sheet("LookupSpec")
    section_spec = {"source": {"columns": ["LEGACY"]}, "destination": {"columns": ["EPL"]}}
    spec = {"modules": {"Permits": {"typeQueries": {"Type": section_spec, "Status": section_spec}}}}
    lookup.append(["spec", None, None, None, json.dumps(spec)])
    book.save(path)
    book.close()


def cells(path: Path) -> list[tuple]:
    book = openpyxl.load_workbook(path)
    try:
        return [tuple(row) for row in book["Permits"].iter_rows(values_only=True)]
    finally:
        book.close()


class Backend:
    batch_size = 250
    model_id = "fake-model"

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.requests: list[MappingBatchRequest] = []

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return tuple(
            MappingDecision(source, "Other", 0.8, f"answer {len(self.requests)} for {source}")
            for source in request.sources
        )


def run(tmp_path: Path, backend: Backend | None, output: str, **overrides) -> MappingReport:
    request = MappingRequest(
        input_path=tmp_path / "input.xlsx",
        output_path=tmp_path / output,
        use_llm=backend is not None,
        ledger_path=tmp_path / "decisions.jsonl",
        **overrides,
    )
    factory = SimpleNamespace(create=lambda: backend) if backend is not None else None
    return MappingService(backend_factory=factory).run(request)


def test_second_run_writes_an_identical_workbook_without_model_calls(tmp_path: Path) -> None:
    build_workbook(tmp_path / "input.xlsx")
    first = run(tmp_path, Backend(), "first.xlsx")

    replay = Backend(error=AssertionError("the ledger must answer every row"))
    second = run(tmp_path, replay, "second.xlsx")

    assert replay.requests == []
    assert cells(tmp_path / "second.xlsx") == cells(tmp_path / "first.xlsx")
    assert (first.ledger_hits, first.live_decisions) == (0, 3)
    assert (second.ledger_hits, second.live_decisions) == (3, 0)


def test_run_manifest_records_what_produced_the_output(tmp_path: Path) -> None:
    build_workbook(tmp_path / "input.xlsx")

    run(tmp_path, Backend(), "output.xlsx")

    manifest = json.loads((tmp_path / "output.xlsx.manifest.json").read_text(encoding="utf-8"))
    assert manifest["model"] == "fake-model"
    assert len(manifest["input"]["sha256"]) == 64
    assert manifest["ledger"]["path"] == str(tmp_path / "decisions.jsonl")
    assert (manifest["ledger"]["hits"], manifest["ledger"]["live_decisions"]) == (0, 3)
    assert manifest["totals"]["rows"] == 4
    assert manifest["sections"]["Permits::Type"] == {
        "rows": 3,
        "premapped": 0,
        "confirmed": 0,
        "deterministic": 1,
        "model": 2,
        "unresolved": 0,
    }
    assert manifest["engine"]["version"]


def test_section_filter_limits_which_sections_are_mapped(tmp_path: Path) -> None:
    build_workbook(tmp_path / "input.xlsx")
    backend = Backend()

    report = run(tmp_path, backend, "output.xlsx", sections=("permits::sta*",))

    assert [request.section_key for request in backend.requests] == ["Permits::Status"]
    assert (report.deterministic, report.model_proposed, report.unresolved) == (0, 1, 3)


def test_confirmed_mapping_applies_without_the_model_lane(tmp_path: Path) -> None:
    build_workbook(tmp_path / "input.xlsx")
    DecisionLedger(tmp_path / "decisions.jsonl").confirm("Permits::Type", ("Alpha",), ("Allowed",))

    report = run(tmp_path, None, "output.xlsx")

    assert (report.confirmed, report.deterministic) == (1, 1)
    assert cells(tmp_path / "output.xlsx")[3][:2] == ("Alpha", "Allowed")


def test_failing_backend_still_writes_the_output_and_warns(tmp_path: Path) -> None:
    build_workbook(tmp_path / "input.xlsx")

    report = run(tmp_path, Backend(error=BackendError("Codex mapping process failed.")), "o.xlsx")

    assert report.failed_decisions == 3
    assert any("3 model decision(s) were not evaluated" in item for item in report.warnings)
    alpha = cells(tmp_path / "o.xlsx")[3]
    assert alpha[:2] == ("Alpha", None)
    assert alpha[2] == "unmapped (0%): not evaluated: Codex mapping process failed."


def test_learn_command_turns_a_reviewed_workbook_into_confirmed_mappings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reviewed = tmp_path / "reviewed.xlsx"
    build_workbook(reviewed, filled={"Alpha": "Other", "Beta": "Typed by hand"})
    ledger_path = tmp_path / "decisions.jsonl"

    assert learn.main([str(reviewed), "--ledger", str(ledger_path)]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "ledger": str(ledger_path),
        "confirmed": 1,
        "invalid": 1,
        "incomplete": 0,
        "blank": 2,
    }
    assert DecisionLedger(ledger_path).confirmed("Permits::Type", ("Alpha",)) == ("Other",)


def test_mapping_cli_resolves_the_ledger_location(tmp_path: Path) -> None:
    parse = mapping_cli.build_parser().parse_args
    projects = tmp_path / "projects"

    explicit = parse(["in.xlsx", "out.xlsx", "--ledger", "custom.jsonl"])
    project = parse(["in.xlsx", "out.xlsx", "--project", "tumwater-wa"])
    sidecar = parse(["folder/in.xlsx", "out.xlsx"])
    disabled = parse(["in.xlsx", "out.xlsx", "--no-ledger"])

    assert mapping_cli.ledger_path(explicit, projects) == Path("custom.jsonl")
    assert mapping_cli.ledger_path(project, projects) == (
        projects / "tumwater-wa" / "mapping_decisions.jsonl"
    )
    assert mapping_cli.ledger_path(sidecar, None) == Path("folder/in.xlsx.decisions.jsonl")
    assert mapping_cli.ledger_path(disabled, projects) is None


def test_mapping_cli_collects_repeated_and_comma_separated_section_filters() -> None:
    args = mapping_cli.build_parser().parse_args(
        ["in.xlsx", "out.xlsx", "--sections", "Permits::*,Plans::Status", "--sections", "Common::*"]
    )

    assert mapping_cli.section_filters(args) == ("Permits::*", "Plans::Status", "Common::*")


def test_mapping_report_shows_ledger_reuse_and_failures() -> None:
    rendered = mapping_cli.format_mapping_report(
        MappingReport(
            rows=5,
            premapped=0,
            deterministic=1,
            model_proposed=2,
            remaining=1,
            confirmed=1,
            ledger_hits=2,
            live_decisions=1,
            failed_decisions=1,
        )
    )

    assert "confirmed: 1" in rendered
    assert "ledger reused: 2" in rendered
    assert "new model decisions: 1" in rendered
    assert "not evaluated: 1" in rendered
