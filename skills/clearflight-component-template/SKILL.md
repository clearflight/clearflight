---
name: clearflight-component-template
description: Create or evolve a ClearFlight component template — the application-scoped field schema (text, number, select, tags, json and eight more types) that every component's custom values are validated against. Use when asked to add metadata fields to components, standardise fields across a team, import or export a template YAML, or change a field without losing existing values.
---

# Authoring a component template

A component template is the application's own field schema for components. It describes metadata
only: it never changes what a release runs. Components store their values in `custom`, and every
value is validated against this schema on write.

One template per name per application; a component points at one template by name. Only an
application administrator may create, edit or delete one.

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

## 1. Look before writing

```bash
api "$BASE/api/v1/component-templates" |
  jq '.[] | {id, name, display, usage, fields: [.fields[].key]}'
```

A name that already exists answers **409** on create. If the intent is "add two fields to the
existing schema", read that template and extend it — do not create a second one.

## 2. Design the fields

```yaml
name: microservice                 # identity, 1-64 chars, unique per application, immutable
display: Microservice
description: Fields every microservice records
fields:
  - key: runtime                   # ^[a-z][a-z0-9_]{0,40}$, immutable, unique
    label: Runtime                 # <= 60 characters
    type: select
    required: true
    options:                       # select / radio / multiselect need >= 1
      - value: jdk21
        label: JDK 21
      - value: node                # a plain string means value = label
  - key: replicas
    label: Replicas
    type: number
    min: 1
    max: 40
    step: 1
    unit: pods
    default: 2
  - key: repo_url
    label: Repository
    type: url
    required: true
  - key: owners
    label: Owners
    type: tags
    max_items: 10
```

| Type | Value shape | Type-specific attributes |
| --- | --- | --- |
| `text` | string | `max_length`, `pattern` |
| `textarea` | string | `max_length` |
| `number` | number | `min`, `max`, `step`, `unit` |
| `select` / `radio` | one option value | `options` (required) |
| `multiselect` | list of option values | `options` (required), `max_items` |
| `checkbox` | boolean | — |
| `date` | `YYYY-MM-DD` string | — |
| `url` | `http(s)://…` string | — |
| `tags` | list of strings | `max_items` |
| `json` | object / array | — |

Every field also accepts `label`, `required`, `default`, `placeholder`, `help` (≤200), `group`,
`show_on_card`, `width` (`full` / `half`). Limits: 40 fields, 100 options, 8 KB per value.

Semantics that are enforced, not suggested:

- A `default` must match the type and, for option types, be one of the options.
- Attributes that do not apply are **cleared**, not kept: `pattern` on a number, `max_length` on a
  select, `min`/`max` on text. Switching a field's type and back does not resurrect them.
- `required` counts `""`, `[]` and `null` as empty; `false` and `0` are values.

## 3. Create

JSON, when the schema comes from a conversation:

```bash
api -X POST "$BASE/api/v1/component-templates" -d '{
  "name": "microservice",
  "display": "Microservice",
  "fields": [
    {"key": "runtime", "label": "Runtime", "type": "select", "required": true,
     "options": [{"value": "jdk21", "label": "JDK 21"}, {"value": "node", "label": "node"}]},
    {"key": "replicas", "label": "Replicas", "type": "number", "min": 1, "max": 40, "unit": "pods"}
  ]
}' | jq '{id, name, fields: [.fields[].key]}'
```

YAML, when a person will review the file — this is the same transport the UI's Import uses:

```bash
api -X POST "$BASE/api/v1/component-templates/import" -d "$(jq -n --rawfile y template.yml '{yaml: $y}')"
```

Import is not a second definition: it parses, runs the same `validate_fields` as the editor, and
writes through create/update. A name that exists answers 409 with `template_id` /
`template_display` / `usage`; pass `template_id` to replace that template's schema instead.

## 4. Confirm and hand over

```bash
api "$BASE/api/v1/component-templates/<id>" | jq '{name, fields: [.fields[] | {key, type, required}]}'
api "$BASE/api/v1/component-templates/<id>/components" | jq '{total, issues: [.components[] | select(.issues|length > 0) | .name]}'
api "$BASE/api/v1/component-templates/<id>/yaml"       # the round-trip form, good for review
```

`usage` is computed by the list endpoint only; use `/components` when you need the affected names.

New components may now pass `"template": "microservice"` plus their `custom` values. Existing
components do not change template by themselves.

## 5. Evolve without losing values

A schema change that removes or retypes a field can orphan data. Ask before doing it:

```bash
# 1. Dry run against the components that already use this template
api -X POST "$BASE/api/v1/component-templates/<id>/check" -d '{"fields": [ ...proposed... ]}'
# {"safe": false, "components_total": 12,
#  "blocking": [{"component": "payment-api", "field": "owners", "reason": "removed"}]}

# 2. If the loss is intended, replace explicitly
api -X PUT "$BASE/api/v1/component-templates/<id>" \
  -d '{"fields": [ ...proposed... ], "force": true,
       "expected_mtime_ns": "<mtime_ns from GET>"}'
```

- `force: false` (default) refuses a data-losing change with 409 — the same question the UI asks.
- Removed values stay in `custom_json` and are ignored while the key is undeclared; that is
  storage, not a backup — do not remove a field and expect to retrieve its values later.
- `expected_mtime_ns` is the optimistic lock: a template edited elsewhere answers 409, so re-read
  and reapply instead of overwriting someone's change.
- Renaming a key is remove + add. Rename it by keeping the old key as well and migrating values,
  or accept the loss explicitly.

## Mistakes that cost time

- **`usage` is not decoration.** A template with `usage > 0` is in production; a replace is a
  migration, not a tidy-up.
- **`type` is not coercible.** `"3"` is not a number and a component write carrying it is a 422.
- **Unknown keys are rejected.** A misspelt field name in a component's `custom` fails the write
  instead of being stored silently.
- **Templates never gate a release.** Required fields are checked on component writes; the release
  policy is a separate object (`clearflight-policy`).
- **401 / 403 mean identity, not schema.** The caller must be an administrator of *this*
  application; a client token pinned to another application cannot be talked around with a header.

## Checklist

- [ ] `GET /component-templates` did not already contain the name
- [ ] every `key` matches `^[a-z][a-z0-9_]{0,40}$` and is unique
- [ ] option types have options; `default` matches the type and the option set
- [ ] a replacement ran `/check` first, and `force: true` only when the loss is intended
- [ ] `GET /{id}/yaml` reads back exactly what was intended
