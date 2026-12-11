"""Dependency-aware deterministic and structured-model mapping resolution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from ..core.errors import BackendError, WorkbookError
from .backends import (
    MAX_CANDIDATES,
    MappingBatchRequest,
    MappingDecision,
    StructuredMappingBackend,
    Unanswered,
    decisions_payload,
    prompt_fingerprint,
    validate_batch_result,
)
from .ledger import DecisionKey, context_fingerprint, related_fingerprint
from .links import SectionLink, find_links
from .match import DeterministicPart, _child_candidates, _nonblank_candidates, resolve_row_parts
from .model import (
    CrosswalkWorkbook,
    PassReport,
    Proposal,
    ResolutionSummary,
    Section,
    SourceRow,
)

if TYPE_CHECKING:
    from .ledger import DecisionLedger

MIN_CONFIDENCE = 0.50
NO_GOOD_MATCH = "NO GOOD MATCH"  # nothing configured fits
USER_INPUT_NEEDED = "USER INPUT NEEDED"  # a candidate exists but a person must choose
NOT_EVALUATED = "NOT EVALUATED"  # the backend gave no usable answer; re-run to retry
MAX_FLAG_LENGTH = 60
MAX_RATIONALE_LENGTH = 180
# One batch size for every backend, so which rows are judged together does not
# depend on the provider that happens to be configured.
ENGINE_BATCH_SIZE = 40
MAX_CONSECUTIVE_BACKEND_ERRORS = 3
# A single poisoned row in a full batch is rejected at most ~7 times in a row
# while the batch is halved down to it; more than that is a systemic failure.
MAX_CONSECUTIVE_REJECTIONS = 10
_Stage = Literal["single", "parent", "child"]
_UniqueKey = tuple[str, str | None]  # (joined source text, dependency)
# The next thing to ask about a row: stage, candidates, destination index, dependency.
_Question = tuple[_Stage, tuple[str, ...], int, str | None]
_Related = dict[str, str | None]  # related destination header -> decided value


class _Unevaluated(MappingDecision):
    """A placeholder for a row the backend could not answer; never persisted."""


@dataclass
class _RowState:
    section: Section
    row: SourceRow
    accepted: list[DeterministicPart | MappingDecision | _ExistingPart | None]
    decisions: list[MappingDecision | None]
    attempted: list[bool]
    preexisting: tuple[bool, ...]
    last_child_parent: str | None = None


@dataclass(frozen=True)
class _ExistingPart:
    """A valid human destination retained as an immutable dependency."""

    value: str
    confidence: float = 1.0


def _accepted_value(
    part: DeterministicPart | MappingDecision | _ExistingPart | None,
) -> str | None:
    if isinstance(part, DeterministicPart):
        return part.value
    if isinstance(part, MappingDecision):
        return part.match
    if isinstance(part, _ExistingPart):
        return part.value
    return None


def _parent_candidates_for_child(section: Section, child: str) -> list[str]:
    """Restrict a blank parent to values compatible with an immutable child."""
    parents = _nonblank_candidates(section.dest_lists[0])
    if not section.cascade:
        return parents
    return [parent for parent in parents if child in _child_candidates(section, parent)]


def _percent(value: float, floor: float | None = None) -> str:
    """Render useful precision without making a below-floor score appear accepted."""
    rendered = f"{value * 100:.3f}"
    if floor is not None and value < floor and float(rendered) >= floor * 100:
        rendered = f"{floor * 100 - 0.001:.3f}"
    return f"{rendered.rstrip('0').rstrip('.')}%"


def _source(row: SourceRow) -> str:
    return " | ".join(value for value in row.values if value)


def _validated_decisions(
    result: tuple[MappingDecision, ...], request: MappingBatchRequest
) -> tuple[MappingDecision, ...]:
    return validate_batch_result(decisions_payload(result, request), request=request)


class ResolutionEngine:
    def __init__(
        self,
        backend: StructuredMappingBackend,
        *,
        max_passes: int = 5,
        token_map: Mapping[str, str] | None = None,
        ledger: DecisionLedger | None = None,
        min_confidence: float = MIN_CONFIDENCE,
    ) -> None:
        if not 1 <= max_passes <= 5:
            raise ValueError("max_passes must be between 1 and 5")
        if not 0 < min_confidence <= 1:
            raise ValueError("min_confidence must be above 0 and at most 1")
        self.min_confidence = min_confidence
        self.backend = backend
        self.max_passes = max_passes
        self.token_map = dict(token_map or {})
        self.batch_size = max(1, min(ENGINE_BATCH_SIZE, int(backend.batch_size)))
        self._backend_errors = 0
        self._rejections = 0
        self._halted: str | None = None
        self._failed = 0
        # A backend that is itself the durable record of its answers (an answers
        # file) must not be shadowed by older copies of those answers.
        self.ledger = None if getattr(backend, "is_decision_store", False) else ledger
        self._ledger_hits = 0
        self._live = 0
        self._prompt = ""
        self._links: dict[str, SectionLink] = {}
        self._related_rows: dict[str, dict[tuple[str, ...], SourceRow]] = {}
        self._states: dict[tuple[str, int], _RowState] = {}
        self._model_label = str(getattr(backend, "model_id", None) or type(backend).__name__)

    def resolve(
        self,
        model: CrosswalkWorkbook,
        source_system: str | None,
        *,
        reference: CrosswalkWorkbook | None = None,
    ) -> ResolutionSummary:
        """Map ``model``; ``reference`` is the whole workbook when ``model`` is a selection."""
        states = self._seed_states(model, self.token_map)
        reports: list[PassReport] = []
        self._prompt = prompt_fingerprint(source_system)
        self._links = find_links(model.sections, (reference or model).sections)
        self._related_rows = {}
        self._states = {(state.section.key, state.row.row_idx): state for state in states}

        for number in range(1, self.max_passes + 1):
            report = self._run_pass(states, model, source_system, number)
            reports.append(report)
            # A pass that only waited on related rows has still unblocked the next one.
            if report.resolved_cells == 0 and report.held_rows == 0:
                break

        self._finalize(states)
        fully_mapped = sum(all(part is not None for part in state.accepted) for state in states)
        partially_mapped = sum(
            any(part is not None for part in state.accepted)
            and any(part is None for part in state.accepted)
            for state in states
        )
        unresolved = sum(all(part is None for part in state.accepted) for state in states)
        return ResolutionSummary(
            tuple(reports),
            fully_mapped,
            partially_mapped,
            unresolved,
            len(reports) < self.max_passes,
            failed_decisions=self._failed,
            halted=self._halted,
            ledger_hits=self._ledger_hits,
            live_decisions=self._live,
            links=tuple((key, link.related.key) for key, link in self._links.items()),
        )

    @staticmethod
    def _question(state: _RowState, before: tuple) -> _Question | None:
        """What to ask next about a row, or None when nothing more will be asked."""
        section = state.section
        if len(before) == 1:
            if before[0] is None and not state.attempted[0]:
                candidates = tuple(_nonblank_candidates(section.dest_lists[0]))
                if candidates:
                    return "single", candidates, 0, None
            return None
        parent = _accepted_value(before[0])
        if parent is None:
            if before[0] is None and not state.attempted[0]:
                candidates = tuple(_nonblank_candidates(section.dest_lists[0]))
                child = _accepted_value(before[1])
                if child is not None:
                    candidates = tuple(_parent_candidates_for_child(section, child))
                if candidates:
                    return "parent", candidates, 0, child
            return None
        if before[1] is not None or state.last_child_parent == parent:
            return None
        candidates = tuple(_child_candidates(section, parent))
        return ("child", candidates, 1, parent) if candidates else None

    def _related(
        self,
        link: SectionLink,
        state: _RowState,
        snapshot: dict[int, tuple],
        questions: dict[int, _Question],
    ) -> tuple[bool, _Related] | None:
        """The related section's decision for this row's legacy record, and whether it is open."""
        section = link.related
        rows = self._related_rows.get(section.key)
        if rows is None:
            rows = {}
            for candidate in section.rows:
                rows.setdefault(tuple(candidate.values), candidate)
            self._related_rows[section.key] = rows
        row = rows.get(tuple(state.row.values[: link.width]))
        if row is None:
            return None
        other = self._states.get((section.key, row.row_idx))
        proposal = section.proposals.get(row.row_idx)
        values: _Related = {}
        for index in range(len(section.dst_cols)):
            value: str | None = None
            if other is not None:
                value = _accepted_value(snapshot[id(other)][index])
            elif row.destination_is_occupied(index):
                value = row.existing[index] if index < len(row.existing) else None
            elif proposal is not None and index < len(proposal.dest):
                value = proposal.dest[index]
            header = section.dst_headers[index] if index < len(section.dst_headers) else ""
            if not header or header in values:
                header = f"{header or 'column'} {index + 1}"
            values[header] = value or None
        return other is not None and id(other) in questions, values

    def _run_pass(
        self,
        states: list[_RowState],
        model: CrosswalkWorkbook,
        source_system: str | None,
        number: int,
    ) -> PassReport:
        snapshot = {id(state): tuple(state.accepted) for state in states}
        # Decided for every row before any section is asked, so what a row waits
        # for or is told does not depend on the order sections are processed in.
        questions: dict[int, _Question] = {}
        for state in states:
            question = self._question(state, snapshot[id(state)])
            if question is not None:
                questions[id(state)] = question
        resolved_cells = 0
        requests = 0
        held = 0
        for section in model.sections:
            link = self._links.get(section.key)
            related_for: dict[_UniqueKey, _Related] = {}
            # Rows are grouped by request context, then by identical
            # (source, dependency): one decision serves every such row.
            groups: dict[
                tuple[_Stage, tuple[str, ...], bool],
                dict[_UniqueKey, list[tuple[_RowState, int]]],
            ] = {}

            def pend(
                stage: _Stage,
                candidates: tuple[str, ...],
                state: _RowState,
                part_index: int,
                dependency: str | None,
            ) -> None:
                group = groups.setdefault((stage, candidates, dependency is not None), {})
                group.setdefault((_source(state.row), dependency), []).append((state, part_index))

            for state in states:
                if state.section is not section or id(state) not in questions:
                    continue
                stage, candidates, part_index, dependency = questions[id(state)]
                related = self._related(link, state, snapshot, questions) if link else None
                if related is not None:
                    still_open, values = related
                    # On the last allowed pass a row is asked with what is known
                    # rather than left unasked.
                    if still_open and number < self.max_passes:
                        held += 1
                        continue
                    related_for.setdefault((_source(state.row), dependency), values)
                pend(stage, candidates, state, part_index, dependency)

            for (stage, candidates, _), unique in groups.items():

                def settle(key: _UniqueKey, decision: MappingDecision) -> int:
                    accepted = 0
                    for state, part_index in unique[key]:
                        state.decisions[part_index] = decision
                        state.attempted[part_index] = True
                        if stage == "child":
                            state.last_child_parent = key[1]
                        if (
                            decision.match is not None
                            and decision.confidence >= self.min_confidence
                        ):
                            state.accepted[part_index] = decision
                            accepted += 1
                    return accepted

                ordered = sorted(unique, key=lambda key: (key[0].casefold(), key[0], key[1] or ""))
                context = self._context(section, stage, candidates)
                related_section = link.related.key if link else None
                contexts = {
                    key: related_fingerprint(context, related_section, related_for.get(key))
                    for key in ordered
                }
                pending: list[_UniqueKey] = []
                for key in ordered:
                    known = (
                        self.ledger.lookup(DecisionKey(section.key, stage, *key, contexts[key]))
                        if self.ledger is not None
                        else None
                    )
                    if known is None:
                        pending.append(key)
                    else:
                        self._ledger_hits += 1
                        resolved_cells += settle(key, known)

                for batch in self._batches(pending):
                    request = self._request(
                        section, stage, candidates, batch, unique, source_system
                    )
                    carried = {key[0]: related_for[key] for key in batch if key in related_for}
                    if carried:
                        request = replace(request, related=carried, related_section=related_section)
                    decisions, calls = self._ask(request)
                    requests += calls
                    for key, decision in zip(batch, decisions):
                        if isinstance(decision, _Unevaluated):
                            self._failed += 1
                        else:
                            self._live += 1
                            if self.ledger is not None:
                                self.ledger.record(
                                    DecisionKey(section.key, stage, *key, contexts[key]),
                                    decision,
                                    model=self._model_label,
                                )
                        resolved_cells += settle(key, decision)

        completed = sum(
            not all(part is not None for part in snapshot[id(state)])
            and all(part is not None for part in state.accepted)
            for state in states
        )
        deferred = sum(any(part is None for part in state.accepted) for state in states)
        return PassReport(number, resolved_cells, completed, deferred, requests, held)

    def _context(self, section: Section, stage: _Stage, candidates: tuple[str, ...]) -> str:
        target_index = 1 if stage == "child" else 0
        return context_fingerprint(
            self._prompt,
            candidates,
            section.src_headers,
            section.dst_headers[target_index] if target_index < len(section.dst_headers) else None,
        )

    def _batches(self, ordered: list[_UniqueKey]) -> list[list[_UniqueKey]]:
        """Split into bounded batches whose source texts are unique within a batch."""
        batches: list[list[_UniqueKey]] = []
        current: list[_UniqueKey] = []
        seen: set[str] = set()
        for key in ordered:
            if len(current) >= self.batch_size or key[0] in seen:
                batches.append(current)
                current, seen = [], set()
            current.append(key)
            seen.add(key[0])
        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _request(
        section: Section,
        stage: _Stage,
        candidates: tuple[str, ...],
        batch: list[_UniqueKey],
        unique: dict[_UniqueKey, list[tuple[_RowState, int]]],
        source_system: str | None,
    ) -> MappingBatchRequest:
        headers = (
            tuple(section.src_headers) if len(section.src_headers) == len(section.src_cols) else ()
        )
        target_index = 1 if stage == "child" else 0
        return MappingBatchRequest(
            section_key=section.key,
            stage=stage,
            sources=tuple(source for source, _ in batch),
            candidates=candidates,
            source_system=source_system,
            dependencies={
                source: dependency for source, dependency in batch if dependency is not None
            },
            source_values=tuple(unique[key][0][0].row.values for key in batch) if headers else (),
            source_headers=headers,
            target_header=(
                section.dst_headers[target_index]
                if target_index < len(section.dst_headers)
                else None
            ),
        )

    @staticmethod
    def _subset(request: MappingBatchRequest, start: int, stop: int | None) -> MappingBatchRequest:
        return ResolutionEngine._restricted(
            request, request.sources[start:stop], request.source_values[start:stop]
        )

    @staticmethod
    def _restricted(
        request: MappingBatchRequest,
        sources: tuple[str, ...],
        source_values: tuple[tuple[str, ...], ...],
    ) -> MappingBatchRequest:
        """The same request for some of its sources, with their per-source context."""
        return replace(
            request,
            sources=sources,
            dependencies={
                source: request.dependencies[source]
                for source in sources
                if source in request.dependencies
            },
            source_values=source_values,
            related={
                source: request.related[source] for source in sources if source in request.related
            },
        )

    @staticmethod
    def _unevaluated(request: MappingBatchRequest, reason: str) -> tuple[MappingDecision, ...]:
        rationale = " ".join(reason.split())
        return tuple(_Unevaluated(source, None, 0.0, rationale) for source in request.sources)

    def _accept(
        self, result: tuple[MappingDecision, ...], request: MappingBatchRequest
    ) -> tuple[MappingDecision, ...]:
        """Validate a backend result, keeping reason codes and per-item deferrals."""
        result = tuple(result)
        if not any(isinstance(decision, Unanswered) for decision in result):
            flags = {decision.source: decision.flag for decision in result}
            return tuple(
                self._flagged(decision, flags.get(decision.source))
                for decision in _validated_decisions(result, request)
            )
        if tuple(decision.source for decision in result) != request.sources:
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: deferred answers "
                "must cover the pending rows in order"
            )
        answered = [
            index for index, decision in enumerate(result) if not isinstance(decision, Unanswered)
        ]
        validated: dict[str, MappingDecision] = {}
        if answered:
            sources = tuple(request.sources[index] for index in answered)
            subset = self._restricted(
                request,
                sources,
                tuple(
                    request.source_values[index]
                    for index in answered
                    if index < len(request.source_values)
                ),
            )
            kept = tuple(result[index] for index in answered)
            for original, decision in zip(kept, _validated_decisions(kept, subset)):
                validated[decision.source] = self._flagged(decision, original.flag)
        return tuple(
            validated.get(decision.source)
            or _Unevaluated(decision.source, None, 0.0, " ".join(decision.rationale.split()))
            for decision in result
        )

    @staticmethod
    def _flagged(decision: MappingDecision, flag: str | None) -> MappingDecision:
        cleaned = " ".join(flag.split())[:MAX_FLAG_LENGTH] if isinstance(flag, str) else ""
        return replace(decision, flag=cleaned or None)

    def _ask(self, request: MappingBatchRequest) -> tuple[tuple[MappingDecision, ...], int]:
        """Answer one request, isolating failures to the rows that cause them.

        Returns the decisions aligned to ``request.sources`` and the number of
        backend calls spent. Never raises for a backend or response failure.
        """
        if self._halted is not None:
            return self._unevaluated(request, f"model backend stopped: {self._halted}"), 0
        if len(request.candidates) > MAX_CANDIDATES:
            reason = f"section exceeds the model candidate limit of {MAX_CANDIDATES}"
            return self._unevaluated(request, reason), 0
        try:
            decisions = self._accept(self.backend.map_batch(request), request)
        except BackendError as exc:
            self._backend_errors += 1
            if self._backend_errors >= MAX_CONSECUTIVE_BACKEND_ERRORS:
                self._halted = str(exc)
            return self._unevaluated(request, str(exc)), 1
        except WorkbookError as exc:
            self._rejections += 1
            if self._rejections >= MAX_CONSECUTIVE_REJECTIONS:
                self._halted = str(exc)
            if len(request.sources) == 1 or self._halted is not None:
                return self._unevaluated(request, str(exc)), 1
            middle = len(request.sources) // 2
            left, left_calls = self._ask(self._subset(request, 0, middle))
            right, right_calls = self._ask(self._subset(request, middle, None))
            return left + right, left_calls + right_calls + 1
        if not all(isinstance(decision, _Unevaluated) for decision in decisions):
            self._backend_errors = 0
            self._rejections = 0
        return decisions, 1

    @staticmethod
    def _seed_states(
        model: CrosswalkWorkbook, token_map: dict[str, str] | None = None
    ) -> list[_RowState]:
        states: list[_RowState] = []
        for section in model.sections:
            for row in section.rows:
                destination_count = len(section.dst_cols)
                existing_values = tuple(
                    row.existing[index] if index < len(row.existing) else ""
                    for index in range(destination_count)
                )
                preexisting = tuple(
                    row.destination_is_occupied(index) for index in range(destination_count)
                )
                if all(preexisting) or row.row_idx in section.proposals:
                    continue
                accepted: list[DeterministicPart | MappingDecision | _ExistingPart | None] = [
                    None
                ] * destination_count
                valid_existing = True
                for index, value in enumerate(existing_values):
                    if not preexisting[index]:
                        continue
                    if row.destination_is_formula(index) or not value:
                        valid_existing = False
                        break
                    candidates = (
                        _nonblank_candidates(section.dest_lists[index])
                        if index < len(section.dest_lists)
                        else []
                    )
                    if value not in candidates:
                        valid_existing = False
                        break
                    accepted[index] = _ExistingPart(value)
                if (
                    valid_existing
                    and destination_count == 2
                    and existing_values[0]
                    and existing_values[1]
                    and existing_values[1] not in _child_candidates(section, existing_values[0])
                ):
                    valid_existing = False
                if not valid_existing:
                    continue

                deterministic = list(resolve_row_parts(section, row, token_map))
                for index, part in enumerate(deterministic):
                    if accepted[index] is not None or part is None:
                        continue
                    if destination_count == 2:
                        parent = existing_values[0] or _accepted_value(deterministic[0])
                        child = existing_values[1] or _accepted_value(deterministic[1])
                        if parent and child and child not in _child_candidates(section, parent):
                            continue
                    accepted[index] = part
                states.append(
                    _RowState(
                        section,
                        row,
                        accepted,
                        [None] * destination_count,
                        [False] * destination_count,
                        preexisting,
                    )
                )
        return states

    def _blank(self, decision: MappingDecision | None) -> tuple[str, str]:
        """Name why a destination was left empty: a reason code and its explanation."""
        if decision is None:
            return NO_GOOD_MATCH, "no faithful candidate"
        rationale = decision.rationale[:MAX_RATIONALE_LENGTH]
        if isinstance(decision, _Unevaluated):
            return NOT_EVALUATED, rationale
        if decision.match is None:
            return decision.flag or NO_GOOD_MATCH, rationale
        return (
            decision.flag or USER_INPUT_NEEDED,
            f"best candidate {decision.match!r} at "
            f"{_percent(decision.confidence, self.min_confidence)} is below the "
            f"{_percent(self.min_confidence)} floor: {rationale}",
        )

    def _finalize(self, states: list[_RowState]) -> None:
        for state in states:
            destinations = tuple(
                "" if state.preexisting[index] else (_accepted_value(part) or "")
                for index, part in enumerate(state.accepted)
            )
            model_decisions = [decision for decision in state.decisions if decision is not None]
            deterministic = [part for part in state.accepted if isinstance(part, DeterministicPart)]
            if model_decisions:
                method = "llm"
            else:
                methods = [part.method for part in deterministic]
                method = methods[0] if len(set(methods)) == 1 else "+".join(methods)

            two_part = len(state.accepted) == 2
            if all(state.accepted):
                confidence = min(part.confidence for part in state.accepted if part)
                if model_decisions:
                    explanation = min(model_decisions, key=lambda item: item.confidence)
                    rationale = explanation.rationale[:MAX_RATIONALE_LENGTH]
                    note = f"proposed ({_percent(confidence)}): {rationale}"
                else:
                    note = f"auto ({method})"
            elif two_part and state.accepted[0] is not None:
                parent = state.accepted[0]
                child_decision = state.decisions[1]
                if child_decision is None:
                    child_confidence = state.decisions[0].confidence if state.decisions[0] else 1.0
                    parent_value = _accepted_value(parent)
                    if parent_value and not _child_candidates(state.section, parent_value):
                        flag = NO_GOOD_MATCH
                        reason = f"no configured child candidates for parent {parent_value}"
                    else:
                        flag, reason = USER_INPUT_NEEDED, "not asked before the pass limit"
                else:
                    child_confidence = child_decision.confidence
                    flag, reason = self._blank(child_decision)
                confidence = min(parent.confidence, child_confidence)
                suffix = ""
                if state.preexisting[0]:
                    confidence = child_confidence
                elif isinstance(parent, MappingDecision):
                    suffix = f" (parent proposed {_percent(parent.confidence)})"
                note = f"{flag} — child: {reason}{suffix}"
            else:
                blocking = state.decisions[0] if two_part else None
                decision = blocking or next(
                    (item for item in state.decisions if item is not None), None
                )
                confidence = decision.confidence if decision is not None else 0.0
                flag, reason = self._blank(decision)
                note = f"{flag} — {'parent: ' if two_part else ''}{reason}"
            state.section.proposals[state.row.row_idx] = Proposal(
                dest=destinations, method=method, confidence=confidence, note=note
            )
