from pathlib import Path

import pytest

from conversion_agent.mapping.backends import MappingBatchRequest, MappingDecision
from conversion_agent.mapping.ledger import (
    DecisionKey,
    DecisionLedger,
    apply_confirmed,
    harvest_confirmed,
)
from conversion_agent.mapping.model import CrosswalkWorkbook, Section, SourceRow
from conversion_agent.mapping.resolution import ResolutionEngine

KEY = DecisionKey("Permits::Type", "single", "A", None, "ctx")


def single_section(*sources: str, candidates: tuple[str, ...] = ("Allowed", "Other")) -> Section:
    return Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=3,
        header_row=1,
        rows=[SourceRow(index + 2, (source,), ("",)) for index, source in enumerate(sources)],
        dest_lists=[list(candidates)],
    )


def cascading_section() -> Section:
    return Section(
        tab="Permits",
        title="Permit Type Class",
        src_cols=[1],
        dst_cols=[2, 3],
        notes_col=4,
        header_row=2,
        rows=[SourceRow(3, ("Legacy permit",), ("", ""))],
        dest_lists=[["Building", "Zoning"], ["Commercial", "Residential"]],
        cascade={"Building": ["Commercial", "Residential"], "Zoning": ["Residential"]},
    )


def workbook(*sections: Section) -> CrosswalkWorkbook:
    return CrosswalkWorkbook("input.xlsx", {"modules": {}}, list(sections))


class CountingBackend:
    batch_size = 250
    model_id = "counting-model"
    confidence = 0.9

    def __init__(self, match: str = "Allowed", *, poison: str | None = None) -> None:
        self.match = match
        self.poison = poison
        self.requests: list[MappingBatchRequest] = []

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        self.requests.append(request)
        return tuple(
            MappingDecision(
                source,
                "Not configured" if source == self.poison else self.match,
                self.confidence,
                f"call {len(self.requests)} for {source}",
            )
            for source in request.sources
        )


def test_recorded_decision_survives_reopening_the_file(tmp_path: Path) -> None:
    path = tmp_path / "decisions.jsonl"
    decision = MappingDecision("A", "Allowed", 0.9, "because")

    DecisionLedger(path).record(KEY, decision, model="m1")

    assert DecisionLedger(path).lookup(KEY) == decision


def test_latest_entry_for_a_key_wins(tmp_path: Path) -> None:
    ledger = DecisionLedger(tmp_path / "decisions.jsonl")
    ledger.record(KEY, MappingDecision("A", "Allowed", 0.9, "first"), model="m1")
    ledger.record(KEY, MappingDecision("A", "Other", 0.7, "second"), model="m1")

    reopened = DecisionLedger(ledger.path)

    assert reopened.lookup(KEY) == MappingDecision("A", "Other", 0.7, "second")


def test_a_line_truncated_by_an_interrupted_run_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "decisions.jsonl"
    DecisionLedger(path).record(KEY, MappingDecision("A", "Allowed", 0.9, "kept"), model="m1")
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"v": 1, "kind": "model", "section": "Permits::Ty')

    ledger = DecisionLedger(path)

    assert ledger.lookup(KEY) == MappingDecision("A", "Allowed", 0.9, "kept")
    ledger.record(
        DecisionKey("Permits::Type", "single", "B", None, "ctx"),
        MappingDecision("B", None, 0.2, "after the torn line"),
        model="m1",
    )
    assert len(DecisionLedger(path)) == 2


def test_second_run_reuses_the_ledger_and_never_calls_the_backend(tmp_path: Path) -> None:
    path = tmp_path / "decisions.jsonl"
    first = single_section("A", "B")
    ResolutionEngine(CountingBackend(), ledger=DecisionLedger(path)).resolve(workbook(first), "S")

    second = single_section("A", "B")
    backend = CountingBackend(match="Other")
    summary = ResolutionEngine(backend, ledger=DecisionLedger(path)).resolve(workbook(second), "S")

    assert backend.requests == []
    assert second.proposals == first.proposals
    assert (summary.ledger_hits, summary.live_decisions) == (2, 0)


def test_unevaluated_rows_are_not_recorded_and_are_asked_again(tmp_path: Path) -> None:
    path = tmp_path / "decisions.jsonl"
    ResolutionEngine(CountingBackend(poison="B"), ledger=DecisionLedger(path)).resolve(
        workbook(single_section("A", "B")), None
    )

    backend = CountingBackend()
    section = single_section("A", "B")
    ResolutionEngine(backend, ledger=DecisionLedger(path)).resolve(workbook(section), None)

    assert [request.sources for request in backend.requests] == [("B",)]
    assert section.proposals[3].dest == ("Allowed",)


def test_changed_candidate_list_is_a_ledger_miss(tmp_path: Path) -> None:
    path = tmp_path / "decisions.jsonl"
    ResolutionEngine(CountingBackend(), ledger=DecisionLedger(path)).resolve(
        workbook(single_section("A")), None
    )

    backend = CountingBackend()
    changed = single_section("A", candidates=("Allowed", "Other", "New option"))
    ResolutionEngine(backend, ledger=DecisionLedger(path)).resolve(workbook(changed), None)

    assert len(backend.requests) == 1


def test_changed_source_system_is_a_ledger_miss(tmp_path: Path) -> None:
    path = tmp_path / "decisions.jsonl"
    ResolutionEngine(CountingBackend(), ledger=DecisionLedger(path)).resolve(
        workbook(single_section("A")), "System one"
    )

    backend = CountingBackend()
    ResolutionEngine(backend, ledger=DecisionLedger(path)).resolve(
        workbook(single_section("A")), "System two"
    )

    assert len(backend.requests) == 1


def test_confirmed_mapping_is_applied_without_a_model_call(tmp_path: Path) -> None:
    ledger = DecisionLedger(tmp_path / "decisions.jsonl")
    ledger.confirm("Permits::Permit Type Class", ("Legacy permit",), ("Zoning", "Residential"))
    section = cascading_section()
    model = workbook(section)
    backend = CountingBackend()

    assert apply_confirmed(model, DecisionLedger(ledger.path)) == 1
    ResolutionEngine(backend, ledger=ledger).resolve(model, None)

    assert backend.requests == []
    assert section.proposals[3].dest == ("Zoning", "Residential")
    assert section.proposals[3].method == "confirmed"
    assert section.proposals[3].note == "confirmed: project ledger"


@pytest.mark.parametrize(
    "dest",
    [("Zoning", "Commercial"), ("Retired value", "Residential"), ("Zoning",)],
    ids=["cascade-violation", "value-no-longer-configured", "wrong-arity"],
)
def test_confirmed_mapping_that_no_longer_fits_the_workbook_is_ignored(
    tmp_path: Path, dest: tuple[str, ...]
) -> None:
    ledger = DecisionLedger(tmp_path / "decisions.jsonl")
    ledger.confirm("Permits::Permit Type Class", ("Legacy permit",), dest)
    section = cascading_section()

    assert apply_confirmed(workbook(section), ledger) == 0
    assert section.proposals == {}


def test_confirmed_mapping_never_replaces_a_human_filled_row(tmp_path: Path) -> None:
    ledger = DecisionLedger(tmp_path / "decisions.jsonl")
    ledger.confirm("Permits::Type", ("A",), ("Other",))
    section = single_section("A")
    section.rows[0].existing = ("Allowed",)

    assert apply_confirmed(workbook(section), ledger) == 0


def test_harvest_records_valid_filled_rows_and_reports_the_rest(tmp_path: Path) -> None:
    ledger = DecisionLedger(tmp_path / "decisions.jsonl")
    section = single_section("A", "B", "C")
    section.rows[0].existing = ("Other",)
    section.rows[1].existing = ("Typed by hand",)

    report = harvest_confirmed(workbook(section), ledger, origin="reviewed.xlsx")

    assert (report.confirmed, report.invalid, report.blank) == (1, 1, 1)
    assert DecisionLedger(ledger.path).confirmed("Permits::Type", ("A",)) == ("Other",)
    assert DecisionLedger(ledger.path).confirmed("Permits::Type", ("B",)) is None


def test_lowering_the_floor_on_a_later_run_accepts_stored_decisions_without_a_call(
    tmp_path: Path,
) -> None:
    path = tmp_path / "decisions.jsonl"
    first = single_section("A")
    backend = CountingBackend()
    backend.confidence = 0.72
    ResolutionEngine(backend, ledger=DecisionLedger(path), min_confidence=0.9).resolve(
        workbook(first), None
    )
    assert first.proposals[2].dest == ("",)

    second = single_section("A")
    replay = CountingBackend(match="Other")
    ResolutionEngine(replay, ledger=DecisionLedger(path), min_confidence=0.7).resolve(
        workbook(second), None
    )

    assert replay.requests == []
    assert second.proposals[2].dest == ("Allowed",)


def test_ledger_keeps_the_reason_code_of_a_blank_decision(tmp_path: Path) -> None:
    path = tmp_path / "decisions.jsonl"
    decision = MappingDecision("A", None, 0.4, "two variants", "USER INPUT NEEDED")

    DecisionLedger(path).record(KEY, decision, model="m1")

    assert DecisionLedger(path).lookup(KEY) == decision
