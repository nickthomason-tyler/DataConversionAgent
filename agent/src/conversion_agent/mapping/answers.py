"""A mapping backend whose answers come from a file instead of a live model.

This lets an interactive agent session, or a person, act as the model while
every answer still passes the same pick-list validation and note writing as a
live backend. Each run reads the answers file, maps the rows it covers, and
lists the rest in ``<answers>.pending.jsonl`` with their candidates, so the
next round of answers can be written and the command re-run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.errors import WorkbookError
from .backends import MappingBatchRequest, MappingDecision, Unanswered

_AnswerKey = tuple[str, str, str, str | None]
_STAGES = {"single", "parent", "child"}


def pending_path(answers_path: Path | str) -> Path:
    path = Path(answers_path)
    return path.with_name(f"{path.stem}.pending.jsonl")


def _fail(path: Path, line_number: int, problem: str) -> WorkbookError:
    return WorkbookError(f"Invalid answer in {path} line {line_number}: {problem}")


def _load(path: Path) -> dict[_AnswerKey, MappingDecision]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkbookError(f"Could not read answers file {path}: {exc}") from exc
    answers: dict[_AnswerKey, MappingDecision] = {}
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise _fail(path, line_number, f"not JSON ({exc.msg})") from exc
        if not isinstance(record, dict):
            raise _fail(path, line_number, "expected an object")
        section, stage, source = (record.get(name) for name in ("section", "stage", "source"))
        if not all(isinstance(value, str) and value for value in (section, source)):
            raise _fail(path, line_number, "section and source must be text")
        if stage not in _STAGES:
            raise _fail(path, line_number, "stage must be single, parent, or child")
        dependency, match, flag = (record.get(name) for name in ("dependency", "match", "flag"))
        if dependency is not None and not isinstance(dependency, str):
            raise _fail(path, line_number, "dependency must be text or null")
        if match is not None and not (isinstance(match, str) and match.strip()):
            raise _fail(path, line_number, "match must be a destination value or null")
        if flag is not None and not (isinstance(flag, str) and 0 < len(flag.strip()) <= 60):
            raise _fail(path, line_number, "flag must be short text or null")
        confidence, rationale = record.get("confidence"), record.get("rationale")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise _fail(path, line_number, "confidence must be a number from 0 to 1")
        if not 0 <= confidence <= 1:
            raise _fail(path, line_number, "confidence must be a number from 0 to 1")
        if not isinstance(rationale, str) or not rationale.strip():
            raise _fail(path, line_number, "rationale must say why")
        answers[(str(section), str(stage), str(source), dependency)] = MappingDecision(
            str(source),
            match,
            float(confidence),
            " ".join(rationale.split()),
            flag.strip() if flag else None,
        )
    return answers


class AnswerFileBackend:
    batch_size = 40
    model_id = "answers-file"
    # The answers file is the durable record: a corrected answer must take
    # effect on the next run instead of being masked by an older ledger entry.
    is_decision_store = True

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._answers = _load(self.path)
        self._pending: list[dict[str, Any]] = []
        pending_path(self.path).unlink(missing_ok=True)

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        allowed = set(request.candidates)
        decisions: list[MappingDecision] = []
        open_items: list[dict[str, Any]] = []
        for index, source in enumerate(request.sources):
            dependency = request.dependencies.get(source)
            answer = self._answers.get((request.section_key, request.stage, source, dependency))
            refused = (
                answer is not None and answer.match is not None and answer.match not in allowed
            )
            if answer is not None and not refused:
                decisions.append(answer)
                continue
            item: dict[str, Any] = {"source": source}
            if request.source_headers and index < len(request.source_values):
                item["values"] = dict(zip(request.source_headers, request.source_values[index]))
            if dependency is not None:
                item["dependency"] = dependency
            if source in request.related:
                item["related"] = dict(request.related[source])
            if refused and answer is not None:
                item["refused"] = answer.match
                reason = f"answer {answer.match!r} is not an allowed value for this row"
            else:
                reason = f"no answer in {self.path.name} yet"
            open_items.append(item)
            decisions.append(Unanswered(source, None, 0.0, reason))
        if open_items:
            document: dict[str, Any] = {"section": request.section_key, "stage": request.stage}
            if request.target_header:
                document["target_column"] = request.target_header
            if request.related_section and any("related" in item for item in open_items):
                document["related_section"] = request.related_section
            document["candidates"] = list(request.candidates)
            document["items"] = open_items
            self._pending.append(document)
            self._write_pending()
        return tuple(decisions)

    def _write_pending(self) -> None:
        path = pending_path(self.path)
        try:
            path.write_text(
                "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in self._pending),
                encoding="utf-8",
            )
        except OSError as exc:
            raise WorkbookError(f"Could not write pending requests {path}: {exc}") from exc


class AnswerFileBackendFactory:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def create(self) -> AnswerFileBackend:
        return AnswerFileBackend(self.path)
