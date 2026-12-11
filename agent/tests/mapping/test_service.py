import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from conversion_agent.core.errors import WorkbookError
from conversion_agent.mapping import llm
from conversion_agent.mapping import service
from conversion_agent.mapping.backends import MappingBatchRequest, MappingDecision
from conversion_agent.mapping.llm import build_system_prompt
from conversion_agent.mapping.model import (
    CrosswalkWorkbook,
    PassReport,
    Proposal,
    ResolutionSummary,
    Section,
    SourceRow,
    WriteReport,
)


def test_model_prompt_is_source_neutral_without_project() -> None:
    prompt = build_system_prompt(None)
    assert "legacy system" in prompt
    assert "New World" not in prompt


def test_model_prompt_uses_project_source_system() -> None:
    prompt = build_system_prompt("Legacy Alpha")
    assert "Legacy Alpha" in prompt


def test_deterministic_run_does_not_create_a_model_client(monkeypatch, tmp_path) -> None:
    model = CrosswalkWorkbook(
        path="input.xlsx",
        spec={"modules": {}},
        sections=[
            Section(
                tab="Permits",
                title="Type",
                src_cols=[1],
                dst_cols=[2],
                notes_col=None,
                header_row=1,
                rows=[SourceRow(row_idx=2, values=("Source",), existing=("",))],
                dest_lists=[["Source"]],
            )
        ],
    )

    monkeypatch.setattr(service, "load_validated_workbook", lambda path: model)
    monkeypatch.setattr(service.writeback, "write", lambda *args, **kwargs: {"auto": 1, "llm": 0})

    class FailingBackendFactory:
        def create(self) -> object:
            raise AssertionError("deterministic run must not create a model client")

    report = service.MappingService(backend_factory=FailingBackendFactory()).run(
        service.MappingRequest(input_path=Path("input.xlsx"), output_path=tmp_path / "output.xlsx")
    )

    assert report.deterministic == 1
    assert report.model_proposed == 0


def test_service_runs_backend_neutral_resolver_and_reports_passes(monkeypatch, tmp_path) -> None:
    model = CrosswalkWorkbook(
        path="input.xlsx",
        spec={"modules": {}},
        sections=[
            Section(
                tab="Permits",
                title="Type",
                src_cols=[1],
                dst_cols=[2],
                notes_col=None,
                header_row=1,
                rows=[SourceRow(row_idx=2, values=("Unknown",), existing=("",))],
                dest_lists=[["Allowed"]],
            )
        ],
    )

    class FakeBackend:
        batch_size = 250

        def __init__(self) -> None:
            self.requests: list[MappingBatchRequest] = []

        def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
            self.requests.append(request)
            return (MappingDecision("Unknown", "Allowed", 0.75, "semantic match"),)

    backend = FakeBackend()
    backend_factory = SimpleNamespace(create=lambda: backend)
    repository = SimpleNamespace(
        load=lambda _: SimpleNamespace(metadata=SimpleNamespace(source_system="Legacy Alpha"))
    )
    monkeypatch.setattr(service, "load_validated_workbook", lambda path: model)
    monkeypatch.setattr(
        service.writeback,
        "write",
        lambda *args, **kwargs: WriteReport(0, 1, 1, 1),
    )

    report = service.MappingService(repository=repository, backend_factory=backend_factory).run(
        service.MappingRequest(
            input_path=Path("input.xlsx"),
            output_path=tmp_path / "output.xlsx",
            use_llm=True,
            project_id="alpha",
            max_passes=5,
        )
    )

    assert report.model_proposed == 1
    assert report.pass_reports[0].resolved_cells == 1
    assert report.stopped_early is True
    assert backend.requests[0].source_system == "Legacy Alpha"


def test_service_forwards_token_map_to_llm_deterministic_seeding(monkeypatch, tmp_path) -> None:
    section = Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=3,
        header_row=1,
        rows=[SourceRow(row_idx=2, values=("permitcode",), existing=("",))],
        dest_lists=[["Building Permit"]],
    )
    model = CrosswalkWorkbook("input.xlsx", {"modules": {}}, [section])

    class FakeBackend:
        batch_size = 250

        def __init__(self) -> None:
            self.requests: list[MappingBatchRequest] = []

        def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
            self.requests.append(request)
            return (MappingDecision("permitcode", "Building Permit", 0.75, "semantic match"),)

    backend = FakeBackend()
    monkeypatch.setattr(service, "load_validated_workbook", lambda _: model)
    monkeypatch.setattr(
        service.writeback,
        "write",
        lambda *args, **kwargs: WriteReport(1, 0, 1, 1),
    )

    report = service.MappingService(backend_factory=SimpleNamespace(create=lambda: backend)).run(
        service.MappingRequest(
            Path("input.xlsx"),
            tmp_path / "output.xlsx",
            token_map={"permitcode": "building permit"},
            use_llm=True,
        )
    )

    assert section.proposals[2].dest == ("Building Permit",)
    assert section.proposals[2].method == "abbrev"
    assert section.proposals[2].note == "mapped (100%): deterministic abbrev match"
    assert backend.requests == []
    assert report.deterministic == 1
    assert report.model_proposed == 0


def test_service_never_calls_backend_or_writes_a_formula_occupied_destination(
    monkeypatch, tmp_path
) -> None:
    row = SourceRow(
        row_idx=2,
        values=("Unknown",),
        existing=("",),
        existing_occupied=(True,),
        existing_formulas=(True,),
    )
    section = Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=None,
        header_row=1,
        rows=[row],
        dest_lists=[["Allowed"]],
    )
    model = CrosswalkWorkbook("input.xlsx", {"modules": {}}, [section])
    backend = SimpleNamespace(
        batch_size=250,
        map_batch=lambda _: pytest.fail("occupied destinations must not reach the backend"),
    )
    written_models: list[CrosswalkWorkbook] = []

    monkeypatch.setattr(service, "load_validated_workbook", lambda _: model)
    monkeypatch.setattr(
        service.writeback,
        "write",
        lambda current, *_args, **_kwargs: (
            written_models.append(current) or WriteReport(0, 0, 0, 0)
        ),
    )

    report = service.MappingService(backend_factory=SimpleNamespace(create=lambda: backend)).run(
        service.MappingRequest(Path("input.xlsx"), tmp_path / "output.xlsx", use_llm=True)
    )

    assert written_models == [model]
    assert section.proposals == {}
    assert report.model_proposed == 0
    assert report.deterministic == 0


def test_deterministic_service_does_not_propose_into_an_occupied_empty_inline_cell(
    monkeypatch, tmp_path
) -> None:
    row = SourceRow(
        row_idx=2,
        values=("Allowed",),
        existing=("",),
        existing_occupied=(True,),
    )
    section = Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=None,
        header_row=1,
        rows=[row],
        dest_lists=[["Allowed"]],
    )
    model = CrosswalkWorkbook("input.xlsx", {"modules": {}}, [section])

    monkeypatch.setattr(service, "load_validated_workbook", lambda _: model)
    monkeypatch.setattr(
        service.writeback,
        "write",
        lambda *_args, **_kwargs: WriteReport(0, 0, 0, 0),
    )

    report = service.MappingService().run(
        service.MappingRequest(Path("input.xlsx"), tmp_path / "output.xlsx")
    )

    assert section.proposals == {}
    assert report.deterministic == 0


def test_build_report_classifies_all_rows_by_effective_destinations() -> None:
    section = Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2, 3],
        notes_col=4,
        header_row=1,
        rows=[
            SourceRow(2, ("Human full",), ("Building", "Commercial")),
            SourceRow(3, ("Human partial",), ("Building", "")),
            SourceRow(4, ("Automatic",), ("", "")),
            SourceRow(5, ("Model partial",), ("", "")),
            SourceRow(6, ("Reason only",), ("", "")),
            SourceRow(7, ("Unresolved",), ("", "")),
        ],
        proposals={
            4: Proposal(("Building", "Commercial"), "exact", 1.0),
            5: Proposal(("Building", ""), "llm-parent", 0.8),
            6: Proposal(("", ""), "llm", 0.2, "no faithful candidate"),
        },
    )
    model = CrosswalkWorkbook("input.xlsx", {"modules": {}}, [section])
    summary = ResolutionSummary(
        passes=(PassReport(1, 3, 1, 2, 2),),
        fully_mapped_rows=1,
        partially_mapped_rows=1,
        unresolved_rows=1,
        stopped_early=True,
    )

    report = service.build_report(model, WriteReport(1, 1, 3, 2), summary)

    assert report.rows == 6
    assert report.premapped == 2
    assert report.deterministic == 1
    assert report.model_proposed == 1
    assert report.remaining == 2
    assert report.pass_reports == summary.passes
    assert report.fully_mapped == 2
    assert report.partially_mapped == 2
    assert report.unresolved == 2
    assert report.stopped_early is True


def test_model_run_accepts_the_legacy_positional_client() -> None:
    section = Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=None,
        header_row=1,
        rows=[SourceRow(row_idx=2, values=("Source",), existing=("",))],
        dest_lists=[["Allowed"]],
    )

    class Messages:
        def parse(self, **kwargs):
            return SimpleNamespace(
                parsed_output={
                    "mappings": [
                        {
                            "id": 0,
                            "match": "Allowed",
                            "confidence": 0.9,
                            "rationale": "exact test match",
                        }
                    ]
                }
            )

    client = SimpleNamespace(messages=Messages())

    llm.run(section, client)

    assert section.proposals[2].dest == ("Allowed",)


def test_model_run_constructs_the_legacy_backend_client_when_omitted(monkeypatch) -> None:
    section = Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=None,
        header_row=1,
        rows=[SourceRow(row_idx=2, values=("Source",), existing=("",))],
        dest_lists=[["Allowed"]],
    )
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **kwargs: SimpleNamespace(parsed_output={"mappings": [_mapping("Source")]})
        )
    )
    monkeypatch.setattr(llm.backend, "make_client", lambda: client)
    monkeypatch.setattr(llm.backend, "model_id", lambda: "legacy-model")

    llm.run(section)

    assert section.proposals[2].dest == ("Allowed",)


def test_build_report_surfaces_write_warnings() -> None:
    model = CrosswalkWorkbook(path="input.xlsx", spec={"modules": {}}, sections=[])

    report = service.build_report(
        model,
        WriteReport(
            deterministic_rows=0,
            model_rows=0,
            destination_cells=0,
            note_cells=0,
            warnings=("Style cloning disabled: ValueError: bad styles",),
        ),
    )

    assert report.warnings == ("Style cloning disabled: ValueError: bad styles",)


def _llm_section(*sources: str, candidates: list[str] | None = None) -> Section:
    return Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=None,
        header_row=1,
        rows=[
            SourceRow(row_idx=index + 2, values=(source,), existing=("",))
            for index, source in enumerate(sources)
        ],
        dest_lists=[candidates or ["Allowed", "Other"]],
    )


_ROW_IDS = {"A": 0, "B": 1, "Source": 0}


def _mapping(source: str, match: str | None = "Allowed", confidence: object = 0.9) -> dict:
    return {
        "id": _ROW_IDS.get(source, 99),
        "match": match,
        "confidence": confidence,
        "rationale": "test rationale",
    }


@pytest.mark.parametrize(
    "mappings",
    [
        [_mapping("A"), _mapping("A")],
        [_mapping("A")],
        [_mapping("A"), _mapping("Unknown")],
        [_mapping("A"), _mapping("B", "Not configured")],
        [_mapping("A"), _mapping("B", confidence=-0.1)],
        [_mapping("A"), _mapping("B", confidence=1.1)],
    ],
    ids=[
        "duplicate-source",
        "missing-source",
        "unknown-source",
        "destination-outside-candidates",
        "confidence-below-zero",
        "confidence-above-one",
    ],
)
def test_model_run_validates_the_complete_response_before_mutation(mappings: list[dict]) -> None:
    section = _llm_section("A", "B")
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **kwargs: SimpleNamespace(parsed_output={"mappings": mappings})
        )
    )

    with pytest.raises(WorkbookError, match="Invalid model proposal batch"):
        llm.run(section, client)

    assert section.proposals == {}


def test_model_run_does_not_keep_an_earlier_batch_when_a_later_batch_is_invalid(
    monkeypatch,
) -> None:
    section = _llm_section("A", "B")
    responses = iter(
        [
            {"mappings": [_mapping("A")]},
            {"mappings": [_mapping("Unknown")]},
        ]
    )
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **kwargs: SimpleNamespace(parsed_output=next(responses))
        )
    )
    monkeypatch.setattr(llm, "BATCH", 1)

    with pytest.raises(WorkbookError, match="Invalid model proposal batch"):
        llm.run(section, client)

    assert section.proposals == {}


def test_model_run_rejects_duplicate_pending_source_keys_before_request() -> None:
    section = _llm_section("Duplicate", "Duplicate")
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **kwargs: pytest.fail("ambiguous source keys must not reach the backend")
        )
    )

    with pytest.raises(WorkbookError, match="unique pending sources"):
        llm.run(section, client)


def test_model_run_rejects_candidate_and_batch_limits_before_request(monkeypatch) -> None:
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **kwargs: pytest.fail("invalid limits must not reach the backend")
        )
    )
    too_many_candidates = [f"Candidate {index}" for index in range(501)]

    with pytest.raises(WorkbookError, match="candidate limit"):
        llm.run(_llm_section("A", candidates=too_many_candidates), client)

    monkeypatch.setattr(llm, "BATCH", 41)
    with pytest.raises(WorkbookError, match="batch limit"):
        llm.run(_llm_section("A"), client)


def test_model_run_filters_whitespace_only_candidates_before_request() -> None:
    section = _llm_section("A", candidates=[" ", "Allowed", "\t"])
    seen: dict[str, object] = {}

    def parse(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(parsed_output={"mappings": [_mapping("A")]})

    llm.run(section, SimpleNamespace(messages=SimpleNamespace(parse=parse)))

    match_schema = seen["output_config"]["format"]["schema"]["properties"]["mappings"]["items"][
        "properties"
    ]["match"]
    assert match_schema["anyOf"][0]["enum"] == ["Allowed"]
    assert section.proposals[2].dest == ("Allowed",)


def test_model_run_filters_whitespace_source_components_and_skips_blank_sources() -> None:
    section = _llm_section("placeholder", "placeholder")
    section.rows[0].values = (" ", "A", "\t")
    section.rows[1].values = (" ", "\t")
    seen: dict[str, object] = {}

    def parse(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(parsed_output={"mappings": [_mapping("A")]})

    llm.run(section, SimpleNamespace(messages=SimpleNamespace(parse=parse)))

    content = seen["messages"][0]["content"]
    serialized = json.loads(content.split("Request:\n", 1)[1])
    assert [item["source"] for item in serialized["items"]] == ["A"]
    assert section.proposals[2].dest == ("Allowed",)
    assert 3 not in section.proposals


def test_model_run_with_only_blank_candidates_or_sources_never_calls_backend() -> None:
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **_: pytest.fail("blank components must not reach the provider")
        )
    )
    blank_candidates = _llm_section("A", candidates=[" ", "\t"])
    blank_sources = _llm_section("placeholder")
    blank_sources.rows[0].values = (" ", "\t")

    llm.run(blank_candidates, client)
    llm.run(blank_sources, client)

    assert blank_candidates.proposals == {}
    assert blank_sources.proposals == {}


def test_model_prompt_explains_the_request_contract() -> None:
    prompt = build_system_prompt(None)

    for term in ("id", "null", "dependency", "parent", "child", "target_column", "DEFAULT"):
        assert term in prompt
    assert "no_good_match" not in prompt
