---
name: clearflight-policy
description: Write, preview and roll out the ClearFlight platform release policy (Control) — the system-wide rules that require a test stage, demand a human approval before deploy, forbid shell, or enforce stage order. Use when asked to add a governance rule, block a release that skips tests, make an approval mandatory, or check which pipelines a new rule would affect.
---

# Writing the platform release policy

Control is **one system-level template**, evaluated when a release or a direct run starts. It is
not per application and not part of a workflow. Only a system administrator may change it; every
signed-in user may read it, because "why was my release blocked" must be answerable.

The policy never edits a workflow. It answers one question at run time: does this parsed workflow
satisfy the rules? At `block`, a violation returns `422 policy_violation` with structured
`details.violations`; at `warn`, the run proceeds and the violation is recorded.

## Connect

```bash
BASE="${CLEARFLIGHT_URL:-http://127.0.0.1:8899}"
TOKEN="${CLEARFLIGHT_TOKEN:?set CLEARFLIGHT_TOKEN to the operator token or a system-admin token}"

api() {
  curl -sS -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' "$@"
}
```

A client token belongs to one application and is not a system administrator; policy writes with
one answer 403. Use `CLEARFLIGHT_AUTH_TOKEN` or a session belonging to a system admin.

## 1. Read the current template

```bash
api "$BASE/api/v1/control/template" | jq '.template | {name, version, enabled, enforcement, rules}'
```

`version` is the optimistic lock for the next write. A `null` template means nothing is configured
— which is not the same as "everything passes": it means there is no floor yet.

## 2. Write the rules

```yaml
name: platform-standard
description: Minimum every pipeline must meet
enforcement: warn               # off | warn | block
rules:
  - id: has-test                # required, unique; stable, it appears in violations
    type: require_stage
    name: test
    severity: error
  - id: approval-before-deploy
    type: require_step
    stage: deploy
    trigger: manual             # the gate must be declared; a step without trigger does not count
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

| `type` | Required fields | Passes when |
| --- | --- | --- |
| `require_stage` | `name` | a stage with that name exists |
| `allow_stages` | `names` (non-empty) | every stage is one of those names |
| `require_step` | `stage` + at least one of `name` / `module` / `trigger` | such a step exists in that stage; `trigger: manual` demands an explicit gate |
| `require_module` | `module` | the module is used at least once |
| `forbid_module` | `module` | the module is never used |
| `require_order` | `stages` (at least two) | the named stages appear in that relative order |
| `require_var` | `names` (non-empty) | those workflow vars are declared |

Every rule accepts `severity` (`error` / `warn`, default `error`), `message` and `hint` (what the
user sees), and `match` (`exact` / `regex` / `contains`) for `name` / `module`. A playbook step is
recorded as `playbook:<file>`, so a module rule may name it that way. Anything else is rejected at
save time: an unknown field is how a rule silently stops checking.

Semantics worth knowing before writing:

- **`require_step(trigger: manual)` means "declared as a gate"**, not "waited at run time". An
  undeclared trigger counts as automatic here, deliberately: otherwise every step would satisfy it.
- **`allow_stages` is a whitelist, not a subset check.** Adding a new stage later breaks pipelines
  until the rule is updated — that is the point, but say so when handing it over.
- **A rule sees the parsed workflow the engine will execute**, not the raw file and not a stale copy.
- **`warn` is a real level.** Start there unless the user has already measured the impact.

## 3. Preview the blast radius before saving

```bash
api -X POST "$BASE/api/v1/control/preview" -d "$(jq -n --slurpfile r rules.json '{rules: $r[0]}')" |
  jq '{applications, workflows, compliant, violating,
       worst: [.items[] | select(.compliant|not) | {application_name, workflow, errors, warns}]}'
```

Preview evaluates **unsaved** rules against every application's workflows and is independent of
the current enforcement level. Lint errors come back as `400 bad_request` with `details.errors`
(unknown fields, duplicate ids, an invalid regex, `require_order` with one stage). Fix those first.

## 4. Save, then tighten

```bash
api -X PUT "$BASE/api/v1/control/template" -d '{
  "name": "platform-standard",
  "description": "Minimum every pipeline must meet",
  "rules": [ ...from step 2... ],
  "enabled": true,
  "enforcement": "warn",
  "expected_version": 3
}' | jq '.template | {version, enabled, enforcement}'

# Once the violations are understood and the owners have been told:
api -X PATCH "$BASE/api/v1/control/template" -d '{"enforcement": "block"}'
```

- `PUT` replaces the whole template; omitted rules are gone. Send the complete list.
- `expected_version` prevents overwriting an edit made in another tab; on 409, re-read and merge.
- `PATCH` changes only `enabled` / `enforcement`, which is the safe way to flip the switch.
- `enabled: false` turns every rule off without deleting the text; `enforcement: off` keeps rules
  readable but unenforced.

## 5. Keep the policy in git

```bash
api "$BASE/api/v1/control/template/yaml" > policy.yml      # the whole policy, as a file

api -X POST "$BASE/api/v1/control/template/import" \
  -d "$(jq -Rs '{yaml: ., expected_version: 3}' policy.yml)" |
  jq '{created, version: .template.version, rules: (.template.rules | length)}'
```

- The file carries `name`, `description`, `enabled`, `enforcement` and `rules` — the whole
  decision. Importing it is the same write as `PUT`: it lints, bumps the version, honours
  `expected_version`, and appears in the audit with `origin: yaml`.
- An unknown top-level key is rejected rather than ignored, and a key the file omits keeps its
  current value — a file containing only `rules:` edits only the rules. Turn enforcement off by
  writing `enforcement: off`, not by deleting the line.
- Export → commit → edit → import reproduces the policy on another instance, which is the way to
  review a policy change instead of typing rules into a form.

## 6. Confirm the effect

```bash
api "$BASE/api/v1/control/status" | jq '{enforcement: .template.enforcement, workflows, violating}'
api "$BASE/api/v1/workflows/<name>/compliance" -H "X-Application-Id: <app>" |
  jq '{enforced, blocked, compliant, violations}'
```

The per-workflow report is what the run will do: `blocked: true` now means a release is refused
until the workflow changes or the rule does.

## Mistakes that cost time

- **There is no per-application rule.** One template governs every application; if a rule is meant
  for one team, express it through names its pipelines actually use (`match` / stage names), and
  say that the naming is the scoping.
- **Blocking on day one.** Use `preview`, then `warn`, then `block`. A bad rule at `block` stops
  every release in every application, and the first reaction is "the product is broken".
- **Expecting the policy to cover a human running ansible by hand.** It governs runs and releases
  started through ClearFlight. That boundary is deliberate and documented, not a gap to paper over.
- **Treating a policy-service fault as a block.** If evaluation itself fails, ClearFlight lets the
  run through; governance must not become a single point of failure.
- **Forgetting the escape hatch.** `CLEARFLIGHT_POLICY_ENFORCE=0` disables enforcement
  process-wide, for when a rule is wrong and releases must move now.

## Checklist

- [ ] the caller is a system administrator (not merely an application admin)
- [ ] every rule has a unique `id`, a valid `type`, and only known fields
- [ ] `POST /control/preview` returns the expected `violating` set, with the expected reasons
- [ ] deployed at `warn` first, unless the impact was already measured
- [ ] `GET /control/status` shows the intended `workflows` / `violating` counts
- [ ] the rule text is readable to non-admins, so a blocked user can see why
