# Agent skills

Five self-contained skills that teach a coding agent to author the objects ClearFlight manages.
They are plain Markdown with YAML frontmatter; nothing in the service loads them.

| Skill | Produces | Permission needed |
| --- | --- | --- |
| [`clearflight-workflow`](clearflight-workflow/SKILL.md) | a workflow YAML (stages, steps, gates, artifacts) installed into an application | application admin (or git push + sync) |
| [`clearflight-component-template`](clearflight-component-template/SKILL.md) | the application's component field schema | application admin |
| [`clearflight-policy`](clearflight-policy/SKILL.md) | the system-wide release policy (Control template), exported to / imported from a YAML file | system admin |
| [`clearflight-evidence-template`](clearflight-evidence-template/SKILL.md) | the release evidence sheet bound to one pipeline | application admin |
| [`clearflight-python-script`](clearflight-python-script/SKILL.md) | a Python script workflow step (`clearflight_python_script`) with context, credentials, outputs and artifacts | application admin (or workflow author) |

## Install

```bash
# Any agent that reads a personal skills directory works; the two common layouts are
# Claude Code (~/.claude/skills) and CodeBuddy (~/.codebuddy/skills).
cp -r skills/clearflight-* ~/.claude/skills/
```

Each directory is standalone: the agent loads one `SKILL.md`, and every skill repeats the four
lines needed to reach the API, so no shared reference has to be found first.

## Common ground

All five assume:

- `CLEARFLIGHT_URL` — the service root (default `http://127.0.0.1:8899`)
- `CLEARFLIGHT_TOKEN` — an application client token, or the operator token for system-level writes
- `CLEARFLIGHT_APP` — the application id for application-scoped objects (a client token already
  pins one; the operator token does not)

and the same reading order: **look at what exists before writing**. Each skill opens with the two
or three `GET`s that make a duplicate, a rename or a data-losing replace visible before it happens.

The skills describe the HTTP API rather than the web UI. Anything they create is the same object
the UI edits, with the same validation, audit rows and optimistic locks.
