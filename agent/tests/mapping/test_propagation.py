"""A decision in one section carried to the sections that share its legacy record."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from conversion_agent.cli import mapping as mapping_cli
from conversion_agent.core.errors import WorkbookError
from conversion_agent.mapping import backends, service
from conversion_agent.mapping.answers import AnswerFileBackend, pending_path
from conversion_agent.mapping.backends import MappingBatchRequest, MappingDecision
from conversion_agent.mapping.ledger import DecisionLedger
from conversion_agent.mapping.links import find_links
from conversion_agent.mapping.llm import build_system_prompt
from conversion_agent.mapping.model import CrosswalkWorkbook, Section, SourceRow, WriteReport
from conversion_agent.mapping.resolution import ResolutionEngine

TYPES = "Permits::Permit Type Class"
FEES = "Permits::Permit Fee Type"
FEE = "r3 | sfr | PLAN CHK"


def type_section(*existing: tuple[str, str], tab: str = "Permits") -> Section:
    """Legacy (type, sub type) -> (Permit Type, Work Class); one legacy type, ``r3``/``sfr``."""
    filled = existing or (("", ""),)
    return Section(
        tab=tab,
        title="Permit Type Class",
        src_cols=[1, 2],
        dst_cols=[3, 4],
        notes_col=5,
        header_row=2,
        rows=[SourceRow(3 + index, ("r3", "sfr"), values) for index, values in enumerate(filled)],
        dest_lists=[["Building", "Zoning"], ["New", "Repair"]],
        cascade={"Building": ["New", "Repair"], "Zoning": ["New"]},
        src_headers=["Permit Type", "Permit Sub Type"],
        dst_headers=["Permit Type", "Work Class"],
    )


def fee_section(*sources: tuple[str, str, str], tab: str = "Permits") -> Section:
    """Legacy (type, sub type, fee) -> (Template Name, Fee Name)."""
    sources = sources or (("r3", "sfr", "PLAN CHK"),)
    return Section(
        tab=tab,
        title="Permit Fee Type",
        src_cols=[1, 2, 3],
        dst_cols=[4, 5],
        notes_col=6,
        header_row=20,
        rows=[SourceRow(21 + index, values, ("", "")) for index, values in enumerate(sources)],
        dest_lists=[["Building Fees", "Zoning Fees"], ["Plan Review", "Permit Fee"]],
        cascade={"Building Fees": ["Plan Review", "Permit Fee"], "Zoning Fees": ["Permit Fee"]},
        src_headers=["Permit Type", "Permit Sub Type", "Fee Type"],
        dst_headers=["Template Name", "Fee Name"],
    )


def workbook(*sections: Section) -> CrosswalkWorkbook:
    return CrosswalkWorkbook("input.xlsx", {"modules": {}}, list(sections))


ANSWERS = {
    (TYPES, "parent"): "Building",
    (TYPES, "child"): "New",
    (FEES, "parent"): "Building Fees",
    (FEES, "child"): "Plan Review",
}


class Recorder:
    """Answer by (section, stage) and keep every request for inspection."""

    batch_size = 40
    model_id = "recorder"

    def __init__(self, answers: dict | None = None) -> None:
        self.answers = {**ANSWERS, **(answers or {})}
        self.requests: list[MappingBatchRequest] = []

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        self.requests.append(request)
        match = self.answers[(request.section_key, request.stage)]
        return tuple(
            MappingDecision(source, match, 0.9 if match else 0.2, f"{request.stage} reason")
            for source in request.sources
        )

    def order(self) -> list[tuple[str, str]]:
        return [(request.section_key, request.stage) for request in self.requests]

    def first(self, section: str, stage: str) -> MappingBatchRequest:
        return next(r for r in self.requests if (r.section_key, r.stage) == (section, stage))


def test_section_links_to_the_one_on_its_tab_whose_source_columns_it_extends() -> None:
    status = Section("Permits", "Status", [1], [2], 3, 40, src_headers=["Permit Type"])
    plan_fees = fee_section(tab="Plans")

    links = find_links([type_section(), fee_section(), status, plan_fees])

    assert {key: (link.related.key, link.width) for key, link in links.items()} == {
        TYPES: ("Permits::Status", 1),
        FEES: (TYPES, 2),
    }


def test_fee_rows_wait_for_the_type_decision_and_carry_it_as_context() -> None:
    types, fees = type_section(), fee_section()
    backend = Recorder()

    summary = ResolutionEngine(backend).resolve(workbook(types, fees), None)

    assert backend.order() == [
        (TYPES, "parent"),
        (TYPES, "child"),
        (FEES, "parent"),
        (FEES, "child"),
    ]
    expected = {FEE: {"Permit Type": "Building", "Work Class": "New"}}
    for stage in ("parent", "child"):
        request = backend.first(FEES, stage)
        assert request.related == expected
        assert request.related_section == TYPES
    assert backend.first(TYPES, "parent").related == {}
    assert fees.proposals[21].dest == ("Building Fees", "Plan Review")
    assert summary.links == ((FEES, TYPES),)
    assert [report.held_rows for report in summary.passes[:3]] == [1, 1, 0]


def test_human_filled_type_row_is_context_from_the_first_pass() -> None:
    types, fees = type_section(("Zoning", "New")), fee_section()
    backend = Recorder()

    ResolutionEngine(backend).resolve(workbook(types, fees), None)

    assert backend.order() == [(FEES, "parent"), (FEES, "child")]
    assert backend.requests[0].related == {FEE: {"Permit Type": "Zoning", "Work Class": "New"}}


def test_type_left_without_a_match_is_passed_on_as_null_and_does_not_end_the_run() -> None:
    types, fees = type_section(), fee_section()
    backend = Recorder({(TYPES, "parent"): None})

    summary = ResolutionEngine(backend).resolve(workbook(types, fees), None)

    assert backend.order() == [(TYPES, "parent"), (FEES, "parent"), (FEES, "child")]
    assert backend.first(FEES, "parent").related == {FEE: {"Permit Type": None, "Work Class": None}}
    assert fees.proposals[21].dest == ("Building Fees", "Plan Review")
    assert summary.passes[0].resolved_cells == 0


def test_first_of_several_type_rows_for_the_same_legacy_type_is_the_context() -> None:
    types, fees = type_section(("Zoning", "New"), ("Building", "Repair")), fee_section()
    backend = Recorder()

    ResolutionEngine(backend).resolve(workbook(types, fees), None)

    assert backend.requests[0].related == {FEE: {"Permit Type": "Zoning", "Work Class": "New"}}


def test_fee_row_for_a_type_missing_from_the_type_section_is_asked_without_context() -> None:
    types, fees = type_section(), fee_section(("elec", "", "PLAN CHK"))
    backend = Recorder()

    ResolutionEngine(backend).resolve(workbook(types, fees), None)

    assert backend.order()[:2] == [(TYPES, "parent"), (FEES, "parent")]
    assert backend.first(FEES, "parent").related == {}


def test_last_allowed_pass_asks_rows_that_are_still_waiting() -> None:
    types, fees = type_section(), fee_section()
    backend = Recorder()

    ResolutionEngine(backend, max_passes=1).resolve(workbook(types, fees), None)

    assert backend.order() == [(TYPES, "parent"), (FEES, "parent")]
    assert backend.first(FEES, "parent").related == {FEE: {"Permit Type": None, "Work Class": None}}


def test_unselected_related_section_still_supplies_what_the_workbook_holds() -> None:
    types, fees = type_section(("Building", "Repair")), fee_section()
    backend = Recorder()

    ResolutionEngine(backend).resolve(workbook(fees), None, reference=workbook(types, fees))

    assert backend.requests[0].related == {FEE: {"Permit Type": "Building", "Work Class": "Repair"}}
    assert types.proposals == {}


def test_ledger_reuses_a_fee_decision_only_while_the_type_decision_is_unchanged(
    tmp_path: Path,
) -> None:
    path = tmp_path / "decisions.jsonl"
    first = Recorder()
    ResolutionEngine(first, ledger=DecisionLedger(path)).resolve(
        workbook(type_section(), fee_section()), None
    )

    same = Recorder()
    summary = ResolutionEngine(same, ledger=DecisionLedger(path)).resolve(
        workbook(type_section(), fee_section()), None
    )
    assert same.requests == []
    assert summary.ledger_hits == 4

    changed = Recorder()
    ResolutionEngine(changed, ledger=DecisionLedger(path)).resolve(
        workbook(type_section(("Zoning", "New")), fee_section()), None
    )
    assert changed.order() == [(FEES, "parent"), (FEES, "child")]


def request_with_related(**overrides) -> MappingBatchRequest:
    values = dict(
        section_key=FEES,
        stage="parent",
        sources=(FEE, "elec | PLAN CHK"),
        candidates=("Building Fees", "Zoning Fees"),
        source_system=None,
        dependencies={},
        related={FEE: {"Permit Type": "Building", "Work Class": None}},
        related_section=TYPES,
    )
    return MappingBatchRequest(**{**values, **overrides})


def test_prompt_puts_the_related_decision_on_the_item_it_belongs_to() -> None:
    prompt = backends.build_batch_prompt(request_with_related())

    document = json.loads(prompt.split("Request:\n", 1)[1])
    assert document["related_section"] == TYPES
    assert document["items"][0]["related"] == {"Permit Type": "Building", "Work Class": None}
    assert "related" not in document["items"][1]


def test_request_without_related_rows_reads_as_before() -> None:
    prompt = backends.build_batch_prompt(request_with_related(related={}, related_section=None))

    assert "related" not in prompt.split("Request:\n", 1)[1]


def test_system_prompt_explains_related_context() -> None:
    prompt = build_system_prompt(None)

    assert "related_section" in prompt
    assert "related (on an item" in prompt


def test_related_context_for_a_row_that_is_not_in_the_batch_is_rejected() -> None:
    request = request_with_related(related={"other": {"Permit Type": "Building"}})

    with pytest.raises(WorkbookError, match="related"):
        backends._validate_request(request)


def test_pending_file_shows_the_related_decision_to_whoever_answers(tmp_path: Path) -> None:
    answers = tmp_path / "answers.jsonl"
    answers.write_text("", encoding="utf-8")

    AnswerFileBackend(answers).map_batch(request_with_related())

    document = json.loads(pending_path(answers).read_text(encoding="utf-8").splitlines()[0])
    assert document["related_section"] == TYPES
    assert document["items"][0]["related"] == {"Permit Type": "Building", "Work Class": None}
    assert "related" not in document["items"][1]


def test_service_reads_related_decisions_from_sections_the_run_does_not_map(
    monkeypatch, tmp_path: Path
) -> None:
    model = workbook(type_section(("Building", "Repair")), fee_section())
    backend = Recorder()
    monkeypatch.setattr(service, "load_validated_workbook", lambda path: model)
    monkeypatch.setattr(service.writeback, "write", lambda *a, **k: WriteReport(0, 1, 2, 1))

    report = service.MappingService(backend_factory=SimpleNamespace(create=lambda: backend)).run(
        service.MappingRequest(
            input_path=Path("input.xlsx"),
            output_path=tmp_path / "output.xlsx",
            use_llm=True,
            sections=(FEES,),
        )
    )

    assert backend.requests[0].related == {FEE: {"Permit Type": "Building", "Work Class": "Repair"}}
    assert report.links == ((FEES, TYPES),)
    manifest = json.loads((tmp_path / "output.xlsx.manifest.json").read_text(encoding="utf-8"))
    assert manifest["links"] == [{"section": FEES, "related": TYPES}]


def test_report_names_linked_sections_and_rows_held_back() -> None:
    rendered = mapping_cli.format_mapping_report(
        service.MappingReport(
            rows=2,
            premapped=0,
            deterministic=0,
            model_proposed=2,
            remaining=0,
            pass_reports=(service.PassReport(1, 1, 0, 2, 1, held_rows=1),),
            links=((FEES, TYPES),),
        )
    )

    assert f"linked: {FEES} uses {TYPES}" in rendered
    assert "backend requests: 1; waiting on a related row: 1" in rendered
