"""Provider-neutral structured mapping contracts and Anthropic implementation."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from ..core.errors import WorkbookError
from ..guidance.backends import run_with_retries

MAX_CANDIDATES = 500


@dataclass(frozen=True)
class MappingBatchRequest:
    section_key: str
    stage: Literal["single", "parent", "child"]
    sources: tuple[str, ...]
    candidates: tuple[str, ...]
    source_system: str | None
    dependencies: Mapping[str, str]


@dataclass(frozen=True)
class MappingDecision:
    source: str
    match: str | None
    confidence: float
    rationale: str


class StructuredMappingBackend(Protocol):
    batch_size: int

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]: ...


def _schema(candidates: tuple[str, ...]) -> dict[str, object]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["mappings"],
        "properties": {
            "mappings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["source", "match", "confidence", "rationale"],
                    "properties": {
                        "source": {"type": "string"},
                        "match": {
                            "anyOf": [
                                {"type": "string", "enum": list(candidates)},
                                {"type": "null"},
                            ],
                            "description": "Chosen destination value, or null for no_good_match",
                        },
                        "confidence": {"type": "number"},
                        "rationale": {"type": "string"},
                    },
                },
            }
        },
    }


def _as_mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        return dumped if isinstance(dumped, Mapping) else None
    return None


def _validate_request(request: MappingBatchRequest, *, batch_size: int | None = None) -> None:
    if not request.sources or any(not isinstance(source, str) for source in request.sources):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: sources must be non-empty text"
        )
    if len(set(request.sources)) != len(request.sources):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: sources must be unique"
        )
    if request.stage == "child":
        if not isinstance(request.dependencies, Mapping) or set(request.dependencies) != set(
            request.sources
        ):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: child dependencies must "
                "match the exact pending sources"
            )
        if any(
            not isinstance(parent, str) or not parent.strip()
            for parent in request.dependencies.values()
        ):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: child dependencies must "
                "have nonblank parent values"
            )
    if not request.candidates or any(
        not isinstance(candidate, str) for candidate in request.candidates
    ):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: candidates must be non-empty text"
        )
    if len(request.candidates) > MAX_CANDIDATES:
        raise WorkbookError(
            f"Section {request.section_key} exceeds the model candidate limit of {MAX_CANDIDATES}"
        )
    if batch_size is not None and len(request.sources) > batch_size:
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: exceeds backend batch size"
        )


def validate_batch_result(
    result: object, *, request: MappingBatchRequest
) -> tuple[MappingDecision, ...]:
    """Validate one complete backend response without mutating external state."""
    _validate_request(request)
    document = _as_mapping(result)
    if document is None or set(document) != {"mappings"}:
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: expected a mappings object"
        )
    mappings = document["mappings"]
    if not isinstance(mappings, list) or len(mappings) != len(request.sources):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: expected exactly "
            f"{len(request.sources)} mappings"
        )

    decisions: list[MappingDecision] = []
    sources: list[str] = []
    required = {"source", "match", "confidence", "rationale"}
    for index, item in enumerate(mappings):
        mapping = _as_mapping(item)
        if mapping is None or set(mapping) != required:
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: mapping {index} has "
                "invalid fields"
            )
        source = mapping["source"]
        match = mapping["match"]
        confidence = mapping["confidence"]
        rationale = mapping["rationale"]
        if not isinstance(source, str):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: source must be text"
            )
        if match is not None and (not isinstance(match, str) or match not in request.candidates):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: destination {match!r} "
                "is not in the bounded candidate list"
            )
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(float(confidence))
            or not 0 <= float(confidence) <= 1
        ):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: confidence must be in [0, 1]"
            )
        if not isinstance(rationale, str):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: rationale must be text"
            )
        sources.append(source)
        decisions.append(MappingDecision(source, match, float(confidence), rationale))

    if len(set(sources)) != len(sources) or set(sources) != set(request.sources):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: response sources must be "
            "the exact unique pending sources"
        )
    return tuple(decisions)


class AnthropicMappingBackend:
    """Structured mapping adapter for Anthropic and Anthropic Bedrock clients."""

    def __init__(
        self,
        *,
        client: Any,
        model_id: str,
        retries: int = 2,
        batch_size: int = 40,
    ) -> None:
        self.client = client
        self.model_id = model_id
        self.retries = retries
        self.batch_size = batch_size

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        from .llm import build_system_prompt

        _validate_request(request, batch_size=self.batch_size)
        response = run_with_retries(
            lambda: self.client.messages.parse(
                model=self.model_id,
                max_tokens=16000,
                system=build_system_prompt(request.source_system),
                output_config={
                    "format": {"type": "json_schema", "schema": _schema(request.candidates)}
                },
                messages=[
                    {
                        "role": "user",
                        "content": (
                            f"Section: {request.section_key}\n"
                            "Candidate destination values:\n"
                            + "\n".join(f"- {candidate}" for candidate in request.candidates)
                            + "\n\nMap each legacy value (return one entry per value, in order):\n"
                            + "\n".join(f"- {source}" for source in request.sources)
                        ),
                    }
                ],
            ),
            retries=self.retries,
        )
        return validate_batch_result(response.parsed_output, request=request)
