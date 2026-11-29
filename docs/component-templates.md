# Component templates

A component has seven fixed attributes (name, display, description, repo, owner, default
version, bindings). Everything else a team needs to record — `runtime`, `replicas`, `zone`,
`on-call team` — is the team's business, not the product's. A **component template** lets an
application administrator declare those extra fields once, and every component of that
application fills in the same form.

A template is **metadata only**. It never changes which pipelines a release runs, and it never
blocks a release. That boundary is the whole design; everything below follows from it.

## The three rules

1. **A template never changes what a release runs.** Bindings stay in `component_pipelines`,
   release policy stays in `control`. `required` is checked when a component is **saved**, never
   when it is **released** — blocking a release because somebody added a field yesterday would be
   a regression, not governance. A component whose required field is empty after a schema change
   shows a hint on its card and still releases.
2. **Field keys are stable.** A key cannot be renamed: that is "remove one field, add another",
   and the value cannot be carried across. The editor therefore does not offer a rename.
3. **Values survive schema edits.** A removed field keeps its value in `custom_json` — hidden,
   and restored by adding the key back. A retyped field loses it, because `"3"` cannot be read as
   a boolean. Both are only allowed with `force=true`, and the answer names every component and
   field that would be affected.

Templates are edited **in place**, not versioned. Versioning would mean the component form and
the template form render from different schemas, plus an "upgrade this component" step — for a
purely descriptive field. `POST /{id}/check` supplies the safety instead: it computes the impact
of a proposed schema without writing anything.

## Data model

`component_templates` (new in migration `m0005`):

| column | type | meaning |
|---|---|---|
| `id` | TEXT PK | 12 hex characters |
| `application_id` | TEXT | tenant; `UNIQUE(application_id, name)` |
| `name` | TEXT | the stable reference used in yml export and the API |
| `display` | TEXT | what the UI shows; falls back to `name` |
| `description` | TEXT | one line, optional |
| `fields_json` | TEXT | the ordered field list (see below) |
| `fields_version` | INT | bumped on every schema change |
| `rev` | INT | `CHECK (rev >= 1)`, optimistic lock |
| `updated_ns` | BIGINT | monotonic; exposed as the string `mtime_ns` |
| `created_at/by`, `updated_at/by` | | audit columns |

`components` gains two columns (additive, so 3.1.0 rows are untouched):

- `template_id TEXT NULL` → `component_templates(id)` `ON DELETE RESTRICT`;
- `custom_json TEXT NOT NULL DEFAULT '{}'`, with `CHECK (jsonb_typeof(...) = 'object')`
  declared `NOT VALID` so the constraint applies to new writes without a table scan at upgrade.

One component belongs to **at most one template**. That is what keeps "which form does this
component see" a single answer.

## Field types

Eleven types cover the forms this product actually needs. The type decides three things: which
control renders, what the JSON stores, and how the value is validated.

| `type` | control | stored JSON | extra options |
|---|---|---|---|
| `text` | one-line input | string | `max_length` `pattern` `placeholder` |
| `textarea` | multi-line input | string | `max_length` `rows` |
| `number` | number input | number | `min` `max` `step` `unit` |
| `select` | dropdown | string | `options` (required) |
| `radio` | radio group | string | `options` (required) |
| `multiselect` | chips | string[] | `options` (required) |
| `checkbox` | switch | boolean | — |
| `date` | date picker | `YYYY-MM-DD` | `min` `max` |
| `url` | input + open link | string | — (fixed 2,048-character ceiling; **must be `http(s)://` with a host**) |
| `tags` | free tag input | string[] | `max_items` |
| `json` | small JSON box | object / array | — |

Deliberately **not** in this release: `user`, `workflow` and `component` pickers. Each needs
cross-module permission rules and dangling-reference handling, which would have doubled the
scope without changing what a template is.

### Field definition

```json
{
  "key": "runtime",
  "label": "Runtime",
  "type": "select",
  "required": true,
  "default": "jdk17",
  "options": [
    { "value": "jdk17", "label": "JDK 17" },
    { "value": "jdk21", "label": "JDK 21" }
  ],
  "placeholder": "",
  "help": "Base runtime for the build image",
  "group": "Build",
  "show_on_card": true,
  "width": "half",
  "max_length": null,
  "pattern": null,
  "min": null,
  "max": null,
  "step": null,
  "max_items": null,
  "unit": ""
}
```

| property | rule |
|---|---|
| `key` | required, `^[a-z][a-z0-9_]{0,40}$`, unique within the template, immutable |
| `label` | required, ≤60 characters; **user data**, shown verbatim and never translated |
| `type` | one of the eleven above |
| `required` | save-time check only (rule 1) |
| `default` | initial value for a new component; must match the type, otherwise 422 |
| `options` | only for `select` / `radio` / `multiselect`; 1–100 entries, unique values, empty label falls back to value |
| `group` | form section heading; consecutive fields with the same group are drawn together |
| `show_on_card` | draw this value on the component card (at most four) |
| `width` | `full` / `half` in the two-column form grid |
| `max_length` `pattern` `min` `max` `step` `max_items` `unit` | applied by type; **properties that do not apply are cleared on save** so switching type cannot leave a stale limit behind. `url` is capped at 2,048 characters and takes no `max_length` |

### Value validation

Every value is checked against its definition; failures are **422** with `loc` pointing at
`["body", "custom", "<key>"]`, and the UI writes the message under that control.

| rule | behaviour |
|---|---|
| unknown key | rejected — a misspelled key would otherwise be stored silently and never shown |
| required + empty | rejected; `""`, `[]` and `null` count as empty, `false` and `0` do not |
| wrong JSON type | rejected; `"3"` is not a number, there is no coercion |
| value outside `options` | rejected |
| `max_length` / `min` / `max` / `pattern` / `max_items` | rejected |
| one value > 8 KB, or `custom_json` > 64 KB | rejected — a field is not a place for a config file |
| `url` that is not an `http(s)` link | rejected — a field rendered with an "open" button must not hold `not a link`, `../../pwn` or `ftp://…`; git-style remotes belong in `repo`, which has its own validator |

Submitting a declared key as absent means **clear it**; a key that is no longer declared but has
a stored value is kept (and ignored). Defaults are applied on create only — an edit never
resurrects a value somebody cleared.

## YAML in and out

The editor is precise but long — one collapsed card per field, each holding seven controls — and
the same shape is often wanted on a second application, or in a review. So a template also
travels as a file: **Export YAML** in the editor head downloads it, **Import YAML** on the page
head takes pasted text or a `.yml` file.

```yaml
name: microservice
display: Microservice
fields:
  - key: runtime
    label: Runtime
    type: select
    required: true
    options:
      - jdk21
      - node
  - key: replicas
    label: Replicas
    type: number
    min: 1
    max: 40
    unit: pods
```

Defaults are left out on export (`required: false`, `width: full`, `show_on_card: false`, an empty
`placeholder` / `help` / `group` / `unit`, no `default`, no options, no bounds) and filled back in
on import, so the file reads like something a person wrote and still round-trips exactly. An
option whose label equals its value is written as a plain string.

The text is a **transport for the schema, not a second definition**: the import parses it, runs the
same `validate_fields` the editor uses, and writes through `create` / `update`. What follows:

- A name exists once per application. Importing a document whose `name` is taken answers `409`
  with `template_id` / `template_display` / `usage`, and the dialog offers "Replace it".
- `name` is an id and cannot be renamed. A replace keeps the template's current name and takes the
  fields, display and description from the file.
- **A replace is a schema edit, not a file copy**: removing or retyping a field that components
  have filled in is the same `409` the editor gets, so the dialog asks the same second question and
  retries with `force=true`. Removed values stay in `custom_json`.
- YAML types are refused rather than coerced: `default: true` on a text field, `label: 2024`, or
  `required: "no"` is a `422` saying "put it in quotes" / "true or false". (`yes` and `on` are
  plain strings in YAML 1.2, so they are not a trap; a number or a boolean that would become the
  string `"True"` is.)
- Limits are the editor's: 200 KB of text (512 KB for a chosen file), 40 fields, 100 options.
- The audit row carries `source: yaml`, so "who imported this" is answerable.
- Nothing watches a directory and nothing is read from disk: export is one `GET`, import is one
  `POST`. Import/export is administrator-only, like every other write here.

## API

New prefix `/api/v1/component-templates` (not under `/components/`, where `/{name}` would swallow it).

| method | path | who | what |
|---|---|---|---|
| `GET` | `/component-templates` | member | list, with `usage` (components pointing at it) |
| `POST` | `/component-templates` | admin | create; 409 on a duplicate name |
| `GET` | `/component-templates/{id}` | member | one template, with `fields` |
| `POST` | `/component-templates/import` | admin | create from YAML, or replace a schema with `template_id`; `409` names the template that owns the name |
| `GET` | `/component-templates/{id}/yaml` | admin | export as `text/yaml`, `<name>.yml` download |
| `PUT` | `/component-templates/{id}` | admin | replace `display` / `description` / `fields`; optimistic lock |
| `DELETE` | `/component-templates/{id}?detach=true` | admin | 409 while components use it; `detach` clears their `template_id` first |
| `POST` | `/component-templates/{id}/check` | admin | **dry run**: `{safe, blocking[], components_total}` |
| `GET` | `/component-templates/{id}/components` | member | components using it, with their `issues` |

Component side (all additive):

```jsonc
// POST /components
{
  "name": "payment-api",
  "template": "microservice",          // name or id; "" = no template
  "custom": { "runtime": "jdk17", "replicas": 3, "public": true },
  "pipelines": [{ "name": "deploy" }]
}

// PUT /components/{name}  — "template": "" detaches, omitting it leaves the binding alone
{ "custom": { "runtime": "jdk21" }, "expected_mtime_ns": "..." }

// GET /components and /components/{name} add:
{
  "template": { "id": "3f9c1a2b4d5e", "name": "microservice", "display": "Microservice" },
  "custom": { "runtime": "jdk17", "replicas": 3, "public": true },
  "custom_issues": [ { "key": "oncall", "label": "On-call team", "reason": "required" } ]
}
```

- `custom` replaces the whole object, but the server keeps values for keys the template no
  longer declares — a client that omits them does not destroy data.
- **`custom` requires a template.** Sending it for a component with `template_id IS NULL` is a
  422 on `["body","custom"]` — the server cannot know which keys are legal, and accepting the
  object would store names that no form, card or export will ever read. Bind a template in the
  same request (`"template": "microservice"`) or drop `custom`.
- A `PUT` that repeats what is already stored is a **no-op, not an error**: it answers `200`
  with `changed=false` and does not bump `mtime_ns` (a bumped revision makes every open tab
  reload). That holds for `display`/`description`/`repo`/`owner`/`default_version` and, since
  3.2.1, for `custom` and `template` too — before that, a re-submitted unchanged `custom`
  returned `400 No fields to update`, giving one endpoint two answers for "nothing to do". A
  request that carries no updatable field at all is still `400`.
- `custom_issues` is computed, never stored; the card uses it for the "N required empty" chip.
- `template` accepts a name or an id, and the response always carries both.
- `GET /components?template=<name>` filters the list; it is also the page's filter dropdown.
- The yml export writes `template: <name>` (a person can read a name without a lookup) plus the
  `custom` block, with empty values omitted. The export is one-way; it is never read back.

## The UI

- **`#/component-templates`** (administrator only): a list pane on the left with each template's
  field count and how many components use it, and an editor on the right. The editor has two
  tabs — *Edit* (the field cards) and *Preview* (a read-only render of the real form). A field
  card collapses; its header carries the label, the key, the type, the `Required` and `On card`
  badges and its position.
- **Delete** offers two buttons when components still use the template: "Detach and delete"
  keeps their values and only drops the binding.
- **Export YAML** (editor head) downloads the template as `<name>.yml`; **Import YAML**
  (page head) creates one from pasted text or a file, and turns "this name is taken" into
  a "Replace it" button instead of a red line the reader has to interpret.
- **A conflict on save** (a removed or retyped field that would lose data) lists the affected
  components and offers "Apply anyway", which retries with `force=true`.
- **The component dialog** gains a template selector and the template's fields below it.
  Switching templates keeps whatever the new template still declares. A 422 lands under the
  offending control.
- **The card** shows up to four on-card values as `label value` chips, then `+N` (with every
  hidden value in its tooltip), then a `N required empty` warning chip if any required field is
  blank. Empty values are left out rather than printed blank.
- **The list view** shows the template name on the row and the toolbar filters by template.
  Free-text search matches custom values too, so "jdk21" finds the components running it.

## Permissions, audit, limits

- **Read**: any member of the application. **Write** (create / edit / delete a template, bind a
  template to a component): application administrator, system administrator, or the ops token —
  the same line as editing a component. The navigation entry is hidden for everybody else, and
  the page itself says "Administrators only" instead of rendering an empty editor.
- **Audit** actions: `component_template.create`, `.update`, `.delete`; the component audit
  records `template` and the added/removed keys. A write that came from a YAML import
  carries `source: yaml`.
- **Limits**: 50 templates per application, 40 fields per template, 100 options per field.
- The database is the only source. Nothing is written to disk, so there is no file to commit;
  "Export yml" on a component is the way to carry a definition into version control.

## Tests

`tests/test_component_templates.py` covers the schema (normalisation, duplicate keys, defaults,
inapplicable properties cleared, the 40-field cap), the values (type strictness, options,
required, unknown keys, historical keys, the size caps), the service (usage counts, force,
dry run, detach, export, filtering, tenant isolation) and the YAML round trip (every
attribute survives, defaults are omitted and filled back, a taken name names its owner, a
replace that would drop a value needs `force`, and YAML types are refused not coerced).
`tests/test_ui_component_templates.py` drives the real pages in a browser: the admin-only entry,
the editor and its badges, the preview, the create dialog with a 422 under the field, the card's
`+N` and warning chips, the list filter, the phone layout, the `.yml` download, an import that
lands, and an import over a name that is taken (replace, then the data-loss confirmation).
