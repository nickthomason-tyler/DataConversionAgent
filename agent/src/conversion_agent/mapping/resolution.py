"""Dependency-aware deterministic and structured-model mapping resolution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from .backends import (
    MappingBatchRequest,
    MappingDecision,
    StructuredMappingBackend,
    validate_batch_result,
)
from .match import DeterministicPart, _child_candidates, _nonblank_candidates, resolve_row_parts
from .model import (
    CrosswalkWorkbook,
    PassReport,
    Proposal,
    ResolutionSummary,
    Section,
    SourceRow,
)

MIN_CONFIDENCE = 0.50
MAX_RATIONALE_LENGTH = 180
_Stage = Literal["single", "parent", "child"]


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


def _format_confidence(confidence: float) -> str:
    """Render useful precision without making a rejected score appear accepted."""
    rendered = f"{confidence * 100:.3f}"
    if confidence < MIN_CONFIDENCE and float(rendered) >= MIN_CONFIDENCE * 100:
        rendered = "49.999"
    return f"{rendered.rstrip('0').rstrip('.')}%"


def _source(row: SourceRow) -> str:
    return " | ".join(value for value in row.values if value)


def _validated_decisions(
    result: tuple[MappingDecision, ...], request: MappingBatchRequest
) -> tuple[MappingDecision, ...]:
    payload = {
        "mappings": [
            {
                "source": decision.source,
                "match": decision.match,
                "confidence": decision.confidence,
                "rationale": decision.rationale,
            }
            for decision in result
        ]
    }
    return validate_batch_result(payload, request=request)


class ResolutionEngine:
    def __init__(
        self,
        backend: StructuredMappingBackend,
        *,
        max_passes: int = 5,
        token_map: Mapping[str, str] | None = None,
    ) -> None:
        if not 1 <= max_passes <= 5:
            raise ValueError("max_passes must be between 1 and 5")
        self.backend = backend
        self.max_passes = max_passes
        self.token_map = dict(token_map or {})

    def resolve(self, model: CrosswalkWorkbook, source_system: str | None) -> ResolutionSummary:
        states = self._seed_states(model, self.token_map)
        reports: list[PassReport] = []

        for number in range(1, self.max_passes + 1):
            report = self._run_pass(states, model, source_system, number)
            reports.append(report)
            if report.resolved_cells == 0:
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
        )

    def _run_pass(
        self,
        states: list[_RowState],
        model: CrosswalkWorkbook,
        source_system: str | None,
        number: int,
    ) -> PassReport:
        snapshot = {id(state): tuple(state.accepted) for state in states}
        resolved_cells = 0
        requests = 0
        for section in model.sections:
            groups: dict[
                tuple[_Stage, tuple[str, ...]],
                list[tuple[_RowState, int, str | None]],
            ] = {}
            for state in states:
                if state.section is not section:
                    continue
                before = snapshot[id(state)]
                if len(before) == 1:
                    if before[0] is None and not state.attempted[0]:
                        candidates = tuple(_nonblank_candidates(section.dest_lists[0]))
                        if not candidates:
                            continue
                        key: tuple[_Stage, tuple[str, ...]] = (
                            "single",
                            candidates,
                        )
                        groups.setdefault(key, []).append((state, 0, None))
                    continue
                parent = _accepted_value(before[0])
                if parent is None:
                    if before[0] is None and not state.attempted[0]:
                        candidates = tuple(_nonblank_candidates(section.dest_lists[0]))
                        child = _accepted_value(before[1])
                        if child is not None:
                            candidates = tuple(_parent_candidates_for_child(section, child))
                        if not candidates:
                            continue
                        key = ("parent", candidates)
                        groups.setdefault(key, []).append((state, 0, child))
                    continue
                if before[1] is not None or state.last_child_parent == parent:
                    continue
                candidates = tuple(_child_candidates(section, parent))
                if not candidates:
                    continue
                key = ("child", candidates)
                groups.setdefault(key, []).append((state, 1, parent))

            for (stage, candidates), pending in groups.items():
                for start in range(0, len(pending), self.backend.batch_size):
                    batch = pending[start : start + self.backend.batch_size]
                    request = MappingBatchRequest(
                        section_key=section.key,
                        stage=stage,
                        sources=tuple(_source(state.row) for state, _, _ in batch),
                        candidates=candidates,
                        source_system=source_system,
                        dependencies={
                            _source(state.row): dependency
                            for state, _, dependency in batch
                            if dependency is not None
                        },
                    )
                    decisions = _validated_decisions(self.backend.map_batch(request), request)
                    requests += 1
                    by_source = {decision.source: decision for decision in decisions}
                    for state, part_index, parent in batch:
                        decision = by_source[_source(state.row)]
                        state.decisions[part_index] = decision
                        state.attempted[part_index] = True
                        if parent is not None:
                            state.last_child_parent = parent
                        if decision.match is not None and decision.confidence >= MIN_CONFIDENCE:
                            state.accepted[part_index] = decision
                            resolved_cells += 1

        completed = sum(
            not all(part is not None for part in snapshot[id(state)])
            and all(part is not None for part in state.accepted)
            for state in states
        )
        deferred = sum(any(part is None for part in state.accepted) for state in states)
        return PassReport(number, resolved_cells, completed, deferred, requests)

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
                if all(preexisting):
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

    @staticmethod
    def _finalize(states: list[_RowState]) -> None:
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

            if all(state.accepted):
                accepted_confidences = [part.confidence for part in state.accepted if part]
                confidence = min(accepted_confidences)
                if model_decisions:
                    explanation = min(model_decisions, key=lambda item: item.confidence)
                    rationale = explanation.rationale[:MAX_RATIONALE_LENGTH]
                    note = f"mapped ({_format_confidence(confidence)}): {rationale}"
                else:
                    note = f"mapped (100%): deterministic {method} match"
            elif len(state.accepted) == 2 and state.accepted[0] is not None:
                parent = state.accepted[0]
                parent_confidence = parent.confidence
                child_decision = state.decisions[1]
                if child_decision is None:
                    child_confidence = state.decisions[0].confidence if state.decisions[0] else 1.0
                    parent_value = _accepted_value(parent)
                    if parent_value and not _child_candidates(state.section, parent_value):
                        reason = f"no configured child candidates for parent {parent_value}"
                    else:
                        reason = "requires parent destination first"
                else:
                    child_confidence = child_decision.confidence
                    reason = child_decision.rationale[:MAX_RATIONALE_LENGTH]
                confidence = min(parent_confidence, child_confidence)
                if state.preexisting[0]:
                    confidence = child_confidence
                    note = f"child unmapped ({_format_confidence(child_confidence)}): {reason}"
                else:
                    note = (
                        f"parent mapped ({_format_confidence(parent_confidence)}); "
                        f"child unmapped ({_format_confidence(child_confidence)}): {reason}"
                    )
            elif len(state.accepted) == 2 and state.accepted[1] is not None:
                parent_decision = state.decisions[0]
                confidence = parent_decision.confidence if parent_decision is not None else 0.0
                rationale = (
                    parent_decision.rationale[:MAX_RATIONALE_LENGTH]
                    if parent_decision is not None
                    else "no faithful candidate"
                )
                note = f"parent unmapped ({_format_confidence(confidence)}): {rationale}"
            else:
                decision = next((item for item in state.decisions if item is not None), None)
                confidence = decision.confidence if decision is not None else 0.0
                rationale = (
                    decision.rationale[:MAX_RATIONALE_LENGTH]
                    if decision is not None
                    else "no faithful candidate"
                )
                if len(state.accepted) == 2 and state.decisions[1] is None:
                    rationale = f"requires parent destination first; {rationale}"
                note = f"unmapped ({_format_confidence(confidence)}): {rationale}"
            state.section.proposals[state.row.row_idx] = Proposal(
                dest=destinations, method=method, confidence=confidence, note=note
            )
