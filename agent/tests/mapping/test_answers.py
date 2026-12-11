"""A session, or any agent, answering mapping requests through a file."""

import json
from pathlib import Path

from conversion_agent.cli import mapping as mapping_cli
from conversion_agent.mapping.answers import AnswerFileBackend, pending_path
from conversion_agent.mapping.ledger import DecisionLedger
from conversion_agent.mapping.model import CrosswalkWorkbook, Section, SourceRow
from conversion_agent.mapping.resolution import ResolutionEngine

from .test_ledger_service import build_workbook, cells


def single_section(*sources: str) -> Section:
    return Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=3,
        header_row=1,
        rows=[SourceRow(index + 2, (source,), ("",)) for index, source in enumerate(sources)],
        dest_lists=[["Allowed", "Other"]],
        src_headers=["Legacy Value"],
        dst_headers=["EPL Value"],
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


def write_answers(path: Path, *answers: dict) -> Path:
    path.write_text("".join(json.dumps(answer) + "\n" for answer in answers), encoding="utf-8")
    return path


def answer(source: str, match: str | None, **extra) -> dict:
    return {
        "section": "Permits::Type",
        "stage": "single",
        "source": source,
        "match": match,
        "confidence": 0.9,
        "rationale": f"reason for {source}",
        **extra,
    }


def test_answered_rows_are_mapped_and_the_rest_are_listed_as_pending(tmp_path: Path) -> None:
    answers = write_answers(tmp_path / "answers.jsonl", answer("A", "Allowed"))
    section = single_section("A", "B")

    summary = ResolutionEngine(AnswerFileBackend(answers)).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Allowed",)
    assert section.proposals[2].note == "proposed (90%): reason for A"
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note == "NOT EVALUATED — no answer in answers.jsonl yet"
    assert (summary.live_decisions, summary.failed_decisions, summary.halted) == (1, 1, None)
    pending = [json.loads(line) for line in pending_path(answers).read_text().splitlines()]
    assert pending == [
        {
            "section": "Permits::Type",
            "stage": "single",
            "target_column": "EPL Value",
            "candidates": ["Allowed", "Other"],
            "items": [{"source": "B", "values": {"Legacy Value": "B"}}],
        }
    ]


def test_answer_outside_the_pick_list_is_refused_without_losing_the_others(
    tmp_path: Path,
) -> None:
    answers = write_answers(
        tmp_path / "answers.jsonl", answer("A", "Allowed"), answer("B", "Typed by hand")
    )
    section = single_section("A", "B")

    ResolutionEngine(AnswerFileBackend(answers)).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Allowed",)
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note == (
        "NOT EVALUATED — answer 'Typed by hand' is not an allowed value for this row"
    )


def test_answer_can_leave_a_row_blank_with_a_reason_code(tmp_path: Path) -> None:
    answers = write_answers(
        tmp_path / "answers.jsonl",
        answer("A", None, flag="USER INPUT NEEDED", rationale="Flat and Percent both configured"),
    )
    section = single_section("A")

    ResolutionEngine(AnswerFileBackend(answers)).resolve(workbook(section), None)

    assert section.proposals[2].note == "USER INPUT NEEDED — Flat and Percent both configured"
    assert not pending_path(answers).exists()


def test_child_answers_are_matched_to_the_parent_they_were_written_for(tmp_path: Path) -> None:
    section_key = "Permits::Permit Type Class"
    parent = {"section": section_key, "stage": "parent", "source": "Legacy permit"}
    child = {"section": section_key, "stage": "child", "source": "Legacy permit"}
    answers = write_answers(
        tmp_path / "answers.jsonl",
        {**parent, "match": "Zoning", "confidence": 0.9, "rationale": "zoning permit"},
        {
            **child,
            "dependency": "Building",
            "match": "Commercial",
            "confidence": 0.9,
            "rationale": "written for another parent",
        },
        {
            **child,
            "dependency": "Zoning",
            "match": "Residential",
            "confidence": 0.8,
            "rationale": "only class offered",
        },
    )
    section = cascading_section()

    ResolutionEngine(AnswerFileBackend(answers)).resolve(workbook(section), None)

    assert section.proposals[3].dest == ("Zoning", "Residential")
    assert section.proposals[3].note == "proposed (80%): only class offered"


def test_a_later_answer_for_the_same_row_replaces_the_earlier_one(tmp_path: Path) -> None:
    answers = write_answers(
        tmp_path / "answers.jsonl", answer("A", "Allowed"), answer("A", "Other")
    )
    section = single_section("A")

    ResolutionEngine(AnswerFileBackend(answers)).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Other",)


def test_corrected_answer_is_not_masked_by_the_decision_ledger(tmp_path: Path) -> None:
    answers = write_answers(tmp_path / "answers.jsonl", answer("A", "Allowed"))
    ledger_path = tmp_path / "decisions.jsonl"
    ResolutionEngine(AnswerFileBackend(answers), ledger=DecisionLedger(ledger_path)).resolve(
        workbook(single_section("A")), None
    )

    write_answers(answers, answer("A", "Other"))
    section = single_section("A")
    ResolutionEngine(AnswerFileBackend(answers), ledger=DecisionLedger(ledger_path)).resolve(
        workbook(section), None
    )

    assert section.proposals[2].dest == ("Other",)


def test_cli_maps_from_an_answers_file_at_the_requested_floor(tmp_path: Path, capsys) -> None:
    build_workbook(tmp_path / "input.xlsx")
    answers = write_answers(
        tmp_path / "answers.jsonl",
        answer("Alpha", "Other"),
        answer("Beta", "Other", confidence=0.6),
        {**answer("Gamma", "Other"), "section": "Permits::Status"},
    )

    code = mapping_cli.main(
        [
            str(tmp_path / "input.xlsx"),
            str(tmp_path / "output.xlsx"),
            "--answers",
            str(answers),
            "--min-confidence",
            "0.8",
        ]
    )

    assert code == 0
    rows = cells(tmp_path / "output.xlsx")
    assert rows[3][:3] == ("Alpha", "Other", "proposed (90%): reason for Alpha")
    assert rows[4][:3] == (
        "Beta",
        None,
        "USER INPUT NEEDED — best candidate 'Other' at 60% is below the 80% floor: reason for Beta",
    )
    assert "new model decisions: 3" in capsys.readouterr().out
    manifest = json.loads((tmp_path / "output.xlsx.manifest.json").read_text(encoding="utf-8"))
    assert manifest["min_confidence"] == 0.8
    assert manifest["model"] == "answers-file"
