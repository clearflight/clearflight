# Release evidence

A run detail page answers "what happened" — stages, logs, artifacts, context. It does not answer
"**what do we record about this run**", because that question has a different answer per team: a
payment service wants the version, the package digest and the test verdict; a data pipeline wants
the row count, the window and the partition.

A **release evidence template** is a template an application administrator composes for one
pipeline. Every run of that pipeline grows a **Release evidence** tab showing the fields the
administrator chose, each with the place its value came from.

## The one rule

**Release evidence is never a store: every read rebuilds it from the run.** The code calls that a
projection and keeps the older word `ledger` in its table, route and service names; the screen does
not use it.

Reading the evidence writes nothing: no snapshot table, no copied values, no "publish the evidence"
step.
The template says *which* fields matter and *where each one comes from*; the values are resolved from
the run's existing records every time the tab is opened.

Three consequences, all deliberate:

- Re-running a step and refreshing the tab shows the new value — there is nothing cached to
  invalidate.
- Editing the template changes how **every** run of that pipeline reads, including finished ones.
  The template answers "what do we record about a release", not "what did we record that day".
- A permanent record is an export (the **Download** button, `/runs/{id}/ledger.md`), not a table.

## One evidence sheet per pipeline

`ledger_templates` is unique on `(application_id, workflow)`, and `workflow` is required. So:

- a run's tab comes from the template bound to **its** workflow name, or the tab does not exist;
- there is no application-wide fallback and no field-level merging — the evidence never shows a
  field the administrator of that pipeline did not choose;
- a pipeline nobody configured looks exactly as it did before this feature: no tab, no empty state,
  no "you could configure one" notice on somebody's failed build.

The editor's "new template" form lists only the pipelines that have no evidence template yet. A pipeline
that already has one is not offered; `POST /ledger-templates` answers `409` with the offending
workflow if two administrators race.

## Sources

A field is **one value from one place**. There is no expression language: no `{{ }}`, no filters, no
arithmetic, no conditionals. A computed value belongs in the pipeline, where the next stage can see
it too.

| source | `ref` means | where it is read |
|---|---|---|
| `run` | a whitelisted run attribute, or `params.<key>` | the run row |
| `var` | a context key | `run_contexts` rows with `scope='var'` — how the run was launched |
| `context` | a context key | `run_contexts` rows with `scope='step'` — what the steps wrote |
| `input` | a form field key | `run_contexts` rows with `scope='input'`; needs `stage` **and** `step` |
| `report` | a report field key | `step_reports` — what a step filed in `clearflight.report.json` |
| `artifact` | a path or glob | the `artifacts` table — **metadata only** |
| `literal` | the text itself | the template, verbatim |

`run` accepts only: `id`, `status`, `workflow`, `backend`, `actor`, `created_at`, `started_at`,
`finished_at`, `duration_ms`, `component`, `message`. A whitelist, not "whatever is on the row": a
template is user data, and a column added later must not become readable by accident.

### `context` vs `var`

`var` is the set of keys the run started with (workflow `vars`, run params, `ctx.run.*`). `context`
is what the steps added while running. Both are keyed the same way, so the source chooses which
layer you are reading — with `stage` and `step` set, the lookup is exact; with neither set, the
highest `seq` wins, which is the same rule `{{ key }}` follows inside a pipeline. A reader who knows
the yml can predict the evidence.

### `report`

`pick: value` (the default) copies the field's text; `pick: status` copies the producer's light
(`green` / `amber` / `red`) and forces `format: status`. `stage` narrows to one stage's report.

The evidence **copies** the light, it never grades anything itself. The overview tab remains the one
place that shows a whole run's report, and a field whose report key disappeared reads `missing`
instead of showing a stale colour. Whether to include report fields at all is decided per field —
a release sheet usually wants the verdict, a build-output sheet usually does not.

### `artifact`

`pick` reduces the match set: `path` (default), `size`, `sha256`, `count`, `exists`, or `all` (a list
of files rendered inside one field). `stage` filters by the stage that collected the file.

Patterns use the same glob semantics as `artifacts:` in the yml (`*`, `?`, `**`). The stored path
carries its collection prefix (the stage name or the step id), so a pattern is matched against both
the full path and the path with that first segment removed: `dist/*.tar.gz` finds
`build/dist/app-1.0.0.tar.gz`. On a re-run the same path can appear twice; the latest row wins,
matching the Artifacts tab.

The file body is **never** read. The evidence shows that a package exists and what it hashes to; it is
not a download channel, so a path cannot be used to read something that was not meant to be read.

## Field properties

| property | meaning |
|---|---|
| `key` | `^[a-z][a-z0-9_]{0,40}$`, unique in the template, immutable (renaming is remove + add) |
| `label` | what the reader sees, ≤60 characters |
| `source` / `ref` | see above |
| `stage` / `step` | narrowing; `step` requires `stage`; `input` requires both; `stage` is refused on `run` / `var` / `literal` |
| `pick` | `artifact` and `report` only |
| `format` | `text` / `number` / `status` / `time` / `duration` / `bytes` / `link` / `code` / `json` |
| `fallback` | what to draw when the value is missing: `dash` (`—`, default), `hide` (draw nothing), or a literal string ≤40 |
| `section` | which card it belongs to; `''` = an unlabelled first block |
| `width` | `half` (default) or `full` in a two-column section |
| `emphasis` | drawn larger — for the two or three values a reader must see first |
| `help` | ≤200 characters, a tooltip on the label |

## Missing values are normal

A skipped stage writes no context; a step may not have run yet; a report field may only appear on
failure paths. Each field therefore reports its own state:

| state | when | what is drawn |
|---|---|---|
| `ok` | resolved | the value |
| `missing` | the key or path is not in this run | the `fallback` |
| `truncated` | longer than 2,000 characters | the first 2,000 plus an ellipsis |
| `error` | the template is broken (unknown `run` field, escaped path) | the fallback, plus a warning line |

One broken field never blanks the page. The warnings collect into a muted line under the last
section — a missing artifact is information, not a failure of the run. One line per **missing
source**, not per field: a template may read the same place twice on purpose (a value and its
light, a size and its path), and a reader counting warnings should be counting causes. The count of
dashes on the page is separate (`stats.missing`, one per field); what a reader gets is a short,
localized line, the first three in the card and the rest in the tooltip.

## The run detail tab

The tab sits between **Artifacts** and **Audit**:

```
Overview · Logs 128 · Artifacts 3 · Release evidence · Audit · Context · Raw
```

It is drawn only when a template matched, and the evidence is fetched once, alongside the run and its
logs. Inside, each section is a card; each field shows its label in small caps, the value in the
largest text of the row, and a muted source line underneath (`artifact · dist/*.tar.gz · sha256`),
because "where did this number come from" is the first question a reader asks and answering it
should not need a hover. Only the parts that carry information are printed: a `var` names its key
(`var · app_name`), a `run` field does not repeat the source it already printed (`run · status`, not
`run · run.status`), a `literal` never echoes its own sentence, and a stage is dropped when a
prefix such as `approval/release_approval` has already named it.

Header actions: **Copy** (the Markdown table to the clipboard), **Download** (`<ledger>.md`), and —
for application administrators only — **Edit template**, which opens the editor with this workflow
selected.

The Markdown is `# display`, then `## section` and a `| Field | Value | Source |` table. It is the
form that survives a paste into a ticket or a release note; the JSON response is the form a script
reads.

## The editor (`#/ledger-templates`)

Same shape as the component template page: a list pane and an editor, because it is the same kind of
object — a schema somebody maintains.

- **Sections** are cards you can reorder; a section is one or two columns.
- **Field cards** collapse to `label · source · ref`; expanded they show every property above.
- **The `ref` control is a combobox** fed by `GET /ledger-templates/suggest?workflow=…`, which reads
  the workflow yml and its latest run. Typing a context key from memory is how a field ends up
  permanently empty with nothing on screen explaining why.
- **Preview** resolves the **unsaved** draft against the workflow's latest run, on the server, with
  the same code the real tab uses. A browser-side re-implementation would drift on glob semantics
  and context layering, and the first place that shows is a preview that disagrees with the tab.
- A field whose `ref` finds nothing in the sample run is flagged "not in the sample run" — a hint,
  not a block, since a template may legitimately reference a key that only appears on failure paths.

## Permissions and limits

| | |
|---|---|
| Read the evidence | any member of the application that owns the run |
| Create / edit / delete a template | application administrator, system administrator, ops token |
| Audit | `ledger_template.create` / `.update` / `.delete`, with the bound workflow in `details` |
| Reading | writes nothing — not even an audit row (run access is already audited) |

Limits: 50 templates per application, 40 fields, 12 sections, `label` ≤60, `help` ≤200, 2,000
characters per value before truncation, 5,000 context rows and 5,000 artifact rows scanned per
resolution.

Context values are already redacted when the engine writes them; the evidence reads those rows and
adds no path that could read an unredacted value.

## YAML in and out

The editor is precise but long — a twelve-field sheet is a dozen expanded cards. So a template also
travels as a file: **Export YAML** in the editor head downloads it, **Import YAML** on the page head
takes pasted text or a `.yml` file.

```yaml
name: payment-api
display: Payment API release
workflow: payment-api
sections:
  - key: details
    label: Details
fields:
  - key: version
    label: Version
    source: context
    ref: version
    stage: build
    step: bump
    width: full
    emphasis: true
```

Defaults are left out on export (`format: text`, `width: half`, `fallback: dash`, `columns: 2`, an
empty `pick` / `section` / `help`) and filled back in on import, so the file reads like something a
person wrote and still round-trips exactly.

The text is a **transport for the schema, not a second definition**: the import parses it, runs the
same `validate_schema` the editor uses, and writes through `create` / `update`. What follows from
that:

- A pipeline never ends up with two templates. Importing a document whose `workflow` is taken answers
  `409` with `template_id` / `template_name` / `template_display`, and the dialog offers "Replace it".
- `name` is an id and cannot be renamed. A replace keeps the template's current name and takes the
  sections, fields, workflow, display and description from the file.
- YAML types are checked rather than coerced: `ref: true` or `label: 2024` is a `422` saying "put it
  in quotes", because `str(True)` as a ref would silently match nothing.
- Limits are the editor's: 200 KB of text (512 KB for a chosen file), 12 sections, 40 fields.
- The audit row carries `source: yaml`, so "who imported this" is answerable.
- Nothing watches a directory and nothing is read from disk: export is one `GET`, import is one
  `POST`.

## API

| method | path | who |
|---|---|---|
| `GET` | `/api/v1/ledger-templates` | member |
| `POST` | `/api/v1/ledger-templates` | admin — `409` if that workflow already has one |
| `GET` | `/api/v1/ledger-templates/{id}` | member |
| `GET` | `/api/v1/ledger-templates/{id}/yaml` | member — `text/yaml` download |
| `POST` | `/api/v1/ledger-templates/import` | admin — `409` names the template that owns the pipeline |
| `PUT` | `/api/v1/ledger-templates/{id}` | admin — optimistic lock via `rev` |
| `DELETE` | `/api/v1/ledger-templates/{id}` | admin |
| `GET` | `/api/v1/ledger-templates/suggest?workflow=x` | admin |
| `POST` | `/api/v1/ledger-templates/preview` | admin — render an unsaved draft |
| `GET` | `/api/v1/runs/{id}/ledger` | anyone who can see the run |
| `GET` | `/api/v1/runs/{id}/ledger.md` | same — `text/markdown` download |

When no template matches, `/runs/{id}/ledger` answers `200 {"template": null}` — not 404. An
unconfigured pipeline is a normal state, and a 404 would make every run page log an error.

## What it is not

- **Not a report builder.** No expressions, no aggregation, no pass/fail roll-up. The release flow
  and the overview tab already grade runs; evidence that graded too would be a fourth opinion.
- **Not a snapshot.** No "freeze this run's evidence". Want a permanent copy? Download the Markdown.
- **Not per-user.** One evidence sheet per pipeline, the same fields for everybody.
- **Not a file browser.** Artifact metadata only. The Artifacts tab previews content.
- **Not about releases.** The evidence is bound to a pipeline name, not to a component or a version.

## A worked example (and what the demo ships)

The product bundles one complete template, `examples/ledger-templates/springboot-cicd.json`, for the
CI/CD pipeline the demo application runs. It is not a minimal sample — it is the feature on display:

| it shows | where |
|---|---|
| six sources | `var` app name, `context` commit, `input` approval form, `report` version / lights, `artifact` checksums and `dist/`, `run` status / actor / duration (no `literal`: a footnote explaining the feature belongs in the docs, not in a release sheet) |
| both report picks | the same report key twice: its value, and its green/amber/red light |
| the artifact picks | `path`, `size`, `count`, and `all` (a list of files with sizes and a total) |
| both fallbacks | `pending approval` when the gate was never approved, `hide` when the run never wrote a release note |
| the layout controls | four sections, an emphasised value, and three full-width rows |

Four sections, twenty-three fields, no missing value on a successful run. On a run that failed before
the approval gate it degrades honestly: dashes for what never happened, the custom fallback for the
gate, one field hidden, and three warnings (the rest in the tooltip).

**The JSON file is a worked example, not an installer.** It describes the template of a pipeline
(`springboot-cicd`) that does not live in `examples/`, so nothing links the two automatically: a
template for a pipeline nobody runs is a row nobody can open, and because one pipeline has one
template it would also block the real one later. Read the file, then build the template on the
Release evidence tab, or copy the JSON if you prefer.

