import pytest

from conversion_agent.core.errors import BackendError, WorkbookError
from conversion_agent.mapping.backends import MappingBatchRequest, MappingDecision
from conversion_agent.mapping.match import DeterministicPart, resolve_row_parts
from conversion_agent.mapping.model import CrosswalkWorkbook, PassReport, Section, SourceRow
from conversion_agent.mapping.resolution import ResolutionEngine, _percent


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
    )


def workbook(*sections: Section) -> CrosswalkWorkbook:
    return CrosswalkWorkbook("input.xlsx", {"modules": {}}, list(sections))


class FakeBackend:
    batch_size = 250

    def __init__(self, responses: list[tuple[MappingDecision, ...]]) -> None:
        self.responses = iter(responses)
        self.requests: list[MappingBatchRequest] = []

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        self.requests.append(request)
        return next(self.responses)


class RuleBackend:
    """Answer each source with a rule; optionally fail any batch containing a poison source."""

    batch_size = 250
    model_id = "rule-model"

    def __init__(self, rule, *, poison: str | None = None, error: Exception | None = None) -> None:
        self.rule = rule
        self.poison = poison
        self.error = error
        self.requests: list[MappingBatchRequest] = []

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        self.requests.append(request)
        if self.error is not None and (self.poison is None or self.poison in request.sources):
            raise self.error
        return tuple(self.rule(source) for source in request.sources)


def allowed(source: str) -> MappingDecision:
    return MappingDecision(source, "Allowed", 0.9, f"reason for {source}")


def cascading_section(source: str = "Legacy permit") -> tuple[Section, SourceRow]:
    row = SourceRow(3, (source,), ("", ""))
    section = Section(
        tab="Permits",
        title="Permit Type Class",
        src_cols=[1],
        dst_cols=[2, 3],
        notes_col=4,
        header_row=2,
        rows=[row],
        dest_lists=[["Building", "Zoning"], ["Commercial", "Residential"]],
        cascade={"Building": ["Commercial", "Residential"], "Zoning": ["Residential"]},
    )
    return section, row


def test_deterministic_resolution_can_retain_parent_without_child() -> None:
    section, row = cascading_section()
    row.values = ("Building", "Unknown")

    assert resolve_row_parts(section, row) == (
        DeterministicPart("Building", "exact", 1.0),
        None,
    )


def test_deterministic_child_is_constrained_by_resolved_parent() -> None:
    section, row = cascading_section()
    row.values = ("Building", "Commercial")

    parts = resolve_row_parts(section, row)

    assert parts[0].value == "Building"
    assert parts[1].value == "Commercial"


def test_deterministic_resolution_exposes_a_single_destination_match() -> None:
    row = SourceRow(3, ("Building",), ("",))
    section = Section(
        tab="Permits",
        title="Permit Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=3,
        header_row=2,
        rows=[row],
        dest_lists=[["Building", "Zoning"]],
    )

    assert resolve_row_parts(section, row) == (DeterministicPart("Building", "exact", 1.0),)


def test_accepts_fifty_percent_and_explains_below_threshold() -> None:
    section = single_section("A", "B")
    backend = FakeBackend(
        [
            (
                MappingDecision("A", "Allowed", 0.50, "semantic match"),
                MappingDecision("B", "Other", 0.49999, "too ambiguous"),
            )
        ]
    )

    summary = ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Allowed",)
    assert section.proposals[2].note == "proposed (50%): semantic match"
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note == (
        "USER INPUT NEEDED — best candidate 'Other' at 49.999% is below the 50% floor: "
        "too ambiguous"
    )
    assert summary.unresolved_rows == 1


def test_whitespace_only_candidates_never_become_destinations() -> None:
    section = single_section("1", "Legacy district")
    section.dest_lists = [[" "]]
    backend = FakeBackend(
        [(MappingDecision("Legacy district", " ", 1.0, "only configured candidate"),)]
    )

    summary = ResolutionEngine(backend).resolve(workbook(section), None)

    assert backend.requests == []
    assert section.proposals[2].dest == ("",)
    assert section.proposals[2].note == "NO GOOD MATCH — no faithful candidate"
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note == "NO GOOD MATCH — no faithful candidate"
    assert summary.unresolved_rows == 2


def test_confidence_formatting_does_not_round_rejected_values_to_threshold() -> None:
    assert _percent(0.49999, 0.5) == "49.999%"
    assert _percent(0.499999, 0.5) == "49.999%"
    assert _percent(0.50, 0.5) == "50%"
    assert _percent(0.80) == "80%"


def test_parent_resolves_on_pass_one_and_child_on_pass_two() -> None:
    section, _ = cascading_section("Legacy permit")
    backend = FakeBackend(
        [
            (MappingDecision("Legacy permit", "Building", 0.8, "building permit"),),
            (MappingDecision("Legacy permit", "Commercial", 0.7, "commercial qualifier"),),
        ]
    )

    summary = ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)

    assert [report.number for report in summary.passes] == [1, 2, 3]
    assert [report.completed_rows for report in summary.passes] == [0, 1, 0]
    assert [report.deferred_rows for report in summary.passes] == [1, 0, 0]
    assert backend.requests[0].stage == "parent"
    assert backend.requests[1].stage == "child"
    assert backend.requests[1].candidates == ("Commercial", "Residential")
    assert section.proposals[3].dest == ("Building", "Commercial")
    assert section.proposals[3].method == "llm"
    assert section.proposals[3].confidence == 0.7
    assert section.proposals[3].note == "proposed (70%): commercial qualifier"


def test_accepted_parent_is_written_when_child_stays_low() -> None:
    section, _ = cascading_section("Legacy permit")
    backend = FakeBackend(
        [
            (MappingDecision("Legacy permit", "Building", 0.8, "building permit"),),
            (MappingDecision("Legacy permit", "Commercial", 0.4, "qualifier unclear"),),
        ]
    )

    ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)

    assert section.proposals[3].dest == ("Building", "")
    assert section.proposals[3].note == (
        "USER INPUT NEEDED — child: best candidate 'Commercial' at 40% is below the 50% floor: "
        "qualifier unclear (parent proposed 80%)"
    )


def test_stops_after_a_complete_pass_with_no_progress() -> None:
    section = single_section("A")
    backend = FakeBackend([(MappingDecision("A", None, 0.2, "no faithful candidate"),)])

    summary = ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)

    assert len(summary.passes) == 1
    assert summary.stopped_early is True


def test_never_exceeds_five_passes_when_each_pass_reports_progress(monkeypatch) -> None:
    engine = ResolutionEngine(FakeBackend([]), max_passes=5)
    invocations: list[int] = []

    def always_progress(_states, _model, _source_system, number: int) -> PassReport:
        invocations.append(number)
        return PassReport(number, 1, 0, 1, 0)

    monkeypatch.setattr(engine, "_run_pass", always_progress)

    summary = engine.resolve(workbook(single_section("A")), None)

    assert [report.number for report in summary.passes] == [1, 2, 3, 4, 5]
    assert invocations == [1, 2, 3, 4, 5]
    assert summary.stopped_early is False


@pytest.mark.parametrize("max_passes", [0, 6])
def test_rejects_pass_limits_outside_the_hard_cap(max_passes: int) -> None:
    with pytest.raises(ValueError, match="between 1 and 5"):
        ResolutionEngine(FakeBackend([]), max_passes=max_passes)


def test_parent_only_result_explains_unattempted_child() -> None:
    section, _ = cascading_section("Legacy permit")
    backend = FakeBackend([(MappingDecision("Legacy permit", "Building", 0.8, "building permit"),)])

    summary = ResolutionEngine(backend, max_passes=1).resolve(workbook(section), None)

    assert len(summary.passes) == 1
    assert summary.partially_mapped_rows == 1
    assert section.proposals[3].dest == ("Building", "")
    assert section.proposals[3].note == (
        "USER INPUT NEEDED — child: not asked before the pass limit (parent proposed 80%)"
    )


def test_invalid_item_is_isolated_and_the_rest_of_the_batch_is_kept() -> None:
    section = single_section("A", "B")
    backend = RuleBackend(
        lambda source: MappingDecision(
            source, "Allowed" if source == "A" else "Not configured", 0.8, "reason"
        )
    )

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Allowed",)
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note.startswith("NOT EVALUATED — ")
    assert [request.sources for request in backend.requests] == [("A", "B"), ("A",), ("B",)]


def test_groups_by_context_splits_batches_and_does_not_resend_unchanged_rows() -> None:
    section = single_section("A", "B", "C")
    backend = FakeBackend(
        [
            (
                MappingDecision("A", "Allowed", 0.9, "allowed"),
                MappingDecision("B", None, 0.2, "no match"),
            ),
            (MappingDecision("C", "Other", 0.9, "other"),),
        ]
    )
    backend.batch_size = 2

    summary = ResolutionEngine(backend).resolve(workbook(section), "Legacy")

    assert [request.sources for request in backend.requests] == [("A", "B"), ("C",)]
    assert all(request.source_system == "Legacy" for request in backend.requests)
    assert [report.backend_requests for report in summary.passes] == [2, 0]
    assert [report.resolved_cells for report in summary.passes] == [2, 0]


def test_seeds_deterministic_values_and_leaves_human_rows_untouched() -> None:
    section = single_section("Allowed", "Legacy")
    section.rows[1].existing = ("Human choice",)

    summary = ResolutionEngine(FakeBackend([])).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Allowed",)
    assert section.proposals[2].method == "exact"
    assert section.proposals[2].note == "auto (exact)"
    assert 3 not in section.proposals
    assert summary.fully_mapped_rows == 1
    assert summary.unresolved_rows == 0


@pytest.mark.parametrize(
    (
        "existing",
        "expected_stage",
        "expected_candidates",
        "expected_dependency",
        "decision_match",
        "expected_proposal",
    ),
    [
        (
            ("Building", ""),
            "child",
            ("Commercial", "Residential"),
            "Building",
            "Commercial",
            ("", "Commercial"),
        ),
        (
            ("", "Commercial"),
            "parent",
            ("Building",),
            "Commercial",
            "Building",
            ("Building", ""),
        ),
    ],
    ids=["human-parent-blank-child", "blank-parent-human-child"],
)
def test_valid_preexisting_cascade_values_are_immutable_dependencies(
    existing: tuple[str, str],
    expected_stage: str,
    expected_candidates: tuple[str, ...],
    expected_dependency: str,
    decision_match: str,
    expected_proposal: tuple[str, str],
) -> None:
    section, row = cascading_section("Legacy permit")
    row.existing = existing
    backend = FakeBackend(
        [(MappingDecision("Legacy permit", decision_match, 0.8, "dependency-aware match"),)]
    )

    summary = ResolutionEngine(backend).resolve(workbook(section), None)

    assert [request.stage for request in backend.requests] == [expected_stage]
    assert backend.requests[0].candidates == expected_candidates
    assert backend.requests[0].dependencies == {"Legacy permit": expected_dependency}
    assert section.proposals[row.row_idx].dest == expected_proposal
    assert section.proposals[row.row_idx].note == "proposed (80%): dependency-aware match"
    assert summary.fully_mapped_rows == 1
    assert [report.resolved_cells for report in summary.passes] == [1, 0]


def test_exact_preexisting_value_with_trailing_space_is_an_immutable_dependency() -> None:
    section, row = cascading_section("Legacy permit")
    section.dest_lists[0] = ["Parent ", "Other"]
    section.cascade = {"Parent ": ["Commercial"], "Other": ["Residential"]}
    row.existing = ("Parent ", "")
    row.existing_occupied = (True, False)
    backend = FakeBackend([(MappingDecision("Legacy permit", "Commercial", 0.8, "exact parent"),)])

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert backend.requests[0].stage == "child"
    assert backend.requests[0].dependencies == {"Legacy permit": "Parent "}
    assert section.proposals[row.row_idx].dest == ("", "Commercial")


def test_leading_space_never_matches_a_trailing_space_candidate() -> None:
    section, row = cascading_section("Legacy permit")
    section.dest_lists[0] = ["Parent "]
    section.cascade = {"Parent ": ["Commercial"]}
    row.existing = (" Parent ", "")
    row.existing_occupied = (True, False)
    backend = FakeBackend([])

    summary = ResolutionEngine(backend).resolve(workbook(section), None)

    assert backend.requests == []
    assert section.proposals == {}
    assert summary.fully_mapped_rows == 0


@pytest.mark.parametrize(
    ("existing", "is_formula"),
    [("   ", False), ("", True), ("", False)],
    ids=["whitespace", "uncached-formula", "empty-inline-string"],
)
def test_physically_occupied_invalid_parent_blocks_resolution(
    existing: str, is_formula: bool
) -> None:
    section, row = cascading_section("Legacy permit")
    row.existing = (existing, "")
    row.existing_occupied = (True, False)
    row.existing_formulas = (is_formula, False)
    backend = FakeBackend([])

    summary = ResolutionEngine(backend).resolve(workbook(section), None)

    assert backend.requests == []
    assert section.proposals == {}
    assert summary.fully_mapped_rows == 0


def test_token_map_is_copied_and_seeds_deterministic_values_without_backend_request() -> None:
    section = single_section("permitcode")
    section.dest_lists = [["Building Permit"]]
    backend = FakeBackend([])
    token_map = {"permitcode": "building permit"}
    engine = ResolutionEngine(backend, token_map=token_map)
    token_map["permitcode"] = "other"

    engine.resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Building Permit",)
    assert section.proposals[2].method == "abbrev"
    assert section.proposals[2].note == "auto (abbrev)"
    assert backend.requests == []


def test_bounds_model_rationale_to_180_characters() -> None:
    section = single_section("A")
    backend = FakeBackend([(MappingDecision("A", "Allowed", 0.9, "x" * 200),)])

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert section.proposals[2].note == f"proposed (90%): {'x' * 180}"


def test_deterministic_parent_makes_child_eligible_on_first_model_pass() -> None:
    section, row = cascading_section()
    row.values = ("Building", "Unknown")
    backend = FakeBackend(
        [(MappingDecision("Building | Unknown", "Commercial", 0.7, "qualifier"),)]
    )

    summary = ResolutionEngine(backend).resolve(workbook(section), None)

    assert [request.stage for request in backend.requests] == ["child"]
    assert backend.requests[0].dependencies == {"Building | Unknown": "Building"}
    assert [report.resolved_cells for report in summary.passes] == [1, 0]
    assert section.proposals[3].dest == ("Building", "Commercial")
    assert section.proposals[3].method == "llm"


@pytest.mark.parametrize(
    "cascade",
    [
        {"Zoning": ["Residential"]},
        {"Building": []},
    ],
    ids=["missing-parent-key", "empty-parent-pool"],
)
def test_deterministic_child_requires_exact_configured_cascade_pool(
    cascade: dict[str, list[str]],
) -> None:
    section, row = cascading_section()
    section.cascade = cascade
    row.values = ("Building", "Commercial")

    assert resolve_row_parts(section, row) == (
        DeterministicPart("Building", "exact", 1.0),
        None,
    )


@pytest.mark.parametrize(
    "cascade",
    [
        {"Zoning": ["Residential"]},
        {"Building": []},
    ],
    ids=["missing-parent-key", "empty-parent-pool"],
)
def test_model_retains_parent_without_requesting_an_unconfigured_child_pool(
    cascade: dict[str, list[str]],
) -> None:
    section, _ = cascading_section("Legacy permit")
    section.cascade = cascade
    backend = FakeBackend([(MappingDecision("Legacy permit", "Building", 0.8, "building permit"),)])

    summary = ResolutionEngine(backend).resolve(workbook(section), None)

    assert [request.stage for request in backend.requests] == ["parent"]
    assert [report.resolved_cells for report in summary.passes] == [1, 0]
    assert section.proposals[3].dest == ("Building", "")
    assert section.proposals[3].note == (
        "NO GOOD MATCH — child: no configured child candidates for parent Building "
        "(parent proposed 80%)"
    )


@pytest.mark.parametrize(
    ("match", "confidence"),
    [("Allowed", 0.8), (None, 0.2)],
    ids=["mapped", "unmapped"],
)
def test_resolver_never_finalizes_a_note_without_a_reason(
    match: str | None, confidence: float
) -> None:
    section = single_section("A")
    backend = FakeBackend([(MappingDecision("A", match, confidence, "   "),)])

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("",)
    assert "rationale must be nonblank text" in section.proposals[2].note


def test_resolver_notes_keep_reason_after_more_than_180_leading_spaces() -> None:
    section = single_section("A", "B")
    rationale = f"{' ' * 181}actual reason"
    backend = FakeBackend(
        [
            (
                MappingDecision("A", "Allowed", 0.8, rationale),
                MappingDecision("B", None, 0.2, rationale),
            )
        ]
    )

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert section.proposals[2].note == "proposed (80%): actual reason"
    assert section.proposals[3].note == "NO GOOD MATCH — actual reason"


def test_identical_sources_are_sent_once_and_share_one_decision() -> None:
    section = single_section("pass", "fail", "pass")
    backend = RuleBackend(allowed)

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert [request.sources for request in backend.requests] == [("fail", "pass")]
    assert section.proposals[2].dest == section.proposals[4].dest == ("Allowed",)
    assert section.proposals[2].note == section.proposals[4].note


def test_rejected_response_for_one_row_does_not_abort_the_run() -> None:
    section = single_section("A", "B", "C", "D")
    backend = RuleBackend(
        allowed, poison="B", error=WorkbookError("Invalid model proposal batch: boom")
    )

    summary = ResolutionEngine(backend).resolve(workbook(section), None)

    assert [section.proposals[row].dest for row in (2, 4, 5)] == [("Allowed",)] * 3
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note.startswith("NOT EVALUATED — ")
    assert summary.failed_decisions == 1


def test_repeated_backend_errors_halt_model_calls_but_still_finalize_rows() -> None:
    sections = [single_section(f"S{index}") for index in range(6)]
    for index, section in enumerate(sections):
        section.title = f"Type {index}"
    backend = RuleBackend(allowed, error=BackendError("Codex mapping process failed."))

    summary = ResolutionEngine(backend).resolve(workbook(*sections), None)

    assert len(backend.requests) == 3
    assert summary.halted == "Codex mapping process failed."
    assert all(section.proposals[2].note.startswith("NOT EVALUATED — ") for section in sections)


def test_batches_are_capped_and_ordered_independently_of_the_backend() -> None:
    sources = [f"source {index:03d}" for index in reversed(range(95))]
    section = single_section(*sources)
    backend = RuleBackend(allowed)

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert [len(request.sources) for request in backend.requests] == [40, 40, 15]
    sent = [source for request in backend.requests for source in request.sources]
    assert sent == sorted(sources)


def test_request_carries_column_headers_for_the_stage_being_mapped() -> None:
    section, row = cascading_section()
    row.values = ("xq7", "Legacy permit")
    section.src_cols = [1, 2]
    section.dst_cols = [3, 4]
    section.src_headers = ["Permit Type", "Permit Sub Type"]
    section.dst_headers = ["Permit Type", "Work Class"]
    backend = RuleBackend(
        lambda source: MappingDecision(source, "Building", 0.9, "parent")
        if len(backend.requests) == 1
        else MappingDecision(source, "Commercial", 0.9, "child")
    )

    ResolutionEngine(backend).resolve(workbook(section), None)

    parent, child = backend.requests
    assert parent.source_headers == child.source_headers == ("Permit Type", "Permit Sub Type")
    assert parent.source_values == (("xq7", "Legacy permit"),)
    assert (parent.target_header, child.target_header) == ("Permit Type", "Work Class")


def test_confidence_floor_can_be_raised_and_explains_what_fell_below_it() -> None:
    section = single_section("A", "B")
    backend = RuleBackend(
        lambda source: MappingDecision(source, "Allowed", 0.95 if source == "A" else 0.72, "why")
    )

    ResolutionEngine(backend, min_confidence=0.8).resolve(workbook(section), None)

    assert section.proposals[2].dest == ("Allowed",)
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note == (
        "USER INPUT NEEDED — best candidate 'Allowed' at 72% is below the 80% floor: why"
    )


@pytest.mark.parametrize("floor", [0.0, -0.1, 1.01])
def test_rejects_a_confidence_floor_outside_zero_to_one(floor: float) -> None:
    with pytest.raises(ValueError, match="min_confidence"):
        ResolutionEngine(FakeBackend([]), min_confidence=floor)


def test_backend_flag_names_why_a_row_was_left_blank() -> None:
    section = single_section("A")
    backend = RuleBackend(
        lambda source: MappingDecision(
            source, None, 0.6, "configured as Flat and Percent", "USER INPUT NEEDED"
        )
    )

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert section.proposals[2].note == "USER INPUT NEEDED — configured as Flat and Percent"


def test_unmapped_parent_names_the_part_that_blocks_the_row() -> None:
    section, _ = cascading_section("Legacy permit")
    backend = FakeBackend([(MappingDecision("Legacy permit", None, 0.2, "nothing similar"),)])

    ResolutionEngine(backend).resolve(workbook(section), None)

    assert section.proposals[3].dest == ("", "")
    assert section.proposals[3].note == "NO GOOD MATCH — parent: nothing similar"
