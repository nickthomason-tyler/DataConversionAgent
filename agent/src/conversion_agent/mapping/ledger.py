"""Persistent mapping decisions, so the same input yields the same output.

A model call is not repeatable, so every accepted or declined model decision is
appended to a per-project JSON Lines file and reused on later runs. The file is
append-only and the latest entry for a key wins, which makes an interrupted run
resumable: whatever was decided before the interruption is simply read back.

Two kinds of entry exist. A ``model`` entry answers one request item and is
valid only for the exact context it was asked in (candidate list, column
headers and prompt). A ``confirmed`` entry is a whole-row mapping a consultant
approved; it outranks every other lane for as long as its values still fit the
workbook's pick lists.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..core.errors import OutputError
from .backends import MappingDecision
from .match import _child_candidates
from .model import CrosswalkWorkbook, Proposal, Section, SourceRow

LEDGER_VERSION = 1
CONFIRMED_METHOD = "confirmed"
CONFIRMED_NOTE = "confirmed: project ledger"


@dataclass(frozen=True)
class DecisionKey:
    section: str
    stage: str
    source: str
    dependency: str | None
    context: str


@dataclass(frozen=True)
class HarvestReport:
    confirmed: int
    invalid: int
    blank: int
    incomplete: int = 0


def context_fingerprint(
    prompt: str,
    candidates: Sequence[str],
    source_headers: Sequence[str],
    target_header: str | None,
) -> str:
    """Identify everything, other than the row itself, that shapes a model answer."""
    document = json.dumps(
        [prompt, list(candidates), list(source_headers), target_header], ensure_ascii=False
    )
    return hashlib.sha256(document.encode("utf-8")).hexdigest()[:16]


def related_fingerprint(
    context: str, related_section: str | None, related: Mapping[str, str | None] | None
) -> str:
    """Extend a context with what a related section decided for the same legacy record."""
    if related is None:
        return context
    document = json.dumps([context, related_section, list(related.items())], ensure_ascii=False)
    return hashlib.sha256(document.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DecisionLedger:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._decisions: dict[DecisionKey, MappingDecision] = {}
        self._confirmed: dict[tuple[str, tuple[str, ...]], tuple[str, ...]] = {}
        self._ends_with_newline = True
        self._load()

    def __len__(self) -> int:
        return len(self._decisions) + len(self._confirmed)

    def lookup(self, key: DecisionKey) -> MappingDecision | None:
        return self._decisions.get(key)

    def record(self, key: DecisionKey, decision: MappingDecision, *, model: str) -> None:
        self._decisions[key] = decision
        self._append(
            {
                "v": LEDGER_VERSION,
                "kind": "model",
                "section": key.section,
                "stage": key.stage,
                "source": key.source,
                "dependency": key.dependency,
                "context": key.context,
                "match": decision.match,
                "confidence": decision.confidence,
                "rationale": decision.rationale,
                "flag": decision.flag,
                "model": model,
                "at": _now(),
            }
        )

    def confirmed(self, section: str, source: Sequence[str]) -> tuple[str, ...] | None:
        return self._confirmed.get((section, tuple(source)))

    def confirm(
        self, section: str, source: Sequence[str], dest: Sequence[str], *, origin: str = ""
    ) -> None:
        self._confirmed[(section, tuple(source))] = tuple(dest)
        self._append(
            {
                "v": LEDGER_VERSION,
                "kind": "confirmed",
                "section": section,
                "source": list(source),
                "dest": list(dest),
                "origin": origin,
                "at": _now(),
            }
        )

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError) as exc:
            raise OutputError(f"Could not read decision ledger {self.path}: {exc}") from exc
        self._ends_with_newline = not text or text.endswith("\n")
        for line in text.splitlines():
            try:
                self._ingest(json.loads(line))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue  # a line torn by an interrupted run, or from a newer version

    def _ingest(self, record: dict) -> None:
        if record["v"] != LEDGER_VERSION:
            raise ValueError("unsupported ledger entry version")
        if record["kind"] == "confirmed":
            source = tuple(str(value) for value in record["source"])
            self._confirmed[(str(record["section"]), source)] = tuple(
                str(value) for value in record["dest"]
            )
            return
        if record["kind"] != "model":
            raise ValueError("unknown ledger entry kind")
        match = record["match"]
        dependency = record["dependency"]
        key = DecisionKey(
            str(record["section"]),
            str(record["stage"]),
            str(record["source"]),
            None if dependency is None else str(dependency),
            str(record["context"]),
        )
        self._decisions[key] = MappingDecision(
            key.source,
            None if match is None else str(match),
            float(record["confidence"]),
            str(record["rationale"]),
            None if record.get("flag") is None else str(record["flag"]),
        )

    def _append(self, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                if not self._ends_with_newline:
                    handle.write("\n")
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise OutputError(f"Could not write decision ledger {self.path}: {exc}") from exc
        self._ends_with_newline = True


def _fits_workbook(section: Section, dest: Sequence[str]) -> bool:
    if len(dest) != len(section.dst_cols) or len(section.dest_lists) < len(dest):
        return False
    if any(not value.strip() or value not in section.dest_lists[i] for i, value in enumerate(dest)):
        return False
    return len(dest) != 2 or dest[1] in _child_candidates(section, dest[0])


def apply_confirmed(model: CrosswalkWorkbook, ledger: DecisionLedger) -> int:
    """Propose every confirmed mapping that still fits; return how many rows it filled."""
    applied = 0
    for section in model.sections:
        for row in section.rows:
            if row.has_occupied_destination() or row.row_idx in section.proposals:
                continue
            dest = ledger.confirmed(section.key, row.values)
            if dest is None or not _fits_workbook(section, dest):
                continue
            section.proposals[row.row_idx] = Proposal(
                dest=dest, method=CONFIRMED_METHOD, confidence=1.0, note=CONFIRMED_NOTE
            )
            applied += 1
    return applied


def _row_destinations(section: Section, row: SourceRow) -> tuple[str, ...]:
    return tuple(
        row.existing[index] if index < len(row.existing) else ""
        for index in range(len(section.dst_cols))
    )


def harvest_confirmed(
    model: CrosswalkWorkbook, ledger: DecisionLedger, *, origin: str = ""
) -> HarvestReport:
    """Record every completely and validly filled row of a reviewed workbook as confirmed."""
    confirmed = invalid = blank = incomplete = 0
    for section in model.sections:
        for row in section.rows:
            dest = _row_destinations(section, row)
            if not row.has_occupied_destination():
                blank += 1
            elif any(row.destination_is_formula(index) for index in range(len(dest))):
                invalid += 1
            elif any(not value for value in dest):
                incomplete += 1
            elif not _fits_workbook(section, dest):
                invalid += 1
            else:
                if ledger.confirmed(section.key, row.values) != dest:
                    ledger.confirm(section.key, row.values, dest, origin=origin)
                confirmed += 1
    return HarvestReport(confirmed, invalid, blank, incomplete)
