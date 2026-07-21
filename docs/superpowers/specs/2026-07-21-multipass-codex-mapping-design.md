# Multi-Pass Codex Mapping Design

**Date:** 2026-07-21  
**Status:** Approved design, pending written-spec review  
**Scope:** Shared mapping core and mapping CLI only

## Context

The mapping pipeline currently performs one deterministic sweep and, when enabled,
one model-assisted sweep. The model lane only handles sections with one destination
column. It silently leaves responses below 50% confidence or with no match unchanged,
so the workbook does not explain why those rows remain unmapped. Two-column cascading
sections are skipped entirely.

This does not meet the intended workflow: revisit the workbook in dependency order,
map every destination that reaches at least 50% confidence, record confidence in the
notes, and explain every destination that remains below the threshold.

The Dania Beach workbook is the first acceptance workbook for the corrected behavior.
The comparison run will use Codex with model `gpt-5.6-sol` through the authenticated
Codex desktop CLI.

## Goals

1. Run at most five dependency-aware mapping passes and stop early when a pass makes
   no progress.
2. Apply deterministic and model decisions at confidence greater than or equal to
   50%, including the exact 50% boundary.
3. Record confidence and a concise rationale for every automatic destination value.
4. Record confidence and a specific reason for every unresolved destination after the
   final pass.
5. Resolve cascading two-column sections parent-first, then constrain the child to the
   valid candidates under the selected parent.
6. Preserve all existing human-entered destination values and notes.
7. Add Codex as a reusable mapping backend without removing Anthropic or Bedrock.
8. Preserve the verified, atomic XLSX writeback guarantees in the shared core.
9. Produce enough per-pass reporting to compare models on the same workbook later.

## Non-Goals

- Adding an HTTP service.
- Changing the guidance/chat backend behavior.
- Inventing dependencies that are not represented by workbook destination columns or
  cascading pick lists.
- Automatically accepting destinations below 50% confidence.
- Replacing or normalizing existing human mappings.
- Publishing generated client workbooks into Git.

## Considered Approaches

### A. Reusable Codex mapping backend in the shared core — selected

Add a backend-neutral structured-mapping interface, retain Anthropic and Bedrock
adapters, and add a Codex CLI adapter. The orchestration service owns the five-pass
state machine. This exercises the same production path that future projects and model
comparisons will use.

### B. One-off Codex proposal script

Generate an external proposal JSON file and feed it into the existing apply command.
This is quicker for one workbook but would not repair the skipped multi-column logic,
the absent low-confidence notes, or the lack of pass-level reporting.

### C. Direct OpenAI API adapter

Call the Responses API from Python. This would be a clean hosted integration, but the
current environment has no `OPENAI_API_KEY`. It would also test a different
authentication and execution path than the Codex run requested for this comparison.

## Architecture

### Structured mapping backend

Introduce a mapping-specific protocol whose input contains:

- section identity;
- destination stage, such as `single`, `parent`, or `child`;
- the exact pending source rows;
- the bounded candidate list;
- any already-resolved dependency values;
- source-system context when a project provides it.

The output remains a strict object containing one decision per requested source:

- source identifier;
- selected candidate or null;
- confidence from 0 through 1;
- concise rationale.

All backend output passes through one local validation gate before it can affect a
workbook. The gate rejects missing or duplicate sources, extra fields, invalid
confidence values, unknown destination values, wrong cardinality, and cascade
violations.

Anthropic and Bedrock retain their current structured-output implementation behind the
new protocol. Codex implements the same protocol with a subprocess adapter.

### Codex adapter

The adapter discovers the executable in this order:

1. an explicit `CONVERSION_AGENT_CODEX_EXECUTABLE` value;
2. the current macOS Codex app binary;
3. `codex` on `PATH`.

It invokes `codex exec` with:

- an explicit model;
- ephemeral history;
- project rules ignored;
- read-only sandboxing;
- a temporary empty working directory;
- a JSON Schema supplied through `--output-schema`;
- a final-response file supplied through `--output-last-message`;
- arguments passed as an argv list and mapping content passed on standard input;
- a bounded timeout and captured output.

The adapter never uses `shell=True`. Authentication remains owned by the Codex CLI;
the application does not read or copy Codex credentials. Temporary prompt/schema/result
files are removed after each request. Errors are translated to the existing typed
backend error contract without exposing prompt content or credentials.

Codex batches may be larger than the existing Anthropic batch size to avoid paying CLI
startup/context overhead for thousands of tiny requests, but every batch remains
bounded and schema-validated. Batch size is an implementation constant covered by
tests, not a workbook semantic.

## Multi-Pass State Machine

The service loads and validates the source workbook once, then builds an in-memory
resolution state for every destination cell that is not human-populated.

### Initial deterministic lane

The deterministic matcher runs first. Its complete matches are accepted at 100%
confidence. Its notes use the same confidence-bearing contract as model matches, for
example:

`mapped (100%): deterministic normalized+subset match`

Two-column deterministic matches remain atomic when both values can already be
resolved safely.

### Model passes

The model lane then makes up to five workbook-wide passes:

1. Single-destination sections request their unresolved destination directly.
2. Two-destination sections request the parent destination first.
3. A parent at or above 50% is retained in the resolution state and narrows the child
   candidates through the workbook cascade.
4. A later pass requests the child only after the parent is resolved.
5. A child at or above 50% completes the pair. If the child remains unresolved, the
   accepted parent can still be written because it independently met the threshold.
6. Rows are not repeatedly sent to the model when neither their input nor dependency
   context has changed.

A pass counts progress when it resolves at least one previously unresolved destination
cell. The run stops after the fifth pass or when a complete pass resolves no new cells.
Low-confidence decisions remain provisional until the engine has exhausted relevant
dependency changes, preventing an early blocker note from hiding a value that becomes
resolvable later.

The 50% comparison is inclusive: `confidence >= 0.50` maps; `confidence < 0.50` does
not.

### Finalization

After the last pass, the engine converts resolution state into workbook proposals.
Notes describe the final row outcome:

- Complete model mapping: `mapped (NN%): <rationale>`
- Partial cascading mapping: `parent mapped (NN%); child unmapped (NN%): <reason>`
- No accepted destination: `unmapped (NN%): <reason>`
- Dependency not resolved: `unmapped (NN%): requires <parent destination> first; <reason>`

The row note uses the lowest confidence among values needed for a complete multi-column
mapping, while retaining parent and child confidence in a partial-result note. Rationale
text is length-bounded before writeback.

If a model returns null, it must still provide a confidence and rationale. If a backend
fails for a batch after configured retries, the run fails without publishing a partial
workbook. It does not mislabel a backend failure as a semantic no-match.

## Preservation and Writeback

Human-entered destination cells are immutable. Existing human notes are also immutable
unless a future, explicit overwrite workflow says otherwise. Automatic notes are added
only where the note cell is empty.

The existing ZIP-level XLSX editor remains the only write path. It will continue to:

- create a separate output workbook;
- preserve package members, hidden sheets, lookup specifications, data-validation
  extensions, formulas, and unrelated worksheet XML;
- apply destination and note changes together to a temporary file;
- verify expected edits before atomically replacing the requested output path.

Partial cascading results write only accepted destination cells; blank unresolved
destinations are not materialized as empty-cell edits.

## Configuration and CLI

The mapping CLI adds `codex` to `--backend` and accepts:

- `--model`, used for the explicit model choice;
- `--max-passes`, defaulting to 5 and constrained to 1 through 5;
- `CONVERSION_AGENT_CODEX_EXECUTABLE` for executable override.

For the Dania Beach comparison run the effective selection is:

```text
--llm --backend codex --model gpt-5.6-sol --max-passes 5
```

Existing Anthropic and Bedrock commands remain valid. Guidance commands do not gain a
Codex backend in this change; selecting Codex outside mapping returns a typed settings
or backend error.

## Reporting

`MappingReport` will retain its existing totals and add structured pass data:

- pass number;
- newly resolved destination cells;
- newly completed rows;
- deferred rows;
- backend requests;
- early-stop indication;
- final fully mapped, partially mapped, and unresolved row counts.

The human-readable CLI report prints this information without exposing workbook source
values. This allows the same workbook to be run with another model and compared on
coverage, confidence distribution, unresolved reasons, request count, and pass count.

## Testing Strategy

Implementation follows test-driven development. Network-free tests use fake structured
backends and temporary workbook fixtures.

Required behavior tests include:

1. Exactly 50% confidence is accepted and 49.999% is not.
2. A single-destination mapping records confidence and rationale.
3. A cascading parent resolves before its child and constrains the child candidates.
4. A parent can be written when the child remains below threshold.
5. A later pass resolves a value after its dependency changes.
6. The engine stops early on no progress and never exceeds five passes.
7. Every final unresolved row receives a confidence-bearing reason when its note cell
   is available.
8. Existing human destinations and notes are never overwritten.
9. Invalid, duplicate, extra, out-of-pick-list, non-finite, and cascade-breaking model
   outputs fail before mutation.
10. Codex subprocess invocation uses an argv list, read-only/ephemeral controls,
    schema-constrained output, timeout handling, and typed redacted errors.
11. Anthropic and Bedrock compatibility tests continue to pass.
12. CLI parsing, defaults, invalid pass counts, and report rendering are covered.
13. Atomic workbook verification covers partial destination writes and reason-only
    notes.

The final verification suite includes Ruff, Ruff formatting, mypy, all non-live pytest
tests, an offline wheel build, and installed-wheel CLI/resource smoke tests.

## Dania Beach Acceptance Run

Input:

`/Users/nick.thomason/Downloads/Copy of MappingDoc_DaniaBeach_07172026.xlsx`

The source remains untouched. The run writes a new workbook under the existing Dania
Beach output directory with a Codex/model/pass-specific filename. Acceptance checks:

1. The command completes through the new shared-core and CLI path.
2. No destination below 50% confidence is written.
3. Every new destination has a confidence-bearing note.
4. Every final unresolved row with an available empty notes cell has a specific
   confidence-bearing reason.
5. Parent/child values obey the workbook cascade.
6. Existing human mappings and notes are byte-for-byte preserved.
7. Workbook package membership, hidden sheets, lookup specification, validations,
   formulas, and unrelated cells pass structural verification.
8. The final report is compared with the prior deterministic result: 6,739 rows,
   153 mapped rows after the reviewed deterministic pass, and 6,586 remaining rows.

## Completion Criteria

The change is complete when the implementation and offline verification pass, the live
Codex run produces a structurally valid Dania Beach workbook, and the final report
states the exact model, pass count, mapping coverage, partial mappings, unresolved
reasons, and any operational limitations observed during the comparison.
