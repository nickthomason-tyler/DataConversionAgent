from types import SimpleNamespace

import pytest

from conversion_agent.core.errors import WorkbookError
from conversion_agent.mapping.backends import (
    AnthropicMappingBackend,
    MappingBatchRequest,
    MappingDecision,
    validate_batch_result,
)


def request(*sources: str) -> MappingBatchRequest:
    return MappingBatchRequest(
        section_key="Permits::Type",
        stage="single",
        sources=tuple(sources),
        candidates=("Allowed", "Other"),
        source_system="Legacy Alpha",
        dependencies={},
    )


def decision(source: str, match: str | None = "Allowed", confidence: object = 0.9) -> dict:
    return {
        "source": source,
        "match": match,
        "confidence": confidence,
        "rationale": "bounded rationale",
    }


def child_request(
    *sources: str,
    candidates: tuple[str, ...] = ("Child Allowed",),
    dependencies: dict[str, str] | None = None,
) -> MappingBatchRequest:
    return MappingBatchRequest(
        section_key="Permits::Subtype",
        stage="child",
        sources=tuple(sources),
        candidates=candidates,
        source_system="Legacy Alpha",
        dependencies=dependencies
        if dependencies is not None
        else {source: "Selected parent" for source in sources},
    )


def test_validates_complete_batch_without_mutating_external_state() -> None:
    assert validate_batch_result(
        {"mappings": [decision("A"), decision("B", None, 0.4)]}, request=request("A", "B")
    ) == (
        MappingDecision("A", "Allowed", 0.9, "bounded rationale"),
        MappingDecision("B", None, 0.4, "bounded rationale"),
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"mappings": [decision("A"), decision("A")]},
        {"mappings": [decision("A")]},
        {"mappings": [decision("A"), decision("Unknown")]},
        {"mappings": [decision("A"), decision("B", "Outside")]},
        {"mappings": [decision("A"), decision("B", confidence=float("nan"))]},
        {"mappings": [decision("A"), {**decision("B"), "extra": True}]},
    ],
)
def test_rejects_invalid_complete_batch(payload: object) -> None:
    with pytest.raises(WorkbookError, match="Invalid model proposal batch"):
        validate_batch_result(payload, request=request("A", "B"))


@pytest.mark.parametrize(
    "dependencies",
    [
        {},
        {"A": "Selected parent", "Unknown": "Selected parent"},
        {"A": "   "},
    ],
    ids=["missing", "extra", "blank"],
)
def test_child_request_rejects_invalid_dependencies_before_backend_mutation(
    dependencies: dict[str, str],
) -> None:
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **_: pytest.fail("invalid child dependencies must not reach the backend")
        )
    )
    backend = AnthropicMappingBackend(client=client, model_id="test-model", retries=0)

    with pytest.raises(WorkbookError, match="Invalid model proposal batch"):
        backend.map_batch(child_request("A", dependencies=dependencies))


def test_child_response_rejects_match_outside_cascade_narrowed_candidates() -> None:
    with pytest.raises(WorkbookError, match="Invalid model proposal batch"):
        validate_batch_result(
            {"mappings": [decision("A", match="Other child")]},
            request=child_request("A", candidates=("Child Allowed",)),
        )


def test_anthropic_adapter_returns_validated_decisions() -> None:
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **_: SimpleNamespace(parsed_output={"mappings": [decision("A")]})
        )
    )
    backend = AnthropicMappingBackend(client=client, model_id="test-model", retries=0)
    assert backend.map_batch(request("A"))[0].match == "Allowed"
