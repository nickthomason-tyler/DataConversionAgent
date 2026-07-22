"""Lane 2 — model-assisted matching with structured outputs.

For values Lane 1 could not claim, ask Claude to choose from the section's
actual pick list. The output schema constrains proposals to valid options
(plus an explicit no-good-match), so an unconfigured value can never be
proposed. Requires ANTHROPIC_API_KEY (or an `ant auth login` profile).
"""

from __future__ import annotations

import anthropic

from .. import backend
from ..core.errors import WorkbookError
from .backends import AnthropicMappingBackend, MappingBatchRequest
from .model import Proposal, Section, SourceRow

BATCH = 40
MAX_BATCH = 40
MIN_CONFIDENCE = 0.5  # below this we leave the row for a human


def build_system_prompt(source_system: str | None) -> str:
    """Build project-aware, source-neutral instructions for the model lane."""
    source = source_system.strip() if source_system and source_system.strip() else "a legacy system"
    return f"""You map legacy lookup values from {source} to configured EPL values.

Rules:
- Choose destination values ONLY from the provided candidate list.
- Expand abbreviations and reason about the source meaning without assuming a specific vendor.
- If no candidate is a faithful semantic match, use no_good_match.
- Report calibrated confidence: 0.9+ only when the meaning is unambiguous.
"""


def run(
    section: Section,
    client: anthropic.Anthropic | None = None,
    *,
    model_id: str | None = None,
    source_system: str | None = None,
    retries: int = 2,
) -> None:
    """Propose mappings for rows Lane 1 left unmatched (single-dest sections)."""
    if not section.dest_lists or len(section.dst_cols) != 1:
        return  # multi-column sections need the two-stage flow; see cli notes
    configured_candidates = section.dest_lists[0]
    if any(not isinstance(candidate, str) for candidate in configured_candidates):
        raise WorkbookError(f"Section {section.key} has an invalid model candidate list")
    candidates = [candidate for candidate in configured_candidates if candidate.strip()]
    if not candidates:
        return
    if not 1 <= BATCH <= MAX_BATCH:
        raise WorkbookError(f"Configured model batch limit must be between 1 and {MAX_BATCH}")

    pending_with_sources: list[tuple[SourceRow, str]] = []
    for row in section.unmatched:
        if any(not isinstance(value, str) for value in row.values):
            raise WorkbookError(f"Section {section.key} has an invalid pending source")
        source = " | ".join(value.strip() for value in row.values if value.strip())
        if source:
            pending_with_sources.append((row, source))
    pending = [row for row, _ in pending_with_sources]
    pending_sources = [source for _, source in pending_with_sources]
    if len(set(pending_sources)) != len(pending_sources):
        raise WorkbookError(f"Section {section.key} must have unique pending sources")
    if not pending:
        return

    client = client or backend.make_client()
    model_id = model_id or backend.model_id()
    mapping_backend = AnthropicMappingBackend(
        client=client,
        model_id=model_id,
        retries=retries,
        batch_size=BATCH,
    )
    staged: dict[int, Proposal] = {}
    for start in range(0, len(pending), BATCH):
        batch = pending[start : start + BATCH]
        sources = pending_sources[start : start + BATCH]
        decisions = mapping_backend.map_batch(
            MappingBatchRequest(
                section_key=section.key,
                stage="single",
                sources=tuple(sources),
                candidates=tuple(candidates),
                source_system=source_system,
                dependencies={},
            )
        )
        by_source = {decision.source: decision for decision in decisions}
        for row, source in zip(batch, sources):
            decision = by_source.get(source)
            if decision is None or decision.match is None or decision.confidence < MIN_CONFIDENCE:
                continue
            confidence = decision.confidence
            staged[row.row_idx] = Proposal(
                dest=(decision.match,),
                method="llm",
                confidence=confidence,
                note=f"proposed ({confidence:.0%}): {decision.rationale[:160]}",
            )
    section.proposals.update(staged)
