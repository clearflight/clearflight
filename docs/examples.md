# Examples

> Reference workflows, to be read and copied. Extracted from `README.md` in 3.3.0.
>
> **Nothing installs these automatically.** They are not a workflow directory, they do not
> appear in any application, and there is no button that copies them for you. Pick the file you
> want, put it in that application's workflow directory (or in the git repository that
> application points at), then adapt its steps to your project.

---

## The workflows

- `examples/ci.release-pipeline.yml`: **the standard release flow** (what components bind by default).
  Five stages — build → deployment → test → release → post-release — with `rollback` on failure, 6
  stages / 23 steps, about 20s; the deploy directory is isolated by `deploy_target` and keeps a rollback
  pointer. Start here to adapt your own release flow. **It contains no environment field**: the deploy
  target is just an ordinary variable, `deploy_target`. Its `repo_url` is a placeholder — point it at
  your repository (or set it in the component's params) before running it.
- `examples/ci.fail-demo.yml`: demonstrates retries, `ignore_errors`, cascading skips, and `on_failure`
  alerting.
- `examples/ci.credential-demo.yml`: demonstrates credential injection into env / extra_vars and log
  redaction.
- `examples/ci.custom-module.yml`: the **custom module** example — `clearflight_hello` /
  `clearflight_http_check` / `clearflight_version_bump`, working on both backends.
- `examples/retry-timeout-notify.yml`: **retry backoff / workflow-level timeout / failure notification** —
  `retry_backoff: exponential` + `retry_max_delay` + `retry_jitter`, workflow `timeout` (terminal state
  `timed_out`), and `notify:` declaring a webhook channel.
- `examples/ci.context-demo.yml`: the **run context** example — register results read and written across
  3 stages, structured `ctx.*` access, and a failed result consumed downstream.
- `examples/ci.jenkins.yml`: the **Jenkins integration** example — `clearflight_jenkins_executor` triggers a
  job, follows the queue item to an executor, waits for the result with separate queue/build timeouts,
  and keeps the console log plus a JSON status report as named artifacts (`console` / `status`).
- `examples/ci.input-demo.yml`: the **manual input gate** example — `step.inputs` stops for a form,
  storage isolated by `(stage, step)`, both the fully qualified `{{ inputs['stage/step'].key }}` and the
  shorthand `{{ inputs.step.key }}`, and two same-named `version` fields that do not collide.
- `examples/ci.demo.yml` (6 stages / 15 steps): the shortest complete chain — clone → build →
  test/scan → package → deploy → notify on failure. Start here to see how the modules fit together.
- `examples/ci.full-demo.yml` (10 / 34): the same chain with artifacts, gates, parallel branches and
  a release note.
- `examples/ci.cicd-showcase.yml` (11 / 51): staging and production as two step groups inside one
  `deploy` stage, with a rollback path.
- `examples/ci.all-features.yml` (13 / 52): the catalogue — parallel steps, `when`, retries, inputs,
  artifacts, status lights and rollback in one run.
- `modules/*.py`: custom module examples; `clearflight_hello.py` doubles as the template for writing one.

**Components are rows**, and no example components ship: `components/*.yml` was removed and the
registry starts empty for every application. Create one on the Components page (name, repository,
which pipelines to bind); the yml export of any component shows the format.

To run one of these workflows, copy it into the application's workflow directory — for the default
application that is `var/workflows` (see `paths.workflow_dirs` in `config.yaml`), for any other it is
`var/apps/<id>/workflows`. A workflow sourced from a git repository is read from that checkout
instead. A custom module dropped into `modules/` appears after refreshing the Modules page (system
administrators only — a workflow calls it by name either way).

The four pipelines that used to clone a bundled sample (`ci.demo`, `ci.full-demo`,
`ci.cicd-showcase`, `ci.all-features`) are kept as working examples of the *shape*: their
`repo_url` is a placeholder, and the build steps assume the layout of the sample project they were
written for. Point `repo_url` at your own repository and adjust the steps.
