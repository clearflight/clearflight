# Examples

> The bundled reference workflows. Extracted from `README.md` in 3.3.0; consolidated in 1.0.0.
>
> **Nothing installs these automatically.** They are not a workflow directory, they do not
> appear in any application, and there is no button that copies them for you. Pick the file you
> want, put it in that application's workflow directory (or in the git repository that
> application points at), then adapt its steps to your project.

**Start with [`examples/README.md`](../examples/README.md)** — the agent-facing quick reference
(schema keys, context namespaces, built-in variables, credential and input references, limits,
Python SDK and report format), mapped to the files below.

## The workflows

- `examples/workflow-features.yml`: **the canonical reference** — one annotated pipeline covering
  every workflow/stage/step key and the limits the loader enforces: DAG/parallelism, `when`,
  retries with backoff/jitter, timeouts, `ignore_errors`, tasks, playbook, named artifacts,
  `outputs`, built-ins, every context reference style, manual/input/role gates, report lights,
  a Python script step with the SDK, `on_failure` rollback/notify and notifications.
- `examples/quickstart.yml`: the smallest runnable pipeline — stages, `needs`, `register`, flat
  and structured context reads, and skipped/ignored states. Used by the UI smoke test.
- `examples/ci.release-pipeline.yml`: **the standard release flow** (what components bind by default).
  Five stages — build → deployment → test → release → post-release — with `rollback` on failure,
  6 stages / 23 steps. The deploy target is just an ordinary variable, `deploy_target`. Its
  `repo_url` is a placeholder — point it at your repository (or set it in the component's params)
  before running it.
- `examples/ci.jenkins.yml`: the **Jenkins integration** example — `clearflight_jenkins_executor`
  triggers a job, follows the queue item to an executor, waits for the result with separate
  queue/build timeouts, keeps the console log and JSON status report, and downloads archived
  artifacts; `clearflight_jenkins_log_extract` pulls keyword values such as `purl` out of the log.
- `examples/ci.credential-demo.yml`: **credential binding** — application credentials at all three
  levels, `cred.<name>.<field>` direct reads, `user_credentials` notes, and log redaction.
- `examples/ci.sonar.yml`: the **SonarQube quality gate** example — `clearflight_sonar_scan`, gate
  polling and the report URL handed to downstream steps.
- `examples/scripts/status_light.py`: a complete `clearflight_python_script` script showing the
  public SDK (`var`, `steps`, `input`, `credential`, `artifact_path`, `set_outputs`, `log`,
  `fail`), and the `clearflight.report.json` format consumed by Release evidence.
- `examples/playbooks/*.yml`: plain Ansible playbooks referenced from a step with `playbook:`.
- `examples/ledger-templates/springboot-cicd.json`: the bundled release-evidence template (see
  `docs/release-evidence.md`).
- `modules/*.py`: custom module examples; `clearflight_hello.py` doubles as the template for
  writing one. `GET /api/v1/modules` lists the ones visible to an application.

**Components are rows**, and no example components ship: `components/*.yml` was removed and the
registry starts empty for every application. Create one on the Components page (name, repository,
which pipelines to bind); the yml export of any component shows the format.

To run one of these workflows, copy it into the application's workflow directory — for the default
application that is `var/workflows` (see the application's workflow directory), for any other it is
`var/apps/<id>/workflows`. A workflow sourced from a git repository is read from that checkout
instead. A custom module dropped into `modules/` appears after refreshing the Modules page (system
administrators only — a workflow calls it by name either way).

The demo pipelines that clone a project (`workflow-features`, `ci.release-pipeline`) keep a
placeholder `repo_url` and assume the layout of the sample project they were written for. Point
`repo_url` at your own repository and adjust the steps.
