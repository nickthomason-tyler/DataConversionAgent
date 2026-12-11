# EPL Conversion Guidance Agent

The conversion agent is a project-isolated, internal Q&A and mapping copilot
for EPL (EnerGov / Permitting & Licensing) conversions. It packages governed
shared DCT and conversion knowledge while keeping real client artifacts outside
Git, in an approved projects root.

## Install and run

For development, install the package and its local quality tools:

```bash
cd agent
pip install -e ".[dev]"
export CONVERSION_AGENT_PROJECTS_ROOT=/approved/path/to/projects
conversion-agent example-client
```

The checked-in `clients/example-client` project remains a development fallback,
so the legacy module command continues to work from this checkout:

```bash
python -m conversion_agent.cli example-client
```

Use an explicit root to override the environment for one command:

```bash
conversion-agent example-client --projects-root /approved/path/to/projects
conversion-map input.xlsx output.xlsx --project example-client --llm
```

`--projects-root` takes precedence over `CONVERSION_AGENT_PROJECTS_ROOT`, which
takes precedence over the source-checkout example project. An installed wheel
has no fallback client storage: configure an approved external root before
loading a project.

The mapping and proposal interfaces retain their module forms and positional
arguments:

```bash
python -m conversion_agent.mapping.cli input.xlsx output.xlsx --rules rules.yaml
python -m conversion_agent.mapping.apply input.xlsx proposals.json output.xlsx
```

The equivalent console scripts are `conversion-map` and `conversion-apply`.
`conversion-map` also accepts additive `--project`, `--projects-root`,
`--backend`, `--model`, and `--debug` flags; it only calls a model with `--llm`.

## Model-assisted mapping

The Codex backend is mapping-only: use it through `conversion-map` to propose
crosswalk values. It is not a backend for the `conversion-agent` guidance CLI.
For an explicit Codex mapping run, select the backend and model alongside
`--llm`:

```bash
conversion-map input.xlsx output.xlsx \
  --llm \
  --backend codex \
  --model gpt-5.6-sol \
  --max-passes 5
```

`--max-passes` accepts one through five passes (and defaults from
`CONVERSION_AGENT_MAPPING_MAX_PASSES`, which is five). Resolution stops early
after a complete pass makes no progress, so five is a hard maximum rather than
a required number of requests.

For a two-column cascading destination, the resolver maps the parent first,
then offers only that parent's configured child candidates. This parent-first
cascade prevents a child from being accepted without its destination parent.
Every proposed row receives a confidence and reason note. A model value is
accepted at the inclusive threshold `confidence >= 50%`; lower-confidence
values remain unmapped with their reason recorded for review.

The mapping adapter discovers Codex in this order: the executable set by
`CONVERSION_AGENT_CODEX_EXECUTABLE`, the Codex desktop-app executable, then a
`codex` executable on `PATH`. The override must name an executable file; use
`--debug` to reveal discovery or subprocess details when a mapping request
fails.

Codex mapping uses **tool-disabled structured inference**. Each request runs
`codex features list` before sending workbook content, dynamically disables
every recognized non-removed feature (including `plugins`, `remote_plugin`,
shell/unified execution, browser/computer control, and future features), and
then verifies that the outgoing inventory has no enabled non-removed feature.
Removed entries are skipped because they expose no runtime capability and their
obsolete flags can be rejected by newer CLIs. A failed or malformed inventory,
or any feature that remains enabled, stops the request before inference. The
verified invocation uses strict configuration, ignores user/project rules and
user configuration, and retains the read-only sandbox as defense in depth. The
child process receives a **sanitized subprocess environment** containing only
the home/auth and network/transport values needed by the Codex CLI; arbitrary
project and host environment variables are not inherited. Desktop ChatGPT
authentication remains owned by Codex and is neither read nor copied by the
mapping application.

## Reproducible runs

A model call is not repeatable, so the mapper remembers its decisions. Every
`--llm` run reads and appends to a **decision ledger**
(`mapping_decisions.jsonl` in the project folder with `--project`, otherwise
`<input>.decisions.jsonl` beside the input workbook; `--ledger PATH` overrides,
`--no-ledger` disables). A row the ledger already answers is not sent to the
model again, so a second run over the same workbook produces the same output
and costs nothing. The ledger is appended after every batch, which makes an
interrupted run resumable: re-run the same command and it continues.

A ledger entry is reused only for the exact question it answered: the same
section, stage, source row, parent dependency, candidate list, column headers
and prompt. Change any of those and that row is asked again.

After a consultant reviews an output workbook, feed it back:

```bash
conversion-learn reviewed.xlsx --project example-city
```

Every completely filled row whose values are valid for the workbook's pick
lists becomes a **confirmed** mapping. Confirmed mappings outrank the
deterministic and model lanes on every later run. Run this only on a workbook
that has actually been reviewed: unreviewed model proposals left in it are
confirmed too.

Resolution order: existing cell, confirmed mapping, deterministic match,
ledger decision, live model call.

Each run also writes `<output>.manifest.json`: engine version and commit,
backend and model, input checksum, ledger reuse versus new model decisions,
and per-section counts. Keep it with the workbook you deliver.

Map part of a workbook with `--sections`, which takes `Tab::Title` patterns
(case-insensitive, wildcards allowed, comma-separated or repeated):

```bash
conversion-map input.xlsx output.xlsx --llm --project example-city \
  --sections "Permits::Permit Type Class,Plans::Plan Type Class"
```

A model failure no longer aborts the run. Identical source rows are sent once,
the model answers by row id, a rejected batch is halved down to the offending
row, and that row is written as `unmapped (0%): not evaluated: <reason>`.
After three consecutive backend errors the mapper stops calling the model,
still writes the workbook, and prints a warning; re-running resumes.

### Passes at a falling confidence floor

`--min-confidence` sets the floor below which a model proposal is left blank.
Start strict, review, then lower it; stored decisions are reused, so each
later pass costs no model calls:

```bash
conversion-map input.xlsx pass1.xlsx --llm --project example-city --min-confidence 0.9
conversion-map input.xlsx pass2.xlsx --llm --project example-city --min-confidence 0.7
conversion-map input.xlsx pass3.xlsx --llm --project example-city --min-confidence 0.5
```

### What the notes column says

| Note | Meaning |
|---|---|
| `auto (exact)` | deterministic match; no model involved |
| `confirmed: project ledger` | a mapping a consultant approved earlier |
| `proposed (86%): reason` | model proposal at or above the floor |
| `NO GOOD MATCH — reason` | nothing configured fits; usually a configuration gap |
| `USER INPUT NEEDED — reason` | a candidate exists but a person must choose, for example the best candidate was below the floor |
| `NOT EVALUATED — reason` | the backend gave no usable answer; re-run to retry |

On two-column sections the note names the blocking part
(`NO GOOD MATCH — child: …`, `USER INPUT NEEDED — parent: …`). Every blank
row carries one of these codes, so the notes column can be filtered into a
review list.

### Decisions carried between sections

A fee section lists the legacy permit type, its sub type and the fee. The type
section on the same tab lists the same type and sub type. When one section's
source columns extend another's like this, the mapper links them:

- Rows of the longer section wait until the related row is decided, whether a
  person filled it, an exact match claimed it, or the model answered (or
  declined) it.
- The related decision is sent with each row as `related`, for example
  `{"Permit Type": "Building Commercial", "Work Class": null}`. `null` means the
  related section found no match. It is context for the model, not a
  restriction on the pick list.
- The related decision is part of the ledger key. Change how a legacy type is
  mapped and its fee rows are asked again; leave it alone and they are reused.

The report lists each link (`linked: Permits::Permit Fee Type uses
Permits::Permit Type Class`) and, per pass, how many rows were waiting. With
`--sections`, a related section that is not being mapped still supplies
whatever the workbook holds for it. Pending requests written by `--answers`
show the same `related` values.

### Answering from a file instead of a live model

`--answers answers.jsonl` takes decisions from a file. This lets an agent
session or a person act as the model while every answer still passes the
pick-list and cascade checks. One JSON object per line:

```json
{"section": "Permits::Permit Fee Type", "stage": "parent", "source": "SGN | SIGN PERMIT | SIGN FEE", "match": "Sign", "confidence": 0.9, "rationale": "Sign permit fee schedule"}
{"section": "Permits::Permit Fee Type", "stage": "child", "source": "SGN | SIGN PERMIT | SIGN FEE", "dependency": "Sign", "match": null, "confidence": 0.4, "flag": "USER INPUT NEEDED", "rationale": "two fees fit"}
```

`stage` is `single` for one-column sections, otherwise `parent` then `child`;
a child answer names the parent it was written for in `dependency`. `source`
is the row's source cells joined with ` | `. Rows the file does not cover are
written to `answers.pending.jsonl` with their candidates, so the next round
can be answered and the command re-run. The answers file is the durable
record for those rows: a corrected answer takes effect on the next run.

## Project layout

Keep each real project as a direct child of the approved projects root. Do not
commit client workbooks, profiles, or overlay knowledge to this repository.

```text
/approved/path/to/projects/
└── example-client/
    ├── project.yaml                 # required
    ├── mapping_workbook.csv         # optional until mapping work begins
    ├── profile_summary.json          # optional until profiling completes
    └── knowledge/                    # optional Markdown-only project overlay
        └── local-rule.md
```

`project.yaml` uses schema version 1. `client_name`, `source_system`, `phase`,
and a unique non-empty `in_scope_entities` list are required. The lead and data
steward fields are optional. Older metadata that omits `schema_version` remains
compatible and is read as version 1.

```yaml
schema_version: 1
client_name: City of Exampleton
source_system: SQL Server (legacy permitting system)
phase: Mock 1
in_scope_entities: [permits, contacts, business_licenses]
conversion_lead: TBD
client_data_steward: TBD
```

The optional `knowledge/` overlay is for project-specific Markdown guidance.
It is searched only in that project session. Governed shared content cites as
`[source: <path> § <heading>]`; an overlay result is deliberately distinct:
`[project source: <project-id>/<path> § <heading>]` (that is,
`[project source: ...]`). Treat the latter as local project guidance, not a
shared standard. Equal-scoring shared results are returned before project-overlay results.

## Packaged shared resources

The wheel contains the canonical shared runtime corpus:

```text
src/conversion_agent/resources/data/
├── dct/dictionary.yaml
└── knowledge/
```

`ResourceCatalog` loads these resources from the installed package. To rebuild
the DCT dictionary from an approved DCT release, install the optional builder
dependency and run `dct/build_dictionary.py`; review the generated packaged
resource before committing it.

```bash
pip install -e ".[dct-build]"
python dct/build_dictionary.py DCT-DB_datatypes.xlsx DCT-DB.docx V2025.2.01
```

## Tests and evaluations

The default test suite never needs live credentials:

```bash
python -m pytest tests -m 'not live' -v
```

Live backend tests are opt-in and must run only in an explicitly configured
environment. The tests are always collected, then skip without the required
credential configuration, so the default offline suite never sends a network
request. Most Codex adapter coverage uses an offline fake subprocess runner. A
separate external-marker probe verifies the real production adapter cannot read
an arbitrary host file; it uses the existing Codex desktop login and does not
open or change a workbook. A real Codex workbook mapping remains a separate,
explicit acceptance action outside default CI and must use an approved
non-client workbook and separate output path.

```bash
python -m pytest -m live -v
ANTHROPIC_API_KEY=... python -m pytest tests/guidance/test_live_smoke.py -m live -v
CONVERSION_AGENT_LIVE_BEDROCK=1 CONVERSION_AGENT_BACKEND=bedrock AWS_REGION=us-east-1 python -m pytest tests/guidance/test_live_smoke.py -m live -v
CONVERSION_AGENT_LIVE_CODEX_SECURITY=1 python -m pytest tests/mapping/test_backends.py::test_live_codex_backend_cannot_read_an_external_marker -v
```

The Bedrock smoke command also requires a standard AWS credential source such
as `AWS_PROFILE` or `AWS_ACCESS_KEY_ID`; use the explicit normalized-exact
`CONVERSION_AGENT_LIVE_BEDROCK=1` opt-in when an instance role supplies those
credentials. To list these tests without contacting either backend, run
`python -m pytest --collect-only -m live`.

The golden-question runner uses the same settings, repository, resource catalog,
and guidance service as the CLI. It calls the live configured backend and writes
`evals/results.md` for SME review, so do not use it as an offline gate:

```bash
python evals/run_evals.py example-client --projects-root /approved/path/to/projects
```

For Bedrock, set `CONVERSION_AGENT_BACKEND=bedrock`, `AWS_REGION`, and standard
AWS credentials; the Anthropic backend uses its normal configured credentials.
Both backends are injected through the same service boundary.
