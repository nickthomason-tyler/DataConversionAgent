"""Provider-neutral structured mapping contracts and provider implementations."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, Protocol

from ..core.errors import BackendError, WorkbookError
from ..core.settings import AppSettings
from ..guidance.backends import AnthropicBackendFactory, run_with_retries

MAX_CANDIDATES = 500
MAX_CODEX_RESULT_BYTES = 4 * 1024 * 1024
CODEX_APP_EXECUTABLE = Path("/Applications/ChatGPT.app/Contents/Resources/codex")
CODEX_ENV_PASSTHROUGH = frozenset(
    {
        "ALL_PROXY",
        "CODEX_ACCESS_TOKEN",
        "CODEX_HOME",
        "HOME",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "NO_COLOR",
        "NO_PROXY",
        "OPENAI_API_KEY",
        "PATH",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TMPDIR",
        "USER",
        "all_proxy",
        "https_proxy",
        "http_proxy",
        "no_proxy",
    }
)


@dataclass(frozen=True)
class MappingBatchRequest:
    section_key: str
    stage: Literal["single", "parent", "child"]
    sources: tuple[str, ...]
    candidates: tuple[str, ...]
    source_system: str | None
    dependencies: Mapping[str, str]
    # Optional context aligned to ``sources``.  ``sources`` stays the row
    # identity (and the ledger key); these only shape what the model reads.
    source_values: tuple[tuple[str, ...], ...] = field(default=())
    source_headers: tuple[str, ...] = field(default=())
    target_header: str | None = None
    # What ``related_section`` decided for the same legacy record, per source:
    # destination column header -> value, or None where it found no match.
    # Unlike the fields above this is part of the question, so it is also part
    # of the ledger key.
    related: Mapping[str, Mapping[str, str | None]] = field(default_factory=dict)
    related_section: str | None = None


@dataclass(frozen=True)
class MappingDecision:
    source: str
    match: str | None
    confidence: float
    rationale: str
    # Why a row was left blank ("NO GOOD MATCH", "USER INPUT NEEDED"); the
    # resolver derives one when the backend does not say.
    flag: str | None = None


class Unanswered(MappingDecision):
    """A backend's way to say it has no answer for one item yet; never persisted."""


class StructuredMappingBackend(Protocol):
    batch_size: int

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]: ...


class MappingBackendFactory(Protocol):
    def create(self) -> StructuredMappingBackend: ...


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
                    "required": ["id", "match", "confidence", "rationale"],
                    "properties": {
                        "id": {"type": "integer"},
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
    if not request.sources or any(
        not isinstance(source, str) or not source.strip() for source in request.sources
    ):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: sources must be non-empty text"
        )
    if len(set(request.sources)) != len(request.sources):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: sources must be unique"
        )
    if not isinstance(request.dependencies, Mapping):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: dependencies must be a map"
        )
    if request.dependencies:
        if set(request.dependencies) != set(request.sources):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: dependencies must "
                "match the exact pending sources"
            )
        if any(
            not isinstance(parent, str) or not parent.strip()
            for parent in request.dependencies.values()
        ):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: dependencies must "
                "have nonblank parent values"
            )
    elif request.stage == "child":
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: child dependencies must "
            "match the exact pending sources"
        )
    if not set(request.related) <= set(request.sources):
        raise WorkbookError(
            f"Invalid model proposal batch for {request.section_key}: related decisions must "
            "belong to the pending sources"
        )
    if not request.candidates or any(
        not isinstance(candidate, str) or not candidate.strip() for candidate in request.candidates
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

    by_id: dict[int, MappingDecision] = {}
    required = {"id", "match", "confidence", "rationale"}
    for index, item in enumerate(mappings):
        mapping = _as_mapping(item)
        if mapping is None or set(mapping) != required:
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: mapping {index} has "
                "invalid fields"
            )
        row_id = mapping["id"]
        match = mapping["match"]
        confidence = mapping["confidence"]
        rationale = mapping["rationale"]
        if (
            isinstance(row_id, bool)
            or not isinstance(row_id, int)
            or not 0 <= row_id < len(request.sources)
            or row_id in by_id
        ):
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: response ids must be "
                "the exact unique pending row ids"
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
        if not isinstance(rationale, str) or not rationale.strip():
            raise WorkbookError(
                f"Invalid model proposal batch for {request.section_key}: rationale must be "
                "nonblank text"
            )
        rationale = rationale.strip()
        by_id[row_id] = MappingDecision(
            request.sources[row_id], match, float(confidence), rationale
        )

    return tuple(by_id[row_id] for row_id in range(len(request.sources)))


def decisions_payload(
    decisions: tuple[MappingDecision, ...], request: MappingBatchRequest
) -> dict[str, object]:
    """Express typed decisions in the wire shape so one validator covers every backend."""
    ids = {source: index for index, source in enumerate(request.sources)}
    return {
        "mappings": [
            {
                "id": ids.get(decision.source, -1),
                "match": decision.match,
                "confidence": decision.confidence,
                "rationale": decision.rationale,
            }
            for decision in decisions
        ]
    }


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
                        "content": build_batch_prompt(request),
                    }
                ],
            ),
            retries=self.retries,
        )
        return validate_batch_result(response.parsed_output, request=request)


def _wire_items(request: MappingBatchRequest) -> list[dict[str, object]]:
    labelled = len(request.source_values) == len(request.sources) and bool(request.source_headers)
    items: list[dict[str, object]] = []
    for index, source in enumerate(request.sources):
        item: dict[str, object] = {"id": index, "source": source}
        if labelled:
            values = request.source_values[index]
            item["source"] = {
                header: value
                for header, value in zip(request.source_headers, values)
                if value.strip()
            }
        dependency = request.dependencies.get(source)
        if dependency is not None:
            item["dependency"] = dependency
        if source in request.related:
            item["related"] = dict(request.related[source])
        items.append(item)
    return items


_BATCH_INSTRUCTION = (
    "Map every item to one candidate or null. Answer each item by its id. Return only JSON "
    "matching the supplied schema."
)


def prompt_fingerprint(source_system: str | None) -> str:
    """Identify the instructions a decision was made under; a changed prompt is a new question."""
    from .llm import build_system_prompt

    text = build_system_prompt(source_system) + "\x00" + _BATCH_INSTRUCTION
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def build_batch_prompt(request: MappingBatchRequest) -> str:
    """Serialize one bounded mapping request for a structured CLI invocation."""
    document: dict[str, object] = {
        "section": request.section_key,
        "stage": request.stage,
        "source_system": request.source_system,
    }
    if request.target_header:
        document["target_column"] = request.target_header
    if request.related and request.related_section:
        document["related_section"] = request.related_section
    document["items"] = _wire_items(request)
    document["candidates"] = request.candidates
    return f"{_BATCH_INSTRUCTION}\nRequest:\n" + json.dumps(document, ensure_ascii=False)


def _executable_failure(path: Path | None, reason: BaseException | None = None) -> BackendError:
    detail = reason or FileNotFoundError(str(path) if path is not None else "codex")
    error = BackendError(
        "Codex executable is missing or not executable. Re-run with --debug for details."
    )
    error.__cause__ = detail
    return error


def _validate_codex_executable(path: Path) -> Path:
    try:
        if not path.is_file():
            raise FileNotFoundError(str(path))
        if not os.access(path, os.X_OK):
            raise PermissionError(str(path))
    except OSError as exc:
        raise _executable_failure(path, exc)
    return path


def discover_codex_executable(configured: Path | None) -> Path:
    """Find and validate the Codex CLI using the documented precedence order."""
    if configured is not None:
        return _validate_codex_executable(configured)
    if CODEX_APP_EXECUTABLE.exists():
        return _validate_codex_executable(CODEX_APP_EXECUTABLE)
    discovered = shutil.which("codex")
    if discovered is not None:
        return _validate_codex_executable(Path(discovered))
    raise _executable_failure(None)


def _codex_environment() -> dict[str, str]:
    """Retain only transport/auth essentials; never expose ambient project secrets."""
    return {key: value for key, value in os.environ.items() if key in CODEX_ENV_PASSTHROUGH}


@dataclass(frozen=True)
class _CodexFeature:
    name: str
    status: str
    enabled: bool


def _parse_codex_features(output: str) -> tuple[_CodexFeature, ...]:
    """Parse ``codex features list`` without assuming a fixed feature catalogue."""
    if not isinstance(output, str) or not output.strip():
        raise ValueError("empty feature inventory")
    features: list[_CodexFeature] = []
    names: set[str] = set()
    for line_number, line in enumerate(output.splitlines(), start=1):
        parts = line.split()
        if len(parts) < 3 or parts[-1] not in {"true", "false"}:
            raise ValueError(f"malformed feature inventory line {line_number}")
        name = parts[0]
        if not name.replace("_", "").isalnum() or name in names:
            raise ValueError(f"invalid feature inventory name on line {line_number}")
        status = " ".join(parts[1:-1])
        if not status:
            raise ValueError(f"missing feature status on line {line_number}")
        features.append(_CodexFeature(name, status, parts[-1] == "true"))
        names.add(name)
    return tuple(features)


def _feature_preflight_error(reason: str) -> BackendError:
    """Create a diagnostic-safe error whose cause contains no command output or paths."""
    error = BackendError("Codex feature safety preflight failed. Re-run with --debug for details.")
    error.__cause__ = RuntimeError(reason)
    return error


class CodexMappingBackend:
    """Structured mapping adapter for an isolated, read-only Codex CLI process."""

    def __init__(
        self,
        executable: Path,
        model_id: str,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        feature_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        timeout_seconds: int = 300,
        batch_size: int = 250,
        retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.executable = _validate_codex_executable(executable)
        self.model_id = model_id
        self.runner = runner
        self.feature_runner = feature_runner
        self.timeout_seconds = timeout_seconds
        self.batch_size = batch_size
        self.retries = retries
        self.sleep = sleep

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        _validate_request(request, batch_size=self.batch_size)
        disabled_features = self._verified_disabled_features()
        prompt = build_batch_prompt(request)
        for attempt in range(self.retries + 1):
            try:
                result = self._run_once(request, prompt, disabled_features)
            except subprocess.TimeoutExpired as exc:
                if attempt < self.retries:
                    self.sleep(2**attempt)
                    continue
                raise BackendError(
                    "Codex mapping request timed out. Re-run with --debug for details."
                ) from exc
            except FileNotFoundError as exc:
                raise _executable_failure(self.executable, exc)
            except OSError as exc:
                raise BackendError(
                    "Codex mapping process could not start. Re-run with --debug for details."
                ) from exc

            if result.returncode == 0:
                return validate_batch_result(result.payload, request=request)

            process_error = subprocess.CalledProcessError(
                result.returncode,
                result.argv,
                output=result.stdout,
                stderr=result.stderr,
            )
            if attempt < self.retries:
                self.sleep(2**attempt)
                continue
            raise BackendError(
                "Codex mapping process failed. Re-run with --debug for details."
            ) from process_error
        raise AssertionError("Codex retry loop exited unexpectedly")

    def _feature_inventory(self, argv: list[str]) -> tuple[_CodexFeature, ...]:
        try:
            completed = self.feature_runner(
                argv,
                text=True,
                capture_output=True,
                check=False,
                timeout=self.timeout_seconds,
                shell=False,
                env=_codex_environment(),
            )
        except subprocess.TimeoutExpired:
            raise _feature_preflight_error("feature inventory command timed out")
        except OSError:
            raise _feature_preflight_error("feature inventory command could not start")
        if completed.returncode != 0:
            raise _feature_preflight_error("feature inventory command returned a failure status")
        try:
            return _parse_codex_features(completed.stdout)
        except ValueError:
            raise _feature_preflight_error("feature inventory was malformed")

    def _verified_disabled_features(self) -> tuple[str, ...]:
        initial = self._feature_inventory([str(self.executable), "features", "list"])
        # Removed switches can reject explicit overrides because no runtime
        # capability remains.  Every other recognized feature, including
        # deprecated and currently-off entries, is forced off so a later
        # default cannot open a tool boundary between inventory and inference.
        disabled = tuple(feature.name for feature in initial if feature.status != "removed")
        verification_argv = [str(self.executable)]
        for feature in disabled:
            verification_argv.extend(("--disable", feature))
        verification_argv.extend(("features", "list"))
        verified = self._feature_inventory(verification_argv)
        verified_by_name = {feature.name: feature for feature in verified}
        if any(name not in verified_by_name for name in disabled):
            raise _feature_preflight_error("verified feature inventory was incomplete")
        if any(feature.enabled and feature.status != "removed" for feature in verified):
            raise _feature_preflight_error("verified feature inventory retained an enabled feature")
        return disabled

    def _run_once(
        self, request: MappingBatchRequest, prompt: str, disabled_features: tuple[str, ...]
    ) -> _CodexProcessResult:
        with TemporaryDirectory(prefix="conversion-agent-codex-") as temporary:
            root = Path(temporary)
            schema_path = root / "schema.json"
            result_path = root / "result.json"
            workspace = root / "workspace"
            workspace.mkdir()
            schema_path.write_text(
                json.dumps(_schema(request.candidates)),
                encoding="utf-8",
            )
            argv = [
                str(self.executable),
                "exec",
                "--ephemeral",
                "--ignore-rules",
                "--ignore-user-config",
                "--strict-config",
            ]
            for feature in disabled_features:
                argv.extend(("--disable", feature))
            argv.extend(
                [
                    "--sandbox",
                    "read-only",
                    "--skip-git-repo-check",
                    "--model",
                    self.model_id,
                    "--cd",
                    str(workspace),
                    "--output-schema",
                    str(schema_path),
                    "--output-last-message",
                    str(result_path),
                    "-",
                ]
            )
            completed = self.runner(
                argv,
                input=prompt,
                text=True,
                capture_output=True,
                check=False,
                timeout=self.timeout_seconds,
                shell=False,
                env=_codex_environment(),
            )
            if completed.returncode != 0:
                return _CodexProcessResult(
                    completed.returncode,
                    argv,
                    completed.stdout,
                    completed.stderr,
                    None,
                )
            payload = self._load_result_file(result_path)
            return _CodexProcessResult(
                completed.returncode,
                argv,
                completed.stdout,
                completed.stderr,
                payload,
            )

    @staticmethod
    def _load_result_file(result_path: Path) -> object:
        if not result_path.is_file():
            missing_error = FileNotFoundError(str(result_path))
            raise BackendError(
                "Codex mapping process did not produce an output. Re-run with --debug for details."
            ) from missing_error
        try:
            size = result_path.stat().st_size
        except OSError as exc:
            raise BackendError(
                "Codex mapping process could not read its output. Re-run with --debug for details."
            ) from exc
        if size > MAX_CODEX_RESULT_BYTES:
            size_error = ValueError(f"Codex result was {size} bytes")
            raise BackendError(
                "Codex mapping output exceeded the 4 MiB limit. Re-run with --debug for details."
            ) from size_error
        try:
            return json.loads(result_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise BackendError(
                "Codex mapping process returned invalid JSON. Re-run with --debug for details."
            ) from exc
        except OSError as exc:
            raise BackendError(
                "Codex mapping process could not read its output. Re-run with --debug for details."
            ) from exc


@dataclass(frozen=True)
class _CodexProcessResult:
    returncode: int
    argv: list[str]
    stdout: str
    stderr: str
    payload: object


def create_mapping_backend(settings: AppSettings) -> StructuredMappingBackend:
    """Create the configured mapping backend without leaking provider checks into services."""
    if settings.backend == "codex":
        return CodexMappingBackend(
            discover_codex_executable(settings.codex_executable),
            settings.model,
            retries=settings.backend_retries,
        )
    provider = AnthropicBackendFactory(settings)
    return AnthropicMappingBackend(
        client=provider.create(),
        model_id=provider.model_id,
        retries=settings.backend_retries,
    )


@dataclass(frozen=True)
class SettingsMappingBackendFactory:
    settings: AppSettings

    def create(self) -> StructuredMappingBackend:
        return create_mapping_backend(self.settings)
