"""Data model and load-time validation for workflow YAML.

One workflow = one YAML file:

    name: demo-ci
    vars: {...}
    env: {...}
    on_failure: [notify]
    stages:
      - name: build
        steps:
          - name: compile
            module: command
            args: {cmd: "make build"}

Each step is one Ansible module execution (ad-hoc module + args); a step may also reference an
external ansible playbook yaml directly via `playbook:`.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

import warnings

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import templating
from .core import toolchain
from .core.constants import BUILTIN_KEYS, ROLE_NAME_RE

# `register` is an ansible keyword; keep the field name and silence pydantic's shadow warning
warnings.filterwarnings("ignore", message=r'Field name "register"', category=UserWarning)

#: Upper bound on the retry count of a single step. Without it, `retries: 1000` with exponential
#: backoff would occupy the worker thread forever, and the UI could not tell retrying from a
#: hang (Phase-1 review issue 11).
MAX_RETRIES = 10

# ---------------------------------------------------------------- data model


def as_credential_list(value: Any) -> List[str]:
    """Accept both `credentials: prod-api` and `credentials: [a, b]`."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out: List[str] = []
        for item in value:
            text = str(item).strip()
            if text and text not in out:
                out.append(text)
        return out
    raise ValueError("credentials must be a credential name or a list of credential names")


def as_name_list(value: Any) -> List[str]:
    """Accept both `needs: a` and `needs: [a, b]`; dedupe and drop empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out: List[str] = []
        for item in value:
            text = str(item).strip()
            if not text:
                continue
            if text not in out:
                out.append(text)
        return out
    raise ValueError("needs must be a name or a list of names")


def assert_no_cycle(graph: Dict[str, List[str]], label: str = "") -> None:
    """Detect cycles with an iterative three-color DFS; raise ValueError when one exists.

    Iterative rather than recursive: steps vastly outnumber stages, and long chains risk
    RecursionError. Unknown nodes (not in graph) are skipped — the caller validates existence
    first; this only looks for cycles.
    """
    white, gray, black = 0, 1, 2
    color = {n: white for n in graph}
    for root in graph:
        if color[root] != white:
            continue
        color[root] = gray
        path = [root]
        stack = [(root, iter(graph.get(root, [])))]
        while stack:
            node, it = stack[-1]
            descended = False
            for dep in it:
                if dep not in color:
                    continue
                if color[dep] == gray:
                    raise ValueError(f"{label}dependency cycle: " + " -> ".join(path + [dep]))
                if color[dep] == white:
                    color[dep] = gray
                    path.append(dep)
                    stack.append((dep, iter(graph.get(dep, []))))
                    descended = True
                    break
            if not descended:
                color[node] = black
                path.pop()
                stack.pop()


#: set_fact arguments that are ansible switches, not variable names
_SET_FACT_SWITCHES = ("cacheable", "_raw_params", "key_value")


def _set_fact_keys(step: "Step") -> List[str]:
    """Variable names a step writes through set_fact."""
    keys: List[str] = []
    for task in step.effective_tasks():
        if str(task.module or "").split(".")[-1] != "set_fact":
            continue
        args = task.args if isinstance(task.args, dict) else {}
        for key in args:
            text = str(key)
            if text in _SET_FACT_SWITCHES:
                continue
            keys.append(text)
    return keys


def as_artifact_list(value: Any) -> List[Union[str, "ArtifactSpec"]]:
    """Normalize `artifacts:` before pydantic's union tries both branches.

    A dict without `name` would otherwise fail as "Input should be a valid string", which is
    true and useless. The rule is: a bare string is an unnamed glob, a mapping is a named
    handle -- say so.
    """
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        value = [value]
    out: List[Any] = []
    for item in value:
        if isinstance(item, dict):
            if not str(item.get("name") or "").strip():
                raise ValueError(
                    "an artifact mapping needs a `name` (that is the handle later steps "
                    "reference); write a bare string for an unnamed glob")
            if not str(item.get("path") or "").strip():
                raise ValueError(f"artifact `{item.get('name')}` needs a `path`")
        out.append(item)
    return out


class ArtifactSpec(BaseModel):
    """A named artifact: `{name: package, path: dist/*.tar.gz}`.

    The name is the handle a template uses (`{{ artifacts.<stage>.package }}`), so it has to
    be stable while the path may be a glob that matches one or several files. Written as a
    separate model rather than a dict so a typo (`pth:`) is rejected instead of silently
    producing an unnamed artifact.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    path: str

    @field_validator("name", "path", mode="before")
    @classmethod
    def _as_text(cls, value: Any) -> str:
        return str(value).strip()

    @model_validator(mode="after")
    def _non_empty(self) -> "ArtifactSpec":
        if not self.name:
            raise ValueError("artifact `name` must not be empty")
        if not self.path:
            raise ValueError(f"artifact `{self.name}`: `path` must not be empty")
        return self


def artifact_entries(items: Sequence[Any]) -> List[Tuple[Optional[str], str]]:
    """`(label, path)` for every declaration, in order. A bare string has no label."""
    out: List[Tuple[Optional[str], str]] = []
    for item in items or []:
        if isinstance(item, ArtifactSpec):
            out.append((item.name, item.path))
        elif isinstance(item, dict):
            out.append((str(item.get("name") or "").strip() or None, str(item.get("path") or "")))
        else:
            out.append((None, str(item)))
    return out


class Task(BaseModel):
    """A single execution unit inside a step (module or playbook + control fields).

    Several Tasks make up the full action sequence of one step and run in declaration order.
    trigger / artifacts / register live at the step level; Task has no concept of them (they are
    parts of a step).
    """

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = None
    module: Optional[str] = None
    args: Union[Dict[str, Any], str, None] = None
    playbook: Optional[str] = None
    when: Optional[str] = None
    ignore_errors: bool = False

    @model_validator(mode="after")
    def _check(self) -> "Task":
        if not self.module and not self.playbook:
            raise ValueError("A task must specify either module or playbook")
        if self.module and self.playbook:
            raise ValueError("module and playbook cannot be used together")
        return self


class StepInput(BaseModel):
    """One input field of a manual approval gate step (the Jenkins `input` fields).

    Declared under the step's `inputs`; when the step is also `trigger: manual`, reaching it
    pauses the run for the user to fill in the form, and the submitted values are written to the
    run context for later steps to reference.

    Isolation semantics: input values are isolated by **stage / step**, so same-named fields in
    different steps do not affect each other (the storage slot is
    `(run_id, scope, stage, step, key)`).
    """

    model_config = ConfigDict(extra="forbid")

    #: Context key name (referenced later as `{{ inputs.<step>.<key> }}`).
    #: Must be a valid identifier so that no quotes are needed inside `{{ }}`.
    key: str
    #: Form display name; falls back to key when omitted
    label: Optional[str] = None
    #: Value type: string / number / bool / choice
    type: Literal["string", "number", "bool", "choice"] = "string"
    #: Whether the field is required
    required: bool = False
    #: Default value; when omitted, string is "", bool is false, choice takes the first option
    default: Any = None
    placeholder: Optional[str] = None
    #: Regex validation (string only), e.g. '^\d+\.\d+\.\d+$'
    pattern: Optional[str] = None
    #: Input description (hint below the form field)
    help: Optional[str] = None
    #: Candidate values when type=choice (must be non-empty)
    choices: List[str] = Field(default_factory=list)

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        v = (value or "").strip()
        if not v:
            raise ValueError("Input key cannot be empty")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v):
            raise ValueError(
                f"Invalid input key `{v}`: must start with a letter or underscore and contain "
                "only letters, digits and underscores")
        return v

    @model_validator(mode="after")
    def _check(self) -> "StepInput":
        if self.type == "choice" and not self.choices:
            raise ValueError(f"Input `{self.key}` requires choices when type=choice")
        if self.type != "choice" and self.choices:
            raise ValueError(f"Input `{self.key}` only supports choices when type=choice")
        if self.pattern:
            if self.type != "string":
                raise ValueError(f"Input `{self.key}` only supports pattern when type=string")
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(
                    f"Input `{self.key}` pattern is not a valid regex: {exc}") from exc
        if self.default is not None and self.type == "choice":
            if str(self.default) not in self.choices:
                raise ValueError(
                    f"Input `{self.key}` default is not among the choices: {self.default}")
        return self

    def effective_label(self) -> str:
        return self.label or self.key

    def effective_default(self) -> Any:
        """Pick a sensible initial form value per type when default is not set."""
        if self.default is not None:
            return self.default
        if self.type == "bool":
            return False
        if self.type == "choice":
            return self.choices[0] if self.choices else ""
        return "" if self.type == "string" else None


def _plain_identifier(value: str, kind: str, why: str) -> str:
    """Reject a name that can steer a path or split a composite key.

    `name: ../../x` used to reach `artifacts/<run>../../x`: mkdir -p created it and the copies
    landed there before the row insert rejected the path -- a file nothing pointed at, outside
    the run. Rejecting at load time is the only place that covers every run, including a replay
    of an old workflow file. `display` is free-form and is what users see; `name` is an
    identifier.

    Stage and Step share this: stages are artifact directories, and step names are half of every
    `stage/step` key (policy rules, audit lines, API paths, the script workspace). A step named
    `../../pwn` used to pass validation while its stage sibling was refused -- the same input
    should not have two answers.
    """
    name = str(value)
    parts = Path(name).parts
    if (not name or name != name.strip() or len(parts) != 1
            or parts[0] in (".", "..") or "\\" in name or "\x00" in name):
        raise ValueError(
            f"{kind} name [{name}] is not a plain identifier: {why}, so it must not contain "
            "path separators, '..', leading/trailing spaces, or NUL")
    return name


class Step(BaseModel):
    """One execution unit: a single module/playbook (shorthand) or a multi-module sequence."""

    model_config = ConfigDict(extra="forbid")

    name: str
    #: Names of the steps this step depends on (within the same stage). Once declared, this step
    #: waits for all dependencies to finish; steps without dependencies run in parallel with it.
    needs: List[str] = Field(default_factory=list)
    module: Optional[str] = None
    args: Union[Dict[str, Any], str, None] = None
    playbook: Optional[str] = None
    #: Multi-module sequence: the step's full action list (mutually exclusive with the single
    #: module/playbook shorthand)
    tasks: List[Task] = Field(default_factory=list)
    description: Optional[str] = None

    register: Optional[str] = None
    when: Optional[str] = None
    ignore_errors: bool = False
    retries: int = 0
    retry_delay: float = 1.0
    #: Retry backoff strategy: fixed = always retry_delay; exponential = retry_delay * 2^(n-1)
    retry_backoff: Literal["fixed", "exponential"] = "fixed"
    #: Backoff cap (exponential only): a single wait never exceeds this many seconds
    retry_max_delay: Optional[float] = None
    #: Jitter ratio 0~1: randomize the computed wait by +-jitter to avoid thundering herds
    retry_jitter: float = 0.0
    #: Timeout of a single attempt (seconds), **excluding retries**: `retries: 2, timeout: 60`
    #: runs at most 3 x 60s plus backoff. Falls back to the global `default_step_timeout`.
    #: (A "total duration cap including retries" would be a separate field and does not exist
    #: yet — see review #14)
    timeout: Optional[int] = None
    env: Dict[str, str] = Field(default_factory=dict)
    #: Files to collect. A bare string is a glob ("dist/*.tar.gz"); `{name, path}` gives the
    #: match a handle that later steps read as `{{ artifacts.<stage>.<name> }}`.
    artifacts: List[Union[str, ArtifactSpec]] = Field(default_factory=list)
    #: Variables this step writes, rendered when the step finishes: `{version: "{{ base }}"}`.
    #: Same effect as a `set_fact` task, without needing a second step — and unlike
    #: `register` (which stores the whole module result) it stores just what you name.
    outputs: Dict[str, Any] = Field(default_factory=dict)
    #: Bound credential names; the injection scope is this step only (minimal exposure)
    credentials: List[str] = Field(default_factory=list)
    #: Personal credentials (the run initiator's own): a Jenkins / Jira token issued to a
    #: person, not to the team. Same three-layer merge as `credentials`; the two keys may not
    #: name the same credential -- which token that would be is a guess, and a silent one.
    user_credentials: List[str] = Field(default_factory=list)
    #: Trigger mode: auto = run automatically once dependencies are ready; manual = an approval
    #: gate: the step waits for a person on every entry point (API, Web UI, releases, schedules,
    #: CLI) and cannot be released by the submission itself.
    #: Falls back to workflow.trigger when omitted; when neither is set the step runs
    #: automatically. Only a **written** `manual` is a gate -- "not declared" is not "someone
    #: approves it". See `resolve_trigger`.
    trigger: Optional[Literal["auto", "manual"]] = None
    #: Manual input fields (Jenkins input semantics). Once declared, the step is only released
    #: after the user submits the form; the values go into the run context and later steps
    #: reference them via `{{ inputs.<step>.<key> }}`.
    #: Values are isolated by stage/step, so same-named fields in different steps do not clash.
    inputs: List[StepInput] = Field(default_factory=list)
    #: Who may trigger this step (release a manual gate / submit inputs).
    #:
    #: - empty: any application member (the default, same as before this change)
    #: - non-empty: must hold **any** of these roles. Application administrators and system
    #:   administrators always pass (otherwise the last admin leaving would deadlock the flow)
    #:
    #: Roles come from the application's member roles (admin / developer / custom, e.g. qa).
    roles: List[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _plain_name(cls, value: str) -> str:
        """A step name is half of every `stage/step` key -- see `_plain_identifier`."""
        return _plain_identifier(value, "Step", "it is half of every stage/step key")

    @field_validator("credentials", mode="before")
    @classmethod
    def _as_credentials(cls, value: Any) -> List[str]:
        return as_credential_list(value)

    @field_validator("user_credentials", mode="before")
    @classmethod
    def _as_user_credentials(cls, value: Any) -> List[str]:
        return as_credential_list(value)

    @field_validator("needs", mode="before")
    @classmethod
    def _as_needs(cls, value: Any) -> List[str]:
        return as_name_list(value)

    @field_validator("artifacts", mode="before")
    @classmethod
    def _as_artifacts(cls, value: Any) -> List[Any]:
        return as_artifact_list(value)

    @field_validator("roles", mode="before")
    @classmethod
    def _as_roles(cls, value: Any) -> List[str]:
        roles = as_name_list(value)
        for role in roles:
            if not ROLE_NAME_RE.match(role):
                raise ValueError(
                    f"role {role!r} is not a valid role name: start with a lowercase letter "
                    f"and use only lowercase letters / digits / _ / - (2-32 characters); "
                    f"role names are case-sensitive, so [QA] will never match the qa role")
        return roles

    @model_validator(mode="after")
    def _check(self) -> "Step":
        if self.tasks:
            if self.module or self.playbook:
                raise ValueError("tasks cannot be used together with module/playbook")
        else:
            if not self.module and not self.playbook:
                raise ValueError("A step must specify one of module, playbook or tasks")
            if self.module and self.playbook:
                raise ValueError("module and playbook cannot be used together")
        if self.retries < 0:
            raise ValueError("retries cannot be negative")
        # upper bound: retries: 1000 with exponential backoff would hog the thread forever, and
        # the UI could not tell "retrying" from "stuck" (Phase-1 review issue 11)
        if self.retries > MAX_RETRIES:
            raise ValueError(f"retries cannot exceed {MAX_RETRIES}")
        # timeout: 0 and negative values make the step time out immediately (the backend fails
        # on timeout <= 0), while the author most likely meant "no limit" — reject it and force
        # an explicit value
        if self.timeout is not None and self.timeout <= 0:
            raise ValueError("Step timeout must be a positive number (seconds)")
        if self.retry_delay is not None and self.retry_delay < 0:
            raise ValueError("retry_delay cannot be negative")
        if self.retry_max_delay is not None and self.retry_max_delay < 0:
            raise ValueError("retry_max_delay cannot be negative")
        if not (0 <= self.retry_jitter <= 1):
            raise ValueError("retry_jitter must be between 0 and 1")
        # input keys must be unique, otherwise a later field silently overrides an earlier one
        # on submit and the user cannot notice
        if self.inputs:
            seen = set()
            for spec in self.inputs:
                if spec.key in seen:
                    raise ValueError(f"Duplicate key `{spec.key}` in inputs")
                seen.add(spec.key)
        # Two artifacts with the same name would make `{{ artifacts.<stage>.<name> }}` resolve
        # to whichever was collected last — silently, and in a different order under parallel
        # execution. Reject it where the author can see it.
        seen_labels: set = set()
        for label, _ in artifact_entries(self.artifacts):
            if not label:
                continue
            if label in seen_labels:
                raise ValueError(f"Duplicate artifact name `{label}` in step `{self.name}`")
            seen_labels.add(label)
        for key in self.outputs:
            if not str(key).strip():
                raise ValueError(f"Step `{self.name}`: an outputs key must not be empty")
        return self

    def effective_tasks(self) -> List[Task]:
        """Normalize to a task sequence: the single module/playbook shorthand equals one task."""
        if self.tasks:
            return self.tasks
        if self.module:
            return [Task(module=self.module, args=self.args)]
        if self.playbook:
            return [Task(playbook=self.playbook)]
        return []


class Stage(BaseModel):
    """One stage: contains several module executions."""

    model_config = ConfigDict(extra="forbid")

    name: str
    display: Optional[str] = None
    needs: List[str] = Field(default_factory=list)
    when: Optional[str] = None
    #: Three states: None = follow the global switch CLEARFLIGHT_STAGE_PARALLEL_DEFAULT (parallel by
    #: default); true = force step-dependency parallelism; false = force declaration-order
    #: serial execution (escape hatch for the old behavior).
    parallel: Optional[bool] = None
    env: Dict[str, str] = Field(default_factory=dict)
    artifacts: List[Union[str, ArtifactSpec]] = Field(default_factory=list)
    steps: List[Step] = Field(default_factory=list)
    #: Bound credential names; the injection scope covers every step of this stage
    credentials: List[str] = Field(default_factory=list)
    #: Personal credential names for this stage (see `Step.user_credentials`)
    user_credentials: List[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _plain_name(cls, value: str) -> str:
        """The name becomes a directory under the run's artifacts dir -- see `_plain_identifier`."""
        return _plain_identifier(value, "Stage", "it is used as the artifact directory")

    @field_validator("credentials", mode="before")
    @classmethod
    def _as_credentials(cls, value: Any) -> List[str]:
        return as_credential_list(value)

    @field_validator("user_credentials", mode="before")
    @classmethod
    def _as_user_credentials(cls, value: Any) -> List[str]:
        return as_credential_list(value)

    def is_parallel(self, default: bool = True) -> bool:
        """Resolve whether the stage actually runs in parallel: default is used when `parallel`
        is not declared."""
        return default if self.parallel is None else bool(self.parallel)

    @model_validator(mode="after")
    def _check(self) -> "Stage":
        if not self.steps:
            raise ValueError(f"Stage [{self.name}] needs at least one step")
        names = [s.name for s in self.steps]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ValueError(f"Duplicate step names in stage [{self.name}]: {sorted(dup)}")
        if self.name in self.needs:
            raise ValueError(f"Stage [{self.name}] cannot depend on itself")

        known = set(names)
        for st in self.steps:
            for dep in st.needs:
                if dep == st.name:
                    raise ValueError(
                        f"Step [{st.name}] in stage [{self.name}] cannot depend on itself")
                if dep not in known:
                    raise ValueError(
                        f"Step [{st.name}] in stage [{self.name}] depends on a step that does "
                        f"not exist: {dep} (step `needs` is in-stage only: to wait for a step in "
                        "another stage, declare the dependency on the stage's `needs` instead)")
        assert_no_cycle({s.name: list(s.needs) for s in self.steps}, label="step ")
        return self


class Workflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: Optional[str] = None
    version: str = "1"
    vars: Dict[str, Any] = Field(default_factory=dict)
    env: Dict[str, str] = Field(default_factory=dict)
    #: Absolute paths of the tools this workflow calls, referenced as `{{ tools.<name> }}`:
    #:
    #:     tools:
    #:       java: /opt/clearflight-tools/java/bin/java
    #:       npm: /usr/local/node20/bin/npm
    #:
    #: Declaring a tool (a) makes the template resolve to exactly one binary and (b) puts its
    #: directory in front of every step's PATH -- `npm ci` spawns `node`, `mvn` spawns `java`,
    #: and neither comes from the resolved command itself. A declared path that does not exist,
    #: or that the demoted step user cannot execute, fails the run at preflight.
    tools: Dict[str, str] = Field(default_factory=dict)
    on_failure: List[str] = Field(default_factory=list)
    stages: List[Stage]
    #: Bound credential names; the injection scope covers the whole workflow
    credentials: List[str] = Field(default_factory=list)
    #: Personal credential names for the whole workflow (the initiator's own tokens)
    user_credentials: List[str] = Field(default_factory=list)
    #: Cascading trigger mode: used by steps that do not set trigger explicitly. When this is
    #: also empty, steps run automatically -- a gate exists only where `manual` is written.
    trigger: Optional[Literal["auto", "manual"]] = None
    #: Workflow-level total timeout (seconds): on expiry the cancel flow takes over and the run's
    #: terminal state is recorded as timed_out
    timeout: Optional[int] = None
    #: Notification outlets (P1-2): dispatched by event after the run finishes; when empty the
    #: global environment variables are the fallback
    notify: List[Dict[str, Any]] = Field(default_factory=list)

    @field_validator("notify")
    @classmethod
    def _check_notify(cls, v: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        allowed = {"on", "channel", "url", "headers", "to", "subject_prefix"}
        for i, item in enumerate(v):
            if not isinstance(item, dict):
                raise ValueError(f"notify[{i}] must be a mapping")
            extra = set(item) - allowed
            if extra:
                raise ValueError(f"notify[{i}] has unknown fields: {sorted(extra)}")
            channel = str(item.get("channel", "webhook"))
            if channel not in ("webhook", "email"):
                raise ValueError(f"notify[{i}] channel must be webhook or email")
            on = item.get("on") or ["failure"]
            bad = [e for e in on if e not in ("failure", "success", "recovered")]
            if bad:
                raise ValueError(f"notify[{i}] on has invalid events: {bad}"
                                 " (allowed: failure/success/recovered)")
            if channel == "webhook" and not item.get("url"):
                raise ValueError(f"notify[{i}] webhook requires url")
            if channel == "webhook":
                from .core import net
                try:
                    net.assert_scheme(str(item["url"]))
                except net.NetPolicyError as exc:
                    raise ValueError(f"notify[{i}] {exc}") from exc
            if channel == "email" and not item.get("to"):
                raise ValueError(f"notify[{i}] email requires to")
        return v

    @field_validator("credentials", mode="before")
    @classmethod
    def _as_credentials(cls, value: Any) -> List[str]:
        return as_credential_list(value)

    @field_validator("user_credentials", mode="before")
    @classmethod
    def _as_user_credentials(cls, value: Any) -> List[str]:
        return as_credential_list(value)

    @field_validator("tools")
    @classmethod
    def _check_tools(cls, value: Dict[str, str]) -> Dict[str, str]:
        """Validate names and path shape at load time.

        Existence is not checked here: the value may be `{{ node_home }}/bin/npm`, and the
        variable table only exists once the run starts. The run's preflight does that check,
        as the user the step will run as.
        """
        for name, raw in (value or {}).items():
            problem = toolchain.validate_declaration(str(name), raw)
            if problem:
                raise ValueError(problem)
        return value

    # Not a YAML field: backfilled after loading
    path: Optional[str] = None

    @field_validator("stages")
    @classmethod
    def _non_empty(cls, v: List[Stage]) -> List[Stage]:
        if not v:
            raise ValueError("A workflow needs at least one stage")
        return v

    @model_validator(mode="after")
    def _check_graph(self) -> "Workflow":
        names = [s.name for s in self.stages]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ValueError(f"Duplicate stage names: {sorted(dup)}")
        for st in self.stages:
            for dep in st.needs:
                if dep not in names:
                    raise ValueError(
                        f"Stage [{st.name}] depends on a stage that does not exist: {dep}")
        for f in self.on_failure:
            if f not in names:
                raise ValueError(f"on_failure references a stage that does not exist: {f}")
        assert_no_cycle({s.name: list(s.needs) for s in self.stages}, label="stage ")
        if self.timeout is not None and self.timeout <= 0:
            raise ValueError("Workflow timeout must be a positive number (seconds)")
        # A name is either the team's credential or a person's -- never both. Picking one
        # silently ("personal wins") would make "whose token did this run use" unanswerable
        # from the YAML alone, which is the entire point of the second key.
        app_names: set = set(self.credentials or [])
        user_names: set = set(self.user_credentials or [])
        for st in self.stages:
            app_names |= set(st.credentials or [])
            user_names |= set(st.user_credentials or [])
            for step in st.steps:
                app_names |= set(step.credentials or [])
                user_names |= set(step.user_credentials or [])
        both = sorted(app_names & user_names)
        if both:
            raise ValueError(
                "These credentials are declared both as application and as personal: "
                f"{', '.join(both)}. A name is one or the other; rename one of them")
        return self

    @model_validator(mode="after")
    def _check_reserved_names(self) -> "Workflow":
        """Reject a step that writes a name the run already owns.

        Such a write is dropped at run time (an input given by the initiator must not change
        halfway through), which used to surface as a single warn line in a long log: the step
        looked like it produced the value, and downstream silently read the old one. Failing at
        load time turns a debugging session into a message.
        """
        if "tools" in (self.vars or {}):
            raise ValueError(
                "`tools` is a reserved name: declare absolute paths in the workflow-level "
                "`tools:` block (`tools: {npm: /usr/local/bin/npm}`), not under `vars`. The "
                "resolved declaration replaces the variable at run time, so a var of that name "
                "would never be read.")
        reserved = set(BUILTIN_KEYS) | {"tools"} | {str(k) for k in (self.vars or {})}
        clashes: List[str] = []
        for stage in self.stages:
            for step in stage.steps:
                if step.register and step.register in reserved:
                    clashes.append(f"{stage.name}/{step.name}: register `{step.register}`")
                for key in step.outputs:
                    if str(key) in reserved:
                        clashes.append(f"{stage.name}/{step.name}: outputs `{key}`")
                for key in _set_fact_keys(step):
                    if key in reserved:
                        clashes.append(f"{stage.name}/{step.name}: set_fact `{key}`")
        if clashes:
            raise ValueError(
                "these steps write a name the run already owns, so the write would be "
                "dropped: " + "; ".join(clashes) + ". Reserved names are the built-ins ("
                + ", ".join(sorted(BUILTIN_KEYS)) + "), `tools`, and workflow vars. Write the "
                "result under a new name (e.g. `release_version`) and reference that downstream.")
        return self

    @property
    def stage_map(self) -> Dict[str, Stage]:
        return {s.name: s for s in self.stages}

    @property
    def total_steps(self) -> int:
        return sum(len(s.steps) for s in self.stages)


def resolve_trigger(step_trigger: Optional[str], wf_trigger: Optional[str]) -> str:
    """The trigger mode that is *written down*: step wins, then workflow, otherwise auto.

    Both the engine ("does this step gate?") and the policy evaluator ("does this step satisfy
    `require_step(trigger: manual)`?") call this one function. They used to answer separately:
    the engine treated an absent trigger as manual while the policy treated it as auto, so a
    policy rule could be satisfied by a gate the engine would never stop at.
    """
    return step_trigger or wf_trigger or "auto"


class WorkflowError(Exception):
    """Invalid workflow definition."""


# ---------------------------------------------------------------- loading


def load_workflow_file(path: Union[str, Path]) -> Workflow:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise WorkflowError(f"Workflow file not found: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:  # pragma: no cover - depends on pyyaml error types
        raise WorkflowError(f"YAML parse failed {p}: {exc}") from exc
    if not isinstance(raw, dict):
        raise WorkflowError(f"Workflow file must be a YAML mapping: {p}")
    return load_workflow_dict(raw, source_path=str(p))


def load_workflow_dict(raw: Dict[str, Any], source_path: Optional[str] = None) -> Workflow:
    try:
        wf = Workflow(**raw)
    except Exception as exc:  # pydantic ValidationError
        raise WorkflowError(f"Invalid workflow definition: {exc}") from exc
    wf.path = source_path or wf.path
    return wf


def discover_workflows(dirs: List[Path]) -> List[Workflow]:
    """Scan directories for *.yml / *.yaml and return the workflows that parse successfully."""
    found: Dict[str, Workflow] = {}
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.rglob("*")):
            if p.suffix.lower() not in (".yml", ".yaml"):
                continue
            try:
                wf = load_workflow_file(p)
            except WorkflowError:
                # Plain ansible playbooks (list or hosts/tasks structure) are rejected by
                # validation and silently skipped
                continue
            found[str(p.resolve())] = wf
    return list(found.values())


# ---------------------------------------------------------------- input value validation


class InputValidationError(ValueError):
    """Input value validation failed: errors is {key: message}, returned to the frontend as is."""

    def __init__(self, errors: Dict[str, str]):
        self.errors = dict(errors)
        detail = "; ".join(f"{k}: {v}" for k, v in self.errors.items())
        super().__init__(f"Input validation failed — {detail}")


def coerce_input_value(spec: StepInput, raw: Any) -> Any:
    """Convert a raw value from the form/API to the field's target type.

    Raises InputValidationError when conversion fails — frontend widgets are not trusted, the
    server must check for itself.
    """
    errors: Dict[str, str] = {}

    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        if spec.required:
            raise InputValidationError({spec.key: "required"})
        return spec.effective_default()

    if spec.type == "bool":
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("1", "true", "yes", "on", "y", "t"):
            return True
        if text in ("0", "false", "no", "off", "n", "f"):
            return False
        errors[spec.key] = "Expected a boolean (true / false)"
    elif spec.type == "number":
        try:
            value = float(raw)
        except (TypeError, ValueError):
            errors[spec.key] = "Expected a number"
        else:
            # keep integer values as int so that {{ }} does not render 1.0
            return int(value) if value.is_integer() else value
    elif spec.type == "choice":
        value = str(raw)
        if value not in spec.choices:
            errors[spec.key] = f"Must be one of: {', '.join(spec.choices)}"
        else:
            return value
    else:  # string
        value = str(raw)
        if spec.pattern and not re.fullmatch(spec.pattern, value):
            errors[spec.key] = f"Does not match pattern {spec.pattern}"
        else:
            return value

    raise InputValidationError(errors)


def validate_input_values(inputs: List[StepInput], values: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize the input values of one step; returns a dict ready for the context.

    - Only declared keys are accepted; anything else is rejected (so arbitrary keys cannot be
      pushed into the context)
    - Missing optional fields are filled with effective_default(), so referencing steps always
      find the key present
    """
    if not inputs:
        return {}
    declared = {spec.key: spec for spec in inputs}
    unknown = [k for k in (values or {}) if k not in declared]
    if unknown:
        raise InputValidationError(
            {k: "undeclared input field" for k in unknown})

    out: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for key, spec in declared.items():
        raw = (values or {}).get(key)
        if raw is None and not spec.required:
            out[key] = spec.effective_default()
            continue
        try:
            out[key] = coerce_input_value(spec, raw)
        except InputValidationError as exc:
            errors.update(exc.errors)
    if errors:
        raise InputValidationError(errors)
    return out


def _initial_value(spec: StepInput, default: Any) -> Any:
    """The form's initial value for a field whose (possibly rendered) default is `default`.

    `default=None` means "no default": fall back to the type's empty value. This mirrors
    `effective_default` minus its literal-default branch, so a default that was rendered and
    then dropped does not resurrect the raw template text.
    """
    if default is not None:
        return default
    if spec.type == "bool":
        return False
    if spec.type == "choice":
        return spec.choices[0] if spec.choices else ""
    return "" if spec.type == "string" else None


def step_input_to_dict(spec: StepInput, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Serialize a field spec into a dict the frontend can render directly.

    `value` is the initial form value (used before submit). The frontend renders widgets from
    it instead of deriving defaults itself, so the rules are not written twice and drift apart.

    When `ctx` is given, a string `default` is rendered against the run context first, so an
    approval form can be pre-filled with a value computed earlier in the run — e.g.
    `default: "{{ ctx.steps.bump.next_version }}"`. A template that cannot be rendered (an
    undefined variable) degrades to "no default" instead of blocking the form. Non-string
    defaults (numbers, bools) and `choice` defaults are never templates — the load-time check
    keeps a `choice` default a literal among its options — so they pass through unchanged.
    """
    default = spec.default
    if ctx is not None and isinstance(default, str) and templating.is_template(default):
        try:
            default = templating.render_value(default, ctx)
        except templating.UndefinedVariableError:
            default = None
    return {
        "key": spec.key,
        "label": spec.effective_label(),
        "type": spec.type,
        "required": bool(spec.required),
        "default": default,
        "value": _initial_value(spec, default),
        "placeholder": spec.placeholder or "",
        "pattern": spec.pattern or "",
        "help": spec.help or "",
        "choices": list(spec.choices or []),
    }


def find_step(wf: Workflow, stage_name: str, step_name: str):
    """Locate a step by stage / step name; returns None when not found."""
    for stage in wf.stages:
        if stage.name != stage_name:
            continue
        for step in stage.steps:
            if step.name == step_name:
                return step
    return None


def find_step_by_name(wf: Workflow, step_name: str):
    """Locate by step name only (for the `{{ inputs.<step>.<key> }}` shorthand).

    Returns None when the step name appears more than once — when ambiguous, do not guess;
    force the user to write the fully qualified form.
    """
    hits = [s for stage in wf.stages for s in stage.steps if s.name == step_name]
    return hits[0] if len(hits) == 1 else None
