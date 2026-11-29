---
name: clearflight-evidence-template
description: Create or edit a ClearFlight release evidence template — the per-pipeline sheet of fields that record version, approvals, artifacts, test reports and context for every run. Use when asked what a release record should contain, to add an evidence field, to bind an evidence template to a pipeline, or to preview a template against a real run before saving it.
---

# Authoring a release evidence template

An evidence template belongs to **one workflow** in one application — the table is unique
on `(application_id, workflow)`. It names fields and says where each value comes from; it never
computes anything. There is no expression language: no `{{ }}`, no filters, no conditionals. A
derived value belongs in the pipeline, where later steps can see it too.

Editing the template changes how **every** run of that workflow reads, including finished runs. It
answers "what do we record about a release", not "what did this run record that day".

Only an application administrator may create, edit or delete one.

## Connect

```bash
BASE="${CLEARFLIGHT_URL:-http://127.0.0.1:8899}"
TOKEN="${CLEARFLIGHT_TOKEN:?set CLEARFLIGHT_TOKEN to a client token or the operator token}"
APP="${CLEARFLIGHT_APP:-default}"

api() {
  curl -sS -H "Authorization: Bearer $TOKEN" \
       -H "X-Application-Id: $APP" -H 'Content-Type: application/json' "$@"
}
```

## 1. Pick the pipeline and see what it can offer

```bash
api "$BASE/api/v1/workflows" | jq '.[] | {name, stages: [.stages[].name]}'
api "$BASE/api/v1/ledger-templates" | jq '.[] | {id, name, workflow, field_count}'
api "$BASE/api/v1/ledger-templates/suggest?workflow=payment-api-release" |
  jq '{vars, run_fields, context, artifacts, stages, sample_run_id}'
```

`suggest` reads the workflow YAML and its latest run, so the keys it returns are the ones that will
resolve instead of rendering `—`. If the pipeline has never run, `sample_run_id` is empty and the
runtime-only sources cannot be previewed yet.

`name` is the template's own id (it appears in the export file name); `workflow` is the binding.
They may differ — `name: payment-release-record` for `workflow: payment-api-release` is fine.

A workflow that already has a template must be **replaced**, not created again: `POST` answers 409
with `details.workflow`. Use `PUT /ledger-templates/{id}`, or import with `template_id`.

## 2. Design the sheet

```yaml
name: payment-api-release          # identity, unique per application, immutable
display: Payment API release record
workflow: payment-api-release      # required; one template per workflow
description: What we keep for every production release
sections:                          # <= 12
  - key: details                   # ^[a-z][a-z0-9_]{0,40}$
    label: Details
    columns: 2                     # 1 or 2
  - key: evidence
    label: Evidence
fields:                            # <= 40
  - key: version
    label: Version
    source: context
    ref: version
    stage: build                   # narrows which write of the key
    step: bump
    width: full
    emphasis: true
  - key: status
    label: Result
    source: run
    ref: status
    format: status
  - key: package
    label: Package
    source: artifact
    ref: "dist/*.tar.gz"
    pick: sha256                   # path | size | sha256 | count | exists | all
    format: code
  - key: tests
    label: Unit tests
    source: report
    ref: unit
    pick: status                   # value | status
    format: status
    stage: test
  - key: operator
    label: Released by
    source: run
    ref: actor
  - key: note
    label: Note
    source: literal
    ref: "See the change ticket for scope"
```

| `source` | `ref` means | read from |
| --- | --- | --- |
| `run` | a whitelisted run attribute, or `params.<key>` | the run row |
| `var` | a context key | what the run started with (workflow `vars`, run params) |
| `context` | a context key | what the steps wrote while running |
| `input` | a manual-input field key; needs `stage` **and** `step` | submitted gate values |
| `report` | a report key filed in `clearflight.report.json` | step reports |
| `artifact` | a path or glob, relative to the workspace | artifact metadata only |
| `literal` | the text itself | the template, verbatim |

`run` accepts only `id`, `status`, `workflow`, `backend`, `actor`, `created_at`, `started_at`,
`finished_at`, `duration_ms`, `component`, `message`, plus `params.<key>`. That whitelist is
deliberate: a column added to the database later must not become readable through a template.

Formats: `text`, `number`, `status`, `time`, `duration`, `bytes`, `link`, `code`, `json`.
`fallback`: `dash` (`—`, default), `hide`, or a literal string ≤40.

Constraints the save enforces:

- `input` requires both `stage` and `step`; `step` always requires `stage`.
- `stage` is refused on `run`, `var` and `literal`.
- `pick` exists only for `artifact` and `report`; `pick: status` forces `format: status`.
- `key` is unique and immutable; renaming is remove + add.

## 3. Preview against a real run

```bash
api -X POST "$BASE/api/v1/ledger-templates/preview" -d '{
  "workflow": "payment-api-release",
  "run_id": "'"${RUN_ID:-}"'",
  "sections": [ ...from step 2... ],
  "fields":   [ ...from step 2... ]
}' | jq '{stats, warnings, rendered: [.sections[].fields[]? | {label, value, source}]}'
```

Preview uses the same resolver as the run's Evidence tab, so a wrong `ref` shows up as `missing`
here rather than on a release record. Without `run_id` it uses the latest run of that workflow; if
there is none it says so instead of inventing values.

## 4. Create

```bash
api -X POST "$BASE/api/v1/ledger-templates" -d '{
  "name": "payment-api-release",
  "display": "Payment API release record",
  "workflow": "payment-api-release",
  "sections": [...],
  "fields": [...]
}' | jq '{id, name, workflow, field_count, section_count}'
```

Or import the YAML reviewed above — the same validator, the same write path:

```bash
api -X POST "$BASE/api/v1/ledger-templates/import" \
  -d "$(jq -n --rawfile y ledger.yml '{yaml: $y}')"
```

## 5. Confirm and hand over

```bash
api "$BASE/api/v1/ledger-templates/<id>" | jq '{workflow, fields: [.fields[] | {key, source, ref}]}'
api "$BASE/api/v1/ledger-templates/<id>/yaml"        # round-trip form, good for review
```

The Evidence tab appears on the next run of that workflow, and on every earlier run too — the
template is a projection over stored records, not a snapshot taken at run time.

## Mistakes that cost time

- **Two templates for one pipeline is impossible by design.** If a second team wants different
  evidence, the pipeline is what should differ.
- **`context` vs `var` is a real choice.** `var` is how the run was launched; `context` is what the
  steps wrote. Both use the same key names, so picking the wrong source silently shows the wrong
  value.
- **`artifact` never reads the file.** It reports existence, size and hash. A path is not a
  download channel, and the evidence cannot be used to read something the run did not collect.
- **`fallback: hide` hides a broken template.** Prefer the default dash plus the preview's
  `warnings` while building, and use `hide` only for fields that are legitimately absent.
- **Editing the template rewrites history's presentation.** Finished runs will read differently
  after a change. That is intended; say it out loud before editing a sheet people already cite.
- **Replacing requires `expected_mtime_ns`.** A concurrent edit answers 409; re-read rather than
  overwrite.

## Checklist

- [ ] the workflow has no template yet, or the intent is explicitly a replacement
- [ ] every field's `ref` appears in `suggest` (or is a known `run` attribute)
- [ ] `input` fields carry `stage` and `step`
- [ ] `POST /preview` shows values, not a wall of `—`
- [ ] sections referenced by `section` exist
- [ ] `GET /{id}/yaml` round-trips the intended schema
