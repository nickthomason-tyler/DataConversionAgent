"""Typed orchestration for deterministic and model-assisted mapping runs."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import match, writeback
from .model import PassReport, ResolutionSummary
from .resolution import ResolutionEngine
from .validation import load_validated_workbook


@dataclass(frozen=True)
class MappingRequest:
    input_path: Path
    output_path: Path
    token_map: dict[str, str] = field(default_factory=dict)
    use_llm: bool = False
    project_id: str | None = None
    overwrite: bool = False
    max_passes: int = 5


@dataclass(frozen=True)
class MappingReport:
    rows: int
    premapped: int
    deterministic: int
    model_proposed: int
    remaining: int
    pass_reports: tuple[PassReport, ...] = ()
    fully_mapped: int = 0
    partially_mapped: int = 0
    unresolved: int = 0
    stopped_early: bool = False
    warnings: tuple[str, ...] = ()


def build_report(
    model,
    written: object | None = None,
    resolution: ResolutionSummary | None = None,
) -> MappingReport:
    """Summarize a completed in-memory mapping model before write verification."""
    rows = sum(len(section.rows) for section in model.sections)
    premapped = sum(
        sum(any(value.strip() for value in row.existing) for row in section.rows)
        for section in model.sections
    )
    model_proposed = sum(
        sum(
            proposal.method.startswith("llm") and any(value.strip() for value in proposal.dest)
            for proposal in section.proposals.values()
        )
        for section in model.sections
    )
    deterministic = sum(
        sum(
            not proposal.method.startswith("llm") and any(value.strip() for value in proposal.dest)
            for proposal in section.proposals.values()
        )
        for section in model.sections
    )
    fully_mapped = 0
    partially_mapped = 0
    unresolved = 0
    for section in model.sections:
        for row in section.rows:
            proposal = section.proposals.get(row.row_idx)
            proposed = proposal.dest if proposal is not None else ()
            populated = [
                bool(
                    (row.existing[index] if index < len(row.existing) else "").strip()
                    or (proposed[index] if index < len(proposed) else "").strip()
                )
                for index in range(len(section.dst_cols))
            ]
            if populated and all(populated):
                fully_mapped += 1
            elif any(populated):
                partially_mapped += 1
            else:
                unresolved += 1
    warnings = tuple(getattr(written, "warnings", ()))
    return MappingReport(
        rows=rows,
        premapped=premapped,
        deterministic=deterministic,
        model_proposed=model_proposed,
        remaining=unresolved,
        pass_reports=resolution.passes if resolution is not None else (),
        fully_mapped=fully_mapped,
        partially_mapped=partially_mapped,
        unresolved=unresolved,
        stopped_early=resolution.stopped_early if resolution is not None else False,
        warnings=warnings,
    )


class MappingService:
    """Coordinate validated workbook parsing, matching, and output write-back."""

    def __init__(self, *, repository=None, backend_factory=None):
        self.repository = repository
        self.backend_factory = backend_factory

    def run(self, request: MappingRequest) -> MappingReport:
        model = load_validated_workbook(request.input_path)
        project = self.repository.load(request.project_id) if request.project_id else None

        resolution = None
        if request.use_llm:
            if self.backend_factory is None:
                raise ValueError("A backend factory is required when use_llm is enabled")
            source_system = project.metadata.source_system if project else None
            resolution = ResolutionEngine(
                self.backend_factory.create(),
                max_passes=request.max_passes,
                token_map=request.token_map,
            ).resolve(model, source_system)
        else:
            for section in model.sections:
                match.run(section, token_map=request.token_map)

        written = writeback.write(model, str(request.output_path), overwrite=request.overwrite)
        return build_report(model, written, resolution)
