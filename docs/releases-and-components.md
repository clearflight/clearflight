# Components, releases and schedules

> The component registry, the release evidence table and tabs, the release
> standard, and cron schedules. Extracted from `README.md` in 3.3.0.

---

## Components and releases

A **component** answers "what can be released", a **pipeline** answers "how", and a **release** is one
execution record of "this component, this version, to this environment".

### Component registry (database only)

Components live in the database (`components` + `component_pipelines`). That is the **only** entry
point: until 3.1.0 `components/*.yml` was scanned on every read and rewritten after every save,
which meant "what does releasing this component run" depended on which of the two had been touched
last. The file channel is gone.

- **Create / edit**: `POST /api/v1/components`, `PUT /api/v1/components/{name}`,
  `PUT /api/v1/components/{name}/pipelines` — through the UI or any HTTP client. Dropping a yml into
  a directory does nothing.
- **Export**: `GET /api/v1/components/{name}/yaml` renders a component as yml text; the "Export yml"
  button downloads it as `<name>.yml`. Use it as a template or to carry a definition into another
  application — the text is never read back automatically. The component page's **Export** button
  downloads every component of the application at once as `components-<app>.json` (full records,
  including metadata, labels, custom values, pipelines and versions) or `components-<app>.csv`
  (one row per component for spreadsheets); the same data is at
  `GET /api/v1/components/export?format=json|csv`.
- **Delete**: `DELETE /api/v1/components/{name}` (application admin; 409 when release records exist,
  only `force=true` proceeds). Only the row is removed.
- **Examples**: none are installed automatically. `examples/*.yml` is reference material; copy the
  file you want into the workflow directory (or commit it to the application's git repository).

A component's yml — the export format — looks like this:

```yaml
name: sample-app                # lowercase letters/digits/./-/_ , max 64
display: Sample application
description: Standard release flow build → deploy → verify → release → post-release
repo: https://example.com/git/sample-app.git
owner: platform
tags: [demo, web]
default_version: "1.0.0"        # version prefilled on the first release
pipelines:                      # at least one; env need not be unique
  - id: p1                      # binding id (unique within the component; omitted → p1/p2… by position)
    name: release-pipeline      # workflow name (or use path to point at a file)
    env: staging                # a label only; may be empty or repeated
    display: Staging release
    params: { deploy_target: staging }   # preset params for this binding
  - id: p2
    name: release-pipeline
    env: prod
    default: true               # the default binding: preselected in the release dialog (at most one)
    params: { deploy_target: prod }
  - id: p3
    name: hotfix-pipeline       # you can also bind a completely different workflow, with no label
```

A component can bind several pipelines (even the same workflow more than once). **A binding's identity
is `id`, not `env`** — `env` is only a human-readable label, two bindings may both say `default`
(omitting it means default), and "duplicate environment" is no longer an error. When `id` is omitted it
is generated as `p1`/`p2`… by position.

### Creating a component in the UI

"＋ New component" in the component-page toolbar inserts a row into the **current application's**
registry. The form only asks for what a human knows and git does not: name, display name,
description, repository, owner, and which pipelines to bind.

**Creating a component does not touch git**: the form only stores the repository URL, does not probe
branches or tags, and fixes `default_version` at `0.1.0`; the write is a single database transaction.
Repository permissions are usually not set up yet when a component is created, and shaking hands
with a remote for two display fields to hit an 8-second timeout is not worth it.

**Branches and tags are read when the component is opened**: clicking a card opens the release dialog,
whose header shows live repository information — `⎇ default branch` plus the 8 most recent tags
(sorted by semver descending, the first highlighted as latest). Clicking a tag fills the version field,
so you no longer need a browser tab on GitLab. When it cannot be read (private repo without a
credential / offline / 8-second timeout) a single hint plus "Retry" appears, and releasing is not
blocked — you can still type the version. The backend caches for 60 seconds; "Refresh" forces a re-read.

A duplicate name returns 409 and is never overwritten. A bound workflow must exist (a 400 right there,
rather than blowing up at release time).

> What you create is a **database row**, full stop. Nothing is written to a directory, so
> there is no file to commit -- use "Export yml" if you want a copy for version control.

### Component templates (custom fields)

A component has seven fixed attributes. Everything else a team records — runtime, replicas, zone,
on-call team — is the team's business, so an application administrator can declare it once in a
**component template** and every component of that application fills in the same form.

A template is an ordered list of up to 40 typed fields; eleven types are available (`text`,
`textarea`, `number`, `select`, `radio`, `multiselect`, `checkbox`, `date`, `url`, `tags`,
`json`). Each field has a label, a key, a type, and optional rules: required, default, options,
`max_length`, `pattern`, `min` / `max` / `step` / `unit`, `max_items`, a form group, half or full
width, and whether it is shown on the card. Values live in `components.custom_json`. A `url` field
must be an absolute `http(s)` link with a host — it renders with an "open" button, so "any string up
to 2,048 characters" is not a value.

**A template never changes what a release runs.** Bindings stay in `component_pipelines` and the
release policy stays in `control`; a template only describes metadata. `required` is enforced when
a component is **saved**, never when it is released — a component whose required field is empty
after a schema change still releases, with a "N required empty" hint on its card.

Edit templates on **`#/component-templates`** (application admin; the whole page is hidden from
everybody else):

- the left pane lists the templates with their field count and how many components use each one;
- the right pane has two tabs — *Edit* (collapsible field cards, reorder with ↑/↓) and *Preview*
  (a read-only render of the form a component will see);
- **a field key cannot be renamed** — that is "remove one field, add another", and the value cannot
  be carried across. Renaming the *label* is free;
- **removing a field or changing its type** would destroy values, so it needs confirmation: the
  dialog names every affected component and field, and "Apply anyway" sends `force=true`. Removing
  a field that nobody filled, or adding one, saves straight through. A removed key keeps its value
  in `custom_json` (hidden; add the key back and it returns); a retyped key is cleared;
- **deleting a template** that components still use offers "Detach and delete": their values stay,
  they just stop rendering the form;
- **export / import YAML**: the editor head downloads the template as `<name>.yml`, and "Import
  YAML" on the page head creates one from pasted text or a file. The text is a transport for the
  schema — it goes through the same validation and the same `force` rule — and importing over a
  name that is taken offers "Replace it".

On the component side the create/edit dialog gains a template selector and the template's form.
Switching templates keeps the values the new template still declares. A rejected value comes back
as a message under that control (`422`, `loc` `["body","custom","<key>"]`). **`custom` needs a
template**: sending it for a component with no template is a 422 on `["body","custom"]`, because
nothing can say which keys are legal. Saving a component whose fields already match what is stored
is a no-op — `200` with `changed=false`, no revision bump. The card shows up to
four on-card values as `label value` chips, then `+N` (every hidden value is in its tooltip);
the list view names the template on the row and the toolbar filters by it, and free-text search
matches custom values too.

API: `/api/v1/component-templates` (list, create, detail, replace, delete, `check` dry run,
components using it, `POST /import` and `GET /{id}/yaml`). The full write-up — data model, every validation rule, the evolution rules
and the limits — is in [`docs/component-templates.md`](component-templates.md).

### List view and bulk tagging

The "Cards / List" switch at the right of the toolbar is remembered in `localStorage` (survives
refresh and navigation). Cards are the "open one component" entry point; the list is the "handle a
batch" entry point:

- A checkbox in the first column plus select-all in the header (partial selection shows the mixed
  state); selected rows get a tinted background;
- With ≥1 selected, a bulk bar appears above the table: `N selected` / "＋ Add tag" / "− Remove tag" /
  "Clear selection";
- "＋ Add tag" opens a dialog where you type `prod, core` (commas or spaces, a leading `#` is stripped),
  and the bottom lists **every tag already in use** — click to append. Tags are worth reusing;
  inventing a second `production` only makes filtering worse over time.
- "− Remove tag" switches the candidates to **the tags the current selection actually carries**
  (ordered by how many objects carry them, greyed out once clicked), annotated with "3 of the 6
  selected carry this tag"; typing also works. Components without the tag are skipped silently, which
  is why the "some but not all" case is called out in advance — otherwise "removed, but half the rows
  did not change" reads as a bug.

Tags are the `tags:` in the component yml (shown as `#demo` on the card). Rules: ≤32 characters each,
no spaces, ≤20 per component; deduplicated case-insensitively (`Prod` and `prod` are the same).
**One invalid tag fails the whole batch with 400**, so you never get "half the components tagged".
The labels are stored on the row (`tags_json`); nothing is written to disk.

API: `POST /api/v1/components/tags`, body `{"names": ["a","b"], "add": ["prod"], "remove": []}`,
requiring **application admin** (the same level as creating / editing a component). It returns
`updated` / `unchanged` / `missing` / `skipped`: components already at 20 tags, or modified by someone
else during the request, do not fail the batch but appear under `skipped`.

### Searching the release evidence

The toolbar's Search box answers the four things a reader arrives with: the version they shipped,
the component, the pipeline that ran it, or the release id from a link. Matching is a
case-insensitive substring across those four fields (`GET /api/v1/releases?q=…`), and it ANDs with
the component, status and tag filters rather than replacing them. The term is mirrored into the
address bar (`#/releases?q=1.0`), so a refresh or a shared link keeps it.

Typing is debounced 350ms and redraws only the rows, so the caret stays in the box; Enter searches
at once. `%` and `_` are escaped, because in SQL they are wildcards — a search for `%` answering
with the whole table is not a search.

### Release-evidence tags and tag search

The releases table gains a checkbox column: tick a few rows → a bulk bar appears → "＋ Add tag" /
"− Remove tag" applies one batch of tags to those releases (or removes them; candidates list only the
tags the selected releases actually carry). Tags appear after the version (at most 3, with `+N` for
the rest) and the tooltip shows all of them. The "Tag" box in the toolbar searches: `hotfix` keeps only
releases with that tag, while `hotfix night-shift` requires **both** (space or comma separated),
case-insensitively (`prod` finds `Prod`). The filter is mirrored into the address bar
(`#/releases?tag=hotfix`), so refresh and shared links keep it, and it stacks with the component and
status filters. The input offers suggestions (tags used in this application's evidence, with counts).

**Permissions are one notch looser than component tags**: tagging only requires being signed in (same
as "cancel release"), not application admin — it annotates a release that already happened without
changing its definition or touching any yml. The tag rules are shared with component tags
(`clearflight/services/labels.py`): no spaces, ≤32 characters each, ≤20 per release, case-insensitive
deduplication, and **validation happens before any write**, so one invalid tag fails the batch with 400.

API: `POST /api/v1/releases/tags`, body `{"ids": ["…"], "add": ["hotfix"], "remove": []}`, at most 200
per call, returning `updated` / `unchanged` / `missing` / `skipped`. Releases already at 20 tags go to
`skipped` without affecting the rest. Suggestions come from `GET /api/v1/releases/tags`.

**Choosing the pipeline when releasing**: the first field in the release dialog is a "Pipeline"
dropdown listing every binding of the component (`display name (env)`), and whichever is selected is
what runs — no more "environment" dropdown as a proxy. The `★` marks the default binding; "Set as
default" next to the dropdown changes it at any time (written back as `default: true` in the component
yml, touching only that flag and no other field). Older components without a `default` still use the
first entry in the list, behaviour unchanged.

The API mirrors this: `POST /api/v1/releases` accepts `pipeline_id` (most precise), `pipeline`
(workflow name / display name / file path) and `env`; precedence is `id → pipeline+env exact →
pipeline → env → default flag → first`. Changing the default alone:
`PUT /api/v1/components/{name}/default-pipeline`, body `{"id": "p2"}` (also accepts `pipeline` / `env`).

> **`env` is not the tool's "environment" field**: it is only a label on a component binding,
> defaulting to `default`, and may be omitted entirely (a component may hold a single binding with
> no `env` at all). Which environments a release goes to, and how many there are, is **the
> workflow's own business** — expressed in its stages and steps (for example, a workflow may write
> staging and production as two groups of steps inside one `deploy` stage).

### The standard release flow (`examples/ci.release-pipeline.yml`)

The default release skeleton for components. Five stages chained together, with **deployment before
verification** — deploy to the target directory first, then accept the instance that is actually
running:

| # | Stage | Meaning | Key actions |
|---|---|---|---|
| 1 | `build` | Produce a releasable artifact | Fetch source → build script → write metadata → `tar.gz` |
| 2 | `deployment` | Ship to the target directory | playbook deploys to `deploy/<deploy_target>` → start the service → health check |
| 3 | `test` | Post-deploy acceptance | Smoke (uri) + regression (run the test suite) + acceptance report |
| 4 | `release` | Formal release | Tag the version → generate release notes → archive |
| 5 | `post-release` | Observe and notify | Final check → monitoring snapshot → notification |
| ✗ | `rollback` | Roll back on failure | `on_failure`: record the rollback point → stop the instance → alert |

```bash
On the Releases page, start a release of sample-app: version 1.2.0, param deploy_target=staging
```

Points to know:

- `deploy_target` (default `staging`) decides the deploy directory `deploy/<deploy_target>` — changing
  environment is changing this value: a component binding can inject it through its `params`, and
  typing `deploy_target=prod` in the parameter form when starting a release overrides it;
  `deploy_root/CURRENT` keeps the current-version pointer that rollback needs.
- Health-check ports are staggered per target (staging 8123 / prod 8124), so releasing to both at once
  does not fight over a port.
- There is **no** trace of `env` (release environment) inside the workflow: the deploy target is just
  an ordinary variable, `deploy_target`, and no environment field exists at the tool level.
- Any stage failing → everything after it is skipped → `rollback` fires; once fixed, rerun from the
  failed step (downstream resets with it).
- The unit of execution is still "one Ansible module execution": `module` and `playbook` are Ansible's;
  ClearFlight only orchestrates and records.

### Version numbers

Typed by hand, with a suggested value prefilled:

| Case | Suggestion |
|---|---|
| First release | `default_version` (**no +1 any more**) |
| Previous `1.0.0` | `1.0.1` (bump the last segment, keep a `v` prefix, drop `-rc/+build` suffixes) |
| Previous `1.2` / `2` | `1.2.1` / `2.0.1` |
| Previous `rel-2024`, `latest` | Returned as-is (if it cannot be inferred, the user types it) |

The suggestion is looked up per environment: latest in the same environment → latest for the component
→ `default_version`. Inference **never raises** (it only prefills an input). A successful release of the
same component + version + environment returns 409 to prevent duplicates, but **a version that failed
can be released again**.

### One release writes one evidence row and starts one run

Execution still reuses the engine and the run detail page entirely:

```
releases table (one evidence row)    ──run_id──▶  runs table (the truth)
   component / version / environment / initiator      stages / steps / logs / artifacts
```

- `releases.status` is only a **snapshot**; read paths uniformly do `LEFT JOIN runs` +
  `COALESCE(runs.status, releases.status)`.
- The snapshot is written back lazily when a run reaches a terminal state; **before deleting a run**
  (user deletion or retention), the terminal state is frozen into the release row, so with
  `ON DELETE SET NULL` that row survives the cleanup with the right status.
- Variable precedence `wf.vars < pipeline.params < user params < {version, component, env}`: evidence
  fields are injected last, so user parameters **cannot override** "which version is actually being
  released", guaranteeing the record and the execution see the same values.

---

## Release evidence

The release evidence table above has **fixed columns**: it always answers "which version, which pipeline,
did it work". It cannot answer "and what do we record about *this* run" — that differs per team, so
an application administrator composes it.

The tab and the admin page are both called **Release evidence**; the table (`ledger_templates`),
the routes and the service keep the older name `ledger`.

A **release evidence template** is bound to one pipeline name (`UNIQUE(application_id, workflow)`, no
application-wide fallback). Every run of that pipeline grows a **Release evidence** tab between
*Artifacts* and *Audit*; a pipeline nobody configured keeps the page it always had — no tab, no empty
state.

Values are **resolved on read, never stored**. A field is one value from one place:

| source | `ref` is | read from |
| --- | --- | --- |
| `run` | a whitelisted attribute (`status`, `actor`, `duration_ms`, …) or `params.<key>` | the run row |
| `var` | a context key | `run_contexts` rows with `scope='var'` — how the run was launched |
| `context` | a context key | `run_contexts` rows with `scope='step'` — what the steps wrote |
| `input` | a form field key | `run_contexts` rows with `scope='input'` (`stage` + `step` required) |
| `report` | a report field key | `step_reports`, `pick: value` or `pick: status` |
| `artifact` | a path or glob | the `artifacts` table — metadata only (path / size / sha256 / count) |
| `literal` | the text | the template, verbatim (no `{{ }}` rendering) |

There is no expression language, no aggregation and no snapshot: a computed value belongs in the
pipeline, and a permanent copy is the **Download** button (`/runs/{id}/ledger.md`). A missing value
is normal — each field reports `ok` / `missing` / `truncated` / `error` and one broken field never
blanks the tab. Editing a template changes how *every* run of that pipeline reads, including
finished ones; that is the design, not a cache bug.

Compose it on **`#/ledger-templates`** (application admin): sections as cards,
collapsible field cards, a `ref` combobox fed by what the workflow and its latest run actually
produce, and a **Preview** that renders the unsaved draft with the same server-side resolver the tab
uses. A worked example ships as
`examples/ledger-templates/springboot-cicd.json`, twenty-three fields covering six of the seven
sources (`literal` is left out: a footnote explaining the feature belongs in the docs). It is
reference only — create the template through this tab to use it.
The full write-up is in [`docs/release-evidence.md`](release-evidence.md).

---
## Release standard (Control)

A workflow is free-form YAML, but a team or platform usually has a floor: a unit-test stage is
mandatory, a deploy needs a human approval, raw `shell` is forbidden. Control writes that floor as one
**system-level template**, checked when a release or run starts.

**One template, effective system-wide.** Only a **system admin** can change it (`users.is_system_admin`;
the first registered account gets it automatically, afterwards it is granted or revoked on the Members
page; `CLEARFLIGHT_AUTH_TOKEN` and anonymous access to an empty database also count as system admin). An
application admin is not included: running one application is not the right to legislate for every team.

```yaml
name: platform-standard
enforcement: warn          # off (default, do not block) | warn (flag in yellow and continue) | block (a violation stops the release)
rules:
  - id: has-test
    type: require_stage
    name: test
    severity: error
  - id: approval-before-deploy
    type: require_step
    stage: deploy
    trigger: manual        # the manual approval must be declared explicitly; a step without trigger does not count
    severity: error
  - id: no-shell
    type: forbid_module
    module: shell
    severity: error
  - id: order
    type: require_order
    stages: [build, test, deploy]
    severity: error
```

Seven kinds of rule: `require_stage` / `allow_stages` / `require_step` / `require_module` /
`forbid_module` / `require_order` / `require_var`. Rules are linted before saving (unknown fields,
duplicate ids, and invalid regular expressions are caught at save time), so one mistyped rule cannot
condemn every release.

**Where the gate sits**: `RunService.create` / `run_sync` validate right after the workflow is
loaded — releasing and a direct "Run" go through the same place, and blocking only releases would
leave a back door. The `block` level returns **422** with structured violations:

```json
{"error": {"code": "policy_violation",
  "message": "workflow deploy-prod does not satisfy the platform standard (platform release baseline v1)",
  "details": {"violations": [{"rule_id": "has-test", "severity": "error",
    "message": "A test stage is required", "hint": "Add - name: test under stages"}]}}}
```

**Blast radius** is on the `/control` page: it lists, across applications, "which workflows would be
hit if this were enabled", and it evaluates even at `off` — use it to gauge the collateral damage
before choosing `warn` or `block`.

**Export / import YAML**: the policy card has "Export YAML" (`GET /control/template/yaml`) and
"Import YAML" (`POST /control/template/import`). The file carries `name`, `description`, `enabled`,
`enforcement` and `rules` — the whole decision, not a summary — so it can be committed next to the
workflows it constrains and reviewed like any other change. Import goes through the same lint and
the same `save` as the editor, so it gets the same version bump, `expected_version` lock and audit
entry (tagged `origin: yaml`); an unknown top-level key is rejected instead of ignored, and a key the
file omits keeps its current value — a file containing only `rules:` edits only the rules.

**Boundary**: Control governs releases and runs inside this system. Someone SSH-ing into the box and
running `ansible-playbook` directly is out of reach — that is the inherent cost of "the file is the
truth", and it is not faked. A fault in the policy service itself **does not block releases** (when
the front end cannot get a compliance result, it lets things through); a governance component should
not become a new single point of failure.

Emergency escape: `CLEARFLIGHT_POLICY_ENFORCE=0` disables validation process-wide.

---

## Schedules

Release automatically at a given time (or run a pipeline). The entry point is the "Schedules" page,
and only **application admins** can create, edit, or delete them.

```
Every day 02:00       0 2 * * *
Weekdays 09:30        30 9 * * 1-5
Every hour at :15     15 * * * *
1st of the month      0 0 1 * *
```

| Setting | Meaning |
| --- | --- |
| What to trigger | `release` (component + pipeline + version policy) or `run` (run the workflow directly) |
| Run parameters | Rendered as a form from the **pipeline/workflow's declared `vars`**; the values are carried into every trigger. Leaving them empty uses the pipeline's own defaults |
| Version policy | `patch`: bump the last segment of the last successful version; `fixed`: a fixed version (fails if already released) |
| cron | 5 fields: minute hour day month weekday, **in the server's local time**. Validated on save; `0 0 31 2 *` (which never fires) is rejected too |

Parameters are **a snapshot, not a live reference**: when the schedule is created the pipeline's
current preset params (`pipelines[].params` on the component) are filled into the form, and
whatever is saved belongs to that schedule; later changes to the component's presets do not touch
existing schedules. Fields may be left empty — empty means not passed, and the workflow uses its own
default (`{{ }}` templates are still evaluated at run time).

```bash
curl -s -X POST $BASE/api/v1/schedules -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{
    "name": "Production release",
    "cron": "0 2 * * *",
    "kind": "release",
    "component": "sample-app",
    "pipeline_id": "p2",
    "params": {"deploy_target": "prod", "health_port": 8080}
  }'
```

Four behavioural rules, all deliberate:

1. **No catch-up.** Slots missed while the service was down are simply skipped; a restart does not
   fire a burst. A schedule wants "run on time from now on", not "make up for what was missed".
2. **Skip if the previous one is still running.** No queueing, and a `last_error` is recorded on the
   schedule. Piling up would put ten releases onto the environment at once.
3. **Failure does not affect the next run.** `last_error` keeps only the latest; history lives in the
   release evidence / run records.
4. **Scheduling state is persisted** (`next_run_at`), so a restart does not depend on memory.

**Run once now** (without disturbing the rhythm) is for a pre-launch trial run; pausing clears
`next_run_at`, and resuming recomputes from the current time.

```bash
# Trigger once by hand
curl -s -X POST $BASE/api/v1/schedules/sch_xxx/run -H "Authorization: Bearer $TOKEN"

# Pause / resume
curl -s -X POST $BASE/api/v1/schedules/sch_xxx/pause  -H "Authorization: Bearer $TOKEN"
curl -s -X POST $BASE/api/v1/schedules/sch_xxx/resume -H "Authorization: Bearer $TOKEN"
```

**Deployment shape**: the scheduler is an in-process thread with the same lifetime as the service.
On a multi-replica deployment only one process should set `CLEARFLIGHT_SCHEDULER_ENABLED`; the claim
mechanism (a CAS update of `next_run_at`) prevents double firing, but two processes spinning idly
buys nothing.

| Setting | Default | Meaning |
| --- | --- | --- |
| `execution.scheduler_enabled` / `CLEARFLIGHT_SCHEDULER_ENABLED` | `true` | When off, due schedules do not fire (manual "Run now" still works) |
| `execution.scheduler_interval` / `CLEARFLIGHT_SCHEDULER_INTERVAL` | `20` | Check interval in seconds; a trigger can be up to this late |

---
