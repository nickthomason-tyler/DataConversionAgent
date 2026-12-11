"""Typed orchestration for deterministic and model-assisted mapping runs."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path

from ..core.errors import WorkbookError
from . import match, writeback
from .backends import prompt_fingerprint
from .ledger import CONFIRMED_METHOD, DecisionLedger, apply_confirmed
from .manifest import engine_identity, file_sha256, write_manifest
from .model import CrosswalkWorkbook, PassReport, ResolutionSummary, Section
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
    ledger_path: Path | None = None
    min_confidence: float = 0.5  # model proposals below this floor are left blank
    sections: tuple[str, ...] = ()  # case-insensitive "Tab::Title" patterns; empty = all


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
    confirmed: int = 0
    ledger_hits: int = 0
    live_decisions: int = 0
    failed_decisions: int = 0
    links: tuple[tuple[str, str], ...] = ()


def _has_value(proposal) -> bool:
    return any(value.strip() for value in proposal.dest)


def _lane(proposal) -> str:
    if proposal.method.startswith("llm"):
        return "model"
    return "confirmed" if proposal.method == CONFIRMED_METHOD else "deterministic"


def section_counts(section: Section) -> dict[str, int]:
    """Count one section's rows by the lane that filled them."""
    counts = {
        "rows": len(section.rows),
        "premapped": sum(row.has_occupied_destination() for row in section.rows),
        "confirmed": 0,
        "deterministic": 0,
        "model": 0,
        "unresolved": 0,
    }
    for proposal in section.proposals.values():
        if _has_value(proposal):
            counts[_lane(proposal)] += 1
    for row in section.rows:
        proposed = section.proposals.get(row.row_idx)
        if not row.has_occupied_destination() and (proposed is None or not _has_value(proposed)):
            counts["unresolved"] += 1
    return counts


def build_report(
    model,
    written: object | None = None,
    resolution: ResolutionSummary | None = None,
) -> MappingReport:
    """Summarize a completed in-memory mapping model before write verification."""
    per_section = [section_counts(section) for section in model.sections]

    def total(name: str) -> int:
        return sum(counts[name] for counts in per_section)

    fully_mapped = 0
    partially_mapped = 0
    unresolved = 0
    for section in model.sections:
        for row in section.rows:
            proposal = section.proposals.get(row.row_idx)
            proposed = proposal.dest if proposal is not None else ()
            populated = [
                row.destination_is_occupied(index)
                or bool((proposed[index] if index < len(proposed) else "").strip())
                for index in range(len(section.dst_cols))
            ]
            if populated and all(populated):
                fully_mapped += 1
            elif any(populated):
                partially_mapped += 1
            else:
                unresolved += 1
    warnings = list(getattr(written, "warnings", ()))
    if resolution is not None and resolution.halted is not None:
        warnings.append(
            f"model backend stopped after repeated failures ({resolution.halted}); the affected "
            "rows were left unmapped. Re-run to resume from the decision ledger."
        )
    elif resolution is not None and resolution.failed_decisions:
        warnings.append(
            f"{resolution.failed_decisions} model decision(s) were not evaluated; the reason is "
            "in each row's note. Re-run to retry only those rows."
        )
    return MappingReport(
        rows=total("rows"),
        premapped=total("premapped"),
        deterministic=total("deterministic"),
        model_proposed=total("model"),
        remaining=unresolved,
        pass_reports=resolution.passes if resolution is not None else (),
        fully_mapped=fully_mapped,
        partially_mapped=partially_mapped,
        unresolved=unresolved,
        stopped_early=resolution.stopped_early if resolution is not None else False,
        warnings=tuple(warnings),
        confirmed=total("confirmed"),
        ledger_hits=resolution.ledger_hits if resolution is not None else 0,
        live_decisions=resolution.live_decisions if resolution is not None else 0,
        failed_decisions=resolution.failed_decisions if resolution is not None else 0,
        links=resolution.links if resolution is not None else (),
    )


def select_sections(model: CrosswalkWorkbook, patterns: tuple[str, ...]) -> list[Section]:
    """Return the sections a run may map; unselected sections are written back untouched."""
    if not patterns:
        return list(model.sections)
    folded = [pattern.casefold() for pattern in patterns]
    selected = [
        section
        for section in model.sections
        if any(fnmatchcase(section.key.casefold(), pattern) for pattern in folded)
    ]
    if not selected:
        available = ", ".join(section.key for section in model.sections)
        raise WorkbookError(f"No section matches {list(patterns)}. Available: {available}")
    return selected


class MappingService:
    """Coordinate validated workbook parsing, matching, and output write-back."""

    def __init__(self, *, repository=None, backend_factory=None):
        self.repository = repository
        self.backend_factory = backend_factory

    def run(self, request: MappingRequest) -> MappingReport:
        model = load_validated_workbook(request.input_path)
        project = self.repository.load(request.project_id) if request.project_id else None
        selected = CrosswalkWorkbook(
            model.path, model.spec, select_sections(model, request.sections)
        )
        ledger = DecisionLedger(request.ledger_path) if request.ledger_path is not None else None
        if ledger is not None:
            apply_confirmed(selected, ledger)

        resolution = None
        backend = None
        source_system = project.metadata.source_system if project else None
        if request.use_llm:
            if self.backend_factory is None:
                raise ValueError("A backend factory is required when use_llm is enabled")
            backend = self.backend_factory.create()
            resolution = ResolutionEngine(
                backend,
                max_passes=request.max_passes,
                token_map=request.token_map,
                ledger=ledger,
                min_confidence=request.min_confidence,
            ).resolve(selected, source_system, reference=model)
        else:
            for section in selected.sections:
                match.run(section, token_map=request.token_map)

        written = writeback.write(model, str(request.output_path), overwrite=request.overwrite)
        report = build_report(model, written, resolution)
        try:
            write_manifest(
                request.output_path,
                {
                    "engine": engine_identity(),
                    "backend": type(backend).__name__ if backend is not None else None,
                    "model": getattr(backend, "model_id", None),
                    "prompt": prompt_fingerprint(source_system) if request.use_llm else None,
                    "min_confidence": request.min_confidence if request.use_llm else None,
                    "input": {
                        "path": str(request.input_path),
                        "sha256": file_sha256(Path(request.input_path)),
                    },
                    "output": {"path": str(request.output_path)},
                    "project": request.project_id,
                    "sections_filter": list(request.sections),
                    "links": [
                        {"section": section, "related": related}
                        for section, related in report.links
                    ],
                    "ledger": {
                        "path": str(request.ledger_path) if request.ledger_path else None,
                        "hits": report.ledger_hits,
                        "live_decisions": report.live_decisions,
                        "failed_decisions": report.failed_decisions,
                    },
                    "totals": {
                        name: getattr(report, name)
                        for name in (
                            "rows",
                            "premapped",
                            "confirmed",
                            "deterministic",
                            "model_proposed",
                            "fully_mapped",
                            "partially_mapped",
                            "unresolved",
                        )
                    },
                    "passes": [asdict(item) for item in report.pass_reports],
                    "sections": {
                        section.key: section_counts(section) for section in model.sections
                    },
                    "warnings": list(report.warnings),
                },
            )
        except OSError as exc:
            report = replace(
                report, warnings=(*report.warnings, f"Run manifest not written: {exc}")
            )
        return report
