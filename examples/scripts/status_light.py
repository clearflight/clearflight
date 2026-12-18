"""Example clearflight_python_script step.

Copy this file into the reviewed script repository configured as `modules.python_script.repo`
in config.yaml, under `scripts/status_light.py`, and call it from a step (workflows do not pass
the repository URL):

    - name: write-report
      module: clearflight_python_script
      register: report_light
      args:
        ref: <full commit sha>              # tags/branches need allow_unpinned: true
        script: scripts/status_light.py
        context: require                    # fail rather than run without the SDK
      artifacts: ["clearflight.report.json"]

The launcher installs a read-only `clearflight` module before the first line of this file runs.
It is a snapshot taken at step start. What it exposes:

    clearflight.vars / params / var(name, default)     workflow vars + launch parameters
    clearflight.env / run / workflow / stage / step    built-in metadata + descriptors
    clearflight.steps[name] / results(name)            earlier step results (rc/stdout/outputs/status)
    clearflight.stages[stage][step]                    the same, grouped by stage
    clearflight.inputs / input(key, stage=, step=)     values submitted to manual-input gates
    clearflight.credential(name, field) / credential_names()
                                                       ONLY credentials the step declares
    clearflight.artifacts / artifact_path(name)        named artifacts / restore one locally
    clearflight.set_output(key, value) / set_outputs(**kw)
                                                       -> {{ register.outputs.key }} downstream
    clearflight.log(message, level="info")             write a line to the run log
    clearflight.fail(message, code=1)                  fail the step with a readable sentence
    clearflight.artifact(path)                         annotate a produced file (collection still
                                                       follows the step's `artifacts:` globs)
    clearflight.workspace / run_id / step_name / stage_name / as_dict()

Security notes: the system is mounted read-only, the process has rlimits and only the workspace
is writable. `allow_network` and `allow_subprocess` default to true; direct os.system / os.popen /
os.exec* / os.spawn* / os.fork* are always refused. Secret values printed to the log are masked
with `********`, but never print them on purpose — transformed values (base64, slices) evade the
literal redaction.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import clearflight


def _step(name: str) -> dict:
    """One earlier step result, or {} when the step never ran (skipped/failed pipeline)."""
    try:
        return clearflight.results(name, {})
    except clearflight.ClearFlightError:
        return {}


def main() -> None:
    # --- Reading the run ---------------------------------------------------------------
    app = clearflight.var("app_name", "sample-app")          # workflow var + run params
    version = clearflight.var("version", clearflight.var("base_version", "0.0.0"))
    run_id = clearflight.env.get("run_id") or clearflight.run_id
    started_by = clearflight.env.get("user") or "(unknown)"
    clearflight.log(f"[status-light] run={run_id} app={app} version={version} by={started_by}")

    # A manual-input gate: `input()` first checks this step's own gate, then a unique other gate.
    # Name the gate (stage=, step=) when several gates could have submitted the same key.
    strategy = clearflight.input("strategy", "rolling",
                                 stage="approval", step="release_approval")
    go_prod = bool(clearflight.input("go_prod", False,
                                     stage="approval", step="release_approval"))
    ticket = clearflight.input("change_ticket", "",
                               stage="approval", step="release_approval")

    # Earlier step results: keys are step names exactly as written in YAML (hyphens included).
    unit = _step("unit-test")
    probe = _step("http-gate")
    smoke = _step("http-probe")
    build = _step("run-build")

    # Earlier named artifacts (from `artifacts: [{name: archive, path: ...}]`). The workspace
    # path is normally still here; `artifact_path()` restores it from the artifact store when
    # the workspace was cleaned or the step ran on another node.
    archives = (clearflight.artifacts.get("package") or {}).get("archive") or []
    archive_name = os.path.basename(archives[0]) if archives else ""
    archive_size = 0
    if archives:
        try:
            archive_size = Path(clearflight.artifact_path(archives[0])).stat().st_size
        except clearflight.ClearFlightError as exc:
            clearflight.log(f"could not read archive: {exc}", level="warning")

    # Credentials are available ONLY when the step declares them under `credentials:`:
    #   token = clearflight.credential("registry", "password")   # or whole dict without field
    # Here the step declares none, so list what is bound (names only, never values):
    clearflight.log(f"credentials bound to this step: {clearflight.credential_names()}")

    # --- Turning results into fields with lights ---------------------------------------
    unit_ok = str(unit.get("status", "")) in ("success", "ignored")
    gate_ok = str(probe.get("status", "")) == "success"
    smoke_ok = str(smoke.get("status", "")) == "success"
    build_ok = str(build.get("status", "")) == "success"

    fields = [
        {"key": "build", "label": "Build", "format": "code",
         "value": str(build.get("rc", "n/a")), "status": "green" if build_ok else "red"},
        {"key": "tests", "label": "Unit tests", "format": "text",
         "value": str(unit.get("status", "not run")), "status": "green" if unit_ok else "red"},
        {"key": "http_gate", "label": "HTTP gate", "format": "text",
         "value": str(probe.get("status_code", "n/a")), "status": "green" if gate_ok else "red"},
        {"key": "smoke", "label": "Smoke", "format": "text",
         "value": str(smoke.get("status_code", "n/a")), "status": "green" if smoke_ok else "red"},
        {"key": "strategy", "label": "Strategy", "format": "text", "value": str(strategy)},
        {"key": "go_prod", "label": "Production", "format": "text",
         "value": "yes" if go_prod else "no"},
        {"key": "ticket", "label": "Change ticket", "format": "text", "value": str(ticket)},
        {"key": "archive", "label": "Archive", "format": "code",
         "value": f"{archive_name} ({archive_size} bytes)" if archive_name else "not built"},
    ]

    lit = [f for f in fields if f.get("status")]
    green = [f for f in lit if f["status"] == "green"]
    verdict = "green" if len(green) == len(lit) else (
        "red" if any(f["status"] == "red" for f in lit) else "amber")

    # --- Publishing outputs for later steps --------------------------------------------
    # `{{ report_light.outputs.status }}` (or ctx.steps['write-report'].outputs.status) is read
    # by the release stage. Values must be JSON-serialisable; other objects arrive as str().
    clearflight.set_outputs(status=verdict, green=len(green), lit=len(lit))

    # --- clearflight.report.json: optional per-step verdict lights ---------------------
    # Shape v1: schema / summary / fields[{key, label, value, status?, format?}]
    #   - key ^[a-z][a-z0-9_.-]{0,31}$, max 10 fields, label <= 32, value <= 200
    #   - status is per field: green | amber | red (omit for a value with no light)
    #   - format: text | code | link
    # The file is read when the step's artifacts are collected, so `artifacts:` must match it.
    report = {
        "schema": "clearflight.report/v1",
        "summary": f"{app} {version}: {verdict} ({len(green)}/{len(lit)} green)",
        "fields": fields,
    }
    out = Path(clearflight.workspace) / "clearflight.report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    clearflight.artifact("clearflight.report.json")
    clearflight.log(f"[status-light] verdict={verdict} fields={len(fields)} -> {out}")

    # Expected business failure (no traceback): raise clearflight.ClearFlightFailed or call
    # clearflight.fail("deploy check failed: HTTP 503", code=2). Any uncaught exception fails
    # the step with its traceback.
    if verdict == "red":
        clearflight.fail(f"release evidence is red: {len(green)}/{len(lit)} checks green", code=1)


if __name__ == "__main__":
    try:
        main()
    except clearflight.ClearFlightFailed as exc:     # fail() already printed the sentence
        clearflight.log(str(exc), level="error")
        sys.exit(exc.code)
