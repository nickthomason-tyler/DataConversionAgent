# Multi-Pass Codex Mapping Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a backend-neutral, five-pass mapping engine and a schema-constrained Codex CLI backend, then use it to produce and verify a confidence-annotated Dania Beach workbook.

**Architecture:** Keep workbook parsing, deterministic matching, model decisions, pass orchestration, and ZIP-level writeback as separate units. A `StructuredMappingBackend` returns locally validated `MappingDecision` objects; the resolver retains per-destination state across at most five passes and materializes only threshold-qualified values plus final reason notes.

**Tech Stack:** Python 3.11–3.13, dataclasses, Protocol, Pydantic settings already in the package, Anthropic SDK, Codex CLI `exec`, JSON Schema, `subprocess`, openpyxl, lxml, pytest, Ruff, mypy, setuptools.

## Global Constraints

- Scope is the shared mapping core and mapping CLI only; do not add HTTP infrastructure or a Codex guidance/chat backend.
- Preserve the existing `conversion-map` arguments, legacy module entry points, Anthropic backend, Bedrock backend, typed errors, and exit codes.
- Run at most five passes; accept exactly `confidence >= 0.50`; stop early after a complete pass with no resolved destination cells.
- Never overwrite a human-populated destination or note in the default workflow.
- Every automatic destination receives a confidence-bearing note; every final unresolved row receives a confidence-bearing reason when its section has a notes column.
- Resolve two-column cascades parent-first and restrict child candidates to `section.cascade[parent]`.
- Validate the complete backend batch before mutating resolution state.
- Invoke Codex with an argv list, never `shell=True`; use explicit model selection, ephemeral history, ignored project rules, read-only sandbox, JSON Schema, a timeout, and redacted typed errors.
- Keep all generated client workbooks outside Git and preserve atomic, verified ZIP-level XLSX writeback.
- Dania acceptance model is `gpt-5.6-sol`; input is `/Users/nick.thomason/Downloads/Copy of MappingDoc_DaniaBeach_07172026.xlsx`.

---

## File Structure

- Create `agent/src/conversion_agent/mapping/backends.py`: backend-neutral request/decision protocol, Anthropic adapter, Codex subprocess adapter, and backend factory.
- Create `agent/src/conversion_agent/mapping/resolution.py`: per-row/per-destination state, pass execution, threshold decisions, final proposal/note materialization, and pass metrics.
- Modify `agent/src/conversion_agent/mapping/llm.py`: retain prompt/schema/local-validation helpers and legacy `run()` compatibility while delegating batch calls through the new contract.
- Modify `agent/src/conversion_agent/mapping/match.py`: expose deterministic row-part resolution so a parent can resolve before a child without weakening the existing full-row `run()` contract.
- Modify `agent/src/conversion_agent/mapping/model.py`: add pass metrics and model-method helpers without coupling workbook models to a provider.
- Modify `agent/src/conversion_agent/mapping/service.py`: coordinate deterministic seeding, multi-pass resolution, finalization, writeback, and expanded reporting.
- Modify `agent/src/conversion_agent/mapping/writeback.py`: classify all model-origin notes consistently and preserve partial destination writes.
- Modify `agent/src/conversion_agent/core/settings.py`: accept mapping backend `codex`, a validated executable override, and a 1–5 pass limit while preserving existing defaults.
- Modify `agent/src/conversion_agent/guidance/backends.py`: reject `codex` with a typed mapping-only error so global settings cannot accidentally route guidance through Anthropic.
- Modify `agent/src/conversion_agent/cli/mapping.py`: add `codex`, `--max-passes`, backend construction, and pass-level report rendering.
- Modify `agent/README.md`: document the new mapping backend, confidence contract, five-pass behavior, and live comparison command.
- Create `agent/tests/mapping/test_backends.py`: offline Codex/Anthropic adapter and complete-batch validation tests.
- Create `agent/tests/mapping/test_resolution.py`: threshold, dependency, pass-cap, early-stop, partial-result, reason-note, and preservation tests.
- Modify `agent/tests/mapping/test_service.py`, `agent/tests/mapping/test_writeback.py`, `agent/tests/core/test_settings.py`, and `agent/tests/cli/test_compatibility.py`: integration and compatibility coverage.

---

### Task 1: Backend-Neutral Structured Mapping Contract

**Files:**
- Create: `agent/src/conversion_agent/mapping/backends.py`
- Modify: `agent/src/conversion_agent/mapping/llm.py`
- Create: `agent/tests/mapping/test_backends.py`
- Modify: `agent/tests/mapping/test_service.py`

**Interfaces:**
- Produces: `MappingBatchRequest`, `MappingDecision`, `StructuredMappingBackend.map_batch(request)`, `validate_batch_result(...)`, `AnthropicMappingBackend`.
- Consumes: existing `build_system_prompt()`, JSON schema rules, `run_with_retries()`, `WorkbookError`, and `BackendError`.

- [ ] **Step 1: Write failing contract and validation tests**

Create `agent/tests/mapping/test_backends.py` with the following core tests and helper:

```python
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


def test_anthropic_adapter_returns_validated_decisions() -> None:
    client = SimpleNamespace(
        messages=SimpleNamespace(
            parse=lambda **_: SimpleNamespace(parsed_output={"mappings": [decision("A")]})
        )
    )
    backend = AnthropicMappingBackend(client=client, model_id="test-model", retries=0)
    assert backend.map_batch(request("A"))[0].match == "Allowed"
```

- [ ] **Step 2: Run the tests and verify they fail before implementation**

Run:

```bash
cd agent
python3 -m pytest tests/mapping/test_backends.py -v
```

Expected: collection fails because `conversion_agent.mapping.backends` does not exist.

- [ ] **Step 3: Implement the contract and move validation behind it**

Create these exact public types in `mapping/backends.py`:

```python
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
```

Move `_schema`, `_as_mapping`, and `_validate_batch_result` from `llm.py` into this
module as `_schema()`, `_as_mapping()`, and public `validate_batch_result()`. Preserve
the exact safeguards already tested, convert validated dictionaries into immutable
`MappingDecision` values, enforce non-empty sources/candidates and exact source sets,
and keep the 500-candidate bound.

Implement `AnthropicMappingBackend.map_batch()` by calling `client.messages.parse()`
through `run_with_retries()`, using `build_system_prompt()` and `_schema()`, then calling
`validate_batch_result()`. Keep `llm.run(section, client=None, ...)` as a compatibility
adapter that creates an `AnthropicMappingBackend`, requests single-column batches, and
materializes accepted decisions exactly as before.

- [ ] **Step 4: Run focused and compatibility tests**

Run:

```bash
cd agent
python3 -m pytest tests/mapping/test_backends.py tests/mapping/test_service.py -v
```

Expected: all tests pass, including legacy positional `llm.run(section, client)` tests.

- [ ] **Step 5: Commit the contract**

```bash
git add agent/src/conversion_agent/mapping/backends.py agent/src/conversion_agent/mapping/llm.py agent/tests/mapping/test_backends.py agent/tests/mapping/test_service.py
git commit -m "refactor: add structured mapping backend contract"
```

---

### Task 2: Safe Codex CLI Mapping Backend and Settings

**Files:**
- Modify: `agent/src/conversion_agent/mapping/backends.py`
- Modify: `agent/src/conversion_agent/core/settings.py`
- Modify: `agent/src/conversion_agent/guidance/backends.py`
- Modify: `agent/tests/mapping/test_backends.py`
- Modify: `agent/tests/core/test_settings.py`

**Interfaces:**
- Consumes: `MappingBatchRequest`, `MappingDecision`, `_schema()`, and `validate_batch_result()` from Task 1.
- Produces: `CodexMappingBackend`, `MappingBackendFactory`, `create_mapping_backend(settings)`, `AppSettings.codex_executable`, and `AppSettings.mapping_max_passes`.

- [ ] **Step 1: Write failing executable, subprocess, schema, timeout, and settings tests**

Add tests that inject a fake runner rather than launching Codex:

```python
import json
from pathlib import Path
import subprocess

from conversion_agent.core.errors import BackendError, SettingsError
from conversion_agent.core.settings import AppSettings
from conversion_agent.mapping.backends import CodexMappingBackend


def test_codex_backend_uses_safe_structured_exec(tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    def runner(argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        output = Path(argv[argv.index("--output-last-message") + 1])
        output.write_text(json.dumps({"mappings": [decision("A")]}), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    backend = CodexMappingBackend(
        executable=tmp_path / "codex",
        model_id="gpt-5.6-sol",
        runner=runner,
        timeout_seconds=90,
    )
    assert backend.map_batch(request("A"))[0].match == "Allowed"
    argv = seen["argv"]
    assert argv[:2] == [str(tmp_path / "codex"), "exec"]
    assert "--ephemeral" in argv
    assert "--ignore-rules" in argv
    assert ["--sandbox", "read-only"] == argv[argv.index("--sandbox") : argv.index("--sandbox") + 2]
    assert ["--model", "gpt-5.6-sol"] == argv[argv.index("--model") : argv.index("--model") + 2]
    assert "--output-schema" in argv
    assert seen["kwargs"]["shell"] is False
    assert seen["kwargs"]["timeout"] == 90


def test_codex_backend_redacts_timeout_and_process_details(tmp_path: Path) -> None:
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 90, stderr="sensitive prompt")

    backend = CodexMappingBackend(tmp_path / "codex", "gpt-5.6-sol", runner=timeout)
    with pytest.raises(BackendError, match="Codex mapping request timed out") as caught:
        backend.map_batch(request("secret source"))
    assert "secret source" not in str(caught.value)
    assert "sensitive" not in str(caught.value)


def test_settings_accept_codex_and_reject_passes_outside_one_through_five(tmp_path: Path) -> None:
    settings = AppSettings.from_sources(
        projects_root=tmp_path,
        environ={
            "CONVERSION_AGENT_BACKEND": "codex",
            "CONVERSION_AGENT_MODEL": "gpt-5.6-sol",
            "CONVERSION_AGENT_CODEX_EXECUTABLE": "/Applications/ChatGPT.app/Contents/Resources/codex",
            "CONVERSION_AGENT_MAPPING_MAX_PASSES": "5",
        },
    )
    assert settings.backend == "codex"
    assert settings.mapping_max_passes == 5
    with pytest.raises(SettingsError, match="mapping_max_passes"):
        AppSettings(projects_root=tmp_path, mapping_max_passes=6)
```

- [ ] **Step 2: Run the new tests and confirm failure**

Run:

```bash
cd agent
python3 -m pytest tests/mapping/test_backends.py tests/core/test_settings.py -v
```

Expected: failures for missing Codex backend and settings fields.

- [ ] **Step 3: Implement executable discovery and Codex execution**

Add `CodexMappingBackend` with constructor:

```python
def __init__(
    self,
    executable: Path,
    model_id: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout_seconds: int = 300,
    batch_size: int = 250,
    retries: int = 2,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
```

Use `TemporaryDirectory(prefix="conversion-agent-codex-")`; write `schema.json`; create
an empty `workspace` directory; call the runner with this argv shape:

```python
[
    str(executable), "exec", "--ephemeral", "--ignore-rules", "--sandbox", "read-only",
    "--skip-git-repo-check", "--model", model_id, "--cd", str(workspace),
    "--output-schema", str(schema_path), "--output-last-message", str(result_path), "-",
]
```

Pass `input=build_batch_prompt(request)`, `text=True`, `capture_output=True`,
`check=False`, `timeout=self.timeout_seconds`, and `shell=False`. Require return code 0,
require a bounded result file of at most 4 MiB, parse JSON, validate it, and translate
missing executables, timeout, nonzero exit, missing output, oversize output, and invalid
JSON to concise `BackendError` messages whose causes remain available only under
`--debug`.

Attempt a Codex batch at most `retries + 1` times. Retry `TimeoutExpired` and nonzero
Codex process exits with exponential waits of `2**attempt`; do not retry missing
executables, invalid/oversize JSON, or local schema-validation failures. Pass
`settings.backend_retries` from the factory and cover the exact attempt count with a
fake runner.

Implement executable discovery as explicit configured path, then
`/Applications/ChatGPT.app/Contents/Resources/codex` when present, then
`shutil.which("codex")`. Reject missing/non-file/non-executable values before the first
mapping request.

- [ ] **Step 4: Extend settings and mapping backend construction**

Add to `AppSettings`:

```python
codex_executable: Path | None = None
mapping_max_passes: int = 5
```

Allow backend values `anthropic`, `bedrock`, and `codex`; parse
`CONVERSION_AGENT_CODEX_EXECUTABLE` and `CONVERSION_AGENT_MAPPING_MAX_PASSES`; validate
the inclusive 1–5 pass range. Preserve `anthropic` and `claude-opus-4-8` as global
defaults. Add `create_mapping_backend(settings)` that returns an
`AnthropicMappingBackend` for Anthropic/Bedrock and a `CodexMappingBackend` for Codex.
Do not change guidance backend construction.

Use this factory boundary so `MappingService` does not inspect provider names:

```python
class MappingBackendFactory(Protocol):
    def create(self) -> StructuredMappingBackend: ...


@dataclass(frozen=True)
class SettingsMappingBackendFactory:
    settings: AppSettings

    def create(self) -> StructuredMappingBackend:
        return create_mapping_backend(self.settings)
```

In `guidance/backends.py`, make `AnthropicBackendFactory.create()` raise
`BackendError("The codex backend is supported only by conversion-map.")` before client
construction when `settings.backend == "codex"`. Add a guidance backend test that
asserts this typed error and confirms no Anthropic client is created.

- [ ] **Step 5: Run focused tests and commit**

```bash
cd agent
python3 -m pytest tests/mapping/test_backends.py tests/core/test_settings.py tests/guidance/test_backends.py -v
git add src/conversion_agent/mapping/backends.py src/conversion_agent/core/settings.py src/conversion_agent/guidance/backends.py tests/mapping/test_backends.py tests/core/test_settings.py tests/guidance/test_backends.py
git commit -m "feat: add safe Codex mapping backend"
```

Expected: all focused tests pass and guidance backend tests remain unchanged.

---

### Task 3: Deterministic Partial Resolution

**Files:**
- Modify: `agent/src/conversion_agent/mapping/match.py`
- Create: `agent/tests/mapping/test_resolution.py`
- Modify: `agent/tests/test_current_behavior.py`

**Interfaces:**
- Produces: `DeterministicPart(value, method, confidence)`, `resolve_row_parts(section, row, token_map=None)`.
- Consumes: existing `Matcher`, destination lists, source tuples, and cascade rules.

- [ ] **Step 1: Write failing deterministic-part tests**

Create a two-column section where the parent is exact but the child is ambiguous:

```python
from conversion_agent.mapping.match import DeterministicPart, resolve_row_parts
from conversion_agent.mapping.model import Section, SourceRow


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
```

- [ ] **Step 2: Verify the tests fail**

Run:

```bash
cd agent
python3 -m pytest tests/mapping/test_resolution.py tests/test_current_behavior.py -v
```

Expected: import failure for the new partial-resolution interface.

- [ ] **Step 3: Extract row-level deterministic resolution**

Add:

```python
@dataclass(frozen=True)
class DeterministicPart:
    value: str
    method: str
    confidence: float = 1.0
```

Move the existing one-column and two-column matching calculations into
`resolve_row_parts()`. Return a tuple aligned to `section.dst_cols`; unresolved parts
are `None`. Restrict child matching to the cascade pool when the parent resolved.
Refactor `match.run()` to call this function and retain its existing behavior of
materializing a `Proposal` only when every destination part resolved. Change the
deterministic note to `mapped (100%): deterministic <method> match`.

- [ ] **Step 4: Run mapping behavior tests and commit**

```bash
cd agent
python3 -m pytest tests/mapping/test_resolution.py tests/mapping/test_service.py tests/test_current_behavior.py -v
git add src/conversion_agent/mapping/match.py tests/mapping/test_resolution.py tests/test_current_behavior.py
git commit -m "refactor: expose deterministic destination resolution"
```

Expected: all tests pass with no change to destination values selected by the legacy
full-row matcher.

---

### Task 4: Five-Pass Dependency-Aware Resolver

**Files:**
- Create: `agent/src/conversion_agent/mapping/resolution.py`
- Modify: `agent/src/conversion_agent/mapping/model.py`
- Modify: `agent/tests/mapping/test_resolution.py`

**Interfaces:**
- Consumes: `StructuredMappingBackend`, `resolve_row_parts()`, `Section`, `SourceRow`, and `Proposal`.
- Produces: `ResolutionEngine.resolve(model, source_system)`, `PassReport`, `ResolutionSummary`, and finalized section proposals.

- [ ] **Step 1: Write failing threshold and note tests**

Use a queued fake backend:

```python
from conversion_agent.mapping.model import CrosswalkWorkbook


def single_section(*sources: str) -> Section:
    return Section(
        tab="Permits",
        title="Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=3,
        header_row=1,
        rows=[
            SourceRow(index + 2, (source,), ("",))
            for index, source in enumerate(sources)
        ],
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


def test_accepts_fifty_percent_and_explains_below_threshold() -> None:
    section = single_section("A", "B")
    backend = FakeBackend([
        (
            MappingDecision("A", "Allowed", 0.50, "semantic match"),
            MappingDecision("B", "Other", 0.49999, "too ambiguous"),
        )
    ])
    summary = ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)
    assert section.proposals[2].dest == ("Allowed",)
    assert section.proposals[2].note == "mapped (50%): semantic match"
    assert section.proposals[3].dest == ("",)
    assert section.proposals[3].note == "unmapped (50%): too ambiguous"
    assert summary.unresolved_rows == 1
```

- [ ] **Step 2: Write failing dependency, partial result, cap, and early-stop tests**

Add tests asserting:

```python
def test_parent_resolves_on_pass_one_and_child_on_pass_two() -> None:
    section, _ = cascading_section("Legacy permit")
    backend = FakeBackend([
        (MappingDecision("Legacy permit", "Building", 0.8, "building permit"),),
        (MappingDecision("Legacy permit", "Commercial", 0.7, "commercial qualifier"),),
    ])
    summary = ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)
    assert [report.number for report in summary.passes] == [1, 2, 3]
    assert backend.requests[0].stage == "parent"
    assert backend.requests[1].stage == "child"
    assert backend.requests[1].candidates == ("Commercial", "Residential")
    assert section.proposals[3].dest == ("Building", "Commercial")


def test_accepted_parent_is_written_when_child_stays_low() -> None:
    section, _ = cascading_section("Legacy permit")
    backend = FakeBackend([
        (MappingDecision("Legacy permit", "Building", 0.8, "building permit"),),
        (MappingDecision("Legacy permit", "Commercial", 0.4, "qualifier unclear"),),
    ])
    ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)
    assert section.proposals[3].dest == ("Building", "")
    assert section.proposals[3].note == (
        "parent mapped (80%); child unmapped (40%): qualifier unclear"
    )


def test_stops_after_no_progress_and_never_exceeds_five_passes() -> None:
    section = single_section("A")
    backend = FakeBackend([(
        MappingDecision("A", None, 0.2, "no faithful candidate"),
    )])
    summary = ResolutionEngine(backend, max_passes=5).resolve(workbook(section), None)
    assert len(summary.passes) == 1
    assert summary.stopped_early is True
```

Include a separate fake whose dependency context changes once per pass and assert exactly
five reports, proving the hard cap.

- [ ] **Step 3: Run tests and confirm resolver is missing**

```bash
cd agent
python3 -m pytest tests/mapping/test_resolution.py -v
```

Expected: failures for missing `ResolutionEngine` and report types.

- [ ] **Step 4: Implement immutable decisions and mutable in-run state**

In `model.py`, add:

```python
@dataclass(frozen=True)
class PassReport:
    number: int
    resolved_cells: int
    completed_rows: int
    deferred_rows: int
    backend_requests: int


@dataclass(frozen=True)
class ResolutionSummary:
    passes: tuple[PassReport, ...]
    fully_mapped_rows: int
    partially_mapped_rows: int
    unresolved_rows: int
    stopped_early: bool
```

In `resolution.py`, keep `_RowState` private with a list of accepted destination parts,
last model decisions per part, and the parent value used for the last child attempt.
Seed deterministic parts at 100%. Take a snapshot at each pass start so a parent accepted
during pass N makes its child eligible only during pass N+1. Batch requests by section,
stage, and identical candidate tuple; split each group by `backend.batch_size`.

Count progress only when an empty destination becomes accepted. After each complete pass,
append `PassReport`; stop when `resolved_cells == 0` or after `max_passes`. Never resend a
stage whose dependency context is unchanged. Validate all batch decisions before applying
any decision from that batch.

Finalize each non-human row to one `Proposal`: use `method="llm"` when any model decision
participated, otherwise the deterministic method; use empty strings for unresolved
destinations so writeback skips them. Bound rationales to 180 characters. For unresolved
children with no child attempt, use the parent's last confidence and
`requires parent destination first` in the note.

- [ ] **Step 5: Run resolver tests and commit**

```bash
cd agent
python3 -m pytest tests/mapping/test_resolution.py -v
git add src/conversion_agent/mapping/resolution.py src/conversion_agent/mapping/model.py tests/mapping/test_resolution.py
git commit -m "feat: add five-pass dependency-aware resolver"
```

Expected: threshold, cascade, partial, early-stop, and five-pass-cap tests pass.

---

### Task 5: Service, Writeback, Report, and CLI Integration

**Files:**
- Modify: `agent/src/conversion_agent/mapping/service.py`
- Modify: `agent/src/conversion_agent/mapping/writeback.py`
- Modify: `agent/src/conversion_agent/cli/mapping.py`
- Modify: `agent/tests/mapping/test_service.py`
- Modify: `agent/tests/mapping/test_writeback.py`
- Modify: `agent/tests/cli/test_compatibility.py`

**Interfaces:**
- Consumes: `ResolutionEngine`, `ResolutionSummary`, and `create_mapping_backend(settings)`.
- Produces: `MappingRequest.max_passes`, expanded `MappingReport`, `--backend codex`, `--max-passes`, and pass-aware CLI output.

- [ ] **Step 1: Write failing service and report tests**

Add a fake backend factory and assert the service uses the resolver only under `--llm`:

```python
def test_service_runs_backend_neutral_resolver_and_reports_passes(monkeypatch, tmp_path) -> None:
    model = workbook(single_section("Legacy"))
    backend = FakeBackend([(
        MappingDecision("Legacy", "Allowed", 0.75, "semantic match"),
    )])
    factory = SimpleNamespace(create=lambda: backend)
    monkeypatch.setattr(service, "load_validated_workbook", lambda _: model)
    monkeypatch.setattr(
        service.writeback,
        "write",
        lambda *_, **__: WriteReport(0, 1, 1, 1),
    )
    report = service.MappingService(backend_factory=factory).run(
        service.MappingRequest(Path("in.xlsx"), tmp_path / "out.xlsx", use_llm=True, max_passes=5)
    )
    assert report.model_proposed == 1
    assert report.pass_reports[0].resolved_cells == 1
```

Add report-rendering assertions for pass number, resolved cells, requests, fully mapped,
partially mapped, unresolved, and early stop.

- [ ] **Step 2: Write failing partial writeback and note-preservation tests**

Extend `_crosswalk()` to create two destination columns and assert:

```python
def test_write_partial_model_proposal_writes_only_accepted_destination(tmp_path: Path) -> None:
    source, model = _two_column_crosswalk(
        tmp_path,
        proposal=Proposal(
            dest=("Building", ""),
            method="llm",
            confidence=0.4,
            note="parent mapped (80%); child unmapped (40%): qualifier unclear",
        ),
    )
    output = tmp_path / "out.xlsx"
    report = writeback.write(model, str(output))
    assert _cell_text(output, "B3") == "Building"
    assert _cell_text(output, "C3") == ""
    assert report.destination_cells == 1
    assert report.note_cells == 1
```

Retain and rerun existing tests proving human notes and stale destinations are preserved.

- [ ] **Step 3: Write failing CLI parsing and validation tests**

Add:

```python
def test_mapping_accepts_codex_and_five_pass_limit() -> None:
    from conversion_agent.cli.mapping import build_parser
    args = build_parser().parse_args(
        ["in.xlsx", "out.xlsx", "--llm", "--backend", "codex", "--model", "gpt-5.6-sol", "--max-passes", "5"]
    )
    assert args.backend == "codex"
    assert args.max_passes == 5


@pytest.mark.parametrize("value", ["0", "6"])
def test_mapping_rejects_pass_limit_outside_one_through_five(value: str) -> None:
    from conversion_agent.cli.mapping import build_parser
    with pytest.raises(SystemExit):
        build_parser().parse_args(["in.xlsx", "out.xlsx", "--max-passes", value])
```

- [ ] **Step 4: Run tests and verify integration failures**

```bash
cd agent
python3 -m pytest tests/mapping/test_service.py tests/mapping/test_writeback.py tests/cli/test_compatibility.py -v
```

Expected: failures for missing request/report fields and CLI choices.

- [ ] **Step 5: Integrate resolver, writeback classification, and CLI**

Add `max_passes: int = 5` to `MappingRequest`. Expand `MappingReport` with:

```python
pass_reports: tuple[PassReport, ...] = ()
fully_mapped: int = 0
partially_mapped: int = 0
unresolved: int = 0
stopped_early: bool = False
```

When `use_llm` is false, preserve the current deterministic `match.run()` path. When
true, create the structured backend once, run `ResolutionEngine`, write only after the
resolver succeeds, and feed its summary into `build_report()`.

In writeback, classify a proposal as model-origin when `proposal.method.startswith("llm")`;
continue skipping empty destination strings; keep note writes conditional on an empty
existing note unless `overwrite=True`.

In CLI parsing, add `codex`, add an integer type function enforcing 1–5, construct the
mapping-specific backend factory, pass `max_passes`, and render each pass plus final full,
partial, unresolved, and early-stop totals. Do not print source values.

- [ ] **Step 6: Run focused integration tests and commit**

```bash
cd agent
python3 -m pytest tests/mapping tests/cli tests/core -m 'not live' -v
git add src/conversion_agent/mapping/service.py src/conversion_agent/mapping/writeback.py src/conversion_agent/cli/mapping.py tests/mapping/test_service.py tests/mapping/test_writeback.py tests/cli/test_compatibility.py
git commit -m "feat: integrate multi-pass mapping into CLI"
```

Expected: focused offline integration tests pass and legacy CLI tests remain green.

---

### Task 6: Documentation and Offline Distribution Verification

**Files:**
- Modify: `agent/README.md`
- Modify: `agent/tests/test_documentation_examples.py`
- Modify: `agent/tests/distribution/test_wheel.py` only if a new module/resource assertion is needed.

**Interfaces:**
- Consumes: final CLI flags and settings from Tasks 2 and 5.
- Produces: user-facing command documentation and installed-wheel compatibility evidence.

- [ ] **Step 1: Write failing documentation assertions**

Add exact assertions:

```python
def test_readme_documents_codex_multipass_mapping() -> None:
    text = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    assert "--backend codex" in text
    assert "--max-passes 5" in text
    assert "confidence >= 50%" in text
    assert "CONVERSION_AGENT_CODEX_EXECUTABLE" in text
```

- [ ] **Step 2: Run the documentation test and confirm failure**

```bash
cd agent
python3 -m pytest tests/test_documentation_examples.py -v
```

Expected: failure because the README lacks the new command and confidence contract.

- [ ] **Step 3: Update README with exact operational behavior**

Document this example:

```bash
conversion-map input.xlsx output.xlsx \
  --llm \
  --backend codex \
  --model gpt-5.6-sol \
  --max-passes 5
```

Explain parent-first cascade resolution, inclusive `confidence >= 50%`, confidence and
reason notes, early stop, executable discovery, the override environment variable, and
the fact that the Codex backend is mapping-only. Update the live-test paragraph so Codex
adapter tests are described as offline subprocess tests and a real workbook run is an
explicit acceptance action, not part of default CI.

- [ ] **Step 4: Run all offline quality gates**

```bash
cd agent
ruff check src tests evals dct
ruff format --check src tests evals dct
mypy src
PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1 python3 -m pytest tests -m 'not live' -q
PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1 python3 -m build --wheel --no-isolation --outdir dist
```

Expected: zero Ruff or mypy errors; all offline tests pass; one wheel is created under
`agent/dist/` without package-index access.

- [ ] **Step 5: Run installed-wheel smoke tests and commit**

Run the existing distribution test and direct help paths:

```bash
cd agent
python3 -m pytest tests/distribution/test_wheel.py tests/cli/test_compatibility.py -v
python3 -m conversion_agent.mapping.cli --help
python3 -m conversion_agent.cli.mapping --help
git add README.md tests/test_documentation_examples.py tests/distribution/test_wheel.py
git commit -m "docs: document Codex multi-pass mapping"
```

Expected: the wheel exposes the existing entry points, both help paths include
`--backend {anthropic,bedrock,codex}` and `--max-passes`, and tests pass.

---

### Task 7: Dania Beach Codex Acceptance Run and Workbook Verification

**Files:**
- Do not modify the source workbook.
- Produce: `/Users/nick.thomason/.codex/visualizations/2026/07/20/019f8152-091a-7970-9f24-998c0fb49a7f/outputs/dania-beach/Dania_Beach_Mapping_Codex_gpt-5.6-sol_5_Pass_2026-07-21.xlsx`
- Produce: a temporary JSON or text CLI report beside the output only when needed for comparison; do not add it to Git.

**Interfaces:**
- Consumes: installed/editable `conversion-map`, authenticated `/Applications/ChatGPT.app/Contents/Resources/codex`, and the Dania input workbook.
- Produces: verified client workbook and exact model/pass/coverage comparison data.

- [ ] **Step 1: Re-run the offline suite immediately before the live acceptance action**

```bash
cd agent
PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1 python3 -m pytest tests -m 'not live' -q
```

Expected: all offline tests pass; do not start a live mapping run from a failing build.

- [ ] **Step 2: Confirm source, output target, executable, and disk state without mutation**

```bash
test -f "/Users/nick.thomason/Downloads/Copy of MappingDoc_DaniaBeach_07172026.xlsx"
test -x "/Applications/ChatGPT.app/Contents/Resources/codex"
test ! -e "/Users/nick.thomason/.codex/visualizations/2026/07/20/019f8152-091a-7970-9f24-998c0fb49a7f/outputs/dania-beach/Dania_Beach_Mapping_Codex_gpt-5.6-sol_5_Pass_2026-07-21.xlsx"
```

Expected: source and executable exist and the exact output path is unused. If the output
already exists, select a new stable filename rather than overwriting it silently.

- [ ] **Step 3: Run the new CLI path with explicit Codex configuration**

```bash
cd agent
PYTHONPATH=src \
CONVERSION_AGENT_CODEX_EXECUTABLE="/Applications/ChatGPT.app/Contents/Resources/codex" \
python3 -m conversion_agent.cli.mapping \
  "/Users/nick.thomason/Downloads/Copy of MappingDoc_DaniaBeach_07172026.xlsx" \
  "/Users/nick.thomason/.codex/visualizations/2026/07/20/019f8152-091a-7970-9f24-998c0fb49a7f/outputs/dania-beach/Dania_Beach_Mapping_Codex_gpt-5.6-sol_5_Pass_2026-07-21.xlsx" \
  --llm \
  --backend codex \
  --model gpt-5.6-sol \
  --max-passes 5
```

Expected: exit 0 with pass-level output; no row below 50% is written as a destination.
While this potentially long run is active, poll it in intervals under 60 seconds and
report meaningful progress without restarting it.

- [ ] **Step 4: Verify structural preservation and mapping semantics**

Use the package parser and XML verifier to assert:

```python
assert source_zip_members == output_zip_members
assert protected_workbook_parts_are_identical
assert hidden_sheets_and_lookup_spec_exist
assert data_validation_extensions_are_identical
assert formula_error_count == 0
assert every_new_destination_has_confidence_note
assert every_model_destination_confidence >= 0.50
assert every_unresolved_row_with_empty_source_note_has_reason_note
assert every_two_column_pair_obeys_cascade
assert preexisting_destination_and_note_cells_are_identical
```

Also compare output coverage with the reviewed deterministic baseline: 6,739 rows,
153 mapped rows, and 6,586 remaining rows. Record exact new full mappings, partial
mappings, unresolved rows, pass count, early-stop state, backend requests, and confidence
distribution.

- [ ] **Step 5: Inspect rendered workbook previews**

Use the `spreadsheets:Spreadsheets` skill and the bundled spreadsheet runtime to render
representative previews from every changed visible sheet. Inspect destination columns,
notes, fills, wrapped text, row heights, frozen panes, hidden tabs, and obvious formula or
layout damage. If a preview exposes a semantic or layout problem, fix the code through a
new failing test and repeat the run to a new output filename.

- [ ] **Step 6: Final verification and handoff**

Run:

```bash
cd agent
git status --short
git diff main...HEAD --check
ruff check src tests evals dct
ruff format --check src tests evals dct
mypy src
PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1 python3 -m pytest tests -m 'not live' -q
```

Expected: clean tracked worktree, no diff whitespace errors, and all quality gates pass.
Hand off the output workbook with exact counts, model `gpt-5.6-sol`, actual pass count,
confidence policy, structural verification results, and any residual limitations. Do not
claim publication or create a PR unless the user separately requests it.
