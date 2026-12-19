"""Workflow engine: DAG scheduling, when/retries/timeout, register variables, state machine, cancel.

Concurrency semantics:
- Stages are always serial (in `needs` topological order)
- Steps inside a stage run in parallel by default: a step may declare `needs`, which
  layers them by dependency, with parallelism inside a layer and a barrier between layers
- Steps in the same layer each get their own variables and ctx snapshot, invisible to
  each other; at the end of a layer the main thread merges register / ansible_facts
  back into the main variable table in declaration order and writes them to context —
  this avoids concurrent writes to the same dict, and guarantees the next layer sees
  the previous layer's results
- With `parallel: false` it falls back to serial declaration order: one step per layer,
  keeping the fail-fast contagion (an upstream failed/canceled step makes all later
  steps skipped)
"""
from __future__ import annotations

import concurrent.futures as futures
import json
import os
import random
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import artifacts as artifacts_mod
from . import reports as reports_mod
from . import backend_ansible, backend_local, events, logstore, redact, script_context, templating
from .backend_local import ExecContext, ModuleResult
from .core.config import Settings, get_settings
from .core.logging import bind, get_logger, unbind
from .core import hostenv, runuser, toolchain
from . import modules
from .core.metrics import gauge, incr, observe
from .core.security import PathPolicy, SecurityError
from .core.text import strip_nul, strip_nul_deep
from .outcomes import (CANCELED_MESSAGE, ON_FAILURE_MESSAGE, bad_dependencies,
                       close_outcome, dependency_message, failed_stages, on_failure_stages,
                       stage_status)
from .repositories import Repositories, get_repositories
from .repositories.contexts import BUILTIN_KEYS, input_slot
from .schema import (InputValidationError, Stage, Step, Workflow,
                     artifact_entries, find_step, find_step_by_name,
                     resolve_trigger, validate_input_values)
from .services.credentials import CredentialService, Resolved

TERMINAL = {"success", "failed", "skipped", "canceled", "timed_out"}

#: How long the right to drive a run lasts without a renewal (seconds). Lives here rather than
#: in `scheduling` because the engine claims the lease too: the fallback driver and a scheduler
#: tick must obey the same rule, or "who may advance this run" would have two answers.
LEASE_TTL = 60


def _make_owner() -> str:
    """This process's identity in the run lease: `host:pid:nonce`."""
    import socket

    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def owner_alive(owner: str) -> bool:
    """Whether the process named by a lease owner still exists.

    Only answerable for this host; for another machine we say "alive" and let the lease TTL
    expire, because guessing wrong means two drivers on one run.
    """
    import socket

    try:
        host, _, rest = (owner or "").partition(":")
        pid = int(rest.split(":", 1)[0])
    except (ValueError, AttributeError):
        return False
    if host != socket.gethostname():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists, owned by someone else
    return True


def _lease(seconds: int) -> str:
    from datetime import timedelta

    return (datetime.now(timezone.utc) + timedelta(seconds=max(0, int(seconds)))).isoformat()


class InputError(Exception):
    """Raised when submitting step inputs fails: code is a stable machine-readable identifier
    for the API to map onto an HTTP status code."""

    def __init__(self, code: str, message: str, errors: Optional[Dict[str, str]] = None):
        self.code = code
        self.errors = dict(errors or {})
        super().__init__(message)


def _retry_delay_for(step: Step, attempt: int) -> float:
    """Seconds to wait before the attempt-th retry (P1-3).

    - fixed: constant retry_delay
    - exponential: retry_delay * 2^(attempt-1), capped by retry_max_delay
    - retry_jitter (0~1): randomize the result by ±jitter so batched tasks do not all
      retry at the same moment
    """
    base = max(float(step.retry_delay or 0.0), 0.0)
    if step.retry_backoff == "exponential":
        delay = base * (2 ** max(attempt - 1, 0))
        if step.retry_max_delay is not None:
            delay = min(delay, float(step.retry_max_delay))
    else:
        delay = base
    jitter = float(step.retry_jitter or 0.0)
    if jitter > 0 and delay > 0:
        delay *= random.uniform(1.0 - jitter, 1.0 + jitter)
    return max(delay, 0.0)


def _sleep_cancelable(seconds: float, cancel: threading.Event) -> bool:
    """Sleep that cancellation can interrupt. Returns True when the full wait elapsed,
    False when canceled midway."""
    deadline = time.time() + max(seconds, 0.0)
    while True:
        remain = deadline - time.time()
        if remain <= 0:
            return True
        if cancel.wait(min(remain, 0.5)):
            return False


# These modules prefer the built-in executor (clearer results / more complex args)
LOCAL_FIRST = {"debug", "set_fact", "assert", "fail", "template"}

# Path arguments of declarative file modules (used for allowlist checks).
# Command modules (command/shell/raw) are arbitrary command execution by nature and are
# not constrained by the path allowlist (workflow authors are trusted); only declarative
# modules that directly read/write the local filesystem are constrained here.
_PATH_KEYS_BY_MODULE = {
    "copy": ("dest", "path", "src"),
    "template": ("dest", "path", "src"),
    "file": ("path", "dest"),
    "stat": ("path"),
    "lineinfile": ("path", "dest"),
    "find": ("paths", "path"),
    "git": ("dest", "path"),
    "replace": ("path", "dest"),
    "blockinfile": ("path", "dest"),
    "ini_file": ("path", "dest"),
}

# Forbidden privilege-escalation commands (lightweight CI: steps may not escalate to root)
_FORBIDDEN_LEADING = ("sudo", "su", "doas")

#: Env keys a workflow may not set through `env:` at any level (workflow / stage / step).
#:
#: These decide **where the sandbox points** and **which policy it runs under**, so letting a
#: step write them means letting the workflow author redefine its own boundary. Measured before
#: this list existed (2.9.3 review 🔴2):
#:
#:     settings allowlist = git.example.com   ->  step.env override = *
#:     real workspace     = /data/workspaces/x ->  step.env override = /tmp/fake-service-root
#:     service-code protection list              ->  [] (everything looks "inside the workspace")
#:
#: The second one is the serious one: `_protect_paths()` deliberately keeps paths inside the
#: workspace writable, so pointing the workspace at the install directory makes `clearflight/`,
#: `modules/` and `web/` writable to the script -- the "service code is read-only" guarantee
#: disappears without a single error message.
_STEP_ENV_RESERVED = frozenset({
    "CLEARFLIGHT_RUN_ID", "CLEARFLIGHT_WORKSPACE",
    "CLEARFLIGHT_CONTEXT_FILE", "CLEARFLIGHT_CONTEXT_DIR",
    "CLEARFLIGHT_RESULT_FILE", "CLEARFLIGHT_CREDENTIALS_FILE",
    "CLEARFLIGHT_ARTIFACT_CHANNEL", "CLEARFLIGHT_ARTIFACT_TOKEN",
    "CLEARFLIGHT_GUARD_POLICY", "CLEARFLIGHT_PROTECT_PATHS",
    "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS", "CLEARFLIGHT_PY_SCRIPT_REPO",
    "CLEARFLIGHT_DATA_DIR", "CLEARFLIGHT_SECRET_KEY", "CLEARFLIGHT_AUTH_TOKEN",
    "HOME", "TMPDIR", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
})


def _drop_reserved_env(layer: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Remove platform-owned keys from one `env:` layer; return (kept, dropped names)."""
    kept: Dict[str, Any] = {}
    dropped: List[str] = []
    for key, value in (layer or {}).items():
        name = str(key)
        if name in _STEP_ENV_RESERVED or name.startswith("CLEARFLIGHT_"):
            # The prefix rule is deliberately broad: a new platform key added later must be
            # protected by default, not only after somebody remembers to list it here.
            dropped.append(name)
            continue
        kept[name] = value
    return kept, dropped


_log = get_logger("clearflight.engine")


# ---------------------------------------------------------------- helpers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ms(started: float) -> int:
    return int((time.time() - started) * 1000)


def _elapsed_ms(started_iso: Optional[str]) -> Optional[int]:
    """Milliseconds since an ISO timestamp, or None when it is missing/unparseable.

    Durations used to come from `time.time()` captured in the function that started the work.
    Once a run can be resumed by another process, the only surviving origin is the column.
    """
    if not started_iso:
        return None
    try:
        started = datetime.fromisoformat(started_iso)
    except (TypeError, ValueError):
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    delta = (datetime.now(timezone.utc) - started).total_seconds() * 1000
    return max(0, int(delta))


def _past_deadline(started_iso: str, timeout_s: float) -> bool:
    """Whether `started_iso + timeout_s` is already in the past."""
    if not started_iso or timeout_s <= 0:
        return False
    try:
        started = datetime.fromisoformat(started_iso)
    except (TypeError, ValueError):
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - started).total_seconds() > timeout_s


def topo_sort(wf: Workflow) -> List[Stage]:
    """Stable topological sort by needs (preserving declaration order)."""
    remaining = list(wf.stages)
    done: set[str] = set()
    out: List[Stage] = []
    while remaining:
        progressed = False
        for st in list(remaining):
            if all(dep in done for dep in st.needs):
                out.append(st)
                done.add(st.name)
                remaining.remove(st)
                progressed = True
        if not progressed:  # cannot happen in theory (schema validates acyclicity)
            out.extend(remaining)
            break
    return out


def step_layers(steps: List[Step]) -> List[List[Step]]:
    """Lay out steps by their `needs`: steps in a layer are independent and may run in
    parallel; layers are separated by a barrier.

    Pure function (no DB / engine state), easy to unit test, and reusable for the UI to
    draw the execution plan.

    - With no dependencies at all it returns a single layer `[steps]`, i.e. "the whole
      stage runs in parallel"
    - Declaration order is preserved inside and between layers, so seq and display order
      are reproducible
    - Dependencies are resolved inside the stage only: names pointing outside are treated
      as missing and ignored (the schema already rejects them)
    """
    if not steps:
        return []
    names = [s.name for s in steps]
    known = set(names)
    # dedupe + keep only dependencies inside this stage
    graph: Dict[str, List[str]] = {
        s.name: [d for d in dict.fromkeys(s.needs) if d in known and d != s.name]
        for s in steps
    }
    order = {n: i for i, n in enumerate(names)}

    indeg = {n: len(graph[n]) for n in names}
    dependents: Dict[str, List[str]] = {n: [] for n in names}
    for n, deps in graph.items():
        for d in deps:
            dependents[d].append(n)

    ready = sorted([n for n in names if indeg[n] == 0], key=lambda x: order[x])
    topo: List[str] = []
    while ready:
        n = ready.pop(0)
        topo.append(n)
        for m in dependents[n]:
            indeg[m] -= 1
            if indeg[m] == 0:
                ready.append(m)
                ready.sort(key=lambda x: order[x])

    if len(topo) != len(names):
        # schema guarantees acyclicity, so reaching here means a bug — raise instead of
        # silently dropping steps
        raise RuntimeError(
            "Step dependency graph cannot be topologically sorted (possible cycle): "
            + ", ".join(sorted(set(names) - set(topo))))

    # derive levels: topological order guarantees the dependencies' levels are known
    level = {n: 0 for n in names}
    for n in topo:
        for m in dependents[n]:
            level[m] = max(level[m], level[n] + 1)

    buckets: Dict[int, List[Step]] = {}
    for s in steps:                       # declaration order -> natural layer order
        buckets.setdefault(level[s.name], []).append(s)
    return [buckets[k] for k in sorted(buckets)]


def _reverse_reachable(graph: Dict[str, List[str]], start: str) -> Set[str]:
    """Nodes reachable backwards from start in the dependency graph (excluding start itself).

    graph is shaped "node -> nodes it depends on", so what this computes is "who depends
    on me".
    """
    rev: Dict[str, List[str]] = {n: [] for n in graph}
    for node, deps in graph.items():
        for d in deps:
            if d in rev and d != node:
                rev[d].append(node)
    seen: Set[str] = set()
    stack = list(rev.get(start, []))
    while stack:
        cur = stack.pop()
        if cur == start or cur in seen:
            continue
        seen.add(cur)
        stack.extend(rev.get(cur, []))
    return seen


def dependent_steps(wf: Workflow, stage_name: str, step_name: str) -> Set[Tuple[str, str]]:
    """Which steps must be reset and rerun together with `stage_name/step_name`.

    Returns `{(stage, step)}` without the target itself. Two hops:

    1. **Inside the stage**: steps reachable backwards from step_name along `needs`
       (step-level precision)
    2. **Across stages**: stages depending on this stage (transitive closure) contribute
       **all** their steps — across stages there is no way to know which part of the
       target's output downstream consumed, so take everything conservatively

    `on_failure` stages stay out of the set: they only run on failure and are handled by
    the rerun's finalization phase.

    Pure function (no DB / engine state), easy to unit test, and used by the UI to draw
    the impact set.
    """
    out: Set[Tuple[str, str]] = set()
    stages = {s.name: s for s in wf.stages}
    target = stages.get(stage_name)
    if target is None:
        return out
    # unknown step name yields an empty set: the cross-stage half only looks at stage
    # deps and would report a pile of false downstream hits
    if step_name not in {s.name for s in target.steps}:
        return out

    known = {s.name for s in target.steps}
    inner = {s.name: [d for d in dict.fromkeys(s.needs) if d in known and d != s.name]
             for s in target.steps}
    for name in _reverse_reachable(inner, step_name):
        out.add((stage_name, name))

    fail_stages = on_failure_stages(wf)
    outer = {s.name: [d for d in dict.fromkeys(s.needs) if d in stages and d != s.name]
             for s in wf.stages}
    for name in _reverse_reachable(outer, stage_name):
        if name in fail_stages:
            continue
        for s in stages[name].steps:
            out.add((name, s.name))

    out.discard((stage_name, step_name))
    return out


def _display_args(step: "Step", variables: Dict[str, Any]) -> Dict[str, Any]:
    """Render args for the panel only, falling back to the source when a value is missing.

    This runs **before** the gate is evaluated, and a step declaring `inputs` has nothing to
    render until the form is submitted. Showing the raw text is honest ("filled in later");
    failing here would park the approval behind a template error. The executed args are
    rendered again after the gate, with the submitted values in place.
    """
    try:
        return templating.render_args(step.args, variables)
    except templating.UndefinedVariableError:
        return step.args if isinstance(step.args, dict) else {}


@dataclass
class StepResult:
    status: str
    vars_delta: Dict[str, Any] = field(default_factory=dict)
    # context entries pending persistence (key -> redacted value), written by _run_steps
    ctx: Dict[str, Any] = field(default_factory=dict)
    #: Status used when persisting the context row. Defaults to status; only ignore_errors
    #: differs — there status must be success (or downstream needs would be wrongly
    #: blocked), while context must faithfully record `ignored`, otherwise the
    #: `run_contexts.status` column contradicts the `status` field inside the value.
    ctx_status: str = ""

    @property
    def status_for_context(self) -> str:
        if self.ctx_status:
            return self.ctx_status
        # `timed_out` is a verdict about the run, not a state of the variable table: the
        # context column only knows success/failed/skipped/canceled/ignored, and downstream
        # steps have to treat an expired gate exactly like a failure (which is also what the
        # CHECK constraint on `run_contexts.status` would enforce, by throwing).
        return "failed" if self.status == "timed_out" else self.status


# ---------------------------------------------------------------- engine


class Engine:
    def __init__(self, backend: Optional[str] = None, max_workers: Optional[int] = None,
                 settings: Optional[Settings] = None, repos: Optional[Repositories] = None,
                 owner: Optional[str] = None):
        self.settings = settings or get_settings()
        self.repos = repos or get_repositories()
        self.backend = (backend or self.settings.backend or "auto").lower()
        #: Identity of this process in the run lease. `host:pid:nonce` -- the host and pid are
        #: what let a restart reclaim its own runs immediately (the process provably no longer
        #: exists) instead of waiting out the lease TTL.
        self.owner = owner or _make_owner()
        # Two pools with different jobs. `pool` runs layers; a layer is short unless a step is
        # long, and a waiting approval does not hold one at all any more. `_dispatch_pool` is
        # the scheduler's single thread; keeping it separate means a slow `advance()` can never
        # starve the loop that renews leases.
        self.pool = futures.ThreadPoolExecutor(
            max_workers=max_workers or self.settings.max_active_runs,
            thread_name_prefix="clearflight-layer",
        )
        self._scheduler: Optional[Any] = None
        self._cancels: Dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._paths = PathPolicy(self.settings)
        self.creds = CredentialService(self.repos, self.settings)
        # privilege-drop identity: empty when disabled / user missing (child keeps
        # the current identity). With per-app isolation `_run_user` is only the shared
        # runtime account/group; each run resolves its own account through `_identity_for_run`.
        self._app_isolation = bool(self.settings.demote_enabled
                                   and self.settings.app_uid_isolation)
        if self._app_isolation:
            # The runtime group and /opt permissions are keyed to this account: create it
            # before the first run needs to resolve a step identity.
            try:
                runuser.ensure_run_user(self.settings)
            except Exception as exc:  # noqa: BLE001 - reported when the first run resolves
                _log.warning("runtime user bootstrap failed: %s", exc)
        self._run_user, self._run_group = self._resolve_demote()
        self._identities: Dict[str, runuser.RunIdentity] = {}
        self._identity_lock = threading.Lock()
        self._runtime_group: Optional[Tuple[str, int]] = None
        self._prepare_run_dirs()
        # context write sequence: contiguous seq per run (not MAX(seq)+1, which would
        # be a read-modify-write race)
        self._ctx_seq: Dict[str, int] = {}
        self._ctx_lock = threading.Lock()
        # running workflows: run_id -> Workflow. Input submission comes from API
        # threads and needs this to validate that a step declares inputs, and its spec.
        # After a restart the dict is cold and entries are rebuilt from the snapshot.
        self._run_workflows: Dict[str, Workflow] = {}
        # in-memory ctx view of running runs: run_id -> ctx_view. Input submission
        # (API thread) writes it, worker threads read it — a step must be able to
        # reference its own inputs right after submission.
        self._ctx_views: Dict[str, Dict[str, Any]] = {}
        # run_id -> renamed ctx names already warned about (`ctx.env`), so a workflow that
        # uses the old name in 40 steps produces one line, not 40
        self._renamed_warned: Dict[str, Set[str]] = {}
        # run-level flags (kept per run_id): the workflow's declared trigger, read at submit
        # so every step resolves `trigger:` against the same snapshot
        self._run_flags: Dict[str, Dict[str, Any]] = {}
        # key set of this run's "input variables": built-ins + wf.vars + launch params.
        # A step's register / ansible_facts may not overwrite them — inputs are facts
        # given by the initiator, and if a step silently changed them, downstream steps
        # and rerun results would become unexplainable.
        self._protected: Dict[str, Set[str]] = {}
        # overwrite warning dedupe: (key, source) — warn once per key per run, or
        # retries / multiple tasks would spam the same line dozens of times
        self._protected_warned: Dict[str, Set[Tuple[str, str]]] = {}
        # layer tasks currently running in this process, per run. Not a correctness mechanism
        # (the lease is), just what keeps one `advance()` from dispatching the same layer twice
        # while the first one is still in the pool.
        self._active_layers: Dict[str, int] = {}
        # per-run locks so a scheduler tick and a `_drive` thread cannot interleave on one run
        self._advance_locks: Dict[str, threading.Lock] = {}
        # how many driving threads this process currently has per run. Without a scheduler
        # `_wake()` starts one, and without this count every finished layer would start another
        # -- the old one is still in its loop, so they pile up and the last one to leave would
        # retire a run that a rerun had already taken over.
        self._drivers: Dict[str, int] = {}
        # runs a rerun worker owns (submitted but not finished). `_advance` must keep its hands
        # off them: the worker resets the stages itself, and a scheduler tick in between would
        # judge a run whose stage rows still say "everything succeeded".
        self._rerunning: Set[str] = set()
        # workspaces that already got the one-time full ownership sweep in this process. The
        # first step of a run pays one recursive walk; later steps only do the cheap top-level
        # scan. A process restart forgets the set, so recovery does the full sweep again.
        self._handed_over: Set[str] = set()
        # "there was a wake while the driver was busy": the driver checks it before parking, so
        # an approval that lands during `_advance()` is not lost.
        self._dirty: Set[str] = set()

    def _resolve_demote(self) -> Tuple[str, str]:
        """Resolve the privilege-drop identity (run_user, run_group); ("", "") when disabled
        or the user is missing."""
        if not self.settings.demote_enabled:
            return "", ""
        user = self.settings.effective_run_user
        try:
            import pwd  # POSIX only; unreachable on Windows because demote_enabled is False

            pwd.getpwnam(user)  # ensure_run_user should have created it at startup; read-only check
        except KeyError:
            _log.warning("Privilege-drop user %s not found, keeping the current identity", user)
            return "", ""
        except ImportError:  # pragma: no cover - Windows
            return "", ""
        group = (self.settings.run_group or "").strip()
        return user, group

    def _runtime_group_entry(self) -> Tuple[str, int]:
        """Resolve (name, gid) of the shared runtime group, caching per engine."""
        if self._runtime_group is None:
            self._runtime_group = runuser.runtime_group(self.settings)
        return self._runtime_group

    def _prepare_run_dirs(self) -> None:
        """Make the run-volume parents traversable by the step user.

        `Settings.ensure_dirs()` creates data/workspaces/runs with whatever umask the service
        happens to have. Under `umask 027` (common for hardened systemd units) those parents
        become 0750 root:root, so a runner-owned workspace still cannot be entered: `mkdir
        <workspace>/jenkins` fails with EACCES naming `/var/lib/clearflight/workspaces/<id>/
        jenkins` even though the workspace itself belongs to the runner. Keep the parents
        root-owned with mode 0750 and the runtime group, the same shape install.sh sets on
        the data dir; only that group can traverse, nobody gets write access. Every per-app
        account is a supplementary member of that group (and carries no other groups).
        """
        if not self._run_user or not hostenv.is_root():
            return
        try:
            if self._app_isolation:
                _name, gid = self._runtime_group_entry()
            else:
                import pwd

                gid = pwd.getpwnam(self._run_user).pw_gid
                if self._run_group:
                    try:
                        import grp

                        gid = grp.getgrnam(self._run_group).gr_gid
                    except (KeyError, ImportError):
                        pass
        except Exception as exc:  # noqa: BLE001 - reported again when a run resolves its uid
            _log.warning("cannot resolve runtime group for %s: %s", self._run_user, exc)
            return
        s = self.settings
        for d in (s.data_dir, s.logs_dir, s.runs_dir, s.workspaces_dir):
            try:
                d.mkdir(parents=True, exist_ok=True)
                st = d.stat()
                if st.st_uid != 0 or st.st_gid != gid:
                    os.chown(d, 0, gid)
                if (st.st_mode & 0o7777) != 0o750:
                    os.chmod(d, 0o750)
            except OSError as exc:
                _log.warning("cannot prepare directory %s for %s: %s", d, self._run_user, exc)

    # ------------------------------------------------------------ per-run identity

    def _legacy_identity(self) -> Optional[runuser.RunIdentity]:
        """The single shared identity (legacy mode / tests that set `_run_user` directly)."""
        if not self._run_user or hostenv.IS_WINDOWS:
            return None
        try:
            import pwd

            pw = pwd.getpwnam(self._run_user)
        except (KeyError, ImportError):
            return None
        gid = pw.pw_gid
        group_name = self._run_group or ""
        if self._run_group:
            try:
                import grp

                gid = grp.getgrnam(self._run_group).gr_gid
            except (KeyError, ImportError):
                pass
        try:
            groups = tuple(int(g) for g in os.getgrouplist(self._run_user, pw.pw_gid))
        except (OSError, AttributeError):
            groups = (pw.pw_gid,)
        return runuser.RunIdentity(user=self._run_user, uid=pw.pw_uid, gid=gid,
                                   groups=groups, group=group_name)

    def _identity_for_app(self, app_id: str) -> runuser.RunIdentity:
        """Resolve (and lazily materialize) the application's execution identity.

        Serialized on the engine lock: two layer threads starting the first runs of the same
        application would otherwise race `useradd` (the loser sees "already exists" and fails
        the run). Across processes the account helpers tolerate winning that same race.
        """
        with self._identity_lock:
            try:
                row = self.repos.applications.get(app_id)
                if row is None:
                    raise KeyError(app_id)
                uid = row.get("runner_uid")
                if uid is None:
                    uid = self.repos.applications.ensure_runner_uid(app_id)
                uid = int(uid)
                cache_key = f"{app_id}:{uid}"
                cached = self._identities.get(cache_key)
                if cached is not None:
                    return cached
                name, real_uid, gid = runuser.ensure_app_user(app_id, uid, self.settings)
                _rt_name, runtime_gid = self._runtime_group_entry()
            except Exception as exc:  # noqa: BLE001 - fail the run, never fall back to root/other
                raise RuntimeError(
                    f"cannot resolve the execution identity for application {app_id}: {exc}"
                ) from exc
            groups = tuple(g for g in (runtime_gid,) if g != gid)
            ident = runuser.RunIdentity(user=name, uid=real_uid, gid=gid, groups=groups,
                                        group=name, app_id=app_id)
            self._identities[cache_key] = ident
            return ident

    def _identity_for_run(self, run_id: str) -> Optional[runuser.RunIdentity]:
        """Identity a step of this run must execute as; None when privilege drop is off."""
        if self._app_isolation:
            return self._identity_for_app(self._run_application(run_id))
        return self._legacy_identity()

    def _log(self, run_id: str, level: str, message: str, **fields: Any) -> Dict[str, Any]:
        """Append a run log record through this engine's own repositories/settings.

        Threading them explicitly keeps logs in the same database as the run even when a test
        (or an embedded engine) uses a private repository aggregate instead of the global one.
        """
        return logstore.append(run_id, level, message, _repos=self.repos,
                              _settings=self.settings, **fields)

    def _chown(self, path: Path, identity: Optional[runuser.RunIdentity] = None) -> None:
        """chown a run-level path to the step identity; failure does not block (the step's
        own preflight/guard reports the real permission problem)."""
        ident = identity or self._legacy_identity()
        if ident is None:
            return
        try:
            hostenv.chown(path, user=ident.uid, group=ident.gid)
        except (OSError, LookupError) as exc:
            _log.warning("chown %s -> %s(%s) failed: %s", path, ident.user, ident.uid, exc)

    def _ensure_workspace(self, workspace: Path, shallow: bool = False,
                          identity: Optional[runuser.RunIdentity] = None) -> None:
        """Make sure the workspace and everything left in it belongs to the run user.

        `_prepare` only chowns the fresh, empty directory. A rerun reuses the workspace from
        the previous attempt, and a workspace created before privilege drop was enabled (or
        under a different run user) is still owned by root/an old account. Steps do not run
        as root, so their first write -- e.g. the jenkins module creating its `jenkins/` log
        directory -- fails with `Permission denied`. Walk without following symlinks and hand
        mismatched entries to the run user; the checkout lock-downs (0555 files) are modes,
        not ownership, and stay intact.

        With `shallow=True` only the workspace root and its direct children are examined; a
        direct child that is not owned correctly is handled the same way (a directory is
        walked recursively, a file is chowned). Every step pays that single `scandir`, which
        covers the "a leftover subdirectory is root-owned and the step cannot create/write
        inside it" case without walking a large checkout on every step (recovery after a
        restart and resumed runs never went through `_prepare`/`_rerun`).
        """
        workspace.mkdir(parents=True, exist_ok=True)
        ident = identity or self._legacy_identity()
        if ident is None:
            return
        self._chown(workspace, ident)
        uid = ident.uid
        gid: Optional[int] = ident.gid

        def _owned(st: os.stat_result) -> bool:
            return st.st_uid == uid and st.st_gid == gid

        if shallow:
            try:
                entries = list(os.scandir(workspace))
            except OSError as exc:
                _log.warning("could not scan workspace %s: %s", workspace, exc)
                return
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if _owned(st):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        self._ensure_workspace(Path(entry.path), identity=ident)
                    else:
                        os.chown(entry.path, uid, gid if gid is not None else -1)
                except OSError:
                    continue
            return

        failures = 0
        for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
            for name in [*dirnames, *filenames]:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                    if os.path.islink(path):
                        # The symlink itself is harmless; its target may live outside the
                        # workspace and must never be touched.
                        continue
                    if _owned(st):
                        continue
                    os.chown(path, uid, gid if gid is not None else -1)
                except OSError:
                    failures += 1
        if failures:
            _log.warning("could not hand %d workspace entries to %s",
                         failures, ident.user)

    def _restore_workspace_if_missing(self, run_id: str, workspace: Path) -> bool:
        """Recreate a missing workspace and restore the run's declared artifacts into it.

        Returns True when the workspace had to be recreated (callers should then hand the
        restored tree to the run identity with a full sweep). Non-artifact temporary files
        are not recoverable across instances by design; declared artifacts are copied back
        from the configured artifact store (local or GCS) via their metadata rows.
        """
        if workspace.exists():
            return False
        workspace.mkdir(parents=True, exist_ok=True)
        restored: List[str] = []
        try:
            restored = self.repos.artifacts.restore_to_workspace(run_id, workspace)
        except Exception as exc:      # noqa: BLE001 - best effort; steps report real errors
            _log.warning("Failed to restore artifacts for run %s: %s", run_id, exc)
        if restored:
            self._log(run_id, "info",
                      f"Workspace was missing on this instance; recreated it and restored "
                      f"{len(restored)} declared artifact(s): " + ", ".join(restored[:10])
                      + (" …" if len(restored) > 10 else ""))
        else:
            self._log(run_id, "info",
                      "Workspace was missing on this instance; recreated it (no declared "
                      "artifacts to restore)")
        return True

    def _next_seq(self, run_id: str, n: int = 1) -> int:
        """Allocate n contiguous context sequence numbers for a run, returning the first."""
        with self._ctx_lock:
            start = self._ctx_seq.get(run_id, 0)
            self._ctx_seq[run_id] = start + max(1, n)
            return start

    def _seed_seq(self, run_id: str) -> None:
        """Seed sequence numbers before a rerun: new context rows must come after all old ones.

        The first execution starts seq at 0 and increments via `_next_seq`; a rerun is a
        new in-process execution whose in-memory `_ctx_seq` was long dropped by `_forget`,
        so continue from MAX(seq) in the DB to make sure `flat()` returns the values
        written by the rerun.
        """
        with self._ctx_lock:
            self._ctx_seq[run_id] = self.repos.contexts.max_seq(run_id) + 1

    # ------------------------------------------------------------ public

    def backend_info(self) -> Dict[str, Any]:
        ansible_ok = backend_ansible.available()
        return {
            "mode": self.backend,
            "ansible_available": ansible_ok,
            "ansible_version": backend_ansible.version() if ansible_ok else "",
            "ansible_reason": backend_ansible.reason(),
            "effective": self._effective_backend(),
            "local_modules": backend_local.SUPPORTED_MODULES,
        }

    def _effective_backend(self) -> str:
        if self.backend == "local":
            return "local"
        return "ansible" if backend_ansible.available() else "local"

    def submit(self, wf: Workflow, params: Optional[Dict[str, Any]] = None,
               request_id: str = "",
               application_id: str = "default", workflow_rev: str = "",
               snapshot_text: Optional[str] = None, actor: str = "",
               actor_id: str = "", actor_source: str = "",
               backend: str = "") -> str:
        """Submit a run asynchronously, returning run_id.

        Approval is not a per-run switch: a step that writes `trigger: manual` (or declares
        `inputs` / `roles`) waits for a person no matter which channel submitted the run.

        snapshot_text: the raw yml this run uses (read from wf.path when omitted). It is
        persisted as run_dir/workflow.yml, and "look back at this run's definition" always
        reads it afterwards — later changes to the source directory cannot affect it.
        workflow_rev is the git coordinate of this content (empty for local sources).

        actor / actor_id / actor_source: initiator identity, persisted into the
        runs table and read back by the engine as the built-in variables `user` /
        `user_id` / `user_source`. The execution thread has no request context, so
        "persist first, read back later" is the only way. Empty when omitted, and
        `{{ user }}` renders as empty.
        """
        run_id = uuid.uuid4().hex[:12]
        cancel = threading.Event()
        snapshot_yaml, sha = self._snapshot(run_id, wf, snapshot_text)
        app_id = application_id or "default"
        # Check the quota under the lock: there must be no window between `count_active()`
        # and the INSERT, otherwise N concurrent requests all read the same active count,
        # all pass, and max_active_runs means nothing (Phase-2 review issue 4). The check
        # in RunService.create stays as a fast fail.
        with self._lock:
            active = self.repos.runs.count_active(app_id)
            if active >= self.settings.max_active_runs:
                raise SecurityError(
                    f"Reached the limit of {self.settings.max_active_runs} concurrent runs,"
                    f" please try again later",
                    "quota_exceeded", 429)
            self._cancels[run_id] = cancel
            # The backend is pinned on the run row: an explicit per-request choice must be
            # honoured by the executing thread, not by swapping in another Engine instance
            # (a swapped engine owns the cancel/gate events, so cancel() silently missed the
            # run and only rewrote the status row while execution continued).
            self.repos.runs.create(run_id, wf.name, wf.path or "", params or {},
                                   (backend or self._effective_backend()),
                                   request_id=request_id,
                                   application_id=app_id,
                                   workflow_rev=workflow_rev or "",
                                   workflow_sha256=sha,
                                   workflow_yaml=snapshot_yaml,
                                   actor=actor, actor_id=actor_id,
                                   actor_source=actor_source)
        # Event delivery is filtered by application (Phase-3 review issue 5): events carry
        # no tenant and are resolved via run_id, so register as soon as the run exists
        events.bind_run(run_id, app_id)
        incr("runs_submitted", workflow=wf.name)
        # Keep the parsed object: the first advance would otherwise re-read the snapshot it
        # was just written from. Every later advance reads state from the DB instead, which is
        # what makes a restart able to pick the run up from the middle.
        self._run_workflows[run_id] = wf
        self._wake(run_id)
        return run_id

    def run_sync(self, wf: Workflow, params: Optional[Dict[str, Any]] = None,
                 on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
                 application_id: str = "default", workflow_rev: str = "",
                 snapshot_text: Optional[str] = None, actor: str = "",
                 actor_id: str = "", actor_source: str = "") -> Dict[str, Any]:
        """Synchronous execution (used by the CLI). Returns when the run either finishes or
        parks on an approval gate; see `submit` for the actor triple."""
        run_id = uuid.uuid4().hex[:12]
        cancel = threading.Event()
        with self._lock:
            self._cancels[run_id] = cancel
        snapshot_yaml, sha = self._snapshot(run_id, wf, snapshot_text)
        self.repos.runs.create(run_id, wf.name, wf.path or "", params or {},
                               self._effective_backend(),
                               application_id=application_id or "default",
                               workflow_rev=workflow_rev or "",
                               workflow_sha256=sha,
                               workflow_yaml=snapshot_yaml,
                               actor=actor, actor_id=actor_id,
                               actor_source=actor_source)
        events.bind_run(run_id, application_id or "default")
        unsub = events.subscribe(on_event) if on_event else None
        self._run_workflows[run_id] = wf
        try:
            self._drive(run_id, stop_when_idle=False)
        finally:
            if unsub:
                unsub()
            self._forget(run_id)
            self._run_flags.pop(run_id, None)
            redact.clear(run_id)
        return self.repos.runs.get(run_id) or {"id": run_id}

    def _snapshot(self, run_id: str, wf: Workflow,
                  snapshot_text: Optional[str] = None) -> Tuple[str, str]:
        """Prepare this run's workflow snapshot: returns (raw yaml, sha256).

        The raw text is stored in `runs.workflow_yaml` by the caller's `runs.create(...)` so
        every instance can read it; writing `run_dir/workflow.yml` stays a best-effort local
        cache for compatibility. Empty text returns ("", "").
        """
        from .services.workflow_snapshot import sha256_text, write_snapshot

        text = snapshot_text
        if text is None:
            # caller passed no raw text (CLI / tests building objects directly): read the source
            try:
                text = Path(wf.path).read_text(encoding="utf-8") if wf.path else ""
            except OSError:
                text = ""
        if not text:
            return "", ""
        sha = sha256_text(text)
        write_snapshot(self.settings, run_id, text)
        return text, sha

    def submit_rerun(self, wf: Workflow, run_id: str, stage: str, step: str,
                     params: Optional[Dict[str, Any]] = None,
                     include_downstream: bool = True) -> bool:
        """Rerun one step inside the original run. False if running.

        Difference from `submit`: no new run, no workspace rebuild; only the target (and, unless
        `include_downstream` is false, its downstream) is reset to pending and run again, all
        other stage / step results are kept as they are.

        A rerun must earn its approval again: approvals are cleared for the steps that will
        actually run, and every gate in the hit set is recomputed from the workflow's
        declarations, so "cancel -> rerun" cannot silently release a step waiting for a person.
        """
        targets = {(stage, step)}
        if include_downstream:
            targets |= dependent_steps(wf, stage, step)
        with self._lock:
            if run_id in self._cancels:      # dedupe: a running run accepts no rerun
                return False
            cancel = threading.Event()
            self._cancels[run_id] = cancel
            # From this moment the run belongs to the rerun worker, even though it has not
            # started yet. Without the flag a scheduler tick landing in that window sees a
            # non-terminal run whose stages are all terminal, writes a verdict for it, and
            # retires the memory -- which sets the cancel Event above and turns the rerun
            # into "Rerun canceled" before it ever ran a step.
            self._rerunning.add(run_id)
        # the rerun reuses the original run's application: events go to the same tenant
        events.bind_run(run_id, (self.repos.runs.get(run_id) or {}).get("application_id", ""))
        # A rerun must earn its approval again: a leftover `approved_at` would let it through
        # the gate it is supposed to stop at. Cleared here, synchronously -- if it happened
        # later inside the worker, an approval arriving in between would be wiped by it.
        # Only the steps that will rerun: an "only this step" rerun leaves downstream
        # approvals (and their success records) untouched.
        self.repos.steps.clear_approvals(run_id, sorted(targets))
        # Also synchronous: the run is "running" from the moment the caller got its 202.
        # Leaving it canceled until the worker starts would make `trigger_step` reject the
        # approval that the same caller sends a millisecond later.
        self.repos.runs.update(run_id, status="running", finished_at=None, message="",
                               duration_ms=None,
                               # The workflow `timeout` is a budget per attempt, so this rerun
                               # starts a new one. Without it the very first tick compares
                               # against the original start -- a deadline that is already hours
                               # in the past -- and kills the rerun before it runs a step.
                               attempt_started_at=_now(),
                               # A rerun starts with a clean slate: the cancel/timeout of the
                               # previous attempt describe *that* attempt. Leaving them set makes
                               # the scheduler stop the new one on its first tick.
                               cancel_requested=0, timed_out=0)
        self.pool.submit(self._safe_rerun, run_id, wf, params or {}, cancel, stage, step,
                         include_downstream)
        return True

    def cancel(self, run_id: str) -> bool:
        """Ask a run to stop. Persisted, because the process that owns it may not be this one."""
        with self._lock:
            ev = self._cancels.get(run_id)
        changed = self.repos.runs.request_cancel(run_id)
        if ev is not None:
            ev.set()
        if not changed and ev is None:
            return False
        self._log(run_id, "warn", "Cancel requested, stopping...")
        incr("runs_cancel_requested")
        self._wake(run_id)
        return True

    def trigger_step(self, run_id: str, stage_name: str, step_name: str,
                     by: str = "") -> bool:
        """Release a manual step that is waiting.

        Returns False when the step cannot be released: not found, the run is over, or the step
        declares `inputs` (those must go through `submit_inputs`, otherwise `{{ inputs.* }}`
        would render empty in that step -- a silent failure that looks like success).

        "The run is over" is decided from the row, not from `is_active`: with a scheduler the
        run may be driven by another process, and after a restart this process has never seen
        it. An in-memory check would refuse exactly the approvals that must work.
        """
        target, stage = self._find_step_row(run_id, stage_name, step_name)
        if target is None:
            return False
        run = self.repos.runs.get(run_id)
        if not run or run["status"] in TERMINAL:
            self._log(
                run_id, "warn",
                f"[step:{step_name}] run is no longer executing, ignoring this trigger",
                stage=stage_name, step=step_name)
            return False
        if self._step_declares_inputs(target):
            self._log(
                run_id, "warn",
                f"[step:{step_name}] this step declares inputs, use the input submission"
                f" API instead (trigger without inputs is rejected)",
                stage=stage_name, step=step_name)
            return False
        if not self.repos.steps.approve(target["id"], by=by):
            self._log(
                run_id, "warn",
                f"[step:{step_name}] step is not waiting for approval (status="
                f"{target.get('status')}), nothing to release",
                stage=stage_name, step=step_name)
            return False
        self._log(
            run_id, "info", f"[step:{step_name}] manual trigger (trigger=manual)",
            stage=stage_name, step=step_name)
        self._wake(run_id)
        return True

    def submit_inputs(self, run_id: str, stage_name: str, step_name: str,
                      values: Dict[str, Any], by: str = "") -> Dict[str, Any]:
        """Submit input values for a manual step with `inputs`, releasing that step.

        Four things, in a meaningful order:
        1. Locate the step and verify it really declares `inputs`
        2. Strict schema validation + type normalization — frontend widgets are not
           trusted, the server must decide
        3. **Persist before releasing**: the step reads `{{ inputs.* }}` the moment it is
           dispatched again, so writing afterwards would race with "the value just submitted
           is not readable yet"
        4. Mark it approved (`approved_at`), which is what the gate reads

        Returns the normalized values actually persisted (including defaults filled in by
        effective_default), so the API can echo them back for confirmation.
        """
        target, stage = self._find_step_row(run_id, stage_name, step_name)
        if target is None:
            raise InputError("step_not_found", f"Step not found: `{step_name}`")
        run = self.repos.runs.get(run_id)
        if not run or run["status"] in TERMINAL:
            raise InputError("not_active", f"Run {run_id} is not executing, cannot submit inputs")
        # Rebuilt from the snapshot when this process did not submit the run (restart, or a
        # second instance serving the API).
        wf = self._workflow_of(run_id, run)
        if wf is None:
            raise InputError("not_active", f"Run {run_id} is not executing, cannot submit inputs")
        step = find_step(wf, stage_name, step_name)
        if step is None:
            raise InputError("step_not_found",
                             f"stage[{stage_name}] step[{step_name}] not found in the workflow")
        # Once the step has finished, stop accepting values: nobody uses what is written,
        # and it becomes "the value filled in last time" on the next rerun (Phase-2 review
        # issue 8). pending is allowed — submitting after the step row is created but
        # before it flips to manual is a valid early fill and must not be rejected.
        if (target.get("status") or "") in TERMINAL or target.get("status") == "running":
            raise InputError(
                "not_waiting",
                f"step `{step_name}` is not waiting for inputs (status={target['status']})")
        if not step.inputs:
            raise InputError(
                "no_inputs",
                f"step `{step_name}` declares no inputs, use the trigger API instead")

        try:
            normalized = validate_input_values(step.inputs, values or {})
        except InputValidationError as exc:
            raise InputError("invalid_values", str(exc), errors=exc.errors) from exc

        step_id = target["id"]
        # Persist redacted: inputs may hold secret-like fields, and log/artifact outputs all
        # go through redaction.
        masked = redact.mask_value_in(normalized, run_id)
        with self._ctx_lock:
            seq0 = self.repos.contexts.max_seq(run_id) + 1
        self.repos.contexts.save_inputs(run_id, stage_name, step_name, masked, seq0)
        # refresh the held ctx_view too, so the worker can read without hitting the DB
        view = self._ctx_views.get(run_id)
        if view is not None:
            ns = view.setdefault("inputs", {})
            ns[step_name] = dict(masked)
            ns[input_slot(stage_name, step_name)] = dict(masked)

        # Values first, approval second: the step reads `{{ inputs.* }}` the instant it is
        # dispatched, and `approved_at` is what makes it runnable.
        self.repos.steps.approve(step_id, by=by)

        shown = ", ".join(f"{k}={v}" for k, v in normalized.items()) or "(no fields)"
        self._log(
            run_id, "info",
            f"[step:{step_name}] inputs submitted, step released: {shown}",
            stage=stage_name, step=step_name)
        events.emit(run_id, "step_inputs",
                    stage=stage_name, step=step_name,
                    values=redact.mask_value_in(normalized, run_id))
        self._wake(run_id)
        return normalized

    def _find_step_row(self, run_id: str, stage_name: str, step_name: str):
        """Locate the step_runs row by stage/step name, returning (row, stage_name)."""
        stage_name_by_id = {
            s["id"]: s["name"] for s in self.repos.stages.list_by_run(run_id)}
        for row in self.repos.steps.list_by_run(run_id):
            if (stage_name_by_id.get(row["stage_id"]) == stage_name
                    and row["name"] == step_name):
                return row, stage_name
        return None, stage_name

    def _step_declares_inputs(self, step_row: Dict[str, Any]) -> bool:
        """Whether a step_runs row maps to a step that declares inputs (consults the running
        workflow)."""
        wf = self._run_workflows.get(step_row["run_id"])
        if wf is None:
            return False
        for stage in wf.stages:
            for step in stage.steps:
                if step.name == step_row["name"] and step.inputs:
                    return True
        return False

    def is_active(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._cancels

    def _forget(self, run_id: str) -> None:
        with self._lock:
            cancel = self._cancels.pop(run_id, None)
        # Set before dropping: anything still holding this Event (a step's ExecContext, a
        # layer task finishing up) must see "the run is over" rather than wait for a signal
        # that will never come.
        if cancel is not None:
            cancel.set()
        events.unbind_run(run_id)
        with self._ctx_lock:
            self._ctx_seq.pop(run_id, None)
            self._run_workflows.pop(run_id, None)
            self._ctx_views.pop(run_id, None)
            self._renamed_warned.pop(run_id, None)
        self._protected.pop(run_id, None)
        self._protected_warned.pop(run_id, None)

    def active_runs(self) -> List[str]:
        with self._lock:
            return list(self._cancels)

    # ------------------------------------------------------------ scheduler

    def start_scheduler(self, tick_seconds: float = 1.0) -> Any:
        """Attach this engine to a scheduler loop and start it. Idempotent.

        Called once at app startup. Without it `_wake()` falls back to one driving thread per
        run, which is fine for tests and the CLI but is exactly the model this release replaces.
        """
        from .scheduling import RunScheduler

        scheduler = self._scheduler
        if scheduler is None:
            scheduler = RunScheduler(self, tick_seconds=tick_seconds)
            self._scheduler = scheduler
        scheduler.start()
        return scheduler

    @property
    def scheduler(self) -> Optional[Any]:
        return self._scheduler

    def shutdown(self, wait: bool = False) -> None:
        """Stop driving: cancel in-flight work, hand back the leases, drain the pool.

        The runs are **not** cancelled. Being asked to stop (deploy, SIGTERM) is not the same
        as being told to give up, so the request is not written to `cancel_requested`; the
        lease is released instead, which lets a restarted instance pick the run up immediately
        rather than waiting out the TTL.
        """
        scheduler = self._scheduler
        if scheduler is not None:
            scheduler.stop()
        with self._lock:
            run_ids = list(self._cancels)
            for cancel in self._cancels.values():
                cancel.set()
        for run_id in run_ids:
            try:
                self.repos.runs.yield_run(run_id, self.owner)
            except Exception as exc:   # noqa: BLE001 - shutdown must not raise
                _log.warning("cannot release run %s: %s", run_id, exc)
        self.pool.shutdown(wait=wait)

    # ------------------------------------------------------------ execution
    #
    # What used to be one thread walking a `for stage in stages` loop is now a state machine
    # whose state is the database. Three consequences, all of which were the point:
    #
    # - `advance()` decides one move and returns. Nothing holds a thread while a step waits
    #   for a person, so eight pending approvals no longer exhaust the pool.
    # - The position is a row, so a restart resumes instead of leaving the run `running`
    #   forever. Same code path as "continue after the first stage" -- there is no separate
    #   resume implementation to drift out of date.
    # - A second instance can take over an abandoned run, because it reads the same rows.

    def _wake(self, run_id: str = "") -> None:
        """Tell the scheduler there may be work. Safe from any thread."""
        scheduler = self._scheduler
        if scheduler is not None:
            scheduler.wake(run_id)
            return
        # No scheduler attached (tests, `run_sync`, the CLI): drive the run on its own thread
        # so `submit()` keeps meaning "this starts running". One thread per run, not per event:
        # a driver already looping will pick the work up by itself, and the flag below makes
        # sure a wake that lands while it is *inside* `_advance()` is not lost.
        with self._lock:
            if run_id:
                self._dirty.add(run_id)
                # Register the in-memory side *before* the thread exists. `is_active()` is the
                # answer to "is anything driving this run", and a caller that wakes a parked run
                # and immediately asks was told "no" until the new thread got scheduled -- a
                # window wide enough for a test to observe, and for a second wake to start a
                # duplicate driver.
                self._cancels.setdefault(run_id, threading.Event())
            if not run_id or self._drivers.get(run_id, 0) > 0:
                return
        threading.Thread(target=self._drive, args=(run_id,), daemon=True,
                         name=f"clearflight-drive-{run_id}").start()

    def _advance_lock_for(self, run_id: str) -> threading.Lock:
        with self._lock:
            lock = self._advance_locks.get(run_id)
            if lock is None:
                lock = threading.Lock()
                self._advance_locks[run_id] = lock
            return lock

    def _drive(self, run_id: str, stop_when_idle: bool = True) -> None:
        """Drive a run until it is done, or until nothing can be done without a person.

        `stop_when_idle=False` (used by `run_sync`) keeps polling through a gate; the default
        returns as soon as the run is parked, because from then on only an approval or the
        scheduler can move it, and a thread spinning on "idle" forever is the very leak this
        release is meant to remove.

        A parked run is *not* retired. Stopping the thread is not the same as ending the run:
        retiring drops the in-memory side (and sets the cancel Event) while the rows still say
        `running`, which would make `is_active()` claim "over" for a run that is only waiting
        for a person. Only a terminal run -- or one that is no longer ours -- is released here.
        """
        tokens = bind(run_id=run_id)
        with self._lock:
            self._drivers[run_id] = self._drivers.get(run_id, 0) + 1
        finished = False
        try:
            while True:
                with self._lock:
                    self._dirty.discard(run_id)   # cleared *before* looking, see `_wake`
                state = self._advance(run_id)
                if state in ("done", "gone"):
                    finished = True
                    break
                if state == "idle" and stop_when_idle:
                    with self._lock:
                        woke = run_id in self._dirty
                    if not woke and not self._parked_with_deadline(run_id):
                        break
                    # A pending deadline still has to be enforced by *somebody*: with a
                    # scheduler that is the tick's scan, here it is this thread. Only runs with
                    # a timed gate stay in the loop, so an untimed approval still frees it.
                    time.sleep(0.2)
                    continue
                time.sleep(0.05)
        except Exception as exc:
            _log.exception("engine error in run %s", run_id)
            self._log(run_id, "error",
                            f"Engine error: {exc}\n{traceback.format_exc(limit=5)}")
            self.repos.runs.update(run_id, status="failed", finished_at=_now(),
                                   phase="finished", message=f"Engine error: {exc}")
            events.emit(run_id, "run", run=self.repos.runs.get(run_id))
            events.emit(run_id, "done", run=self.repos.runs.get(run_id))
            finished = True
        finally:
            with self._lock:
                left = self._drivers.get(run_id, 1) - 1
                if left > 0:
                    self._drivers[run_id] = left
                else:
                    self._drivers.pop(run_id, None)
                self._dirty.discard(run_id)
            # The run may have stopped being ours without going through `_finish`: a cancel, a
            # reap after a restart, or another instance finishing it. Releasing here is what
            # keeps `is_active()` (and the memory behind it) from outliving the run.
            if finished:
                self._retire(run_id)
            unbind(tokens)

    def _parked_with_deadline(self, run_id: str) -> bool:
        """Whether this run is waiting on a gate that has a clock attached.

        The deadline is a column, so enforcing it is a scan -- `_expire_gates_for` above. With
        a scheduler the tick runs that scan; without one (tests, `run_sync`, the CLI) nobody
        would, and `manual_gate_timeout` would silently do nothing. So the driver keeps watching
        for exactly as long as a deadline exists, and gives up the thread when there is none.
        """
        if not (self.settings.manual_gate_timeout or 0) > 0:
            return False
        try:
            rows = self.repos.steps.list_by_run(run_id)
        except Exception as exc:          # noqa: BLE001 - never let this decide the run
            _log.warning("cannot inspect gates of %s: %s", run_id, exc)
            return False
        return any(r["status"] in ("manual", "waiting") and (r.get("gate_deadline") or "")
                   for r in rows)

    def _advance(self, run_id: str) -> str:
        """Move a run one step forward: "busy", "idle", "done" or "gone".

        The per-run lock is not the lease. The lease stops *another process*; this stops two
        threads of this process (a scheduler tick and a `_drive`) from interleaving on the same
        run, which would cost a duplicate dispatch, not correctness.
        """
        lock = self._advance_lock_for(run_id)
        if not lock.acquire(blocking=False):
            return "busy"
        try:
            return self._advance_locked(run_id)
        finally:
            lock.release()

    def _hold_lease(self, run_id: str, run: Dict[str, Any]) -> bool:
        """Make sure this process holds the right to drive this run.

        The scheduler claims before it advances, so on that path this is a comparison, not a
        write. It matters for the fallback driver (`_wake` without a scheduler): without the
        claim, a single-process run would never record an owner, and "is someone working on
        this" would be unanswerable after a crash -- the whole reason the column exists.

        One UPDATE per run per process lifetime: once the row says we own it, the check passes
        for free until the run ends.
        """
        if run.get("owner") == self.owner:
            return True
        return self.repos.runs.claim(run_id, self.owner, LEASE_TTL,
                                     can_steal=lambda holder: not owner_alive(holder))

    def _advance_locked(self, run_id: str) -> str:
        run = self.repos.runs.get(run_id)
        if not run:
            return "gone"
        if run["status"] in TERMINAL:
            return "done"
        if run_id in self._rerunning:
            return "busy"          # a rerun worker owns this run; it resets and drives itself
        if not self._hold_lease(run_id, run):
            # Another process is driving it. Not an error and not something to wait for: this
            # driver is done with the run, which is exactly what "gone" tells `_drive`.
            return "gone"
        run = self.repos.runs.get(run_id) or run

        wf = self._workflow_of(run_id, run)
        if wf is None:
            message = "Workflow snapshot is missing or invalid, cannot continue"
            self._log(run_id, "error", message)
            self.repos.runs.update(run_id, status="failed", finished_at=_now(),
                                   phase="finished", owner="", lease_until="",
                                   message=message)
            events.emit(run_id, "run", run=self.repos.runs.get(run_id))
            events.emit(run_id, "done", run=self.repos.runs.get(run_id))
            incr("runs_finished", status="failed")
            self._retire(run_id)
            return "done"

        cancel = self._runtime(run_id, run, wf)

        # An approval nobody answered must end the run even when nothing else is driving it:
        # `_drive` calls this in a loop, and the scheduler scans all runs on every tick. Both
        # paths land here, so neither depends on a per-gate polling thread.
        self._expire_gates_for(run_id)

        # The workflow deadline is checked, not watched. A watchdog thread could not survive a
        # restart, and the deadline is a function of a column.
        #
        # It is anchored to the **attempt**, not to `started_at`: `timeout` is a budget for one
        # execution, and a rerun is a new execution of the same run row. Anchoring it to
        # `started_at` meant "gate timed out after 30 min -> rerun" was killed on the very next
        # tick, because the original deadline was hours in the past -- the run looked like it
        # accepted the rerun and then canceled itself two seconds later.
        attempt_started = run.get("attempt_started_at") or run.get("started_at")
        if wf.timeout and wf.timeout > 0 and attempt_started and not run.get("timed_out"):
            if _past_deadline(attempt_started, float(wf.timeout)):
                self.repos.runs.mark_timed_out(run_id)
                cancel.set()
                self._log(
                    run_id, "error",
                    f"workflow total timeout {wf.timeout}s reached, terminating the run...")
                events.emit(run_id, "run", run=self.repos.runs.get(run_id))
                run = self.repos.runs.get(run_id) or run

        if run.get("cancel_requested") or cancel.is_set():
            return self._finish(run_id, wf, run, cancel, timed_out=bool(run.get("timed_out")))

        if run.get("phase") == "created":
            error = self._prepare(run_id, run, wf)
            if error:
                self._log(run_id, "error", f"Preflight failed: {error}")
                self.repos.runs.update(run_id, status="failed", finished_at=_now(),
                                       phase="finished", owner="", lease_until="",
                                       message=error)
                events.emit(run_id, "run", run=self.repos.runs.get(run_id))
                events.emit(run_id, "done", run=self.repos.runs.get(run_id))
                incr("runs_finished", status="failed")
                gauge("runs_active", max(len(self.active_runs()) - 1, 0))
                self._retire(run_id)
                return "done"
            run = self.repos.runs.get(run_id) or run

        return self._advance_stages(run_id, run, wf, cancel)

    def _workflow_of(self, run_id: str, run: Dict[str, Any]) -> Optional[Workflow]:
        """This run's definition: the graph it was submitted with, or its snapshot after a
        restart. The in-memory copy is a cache, never the source of truth."""
        wf = self._run_workflows.get(run_id)
        if wf is not None:
            return wf
        from .services.workflow_snapshot import load_snapshot

        wf = load_snapshot(self.settings, run_id,
                           source_path=run.get("workflow_path") or "", repos=self.repos)
        if wf is not None:
            self._run_workflows[run_id] = wf
        return wf

    def _runtime(self, run_id: str, run: Dict[str, Any],
                 wf: Workflow) -> threading.Event:
        """Make sure this process has the in-memory side of a run it is about to drive."""
        with self._lock:
            cancel = self._cancels.get(run_id)
            if cancel is None:
                cancel = threading.Event()
                self._cancels[run_id] = cancel
        if run.get("cancel_requested"):
            cancel.set()
        self._run_workflows[run_id] = wf
        if run_id not in self._run_flags:
            self._run_flags[run_id] = {"wf_trigger": wf.trigger}
        if run_id not in self._ctx_views:
            view = self.repos.contexts.tree(run_id)
            for key in ("vars", "env", "stages", "steps", "inputs"):
                view.setdefault(key, {})
            self._ctx_views[run_id] = view
        return cancel

    def _ensure_seq(self, run_id: str) -> None:
        """Seed the context sequence once per process. Unlike `_seed_seq` this never moves it
        backwards, so concurrent layer tasks cannot clobber each other's allocation."""
        with self._ctx_lock:
            if run_id not in self._ctx_seq:
                self._ctx_seq[run_id] = self.repos.contexts.max_seq(run_id) + 1

    def _expire_gates_for(self, run_id: str) -> None:
        """Record this run's expired approval gates without ending the wait.

        A scan rather than a timer per gate: the deadline is a column, so "has it expired" is a
        question anyone can ask at any time -- including a process that did not create the gate.
        The step stays `waiting` (the deadline is cleared and the timeout logged), so stage, run
        and release remain `waiting` and a late approval can still continue the release.
        """
        timeout = self.settings.manual_gate_timeout or 0
        try:
            rows = self.repos.steps.expired_gates(run_id=run_id)
        except Exception as exc:          # noqa: BLE001 - a scan failure must not stop the run
            _log.warning("cannot scan expired gates for %s: %s", run_id, exc)
            return
        for row in rows:
            message = (f"Approval gate timed out after {int(timeout)}s without a response"
                       if timeout else "Approval gate expired without a response")
            if not self.repos.steps.unpark_expired(row["id"], message):
                continue                  # answered between the scan and the update
            self._log(run_id, "error", f"[step:{row['name']}] {message}", step=row["name"])
            events.emit(run_id, "step", step=row["name"])

    def _prepare(self, run_id: str, run: Dict[str, Any], wf: Workflow) -> str:
        """First-time initialization; returns an error message or "".

        Runs once per run (`phase: created -> prepared`). Every step is idempotent because a
        crash between any two of them replays the whole function: mkdir, context upsert, and
        the credential preflight all tolerate being repeated.
        """
        settings = self.settings
        workspace = Path(settings.workspace_dir(run_id))
        workspace.mkdir(parents=True, exist_ok=True)
        artifacts = Path(settings.artifacts_dir(run_id))
        artifacts.mkdir(parents=True, exist_ok=True)
        try:
            identity = self._identity_for_run(run_id)
        except Exception as exc:  # noqa: BLE001 - preflight error, fail before any step
            return str(exc)
        if identity is not None:
            self._ensure_workspace(workspace, identity=identity)
            self._handed_over.add(str(workspace))
            self._chown(artifacts, identity)
            if identity.is_app:
                try:
                    os.chmod(artifacts, 0o700)
                except OSError:
                    pass

        self._ensure_seq(run_id)
        self._run_workflows[run_id] = wf
        self._run_flags.setdefault(run_id, {"wf_trigger": wf.trigger})

        # `started_at` is set once and read back later: it is the origin of the `now` built-in
        # (a rerun reproduces the original execution time), so re-preparing must not move it.
        # `attempt_started_at` is the workflow-timeout origin and *does* move on a rerun.
        started = run.get("started_at") or _now()
        self.repos.runs.update(run_id, status="running", started_at=started,
                               attempt_started_at=run.get("attempt_started_at") or started,
                               phase="prepared", backend=self._effective_backend())
        events.emit(run_id, "run", run=self.repos.runs.get(run_id))

        params = run.get("params") or {}
        variables: Dict[str, Any] = {}
        variables.update(wf.vars or {})
        variables.update(params)
        variables.update(self._builtin_vars(run_id, wf, params, workspace, settings,
                                            now=started))
        tools, tool_error = self._resolve_tools(
            wf, variables, run_user=identity.user if identity is not None else "")
        if tool_error:
            return tool_error
        if tools:
            self._log(run_id, "info",
                            "tools: " + ", ".join(f"{n}={p}" for n, p in tools.items()))
        self._register_protected_vars(run_id, wf, params)
        # Checked here, injected later: `_rerun_variables` resolves the table again for the
        # execution itself. `tools` never enters the recorded context -- it is a template
        # table, not run state, and `ctx.vars` is defined as "what the initiator declared".
        ctx_view = self._init_context(run_id, wf, params, variables)
        self._ctx_views[run_id] = ctx_view

        gauge("runs_active", len(self.active_runs()))
        self._log(
            run_id, "info",
            f"workflow `{wf.name}` started · backend={self._effective_backend()}"
            f" · workspace={workspace}",
        )
        return self._preflight_credentials(run_id, wf)

    def _ensure_stage_rows(self, run_id: str, stages: List[Stage]
                           ) -> Dict[str, Dict[str, Any]]:
        """Create the missing stage rows. Idempotent, so a resumed run fills the gap rather
        than starting over."""
        rows = {s["name"]: s for s in self.repos.stages.list_by_run(run_id)}
        missing = [s for s in stages if s.name not in rows]
        if not missing:
            return rows
        for idx, stage in enumerate(stages):
            if stage.name in rows:
                continue
            self.repos.stages.create(f"{run_id}-{idx}-{stage.name}", run_id, stage.name,
                                     stage.display or stage.name, idx)
        rows = {s["name"]: s for s in self.repos.stages.list_by_run(run_id)}
        for stage in stages:
            row = rows.get(stage.name)
            if row is not None:
                self._emit_stage(run_id, row["id"])
        return rows

    def _advance_stages(self, run_id: str, run: Dict[str, Any], wf: Workflow,
                        cancel: threading.Event) -> str:
        stages = topo_sort(wf)
        fail_stages = on_failure_stages(wf)
        db_stages = self._ensure_stage_rows(run_id, stages)
        results = {s.name: (db_stages.get(s.name) or {}).get("status", "pending")
                   for s in stages}

        if run.get("phase") != "finalizing":
            for stage in stages:
                row = db_stages.get(stage.name)
                if row is None:
                    continue
                if stage.name in fail_stages:
                    # on_failure stages never run in the main flow. Give them a state right
                    # away so the DAG is complete; `finalizing` re-opens them if needed.
                    if results.get(stage.name) not in TERMINAL:
                        self._settle_skipped(run_id, stage, row["id"], "skipped",
                                             ON_FAILURE_MESSAGE)
                        results[stage.name] = "skipped"
                        # `db_stages` was read before this loop: leaving the stale "pending"
                        # row here lets the finalize pass below advance a stage that was parked
                        # one statement ago -- its steps are still `skipped`, so the stage
                        # settles `0/N steps ok` without ever running. Update the snapshot.
                        db_stages[stage.name] = dict(row, status="skipped",
                                                     message=ON_FAILURE_MESSAGE)
                    continue
                if results.get(stage.name) in TERMINAL:
                    continue
                return self._advance_stage(run_id, wf, run, stage, row, results, cancel)
            # Every ordinary stage is terminal: the verdict is decided, only rollback is left.
            self.repos.runs.update(run_id, phase="finalizing")
            run = self.repos.runs.get(run_id) or run

        failed = bool(failed_stages(stages, results, fail_stages))
        if failed and fail_stages:
            for stage in stages:
                if stage.name not in fail_stages:
                    continue
                row = db_stages.get(stage.name)
                if row is None:
                    continue
                if row["status"] in TERMINAL:
                    # Re-open only a stage the **main flow** parked (its message is still the
                    # parking one): that stage has not had its chance yet. A stage that already
                    # ran and settled `skipped` on its own -- `when` false, or every step
                    # skipped -- must stay closed, or this loop re-opens it on every advance and
                    # the run never reaches a verdict.
                    if row["status"] == "skipped" and row.get("message") == ON_FAILURE_MESSAGE:
                        self._reopen_stage(run_id, stage, row["id"])
                        row = self.repos.stages.get(row["id"]) or row
                        db_stages[stage.name] = row
                    else:
                        continue
                return self._advance_stage(run_id, wf, run, stage, row, results, cancel)

        return self._finish(run_id, wf, run, cancel,
                            timed_out=bool(run.get("timed_out")))

    def _reopen_stage(self, run_id: str, stage: Stage, stage_id: str) -> None:
        """Put a skipped on_failure stage back to pending, steps included.

        The step rows were seeded `skipped` when the stage was skipped; leaving them would make
        `_next_layer` believe every layer had already finished and settle the stage without
        running anything.
        """
        for row in self.repos.steps.list_by_stage(stage_id):
            self.repos.steps.reset(row["id"])
            self.repos.artifacts.delete_by_step(row["id"])
            self._emit_step(run_id, stage_id, row["id"])
        self.repos.stages.update(stage_id, status="pending", message="", started_at=None,
                                 finished_at=None, duration_ms=None)
        self._emit_stage(run_id, stage_id)
        self._log(run_id, "warn",
                        f"===== on_failure stage [{stage.name}] re-opened =====",
                        stage=stage.name)

    def _advance_stage(self, run_id: str, wf: Workflow, run: Dict[str, Any], stage: Stage,
                       row: Dict[str, Any], results: Dict[str, str],
                       cancel: threading.Event) -> str:
        stage_id = row["id"]

        # One layer at a time, and "the layer is running" means its task has *finished*, not
        # "its step rows are terminal". A step row turns `success` before its register values
        # are written, so without this guard the next layer could be dispatched in that window
        # and render its templates against a variable table missing exactly those values
        # (`{{ left }}{{ right }}` silently becoming `""`). PostgreSQL widened the window from
        # microseconds to a round trip, which is how it became reproducible.
        if self._active_layers.get(run_id) is not None:
            return "busy"

        if row["status"] == "pending":
            bad = bad_dependencies(stage, results)
            if bad:
                message = dependency_message(bad)
                self._settle_skipped(run_id, stage, stage_id, "skipped", message)
                self._log(run_id, "warn", f"[stage:{stage.name}] skipped — {message}",
                                stage=stage.name)
                results[stage.name] = "skipped"
                # "busy", not "idle": the stage moved, and the run still owes a verdict.
                return "busy"

            workspace = Path(self.settings.workspace_dir(run_id))
            variables = self._rerun_variables(run_id, wf, run.get("params") or {},
                                              workspace, self.settings)
            try:
                # ctx is its own top-level key: it does not collide with the stages
                # (stage states) from results_context
                cond = templating.render_condition(
                    stage.when,
                    {**variables, **results_context(results),
                     "ctx": self._ctx_views.get(run_id) or {}})
            except Exception as exc:
                message = f"when evaluation failed: {exc}"
                self._settle_skipped(run_id, stage, stage_id, "failed", message)
                results[stage.name] = "failed"
                return "busy"
            if not cond:
                message = f"when condition not met: {stage.when}"
                self._settle_skipped(run_id, stage, stage_id, "skipped", message)
                self._log(run_id, "info", f"[stage:{stage.name}] skipped — when false",
                                stage=stage.name)
                results[stage.name] = "skipped"
                return "busy"
            if cancel.is_set():
                self._settle_skipped(run_id, stage, stage_id, "canceled", "Canceled")
                results[stage.name] = "canceled"
                return "busy"      # "busy", not "idle": the deadline is still to be written

            self.repos.stages.update(stage_id, status="running", started_at=_now(),
                                     message="")
            self._emit_stage(run_id, stage_id)
            self._log(run_id, "info", f"===== stage [{stage.name}] start =====",
                            stage=stage.name)
            row = self.repos.stages.get(stage_id) or dict(row, status="running")

        layer_idx, layer, states = self._next_layer(run_id, stage, stage_id)
        if layer is None:
            return self._settle_stage(run_id, wf, run, stage, stage_id, row, results)
        if "running" in states:
            return "busy"          # a layer task of this process owns it
        if any(s in ("manual", "waiting") for s in states):
            # Parked behind an approval / input gate: no thread, no polling. The approval itself
            # wakes us. Stage and run mirror the wait so the release list shows "waiting"
            # instead of an active "running" release that is only blocked on a person.
            if row["status"] != "waiting":
                self.repos.stages.update(stage_id, status="waiting")
                self._emit_stage(run_id, stage_id)
            if run.get("status") != "waiting":
                self.repos.runs.update(run_id, status="waiting")
                events.emit(run_id, "run", run=self.repos.runs.get(run_id))
            return "idle"
        if cancel.is_set():
            # A cancel is progress, not idleness: report "busy" so the driver loops once more
            # and lands in `_finish` instead of parking a run the user already stopped.
            return "busy"
        # Work can proceed: leave the waiting state written while the gate was parked.
        if row["status"] == "waiting":
            self.repos.stages.update(stage_id, status="running")
            self._emit_stage(run_id, stage_id)
            row = dict(row, status="running")
        if run.get("status") == "waiting":
            self.repos.runs.update(run_id, status="running")
            events.emit(run_id, "run", run=self.repos.runs.get(run_id))
        return self._dispatch_layer(run_id, stage, layer_idx)

    def _layers_of(self, stage: Stage) -> List[List[Step]]:
        """The execution layers of a stage, recomputed from the definition each time.

        Cheap (a topological sort over a handful of steps) and, more importantly, stable: the
        layers a resumed run computes are the layers the first attempt computed, as long as the
        snapshot is unchanged -- which it is, by construction.
        """
        if stage.is_parallel(self.settings.stage_parallel_default):
            return step_layers(stage.steps)
        return [[s] for s in stage.steps]

    def _next_layer(self, run_id: str, stage: Stage, stage_id: str
                    ) -> Tuple[Optional[int], Optional[List[Step]], List[str]]:
        """The first layer that still has work, with the DB status of each of its steps."""
        layers = self._layers_of(stage)
        rows = {r["name"]: r for r in self.repos.steps.list_by_stage(stage_id)}
        for idx, layer in enumerate(layers):
            states = [(rows.get(s.name) or {}).get("status") or "missing" for s in layer]
            if all(s in TERMINAL for s in states):
                continue
            return idx, layer, states
        return None, None, []

    def _mirror_gate_wait(self, run_id: str, stage_id: str) -> None:
        """Mirror a parked approval gate onto its stage and run.

        The execution layer is over once a step parks (no worker is held), so both rows must
        read `waiting` like the step. Doing it right after the park, before the next scheduler
        tick, keeps observers from seeing a waiting step under a `running` release. Idempotent:
        a status already written by the sole-step fast path or an earlier mirror is left alone.
        """
        stage = self.repos.stages.get(stage_id)
        if stage and stage.get("status") != "waiting":
            self.repos.stages.update(stage_id, status="waiting")
            self._emit_stage(run_id, stage_id)
        run = self.repos.runs.get(run_id)
        if not run or run.get("status") in TERMINAL or run.get("status") == "waiting":
            return
        self.repos.runs.update(run_id, status="waiting")
        events.emit(run_id, "run", run=self.repos.runs.get(run_id))

    def _dispatch_layer(self, run_id: str, stage: Stage, layer_idx: int) -> str:
        """Hand one layer to the pool and return immediately.

        The guard is per-process only: the run lease already guarantees no other instance is
        working on this run, so `_active_layers` just avoids queueing the same layer twice
        because two ticks saw it as "not running yet".
        """
        with self._lock:
            if self._active_layers.get(run_id) == layer_idx:
                return "busy"
            self._active_layers[run_id] = layer_idx
        try:
            self.pool.submit(self._run_layer_task, run_id, stage.name, layer_idx)
        except RuntimeError:      # pool already shut down
            with self._lock:
                if self._active_layers.get(run_id) == layer_idx:
                    self._active_layers.pop(run_id, None)
            return "idle"
        return "busy"

    def _run_layer_task(self, run_id: str, stage_name: str, layer_idx: int) -> None:
        """Execute one layer, then wake the scheduler so it can decide what is next.

        This is the unit of work the pool runs. It is deliberately short-lived: it ends as soon
        as the layer's steps are terminal, which includes "one of them parked behind an
        approval". That is the whole reason a pending approval no longer occupies a worker.
        """
        tokens = bind(run_id=run_id)
        try:
            run = self.repos.runs.get(run_id)
            if not run or run["status"] in TERMINAL:
                return
            if run.get("owner") and run["owner"] != self.owner:
                return            # another process took the lease over
            wf = self._workflow_of(run_id, run)
            if wf is None:
                return
            cancel = self._runtime(run_id, run, wf)
            if cancel.is_set():
                return
            stage = next((s for s in wf.stages if s.name == stage_name), None)
            row = next((s for s in self.repos.stages.list_by_run(run_id)
                        if s["name"] == stage_name), None)
            if stage is None or row is None or row["status"] != "running":
                return
            layers = self._layers_of(stage)
            if layer_idx >= len(layers):
                return

            settings = self.settings
            workspace = Path(settings.workspace_dir(run_id))
            self._ensure_seq(run_id)
            variables = self._rerun_variables(run_id, wf, run.get("params") or {},
                                              workspace, settings)
            ctx_view = self.repos.contexts.tree(run_id)
            for key in ("vars", "env", "stages", "steps", "inputs"):
                ctx_view.setdefault(key, {})
            self._ctx_views[run_id] = ctx_view
            results = self._seed_results(run_id, stage, row["id"])

            stopped = False
            if not stage.is_parallel(settings.stage_parallel_default):
                # Serial mode's fail-fast contagion is a property of the stage, not of one
                # call: rebuild it from positions, otherwise a resumed run would happily run
                # steps that the first attempt was supposed to skip.
                positions = {s.name: i for i, s in enumerate(stage.steps)}
                limit = positions[layers[layer_idx][0].name]
                # The effective status, not the row's: a failed step with `ignore_errors` is
                # stored as failed but counts as success, and must not poison what follows.
                stopped = any(
                    self._effective_step_status(run_id, stage, r) in ("failed", "canceled")
                    and r["position"] < limit
                    for r in self.repos.steps.list_by_stage(row["id"]))

            self._run_one_layer(
                run_id, row["id"], stage, layers[layer_idx], results, variables, workspace,
                cancel, wf.env or {}, wf.credentials or [],
                str(Path(wf.path).parent) if wf.path else None, ctx_view, stopped=stopped,
                wf_user_creds=wf.user_credentials or [])
        except Exception as exc:      # noqa: BLE001 - a bad layer must not kill the scheduler
            _log.exception("layer task failed run=%s stage=%s layer=%s",
                           run_id, stage_name, layer_idx)
            self._log(run_id, "error",
                            f"Layer execution error: {exc}\n{traceback.format_exc(limit=5)}")
        finally:
            with self._lock:
                if self._active_layers.get(run_id) == layer_idx:
                    self._active_layers.pop(run_id, None)
            self._wake(run_id)
            unbind(tokens)

    def _seed_results(self, run_id: str, stage: Stage,
                      stage_id: str) -> Dict[str, StepResult]:
        """Terminal steps, as `StepResult`s, for `needs` and contagion checks.

        `ignore_errors` is the trap: the row says `failed` (the message carries "(ignored)"),
        but `needs` must see `success`. The context row holds the effective status, so it wins.
        """
        out: Dict[str, StepResult] = {}
        for row in self.repos.steps.list_by_stage(stage_id):
            status = row["status"]
            if status not in TERMINAL:
                continue
            ctx_row = self.repos.contexts.get(run_id, row["name"], stage=stage.name,
                                              step=row["name"], scope="step")
            ctx_status = (ctx_row or {}).get("status") or ""
            if ctx_status == "ignored":
                status = "success"
            elif ctx_status in ("success", "failed", "canceled", "skipped"):
                status = ctx_status
            out[row["name"]] = StepResult(status)
        return out

    def _settle_skipped(self, run_id: str, stage: Stage, stage_id: str,
                        status: str, message: str) -> None:
        """Close a stage that will not run, steps included."""
        self.repos.stages.update(stage_id, status=status, message=message)
        self._seed_stage_steps(run_id, stage_id, stage, status, message)
        self._emit_stage(run_id, stage_id)

    def _settle_stage(self, run_id: str, wf: Workflow, run: Dict[str, Any], stage: Stage,
                      stage_id: str, stage_row: Dict[str, Any],
                      results: Dict[str, str]) -> str:
        """Every layer is terminal: compute the stage verdict and collect its artifacts."""
        rows = self.repos.steps.list_by_stage(stage_id)
        statuses = [self._effective_step_status(run_id, stage, r) for r in rows]
        # The rule (canceled > failed, an expired gate included > all skipped > success) lives
        # in `outcomes.stage_status`, shared with the rerun path.
        status = stage_status(statuses)
        ok = len([s for s in statuses if s == "success"])
        self.repos.stages.update(
            stage_id, status=status, finished_at=_now(),
            duration_ms=_elapsed_ms(stage_row.get("started_at")),
            message=(f"{ok}/{len(statuses)} steps ok" if status != "failed"
                     else "Some step failed"),
        )
        self._emit_stage(run_id, stage_id)
        self._log(
            run_id, "info" if status == "success" else "error",
            f"===== stage [{stage.name}] end: {status} =====", stage=stage.name,
        )
        results[stage.name] = status

        # The copies belong to the stage: collecting per step would insert one `artifacts` row
        # per file per step. The lights were already written by the steps that produced them;
        # only the stage-level row is refreshed here, which also covers a stage whose last step
        # was skipped (a skipped step never reaches its terminal collection).
        if stage.artifacts:
            workspace = Path(self.settings.workspace_dir(run_id))
            variables = self._rerun_variables(run_id, wf, run.get("params") or {},
                                              workspace, self.settings)
            patterns, labels = self._artifact_patterns(stage.artifacts, variables)
            try:
                saved = artifacts_mod.collect(
                    run_id, stage_id, None, patterns,
                    str(workspace), prefix=stage.name, repos=self.repos, settings=self.settings,
                    capture={reports_mod.FILENAME: reports_mod.MAX_FILE_BYTES}, labels=labels,
                )
                self._harden_artifacts(run_id, saved)
            except (artifacts_mod.ArtifactSecretError, artifacts_mod.ArtifactPathError) as exc:
                # The stage has already reached its verdict; refusing the copies and saying so
                # is the right blast radius here. A step-level declaration fails the step.
                self._log(run_id, "error", str(exc), stage=stage.name)
                saved = []
            for rec in saved:
                events.emit(run_id, "artifact", artifact=rec)
            reports_mod.ingest(run_id, stage_id, "", saved, self.repos)
        # "busy", not "idle": the stage is done, which usually means the next one starts or the
        # run is ready for its verdict. Reporting "idle" here would park a run that still has
        # work, and nothing would be left to wake it.
        return "busy"

    def _effective_step_status(self, run_id: str, stage: Stage, row: Dict[str, Any]) -> str:
        status = row["status"]
        if status != "failed":
            return status
        ctx_row = self.repos.contexts.get(run_id, row["name"], stage=stage.name,
                                          step=row["name"], scope="step")
        if (ctx_row or {}).get("status") == "ignored":
            return "success"
        return status

    def _finish(self, run_id: str, wf: Workflow, run: Dict[str, Any],
                cancel: threading.Event, timed_out: bool = False) -> str:
        """Write the verdict, notify, and let go of the run."""
        stages = topo_sort(wf)
        fail_stages = on_failure_stages(wf)

        # Anything still open is closed now: the UI must never show a finished run with
        # stages that are still "running". `_ensure_stage_rows` first, because a cancel can
        # land before the stage loop ever created a row -- and "stage missing, step missing"
        # is exactly the detail view nobody can read.
        db_stages_now = self._ensure_stage_rows(run_id, stages)
        closed: Dict[str, str] = {}
        for stage in stages:
            row = db_stages_now.get(stage.name)
            if row is None:
                continue
            if row["status"] in TERMINAL:
                closed[stage.name] = row["status"]
                continue
            # Same rules as the running loop, and now the same code: an on_failure stage never
            # runs in the main flow, a stage behind a bad dependency is `skipped` (it never got
            # the chance), and only the rest is `canceled`. Closing everything as `canceled`
            # would both fire the rollback path on a plain cancel and claim those stages were
            # running. `closed` accumulates as we go, so a stage skipped just above is already
            # visible to the stage that depends on it.
            outcome = close_outcome(stage, closed, on_failure=fail_stages,
                                    canceled=cancel.is_set(), timed_out=timed_out)
            self._settle_skipped(run_id, stage, row["id"], outcome.status, outcome.message)
            closed[stage.name] = outcome.status

        db_stages = {s["name"]: s for s in self.repos.stages.list_by_run(run_id)}
        results = {name: row["status"] for name, row in db_stages.items()}
        failed_names = failed_stages(stages, results, fail_stages)

        # A stop that did not come from a user is not a verdict. When this process is going
        # away (shutdown / deploy), the run is left resumable instead of being branded
        # "canceled" -- otherwise every restart would destroy the runs it was supposed to
        # continue.
        if cancel.is_set() and not run.get("cancel_requested") and not timed_out:
            self._log(run_id, "warn",
                            "Run interrupted by service shutdown, it will resume on restart")
            self.repos.runs.update(run_id, status="pending", phase="prepared",
                                   owner="", lease_until="")
            events.emit(run_id, "run", run=self.repos.runs.get(run_id))
            self._retire(run_id)
            return "done"

        if timed_out:
            final = "timed_out"
            message = (f"Run timed out (workflow timeout={wf.timeout}s) and was terminated")
        elif cancel.is_set():
            final, message = "canceled", "Run canceled"
        elif failed_names:
            final = "failed"
            cause = ((db_stages.get(failed_names[0]) or {}).get("message") or "")
            detail = " when evaluation failed" if cause.startswith("when evaluation failed") else ""
            message = f"stage[{failed_names[0]}]{detail} failed"
        else:
            final, message = "success", "All stages succeeded"

        # The run's own "how long did this take" is the *attempt* too, for the same reason the
        # timeout is: a run that sat at a gate overnight and was rerun in the morning took the
        # rerun's time, not the night. Stage / step durations keep their own history.
        self.repos.runs.update(
            run_id, status=final, phase="finished", finished_at=_now(),
            duration_ms=_elapsed_ms(run.get("attempt_started_at") or run.get("started_at")),
            message=message, owner="", lease_until="",
        )
        finished = self.repos.runs.get(run_id)
        self._log(run_id, "info", f"workflow finished: {final}")
        observe("run_duration_ms",
                _elapsed_ms(run.get("attempt_started_at") or run.get("started_at")) or 0,
                status=final)
        incr("runs_finished", status=final)
        gauge("runs_active", max(len(self.active_runs()) - 1, 0))
        events.emit(run_id, "run", run=finished)
        events.emit(run_id, "done", run=finished)

        try:
            self._dispatch_notify(run_id, wf, final)
        except Exception as exc:  # pragma: no cover - notify must not take the engine down
            _log.warning("notification dispatch failed run=%s: %s", run_id, exc)

        self._retire(run_id)
        return "done"

    def _retire(self, run_id: str) -> None:
        """Drop everything this process held for a run that is over (or no longer ours)."""
        self._forget(run_id)
        self._run_flags.pop(run_id, None)
        with self._lock:
            self._active_layers.pop(run_id, None)
            # Only drop the lock when nobody is holding it. Popping it while a `_drive` loop
            # still sits inside `_advance` would hand the next caller a *different* lock and
            # silently remove the mutual exclusion exactly when a rerun is about to start.
            lock = self._advance_locks.get(run_id)
            if lock is not None and not lock.locked():
                self._advance_locks.pop(run_id, None)
        # the plaintext registry is memory-only; release it when the run ends (also on error)
        redact.clear(run_id)
        # Script context directories are only meaningful while the run is going: dropping them
        # here means a crashed step cannot leave a credential file (or a snapshot) behind.
        try:
            script_context.sweep(self.settings, run_id)
        except Exception as exc:  # noqa: BLE001 - cleanup must never mask the run result
            _log.warning("cannot remove the script context of run %s: %s", run_id, exc)

    def _dispatch_notify(self, run_id: str, wf: Workflow, final: str) -> None:
        """Pick the event for the final state and dispatch notifications.

        success -> `success` event; failed/timed_out -> `failure` event;
        canceled -> nothing (the user aborted it, that is not an alert).
        `recovered` is decided by "the previous run of the same workflow failed and this one
        succeeded", for recovery notifications.
        """
        if final == "canceled":
            return
        if final == "success":
            event = "recovered" if self._last_was_failure(wf.name, run_id) else "success"
        else:
            event = "failure"

        from .services import notify as notify_svc

        targets = notify_svc.collect_targets(wf, event, self.settings)
        if not targets:
            return
        run = self.repos.runs.get(run_id) or {}
        failed_step = None
        if event == "failure":
            failed_step = self._first_failed_step(run_id)
        n = notify_svc.notify_run(run, wf, event, repos=self.repos,
                                  settings=self.settings, failed_step=failed_step)
        if n:
            self._log(run_id, "info", f"dispatched {n} notifications (event {event})")

    def _last_was_failure(self, wf_name: str, current_run_id: str) -> bool:
        """Whether the previous completed run of the same workflow failed (for the recovered check)."""
        try:
            run = self.repos.runs.get(current_run_id) or {}
            app_id = run.get("application_id") or "default"
            page = self.repos.runs.page(limit=10, application_id=app_id)
            for item in page.get("items", []):
                if item["id"] == current_run_id or item.get("workflow") != wf_name:
                    continue
                return item.get("status") in ("failed", "timed_out")
        except Exception:
            pass
        return False

    def _first_failed_step(self, run_id: str) -> Optional[Dict[str, Any]]:
        try:
            for row in self.repos.steps.list_by_run(run_id):
                if row.get("status") == "failed":
                    return dict(row)
        except Exception:
            pass
        return None

    # ------------------------------------------------------------ rerun

    def _safe_rerun(self, run_id: str, wf: Workflow, params: Dict[str, Any],
                    cancel: threading.Event, stage: str, step: str,
                    include_downstream: bool = True) -> None:
        """Thread-pool wrapper for reruns: exception backstop + memory cleanup.

        Holds the run's advance lock for the whole rerun. Without it a `_drive` loop started by
        `submit()` can still be finishing when the rerun begins, and both would dispatch the
        same step -- which shows up as one step executing twice, not as an error.
        """
        tokens = bind(run_id=run_id)
        lock = self._advance_lock_for(run_id)
        lock.acquire()
        try:
            self._rerun(run_id, wf, params, cancel, stage, step, include_downstream)
        except Exception as exc:
            _log.exception("rerun error in run %s", run_id)
            self._log(run_id, "error",
                            f"Rerun error: {exc}\n{traceback.format_exc(limit=5)}")
            self.repos.runs.update(run_id, status="failed", finished_at=_now(),
                                   message=f"Rerun error: {exc}")
            events.emit(run_id, "run", run=self.repos.runs.get(run_id))
            events.emit(run_id, "done", run=self.repos.runs.get(run_id))
        finally:
            lock.release()
            with self._lock:
                self._rerunning.discard(run_id)
            self._forget(run_id)
            redact.clear(run_id)
            unbind(tokens)

    def _rerun(self, run_id: str, wf: Workflow, params: Dict[str, Any],
               cancel: threading.Event, stage_name: str, step_name: str,
               include_downstream: bool = True) -> None:
        """Rerun a step: reset the target (and, by default, its downstream) to pending, then run
        them in dependency order.

        Key differences from `_execute`:

        - **Hit set**: only the target and its downstream run, all other stages/steps keep
          their existing results. With `include_downstream=False` the hit set is the target
          alone; downstream keeps its results and its approvals, which is the caller's explicit
          choice ("just retry this one").
        - **Variable table**: rebuilt from `run_contexts` (the in-memory table of the first
          execution is long gone)
        - **Prefilled results**: non-hit steps get their DB terminal state seeded into
          `results`, so `_blocked_reason`'s `needs` check does not mistake them for
          "dependency not executed"
        - **Sequence numbers**: `_seed_seq` gives new context rows a seq above all old rows
        """
        started = time.time()
        # Run-level flags: the workflow trigger comes from the same snapshot the rerun uses.
        # Gates are recomputed from declarations, not from how the original run was submitted.
        self._run_flags[run_id] = {"wf_trigger": wf.trigger}
        # inputs must also be submittable during a rerun (submit_inputs relies on this)
        self._run_workflows[run_id] = wf
        settings = self.settings
        workspace = Path(settings.workspace_dir(run_id))

        hit = dependent_steps(wf, stage_name, step_name) if include_downstream else set()
        hit.add((stage_name, step_name))
        by_stage: Dict[str, Set[str]] = {}
        for st, sp in hit:
            by_stage.setdefault(st, set()).add(sp)

        db_stages = {s["name"]: s for s in self.repos.stages.list_by_run(run_id)}
        stage_name_by_id = {s["id"]: s["name"] for s in db_stages.values()}
        step_index: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for row in self.repos.steps.list_by_run(run_id):
            step_index[(stage_name_by_id.get(row["stage_id"], ""), row["name"])] = row

        def _abort(message: str) -> None:
            self._log(run_id, "error", f"Rerun aborted: {message}")
            self.repos.runs.update(run_id, status="failed", finished_at=_now(),
                                   message=message)
            run = self.repos.runs.get(run_id)
            events.emit(run_id, "run", run=run)
            events.emit(run_id, "done", run=run)

        # A rerun may land on a different instance or after the local workspace was purged.
        # Recreate it and restore declared artifacts from the artifact store instead of
        # aborting: the workflow history and context are in PostgreSQL, so the rerun can
        # still proceed.
        recreated = self._restore_workspace_if_missing(run_id, workspace)

        # A rerun reuses the previous attempt's workspace. If that attempt ran before the
        # privilege drop was enabled (or under another run user), the tree is not owned by the
        # account the steps run as; hand it over before running anything.
        try:
            identity = self._identity_for_run(run_id)
        except Exception as exc:  # noqa: BLE001
            _abort(str(exc))
            return
        if identity is not None:
            self._ensure_workspace(workspace, identity=identity)
            self._handed_over.add(str(workspace))

        missing_stages = sorted(st for st in by_stage if st not in db_stages)
        if missing_stages:
            # workflow changed (stage deleted / renamed): the stored history no longer
            # matches, running it would be wrong anyway
            _abort("Workflow no longer matches the history, stage not found: "
                   + ", ".join(missing_stages))
            return

        # backfill steps that never got a row: a stage skipped last time never reached step
        # creation, so activating it in a rerun needs the row first, else results have no home
        wf_positions = {(st.name, s.name): i
                        for st in wf.stages for i, s in enumerate(st.steps)}
        for st, sp in sorted(hit):
            if (st, sp) in step_index:
                continue
            srow = db_stages[st]
            pos = wf_positions.get((st, sp), 0)
            step_id = f"{srow['id']}-{pos}-{sp}"
            # use the return value: an existing old row for the same step name (revised
            # workflow) keeps the old id
            step_id = self.repos.steps.create(step_id, run_id, srow["id"], sp, "", {}, pos)
            step_index[(st, sp)] = self.repos.steps.get(step_id) or {}

        # ---- reset: drop old output so downstream never reads a half-new half-old state
        for st, sp in sorted(hit):
            row = step_index[(st, sp)]
            self.repos.steps.reset(row["id"])
            self.repos.artifacts.delete_by_step(row["id"])
            self._emit_step(run_id, row["stage_id"], row["id"])
        for st in sorted(by_stage):
            srow = db_stages.get(st)
            if not srow:
                continue
            self.repos.stages.update(srow["id"], status="pending", finished_at=None,
                                     duration_ms=None, message="")
            self._emit_stage(run_id, srow["id"])

        self.repos.runs.update(run_id, status="running", finished_at=None,
                               duration_ms=None, message="")
        events.emit(run_id, "run", run=self.repos.runs.get(run_id))
        self._log(
            run_id, "info",
            f"Rerun {stage_name}/{step_name} · "
            + (f"{len(hit) - 1} downstream steps · " if include_downstream
               else "only this step · ")
            + f"{len(by_stage)} stages",
        )

        # ---- rebuild context
        # same as the first execution: reruns protect input variables too (stored context
        # may still hold values written by an older version)
        self._register_protected_vars(run_id, wf, params)
        variables = self._rerun_variables(run_id, wf, params, workspace, settings)
        ctx_view = self.repos.contexts.tree(run_id)
        for key in ("vars", "env", "stages", "steps", "inputs"):
            ctx_view.setdefault(key, {})
        self._ctx_views[run_id] = ctx_view
        self._seed_seq(run_id)

        # A rerun is a new execution against whatever this runner looks like today, so the
        # `tools:` block is resolved again and checked strictly here rather than trusted from
        # the first attempt (`_rerun_variables` only fills the variable table).
        tools, tool_error = self._resolve_tools(
            wf, variables, run_user=identity.user if identity is not None else "")
        variables["tools"] = tools

        cred_error = self._preflight_credentials(run_id, wf)
        preflight_error = tool_error or cred_error
        if preflight_error:
            self._log(run_id, "error", f"Preflight failed: {preflight_error}")
            self.repos.runs.update(run_id, status="failed", finished_at=_now(),
                                   duration_ms=_ms(started), message=preflight_error)
            run = self.repos.runs.get(run_id)
            events.emit(run_id, "run", run=run)
            events.emit(run_id, "done", run=run)
            return

        stages = topo_sort(wf)
        results: Dict[str, str] = {
            s.name: (db_stages.get(s.name) or {}).get("status", "pending") for s in stages}
        fail_stages = on_failure_stages(wf)

        for stage in stages:
            if stage.name not in by_stage:
                continue
            stage_id = (db_stages.get(stage.name) or {}).get("id")
            if not stage_id:
                continue
            hit_names = by_stage[stage.name]

            if stage.name in fail_stages:
                results[stage.name] = "skipped"
                self.repos.stages.update(stage_id, status="skipped",
                                         message=ON_FAILURE_MESSAGE)
                self._emit_stage(run_id, stage_id)
                continue

            bad = bad_dependencies(stage, results)
            if bad:
                msg = dependency_message(bad)
                self._mark_stage_steps(run_id, stage_id, stage.name, hit_names, step_index,
                                       "skipped", msg)
                self.repos.stages.update(stage_id, status="skipped", message=msg)
                results[stage.name] = "skipped"
                self._log(run_id, "warn", f"[stage:{stage.name}] skipped — {msg}",
                                stage=stage.name)
                self._emit_stage(run_id, stage_id)
                continue

            try:
                cond = templating.render_condition(
                    stage.when,
                    {**variables, **results_context(results), "ctx": ctx_view})
            except Exception as exc:
                msg = f"when evaluation failed: {exc}"
                # steps must get a terminal state too: otherwise the stage is failed while
                # steps stay pending and the frontend looks "stuck"
                self._mark_stage_steps(run_id, stage_id, stage.name, hit_names, step_index,
                                       "failed", msg)
                self.repos.stages.update(stage_id, status="failed", message=msg)
                results[stage.name] = "failed"
                self._emit_stage(run_id, stage_id)
                continue
            if not cond:
                msg = f"when condition not met: {stage.when}"
                self._mark_stage_steps(run_id, stage_id, stage.name, hit_names, step_index,
                                       "skipped", msg)
                self.repos.stages.update(stage_id, status="skipped", message=msg)
                results[stage.name] = "skipped"
                self._log(run_id, "info", f"[stage:{stage.name}] skipped — {msg}",
                                stage=stage.name)
                self._emit_stage(run_id, stage_id)
                continue

            if cancel.is_set():
                msg = CANCELED_MESSAGE
                self.repos.stages.update(stage_id, status="canceled", message=msg)
                # The hit set was just reset to pending, so a terminal state must be written
                # here: otherwise a successful historical result washed to pending by the
                # rerun is left unattended, the run is canceled while the UI shows
                # "0/N pending" (Phase-2 review issue 2)
                self._mark_stage_steps(run_id, stage_id, stage.name, hit_names,
                                       step_index, "canceled", msg)
                results[stage.name] = "canceled"
                self._emit_stage(run_id, stage_id)
                continue

            stage_started = time.time()
            self.repos.stages.update(stage_id, status="running", started_at=_now())
            self._emit_stage(run_id, stage_id)
            self._log(run_id, "info", f"===== stage [{stage.name}] rerun start =====",
                            stage=stage.name)

            parallel = stage.is_parallel(settings.stage_parallel_default)
            if parallel:
                layers = [[s for s in ly if s.name in hit_names]
                          for ly in step_layers(stage.steps)]
                layers = [ly for ly in layers if ly]
            else:
                # serial: one step per layer, layers only for hits, keeping fail-fast contagion
                layers = [[s] for s in stage.steps if s.name in hit_names]
            preloaded = self._preload_results(run_id, stage, hit_names, step_index)

            step_results = self._run_layered(
                run_id, stage_id, stage, layers, parallel, variables, workspace,
                cancel, wf.env or {}, wf.credentials or [],
                str(Path(wf.path).parent) if wf.path else None, ctx_view,
                preloaded=preloaded, wf_user_creds=wf.user_credentials or [],
            )
            if any(r.status == "waiting" for r in step_results):
                # The rerun reached an approval gate. Hand the rest to the scheduler instead
                # of waiting here: the whole point of 2.14.0 is that nobody holds a thread for
                # a click, and a rerun is not an exception. Everything it needs is already in
                # the rows (hit steps reset to pending, this stage running), so the scheduler
                # continues exactly where this function stops.
                self._mirror_gate_wait(run_id, stage_id)
                self.repos.runs.update(run_id, status="waiting", phase="prepared",
                                       finished_at=None, duration_ms=None,
                                       owner="", lease_until="")
                self._log(run_id, "info",
                                f"===== stage [{stage.name}] paused at an approval gate =====",
                                stage=stage.name)
                self._wake(run_id)
                return
            statuses = [r.status for r in step_results]
            status = stage_status(statuses)
            results[stage.name] = status
            ok = len([s for s in statuses if s == "success"])
            self.repos.stages.update(
                stage_id, status=status, finished_at=_now(),
                duration_ms=_ms(stage_started),
                message=f"rerun {ok}/{len(statuses)} steps ok" if status != "failed"
                else "Some step failed",
            )
            self._emit_stage(run_id, stage_id)
            self._log(
                run_id, "info" if status == "success" else "error",
                f"===== stage [{stage.name}] rerun end: {status} =====", stage=stage.name,
            )

            # Same split as the first execution: the copies are the stage's business, the
            # light was already written by whichever step produced it (see
            # `_finish_step_artifacts`); here only the stage-level row is refreshed.
            if stage.artifacts:
                patterns, labels = self._artifact_patterns(stage.artifacts, variables)
                try:
                    saved: List[Dict[str, Any]] = artifacts_mod.collect(
                        run_id, stage_id, None, patterns,
                        str(workspace), prefix=stage.name, repos=self.repos, settings=settings,
                        # Read the report now: this process just produced the file, and the
                        # artifacts dir is node-local -- a different instance could not read it.
                        capture={reports_mod.FILENAME: reports_mod.MAX_FILE_BYTES}, labels=labels,
                    )
                    self._harden_artifacts(run_id, saved)
                except artifacts_mod.ArtifactSecretError as exc:
                    self._log(run_id, "error", str(exc), stage=stage.name)
                    saved = []
                for rec in saved:
                    events.emit(run_id, "artifact", artifact=rec)
                reports_mod.ingest(run_id, stage_id, "", saved, self.repos)

        # The final state is derived from "the final state of all stages": if a stage outside
        # the rerun's hit set still holds an old failure, the run must stay failed — otherwise
        # "the DB has a failed stage but the run claims success".
        failed_names = failed_stages(stages, results, fail_stages)
        failed = bool(failed_names)
        failure_message = f"stage[{failed_names[0]}] failed" if failed_names else ""

        if failed and fail_stages:
            for idx, stage in enumerate(stages):
                if stage.name not in fail_stages:
                    continue
                stage_id = (db_stages.get(stage.name) or {}).get("id")
                if not stage_id:
                    continue
                self.repos.stages.update(stage_id, status="running", started_at=_now())
                self._emit_stage(run_id, stage_id)
                self._log(run_id, "warn",
                                f"===== on_failure stage [{stage.name}] rerun start =====",
                                stage=stage.name)
                started_at = time.time()
                self._run_steps(
                    run_id, stage_id, stage, variables, workspace, cancel, wf.env or {},
                    wf.credentials or [],
                    str(Path(wf.path).parent) if wf.path else None, ctx_view,
                    wf_user_creds=wf.user_credentials or [],
                )
                rows = self.repos.steps.list_by_stage(stage_id)
                status = "failed" if any(r["status"] == "failed" for r in rows) else "success"
                self.repos.stages.update(stage_id, status=status, finished_at=_now(),
                                         duration_ms=_ms(started_at))
                self._emit_stage(run_id, stage_id)
        elif fail_stages:
            # this rerun did not fail: notify/rollback results left by the last failure are
            # stale, reset them to skipped
            for stage in stages:
                if stage.name not in fail_stages:
                    continue
                srow = db_stages.get(stage.name)
                if not srow or srow["status"] == "skipped":
                    continue
                self.repos.stages.update(srow["id"], status="skipped",
                                         message="on_failure stage: the rerun did not fail")
                for sp in stage.steps:
                    row = step_index.get((stage.name, sp.name))
                    if row:
                        self.repos.steps.reset(row["id"])
                        self._update_step(run_id, srow["id"], row["id"], status="skipped",
                                          message="on_failure stage not executed")
                self._emit_stage(run_id, srow["id"])

        canceled = cancel.is_set()
        final = "canceled" if canceled else ("failed" if failed else "success")
        self.repos.runs.update(
            run_id, status=final, finished_at=_now(), duration_ms=_ms(started),
            message="Rerun canceled" if canceled
            else (failure_message or "Rerun finished, all stages succeeded"),
        )
        run = self.repos.runs.get(run_id)
        self._log(run_id, "info", f"Rerun finished: {final}")
        incr("runs_rerun_finished", status=final)
        events.emit(run_id, "run", run=run)
        events.emit(run_id, "done", run=run)

    def _seed_stage_steps(self, run_id: str, stage_id: str, stage: Stage,
                          status: str, message: str) -> None:
        """When a whole stage does not execute, persist terminal states for its steps too.

        Otherwise the run detail shows "stage is failed/skipped and there is not a single
        step below" — the user cannot tell which step did not run, nor tell "skipped" from
        "record lost". `steps.create` is idempotent by (stage, step) name, so a real later
        execution of an on_failure stage reuses the rows.
        """
        for i, st in enumerate(stage.steps):
            step_id = f"{stage_id}-{i}-{st.name}"
            step_id = self.repos.steps.create(step_id, run_id, stage_id, st.name,
                                              st.module or f"playbook:{st.playbook}", {}, i)
            # A step that already has a result keeps it. This is called when a stage is closed
            # without running, and "closed without running" is not always true for every step:
            # a cancel that lands mid-stage must not rewrite the step that already succeeded.
            if (self.repos.steps.get(step_id) or {}).get("status") in TERMINAL:
                continue
            self._update_step(run_id, stage_id, step_id, status=status, message=message)

    def _mark_stage_steps(self, run_id: str, stage_id: str, stage_name: str,
                          hit_names: Set[str], step_index: Dict[Tuple[str, str], Dict[str, Any]],
                          status: str, message: str) -> None:
        """When a whole stage is skipped, mark the steps in the hit set skipped too (else they
        stay pending)."""
        for sp in sorted(hit_names):
            row = step_index.get((stage_name, sp))
            if not row:
                continue
            self._update_step(run_id, stage_id, row["id"], status=status, message=message)

    def _rerun_variables(self, run_id: str, wf: Workflow, params: Dict[str, Any],
                         workspace: Path, settings: Settings) -> Dict[str, Any]:
        """Rebuild the variable table for a rerun: built-ins + wf.vars + params + stored context.

        `now` takes the original `runs.started_at` — a rerun should reproduce that execution,
        not refresh the timestamp to right now.
        """
        run = self.repos.runs.get(run_id) or {}
        variables: Dict[str, Any] = {}
        variables.update(wf.vars or {})
        variables.update(params or {})
        variables.update(self._builtin_vars(
            run_id, wf, params, workspace, settings,
            now=run.get("started_at") or _now()))
        step_names = {s.name for st in wf.stages for s in st.steps}
        register_names = {s.register for st in wf.stages for s in st.steps if s.register}
        # Input variables (built-ins + wf.vars + params) come from this run's declarations;
        # leftover values with the same name are skipped — otherwise overwrites written by an
        # older version would come back from the dead on rerun
        guard = self._guard_keys(run_id) or set(BUILTIN_KEYS)
        # Named artifacts are rebuilt from the artifact rows, not from the variable table:
        # they are derived data, and a step that is in the rerun hit set does not run again,
        # so its in-memory delta would be gone.
        variables["artifacts"] = self.repos.contexts.artifact_view(run_id)
        for key, value in self.repos.contexts.flat(run_id).items():
            if key in guard:
                continue
            # keys that are step names hold state objects (for ctx.steps.*); they are not
            # part of the variable table on the first execution
            if key in step_names and key not in register_names:
                continue
            variables[key] = value
        # Re-resolved rather than copied from the first execution: a rerun is a new execution
        # and the runner may have changed. A broken declaration yields `{}` here; the rerun
        # entry point checks it strictly before advancing any stage.
        tools, _error = self._resolve_tools(
            wf, variables, run_user=self._run_user or "")
        variables["tools"] = tools
        return variables

    def _preload_results(self, run_id: str, stage: Stage, hit_names: Set[str],
                         step_index: Dict[Tuple[str, str], Dict[str, Any]]
                         ) -> Dict[str, StepResult]:
        """Prefill non-hit steps with their DB terminal state, for `needs` / contagion checks.

        `ignore_errors` is a trap: the DB `step_runs.status` records `failed` (message carries
        "(ignored)"), while the needs check must see `success` — so prefer
        `run_contexts.status`.
        """
        out: Dict[str, StepResult] = {}
        for st in stage.steps:
            if st.name in hit_names:
                continue
            row = step_index.get((stage.name, st.name)) or {}
            status = row.get("status") or "skipped"
            ctx_row = self.repos.contexts.get(run_id, st.name, stage=stage.name,
                                              step=st.name, scope="step")
            ctx_status = (ctx_row or {}).get("status") or ""
            if ctx_status == "ignored":
                status = "success"
            elif ctx_status in ("success", "failed", "canceled", "skipped"):
                status = ctx_status
            out[st.name] = StepResult(status)
        return out

    # ------------------------------------------------------------ steps

    def _run_steps(self, run_id: str, stage_id: str, stage: Stage, variables: Dict[str, Any],
                   workspace: Path, cancel: threading.Event, wf_env: Dict[str, str],
                   wf_creds: Optional[List[str]] = None,
                   wf_dir: Optional[str] = None,
                   ctx_view: Optional[Dict[str, Any]] = None,
                   wf_user_creds: Optional[List[str]] = None) -> List[StepResult]:
        """Execute by step dependency layers, returning results in declaration order."""
        ctx_view = ctx_view if ctx_view is not None else {
            "vars": {}, "run": {}, "env": {}, "steps": {}, "stages": {},
            "artifacts": {}, "inputs": {}}
        wf_creds = list(wf_creds or [])
        steps = stage.steps
        if not steps:
            return []

        parallel = stage.is_parallel(self.settings.stage_parallel_default)
        if parallel:
            layers = step_layers(steps)
        else:
            # force serial: one step per layer, keeping the old fail-fast contagion semantics
            layers = [[s] for s in steps]
        return self._run_layered(run_id, stage_id, stage, layers, parallel, variables,
                                 workspace, cancel, wf_env, wf_creds, wf_dir, ctx_view)

    def _run_one_layer(self, run_id: str, stage_id: str, stage: Stage, layer: List[Step],
                       results: Dict[str, StepResult], variables: Dict[str, Any],
                       workspace: Path, cancel: threading.Event, wf_env: Dict[str, str],
                       wf_creds: List[str], wf_dir: Optional[str],
                       ctx_view: Dict[str, Any], stopped: bool = False,
                       wf_user_creds: Optional[List[str]] = None) -> None:
        """Run every runnable step of one layer, in parallel, and merge at the end.

        Two invariants carried over from the single-threaded version, both of which broke
        something visible when violated:

        - **Declaration order decides who wins** when two steps in a layer write the same
          variable. `_merge_layer` walks the layer in declaration order for that reason.
        - **A step writes its context the moment it is done**, not at the end of the layer.
          Waiting would mean a crash mid-layer loses the `register` values of steps that had
          already succeeded -- they are not rerun, so nothing would ever write them again.
        """
        positions = {s.name: i for i, s in enumerate(stage.steps)}
        runnable: List[Step] = []
        for st in layer:
            existing = results.get(st.name)
            if existing is not None and existing.status in TERMINAL:
                continue          # finished by an earlier dispatch of this layer
            blocked = self._blocked_reason(st, results, cancel, stopped)
            if blocked is None:
                runnable.append(st)
                continue
            status, message = blocked
            step_id = f"{stage_id}-{positions[st.name]}-{st.name}"
            step_id = self.repos.steps.create(step_id, run_id, stage_id, st.name,
                                              st.module or f"playbook:{st.playbook}",
                                              {}, positions[st.name])
            self._update_step(run_id, stage_id, step_id, status=status, message=message)
            res = StepResult(status)
            res.ctx = self._ctx_payload(st, status, None, run_id)
            results[st.name] = res
            self._record_context(run_id, stage.name, st.name, res.status_for_context,
                                 res.ctx, ctx_view)

        if not runnable:
            self._merge_layer(layer, results, variables)
            return

        parallel = stage.is_parallel(self.settings.stage_parallel_default)
        if len(runnable) == 1 and not parallel:
            # serial: the layer is one step, run it on this thread with the live variable table
            st = runnable[0]
            try:
                res = self._run_step(run_id, stage_id, positions[st.name], st, variables,
                                     workspace, cancel, stage, wf_env, wf_creds, wf_dir,
                                     ctx_view, wf_user_creds=wf_user_creds,
                                     sole_in_layer=(len(runnable) == 1))
            except Exception as exc:   # noqa: BLE001 - a raising step must not strand the run
                # Same contract as the parallel branch below. Without it an exception thrown
                # outside the module-execution try (a template error, for instance) escapes
                # the layer, no verdict is written, and the run sits at `running` forever.
                _log.exception("step %s raised", st.name)
                res = self._fail_crashed_step(run_id, stage_id, stage, st,
                                              positions[st.name], exc)
            results[st.name] = res
            if res.ctx:
                self._record_context(run_id, stage.name, st.name, res.status_for_context,
                                     res.ctx, ctx_view)
        else:
            max_workers = max(1, min(self.settings.max_parallel_steps, len(runnable)))
            with futures.ThreadPoolExecutor(max_workers=max_workers,
                                            thread_name_prefix="clearflight-step") as ex:
                pending = {
                    ex.submit(self._run_step, run_id, stage_id, positions[st.name], st,
                              dict(variables), workspace, cancel, stage, wf_env, wf_creds,
                              wf_dir, _ctx_snapshot(ctx_view),
                              wf_user_creds=wf_user_creds,
                              sole_in_layer=(len(runnable) == 1)): st
                    for st in runnable
                }
                # `as_completed`, not "in submission order": a finished step must not wait for
                # a slower sibling before its context is durable.
                for fut in futures.as_completed(pending):
                    st = pending[fut]
                    try:
                        res = fut.result()
                    except Exception as exc:   # noqa: BLE001 - one step must not kill the layer
                        _log.exception("step %s raised", st.name)
                        res = self._fail_crashed_step(run_id, stage_id, stage, st,
                                                      positions[st.name], exc)
                    results[st.name] = res
                    if res.ctx:
                        self._record_context(run_id, stage.name, st.name,
                                             res.status_for_context, res.ctx, ctx_view)

        self._merge_layer(layer, results, variables)
        # Parallel layer: one step may park behind a gate while siblings still run. Only once
        # the whole layer is done is the run really waiting; mirror it now rather than waiting
        # for the next scheduler tick (and for the sole-step fast path this is a no-op).
        if (not cancel.is_set()
                and any((results.get(s.name) or StepResult("")).status == "waiting"
                        for s in layer)):
            self._mirror_gate_wait(run_id, stage_id)

    def _fail_crashed_step(self, run_id: str, stage_id: str, stage: Stage, step: Step,
                           position: int, exc: BaseException) -> StepResult:
        """Record a step that raised outside its own error handling.

        The **row** has to be written, not just the in-memory result: the layer is judged
        finished by looking at step rows, so a crash that only produced a `StepResult` leaves
        the row at `running` and the run never advances again. Template errors (an undefined
        variable, a malformed `when`) take exactly this path.
        """
        step_id = self.repos.steps.create(
            f"{stage_id}-{position}-{step.name}", run_id, stage_id, step.name,
            step.module or f"playbook:{step.playbook}", {}, position)
        message = f"crashed: {exc}"
        self._update_step(run_id, stage_id, step_id, status="failed", message=message)
        self._log(run_id, "error", f"step [{step.name}] crashed: {exc}",
                        stage=stage.name, step=step.name)
        res = StepResult("failed")
        res.ctx = self._ctx_payload(step, "failed", None, run_id)
        return res

    def _merge_layer(self, layer: List[Step], results: Dict[str, StepResult],
                     variables: Dict[str, Any]) -> None:
        """Fold this layer's register / facts into the variable table, in declaration order.

        Must happen on the layer's own thread before the next layer is dispatched: the next
        layer reads `variables`, and the order decides who wins on a duplicate key.
        """
        for st in layer:
            res = results.get(st.name)
            if res is None:
                continue
            if res.vars_delta:
                for key, value in res.vars_delta.items():
                    if key == "artifacts" and isinstance(value, dict):
                        # Deep merge one level: two steps of the same layer each contribute
                        # names, and a plain update would let the last one erase the other.
                        base = variables.get("artifacts")
                        merged = dict(base) if isinstance(base, dict) else {}
                        for stage_name, names in value.items():
                            prev = merged.get(stage_name)
                            slot = dict(prev) if isinstance(prev, dict) else {}
                            slot.update(names if isinstance(names, dict) else {})
                            merged[stage_name] = slot
                        variables["artifacts"] = merged
                    else:
                        variables[key] = value
                res.vars_delta = {}

    def _run_layered(self, run_id: str, stage_id: str, stage: Stage,
                     layers: List[List[Step]], parallel: bool,
                     variables: Dict[str, Any], workspace: Path,
                     cancel: threading.Event, wf_env: Dict[str, str],
                     wf_creds: List[str], wf_dir: Optional[str],
                     ctx_view: Dict[str, Any],
                     preloaded: Optional[Dict[str, StepResult]] = None,
                     wf_user_creds: Optional[List[str]] = None) -> List[StepResult]:
        """Run every layer in order, on the calling thread.

        Kept for the rerun path, which is a single synchronous call with a hit set that exists
        only in memory. The scheduler does not use it: it dispatches one layer at a time through
        `_run_one_layer` and returns between layers.
        """
        results: Dict[str, StepResult] = dict(preloaded or {})
        stopped = False            # fail-fast contagion flag, serial mode only
        for layer in layers:
            self._run_one_layer(run_id, stage_id, stage, layer, results, variables, workspace,
                                cancel, wf_env, wf_creds, wf_dir, ctx_view, stopped=stopped,
                                wf_user_creds=wf_user_creds)
            # A parked step suspends the stage. Continuing would judge the next layer's `needs`
            # against a step that has not failed -- it is waiting for a person -- and mark its
            # whole downstream `skipped`, which is both wrong and invisible after the release.
            if any(res.status == "waiting" for res in
                   (results.get(s.name) for s in layer) if res is not None):
                break
            if not parallel:
                for st in layer:
                    res = results.get(st.name)
                    if res is not None and res.status in ("failed", "canceled"):
                        stopped = True
        return [results.get(s.name) or StepResult("skipped") for s in stage.steps]

    def _blocked_reason(self, step: Step, results: Dict[str, StepResult],
                        cancel: threading.Event, stopped: bool) -> Optional[Tuple[str, str]]:
        """Return (status, message) when the step is blocked; None means it may run."""
        unmet = [d for d in step.needs
                 if d not in results or results[d].status != "success"]
        if unmet:
            detail = ", ".join(f"{d}={results[d].status}" if d in results else f"{d}=not executed"
                               for d in unmet)
            return "skipped", f"Dependency step did not succeed: {detail}"
        if stopped:
            return "skipped", "Upstream step failed, not executed"
        if cancel.is_set():
            return "canceled", "Canceled"
        return None

    def _task_label(self, task: Any) -> str:
        """Display name of a task: name first, then module / playbook."""
        return task.name or task.module or f"playbook:{task.playbook}"

    def _execute_tasks(self, run_id: str, stage: Stage, step: Step, tasks: List[Any],
                       step_vars: Dict[str, Any], ctx: ExecContext,
                       workspace: Path, wf_dir: Optional[str]) -> ModuleResult:
        """Run a step's task sequence in order and aggregate it into a single ModuleResult.

        With a single task the original result is returned as is (top-level fields unchanged,
        register semantics stay backward compatible); with multiple tasks stdout/stderr are
        concatenated per task segment and `data.tasks` holds each segment's result.
        """
        outs: List[str] = []
        errs: List[str] = []
        summaries: List[Dict[str, Any]] = []
        changed = False
        failed = False
        canceled = False
        last_rc = 0
        last_msg = ""
        last_result: Optional[ModuleResult] = None

        for task in tasks:
            if ctx.cancel is not None and ctx.cancel.is_set():
                # Cancelled before this task started (possibly before the very first one):
                # the empty aggregate must not read as a successful step. `_run_step` turns a
                # failed result with cancel set into `canceled`.
                canceled = True
                failed = True
                last_msg = "Canceled"
                break
            label = self._task_label(task)

            if task.when:
                try:
                    cond = templating.render_condition(task.when, step_vars)
                except Exception as exc:
                    self._log(run_id, "error",
                                    f"task [{label}] when evaluation failed: {exc}",
                                    stage=stage.name, step=step.name)
                    failed = True
                    last_msg = f"task [{label}] when evaluation failed: {exc}"
                    break
                if not cond:
                    self._log(run_id, "info",
                                    f"· task [{label}] skipped (when not satisfied)",
                                    stage=stage.name, step=step.name)
                    summaries.append({"name": label, "module": task.module or "",
                                      "status": "skipped"})
                    continue

            task_args = templating.render_args(task.args, step_vars)
            playbook_path = self._resolve_playbook(task, workspace, wf_dir)
            bundle = getattr(ctx, "context_bundle", None)
            if bundle is not None:
                # Rewritten per task and per retry: the module deletes the file as soon as it
                # has read it, so plaintext is on disk only in the moment between two launches.
                bundle.refresh()
            result = self._invoke(task, task_args, ctx, playbook_path=playbook_path)
            last_result = result
            last_rc = result.rc
            last_msg = result.msg

            for ln in (result.stdout or "").splitlines():
                if ln.strip():
                    self._log(run_id, "info", ln,
                                    stage=stage.name, step=step.name, stream="stdout")
            for ln in (result.stderr or "").splitlines():
                if ln.strip():
                    self._log(run_id, "error", ln,
                                    stage=stage.name, step=step.name, stream="stderr")
            incr("steps_executed", module=str(task.module or task.playbook or ""),
                 backend=result.backend)

            outs.append(result.stdout or "")
            errs.append(result.stderr or "")
            changed = changed or result.changed
            summaries.append({
                "name": label,
                "module": task.module or f"playbook:{task.playbook}",
                "status": "failed" if result.failed else "success",
                "rc": result.rc,
                "changed": result.changed,
                "failed": result.failed,
                "ignored": bool(task.ignore_errors and result.failed),
                "stdout": redact.mask_text(run_id, result.stdout or ""),
                "stderr": redact.mask_text(run_id, result.stderr or ""),
                "msg": redact.mask_text(run_id, (result.msg or "")[:500]),
            })

            if result.failed:
                if not task.ignore_errors:
                    failed = True
                    self._log(run_id, "error",
                                    f"task [{label}] failed: {result.msg or 'rc != 0'}",
                                    stage=stage.name, step=step.name)
                    break
                self._log(run_id, "warn",
                                f"task [{label}] failed but ignored (ignore_errors)",
                                stage=stage.name, step=step.name)

        if len(tasks) == 1 and last_result is not None and not canceled:
            return last_result
        return ModuleResult(
            rc=last_rc,
            stdout="\n".join(x for x in outs if x),
            stderr="\n".join(x for x in errs if x),
            changed=changed,
            failed=failed,
            msg=last_msg,
            data={"tasks": summaries},
        )

    def _run_step(self, run_id: str, stage_id: str, position: int, step: Step,
                  variables: Dict[str, Any], workspace: Path, cancel: threading.Event,
                  stage: Stage, wf_env: Dict[str, str],
                  wf_creds: Optional[List[str]] = None,
                  wf_dir: Optional[str] = None,
                  ctx_view: Optional[Dict[str, Any]] = None,
                  wf: Optional[Workflow] = None,
                  wf_user_creds: Optional[List[str]] = None,
                  sole_in_layer: bool = False) -> StepResult:
        step_id = f"{stage_id}-{position}-{step.name}"
        try:
            identity = self._identity_for_run(run_id)
        except Exception as exc:  # noqa: BLE001 - fail the step closed, never fall back
            message = f"execution identity unavailable: {exc}"
            self._log(run_id, "error", f"step [{step.name}] failed: {message}",
                            stage=stage.name, step=step.name)
            self._update_step(run_id, stage_id, step_id, status="failed",
                              finished_at=_now(), message=message[:500])
            res = StepResult("failed")
            res.ctx = self._ctx_payload(step, "failed", None, run_id)
            return res
        # A resumed run or rerun can reach this step on an instance without the first
        # attempt's local workspace. Recreate it and restore declared artifacts before the
        # step starts writing; non-artifact temp files are expected to be lost with the node.
        recreated = self._restore_workspace_if_missing(run_id, workspace)
        # Cheap safety net before every attempt: a workspace re-created by another code path,
        # left over from an earlier run user, or resumed without passing _prepare / _rerun
        # (restart recovery, approval resume) must not surface as Permission denied on a
        # step's first write. The root plus its direct children are checked; a mismatch in a
        # child (e.g. a root-owned `jenkins/`) is handed over recursively.
        if identity is not None:
            # Once per process per workspace do the full recursive sweep (a tree can hold
            # root-owned files inside a directory that is already runner-owned); inside a
            # running step loop the cheap top-level scan is enough and avoids walking a large
            # checkout on every step.
            key = str(workspace)
            if key in self._handed_over and not recreated:
                self._ensure_workspace(workspace, shallow=True, identity=identity)
            else:
                self._ensure_workspace(workspace, identity=identity)
                self._handed_over.add(key)
        if wf is None:
            wf = self._run_workflows.get(run_id)
        self._warn_renamed_ctx(run_id, f"{stage.name}/{step.name}",
                               step.when, step.args, step.env, step.outputs, step.artifacts,
                               [t.args for t in step.effective_tasks()])

        # credential resolution: wf -> stage -> step, three layers overlaid, later wins.
        # Personal and application credentials merge into the same `cred` namespace because a
        # step only cares about the value; the lookup itself never crosses scopes.
        resolved = self._bind_credentials(
            run_id,
            (wf_creds or []) + (stage.credentials or []) + (step.credentials or []),
            (wf_user_creds or []) + (stage.user_credentials or [])
            + (step.user_credentials or []))
        step_vars = {**variables, **resolved.extra_vars} if resolved else variables
        if resolved and resolved.cred:
            # cred.<name>.<field> references credential fields directly; visible only to
            # steps that declare credentials
            step_vars = {**step_vars, "cred": resolved.cred}
        if ctx_view is not None:
            # serial: this is a reference (immediately visible to later steps); parallel:
            # a snapshot (isolated)
            step_vars = {**step_vars, "ctx": ctx_view}
        # {{ inputs.* }}: merge every input value submitted in this run into the template
        # context. This is the carrier for **cross-step references** — this step's own inputs
        # are injected only after the gate releases (see _inject_own_inputs below the gate),
        # so only the already submitted part goes in here.
        step_vars = {**step_vars, "inputs": self._inputs_ns(run_id, wf)}
        # `{{ artifacts.<stage>.<name> }}`: always present, so "no such artifact yet" is a
        # normal undefined-variable error with candidates rather than "artifacts is undefined"
        step_vars = {**step_vars, "artifacts": variables.get("artifacts") or {}}
        # The resolved declaration is the platform's, not an injectable variable: a credential
        # type with `extra_vars: {tools: ...}` must not be able to point `{{ tools.npm }}` at
        # a binary the preflight never checked.
        step_vars = {**step_vars, "tools": variables.get("tools") or {}}

        tasks = step.effective_tasks()
        # display column: task name list for multiple tasks, module/playbook for one
        module_label = ("+".join(self._task_label(t) for t in tasks)
                        if step.tasks else (step.module or f"playbook:{step.playbook}"))
        # persisted args: task summaries for multiple tasks, rendered args for one (masked)
        args_display = (redact.mask_value_in(
            [{"module": t.module or t.playbook, "args": t.args} for t in tasks], run_id)
            if step.tasks
            else redact.mask_value_in(_display_args(step, step_vars), run_id))
        # The return value must be used: after a workflow revision the old row id of a
        # same-named step differs from the one built now, and only reusing the old row keeps
        # later update / emit calls hitting a row that really exists
        step_id = self.repos.steps.create(
            step_id, run_id, stage_id, step.name,
            module_label, args_display, position,
        )
        self._emit_step(run_id, stage_id, step_id)

        # ---- manual trigger / manual input gate ----
        # Trigger resolution: step.trigger -> workflow.trigger -> auto, through the same
        # function the policy evaluator uses (`schema.resolve_trigger`). Only a **written**
        # `manual` is an approval gate: writing nothing means the step runs. There is no
        # per-run switch to skip a declared gate -- "the token that submitted the run approves
        # it" is not an approval, the same reason `roles` has always blocked (3.4.2).
        #
        # Steps declaring `inputs` follow "fill in the form" semantics: they must go through
        # submit_inputs(), and the submitted values are both persisted and injected into this
        # step's template context (`{{ inputs.<step>.<key> }}`).
        flags = self._run_flags.get(run_id, {})
        effective_trigger = resolve_trigger(step.trigger, flags.get("wf_trigger"))
        needs_input = bool(step.inputs)
        role_gate = bool(step.roles)
        approval = self.repos.steps.get(step_id) or {}
        # A step already parked before an upgrade stays parked: the new "undeclared is auto"
        # default must not release a run that was genuinely waiting for a person. One
        # primary-key read per step -- the same row `steps.create` just looked up by
        # (stage_id, name) -- buys that across a rolling upgrade.
        gate_required = (needs_input or role_gate or effective_trigger == "manual"
                         or approval.get("status") in ("manual", "waiting"))
        if gate_required:
            # The approval is a row, not an Event. An Event cannot be set by another instance,
            # does not survive a restart, and forces a thread to sit and wait on it -- which is
            # exactly what this release removes.
            if not approval.get("approved_at"):
                wait_msg = ("Waiting for manual input submission (step declares inputs)"
                            if needs_input else "Waiting for manual trigger (trigger=manual)")
                # For steps with inputs, the last submitted values are prefilled into the
                # form. Without this line the user cannot tell whether what they see is "what
                # they filled in now" or "what was left from last time", and the audit trail
                # cannot tell either (Phase-2 review issue 7: keep the prefill, but make it
                # visible)
                if needs_input:
                    previous = self.repos.contexts.inputs_by_step(
                        run_id, stage.name, step.name)
                    if previous:
                        self._log(
                            run_id, "info",
                            f"[step:{step.name}] prefilled values from the last submission: "
                            + ", ".join(f"{k}={v}" for k, v in previous.items())
                            + " (review before releasing)",
                            stage=stage.name, step=step.name)
                deadline = ""
                if self.settings.manual_gate_timeout and self.settings.manual_gate_timeout > 0:
                    deadline = _lease(self.settings.manual_gate_timeout)
                # When this is the only runnable step of the layer, write the stage/run
                # `waiting` mirror first: then an observer that sees the step parked can never
                # observe a stale `running` run. For a parallel layer with siblings still
                # running the mirror is written by `_run_one_layer` once the layer is done.
                if sole_in_layer and not cancel.is_set():
                    self._mirror_gate_wait(run_id, stage_id)
                # `park` writes waiting + deadline and drops the execution lease in one UPDATE.
                # Returning here is what frees the thread: the layer task ends, the scheduler
                # sees a waiting step and idles, and an approval wakes it again days later.
                self.repos.steps.park(step_id, deadline)
                self._emit_step(run_id, stage_id, step_id)
                self._log(run_id, "info",
                                f"[step:{step.name}] {wait_msg}",
                                stage=stage.name, step=step.name)
                return StepResult("waiting")

            # Approved (just now, or before a restart): inject this step's own inputs.
            if needs_input:
                own = self._own_inputs(run_id, stage_id, stage.name, step)
                step_vars = {**step_vars,
                             "inputs": self._inputs_ns(run_id, wf, extra=own)}
                # The display column (args in the panel) was rendered before the gate,
                # when this step's own inputs were not available yet, so it shows empty
                # values. Re-render now that the inputs are here and write it back, so the
                # UI / logs show the command that is really executed.
                if not step.tasks:
                    self._update_step(
                        run_id, stage_id, step_id,
                        args_json=json.dumps(
                            redact.mask_value_in(
                                templating.render_args(step.args, step_vars), run_id),
                            ensure_ascii=False, default=str))
                else:
                    self._emit_step(run_id, stage_id, step_id)
                self._log(
                    run_id, "info",
                    f"[step:{step.name}] inputs received: "
                    + (", ".join(f"{k}={v}" for k, v in own.items()) or "(no fields)"),
                    stage=stage.name, step=step.name)

        try:
            cond = templating.render_condition(step.when, step_vars)
        except Exception as exc:
            self._update_step(run_id, stage_id, step_id, status="failed",
                              message=f"when evaluation failed: {exc}")
            res = StepResult("failed")
            res.ctx = self._ctx_payload(step, "failed", None, run_id)
            return res
        if not cond:
            self._update_step(run_id, stage_id, step_id, status="skipped",
                              message=f"when not satisfied: {step.when}")
            res = StepResult("skipped")
            res.ctx = self._ctx_payload(step, "skipped", None, run_id)
            return res

        if cancel.is_set():
            self._update_step(run_id, stage_id, step_id, status="canceled")
            res = StepResult("canceled")
            res.ctx = self._ctx_payload(step, "canceled", None, run_id)
            return res

        attempts = (step.retries or 0) + 1
        # Declarative layers first (credential -> workflow -> stage -> step), then the platform
        # keys on top: whatever a workflow writes under `env:`, CLEARFLIGHT_WORKSPACE and
        # CLEARFLIGHT_RUN_ID still describe this step's real locations.
        env: Dict[str, Any] = {}
        if resolved:
            # credential injection goes first: wf.env / stage.env / step.env are more
            # specific declarations and should be able to override it
            env.update(resolved.env)
        dropped: List[str] = []
        for layer, where in ((wf_env, "workflow"), (stage.env or {}, "stage"),
                             (step.env or {}, "step")):
            kept, names = _drop_reserved_env(layer)
            env.update(kept)
            dropped += [f"{where}:{name}" for name in names]
        env = {k: str(templating.render_value(v, step_vars)) for k, v in env.items()}
        env.update({"CLEARFLIGHT_RUN_ID": run_id,
                    # From ctx.workspace, never from a workflow: `_protect_paths()` keeps
                    # everything inside the workspace writable, so a step-chosen workspace is
                    # a step-chosen write boundary.
                    "CLEARFLIGHT_WORKSPACE": str(workspace)})
        # `tools:` directories go in front of PATH *after* the workflow's env layers were
        # applied. A step that writes `PATH: /opt/foo/bin` replaces the inherited value (the
        # backends assign it), and without this its own declared tools would disappear from
        # the very command that references them. `npm ci` also spawns `node` through
        # `#!/usr/bin/env node`, which no amount of `{{ tools.npm }}` substitution can fix.
        tool_dirs = toolchain.tool_dirs(variables.get("tools") or {})
        if tool_dirs:
            # The base is the step's own PATH when it set one, otherwise the service's PATH --
            # which is what the backend would have inherited. Using "" here would *replace*
            # the inherited PATH with the tool directories and take /usr/bin with it.
            base_path = str(env.get("PATH") or os.environ.get("PATH") or "")
            env["PATH"] = toolchain.prepend_path(base_path, tool_dirs)
        if dropped:
            self._log(
                run_id, "warn",
                "ignored reserved env keys from the workflow (the platform owns them): "
                + ", ".join(sorted(dropped)),
                stage=stage.name, step=step.name)

        # Context bundle for programmable steps. The module declares `x-clearflight-context: true` in its
        # DOCUMENTATION and gets a per-step directory with the run snapshot, the `af` SDK and the
        # launcher; the engine decides *whether* to write it, the module decides what the script
        # may see. Steps without such a module pay nothing.
        bundle = None
        if any(modules.wants_context(str(getattr(t, "module", "") or "")) for t in tasks):
            bundle = self._publish_script_context(
                run_id, wf, stage, step, workspace, ctx_view, variables, resolved,
                inputs=step_vars.get("inputs"))
            if bundle is not None:
                try:
                    bundle.start_artifact_broker(settings=self.settings, repos=self.repos)
                except Exception as exc:  # noqa: BLE001 - a broker failure must not crash the run
                    self._log(run_id, "warn",
                                    f"artifact download channel could not start: {exc}",
                                    stage=stage.name, step=step.name)
                env.update(bundle.env())

        last: Optional[ModuleResult] = None
        # The credential file must not outlive the step: `refresh()` rewrites it before every
        # task, so a step that fails before the module reads it (denied, timeout, launcher
        # error) used to leave plaintext on disk until the whole run directory was swept.
        try:
            for attempt in range(1, attempts + 1):
                if cancel.is_set():
                    self._update_step(run_id, stage_id, step_id, status="canceled",
                                      attempt=attempt)
                    res = StepResult("canceled")
                    res.ctx = self._ctx_payload(step, "canceled", last, run_id)
                    return res

                self._update_step(run_id, stage_id, step_id, status="running",
                                  started_at=_now(), attempt=attempt)
                self._log(
                    run_id, "info",
                    f"--- step [{step.name}] ({len(tasks)} tasks, attempt {attempt}/{attempts}) ---",
                    stage=stage.name, step=step.name,
                )

                ctx = ExecContext(
                    run_id=run_id,
                    workspace=str(workspace),
                    env=env,
                    timeout=step.timeout or self.settings.default_step_timeout,
                    cancel=cancel,
                    stage=stage.name,
                    step=step.name,
                    variables=step_vars,
                    secrets=list(resolved.secrets) if resolved else [],
                    run_user=identity.user if identity is not None else "",
                    run_group=identity.group if identity is not None else "",
                    run_uid=identity.uid if identity is not None else None,
                    run_gid=identity.gid if identity is not None else None,
                    run_groups=list(identity.groups) if identity is not None else None,
                    context_bundle=bundle,
                    on_line=lambda stream, line, _s=stage.name, _n=step.name: self._on_line(
                        run_id, _s, _n, stream, line),
                )

                result = self._execute_tasks(run_id, stage, step, tasks, step_vars, ctx,
                                             workspace, wf_dir)
                last = result

                if result.failed and cancel.is_set():
                    # an interruption caused by cancellation is not a failure and must not
                    # trigger on_failure
                    self._update_step(
                        run_id, stage_id, step_id,
                        status="canceled", finished_at=_now(), duration_ms=result.duration_ms,
                        rc=result.rc, changed=int(result.changed), stdout=_mask(result.stdout, run_id),
                        stderr=_mask(result.stderr, run_id),
                        result_json=_dump(result.to_dict(), run_id),
                        backend=result.backend, attempt=attempt, message="Canceled",
                    )
                    res = StepResult("canceled")
                    res.ctx = self._ctx_payload(step, "canceled", result, run_id)
                    return res

                if result.failed:
                    self._log(run_id, "error",
                                    f"step [{step.name}] failed: {result.msg or 'rc != 0'}",
                                    stage=stage.name, step=step.name)
                    if attempt < attempts:
                        delay = _retry_delay_for(step, attempt)
                        self._log(run_id, "warn",
                                        f"retrying in {delay:.1f}s (retry {attempt}/{attempts - 1}, "
                                        f"backoff={step.retry_backoff})...",
                                        stage=stage.name, step=step.name)
                        _sleep_cancelable(delay, cancel)
                        continue
                    self._update_step(
                        run_id, stage_id, step_id,
                        status="failed", finished_at=_now(), duration_ms=result.duration_ms,
                        rc=result.rc, changed=int(result.changed), stdout=_mask(result.stdout, run_id),
                        stderr=_mask(result.stderr, run_id),
                        result_json=_dump(result.to_dict(), run_id),
                        backend=result.backend, attempt=attempt,
                        message=redact.mask_text(
                            run_id, (result.msg or "Execution failed")[:500]
                            + (" (ignored)" if step.ignore_errors else "")),
                    )
                    if step.ignore_errors:
                        self._log(run_id, "warn", f"step [{step.name}] failed but ignored",
                                        stage=stage.name, step=step.name)
                        try:
                            named = self._finish_step_artifacts(run_id, stage_id, step_id, step,
                                                                stage, step_vars, workspace)
                        except (artifacts_mod.ArtifactSecretError,
                                artifacts_mod.ArtifactPathError) as exc:
                            # `ignore_errors` covers the module failing, not a rejected
                            # artifact boundary: silently continuing would hand downstream
                            # steps a missing artifact and call it a success.
                            return self._fail_on_artifact_rejected(
                                run_id, stage_id, step_id, step, stage, result, exc)
                        # status must be success, otherwise downstream needs would be skipped
                        # along with it; but context faithfully records ignored — downstream uses
                        # that to tell "this step did not really run"
                        res = StepResult("success", ctx_status="ignored")
                        res.vars_delta = self._ctx_vars_delta(step, result, run_id, step_vars)
                        res.ctx = self._ctx_payload(step, "ignored", result, run_id,
                                                    self._outputs_of(step, res.vars_delta))
                        self._add_artifact_vars(res, variables, stage.name, named)
                        return res
                    res = StepResult("failed")
                    res.ctx = self._ctx_payload(step, "failed", result, run_id)
                    res.vars_delta = self._ctx_vars_delta(step, result, run_id)
                    return res

                self._update_step(
                    run_id, stage_id, step_id,
                    status="success", finished_at=_now(), duration_ms=result.duration_ms,
                    rc=result.rc, changed=int(result.changed), stdout=_mask(result.stdout, run_id),
                    stderr=_mask(result.stderr, run_id),
                    result_json=_dump(result.to_dict(), run_id),
                    backend=result.backend, attempt=attempt,
                    message=redact.mask_text(run_id, (result.msg or "")[:500]),
                )

                # register / facts / outputs are used as variables by later steps: mask them
                # here too, otherwise "step A's output carries a token -> step B references it
                # -> it lands in B's args_json" would leak
                try:
                    named = self._finish_step_artifacts(run_id, stage_id, step_id, step, stage,
                                                        step_vars, workspace)
                except (artifacts_mod.ArtifactSecretError,
                        artifacts_mod.ArtifactPathError) as exc:
                    return self._fail_on_artifact_rejected(run_id, stage_id, step_id, step,
                                                           stage, result, exc)
                res = StepResult("success", self._ctx_vars_delta(step, result, run_id,
                                                                 step_vars))
                res.ctx = self._ctx_payload(step, "success", result, run_id,
                                            self._outputs_of(step, res.vars_delta))
                self._add_artifact_vars(res, variables, stage.name, named)
                return res

        finally:
            if bundle is not None:
                bundle.drop_credentials()
                bundle.stop_artifact_broker()

        res = StepResult("failed")
        res.ctx = self._ctx_payload(step, "failed", last, run_id)
        return res

    # ------------------------------------------------------------ context

    def _publish_script_context(self, run_id: str, wf: Optional[Workflow], stage: Stage,
                                step: Step, workspace: Path, view: Dict[str, Any],
                                variables: Dict[str, Any],
                                resolved: Optional["Resolved"],
                                inputs: Optional[Dict[str, Any]] = None
                                ) -> Optional[script_context.Bundle]:
        """Write this step's context directory (see af/script_context.py).

        `params` is derived rather than stored: the variable table is "wf.vars + launch params +
        built-ins", and a script that asks for a parameter wants the launch value, not the whole
        table. Credentials are the resolved ones for this step only — the same set the step
        declared in `credentials:`, nothing inherited from elsewhere in the workflow.
        """
        wf_vars = dict(getattr(wf, "vars", {}) or {})
        params = {k: v for k, v in (variables or {}).items()
                  if k not in wf_vars and k not in BUILTIN_KEYS}
        credentials = dict(resolved.cred) if (resolved and resolved.cred) else None
        try:
            ident = self._identity_for_run(run_id)
        except Exception:  # noqa: BLE001 - the step path reports identity errors itself
            ident = self._legacy_identity()
        owner = (ident.uid, ident.gid) if ident is not None else None
        # Named artifacts live in the variable table (`variables["artifacts"]`), while `view`
        # can lag a layer behind. Overlay the current map so the SDK's `clearflight.artifacts`
        # matches `{{ artifacts.<stage>.<label> }}` in the same step.
        view = {
            **(view or {}),
            "artifacts": dict(variables.get("artifacts")
                              or (view or {}).get("artifacts") or {}),
        }
        try:
            bundle = script_context.publish(
                settings=self.settings, run_id=run_id, workflow=wf, stage=stage, step=step,
                workspace=workspace, view=view, params=params,
                credentials=credentials, owner=owner,
                # `step_vars["inputs"]`, passed in by the caller: it is rebuilt from the DB and
                # already contains the values just submitted to this step's gate. `view["inputs"]`
                # is the cached view of the run and may be stale (or, right after a restart,
                # empty). The old code read `variables["inputs"]`, a key that does not exist --
                # `variables` excludes scope='input' rows by construction, so the `{}` it
                # produced also defeated the producer's own fallback to `view["inputs"]`.
                inputs=inputs)
        except Exception as exc:  # noqa: BLE001 - a broken context must not crash the run
            self._log(run_id, "error", f"cannot write the script context: {exc}",
                            stage=stage.name, step=step.name)
            return None
        for warning in bundle.warnings:
            self._log(run_id, "warn", warning, stage=stage.name, step=step.name)
        return bundle

    def _register_protected_vars(self, run_id: str, wf: Workflow,
                                 params: Optional[Dict[str, Any]] = None) -> None:
        """Register the key set of this run's "input variables" for the register /
        ansible_facts overwrite check.

        Input variables = built-ins + `wf.vars` + launch params. They are facts given by the
        initiator: once the run starts no step should silently rewrite them, otherwise
        `{{ key }}` points at different things in different steps and the variable table
        rebuilt on rerun would differ from the first execution.

        `tools` belongs here for the same reason: it is the run's resolved tool paths, not a
        value a step may publish. A step writing `tools` would make `{{ tools.npm }}` name
        something the preflight never checked.
        """
        keys: Set[str] = set(BUILTIN_KEYS) | {"tools"}
        keys |= set((wf.vars or {}).keys())
        keys |= set((params or {}).keys())
        self._protected[run_id] = keys

    def _guard_keys(self, run_id: str) -> Set[str]:
        return self._protected.get(run_id) or set()

    def _warn_protected(self, run_id: str, step: "Step", key: str, source: str) -> None:
        seen = self._protected_warned.setdefault(run_id, set())
        if (key, source) in seen:
            return
        seen.add((key, source))
        self._log(
            run_id, "warn",
            f"step [{step.name}] {source} tried to overwrite input variable `{key}`, ignored"
            f" (wf.vars / launch params / built-ins may not be overwritten by a step)",
            step=step.name,
        )

    def _builtin_vars(self, run_id: str, wf: Workflow, params: Dict[str, Any],
                      workspace: Path, settings: Settings, *,
                      now: str = "") -> Dict[str, Any]:
        """Metadata variables of this run. Keys must line up with `BUILTIN_KEYS`.

        - `component`: written into params by `ReleaseService` on release (ledger field,
          highest priority); direct runs / schedules have no component concept, so it is an
          empty string — **it always exists**, so a template using `{{ component }}` never
          silently changes behaviour because the key is missing
        - `application_id`: read back from the run record (the async thread has no request context)
        - `now`: current time on the first execution; `runs.started_at` on rerun, so it is
          reproducible
        - `user` / `user_id` / `user_source`: initiator identity, also read back from the run
          record. Empty string when unavailable — old runs, direct test calls and
          schedules are all empty, and `{{ user }}` renders empty instead of raising, the same
          way `component` is handled.
        """
        # One read for both fields: they come from the same row and neither changes during
        # a run, so `_run_actor` + `_run_application` used to be two identical SELECTs.
        try:
            run_row = self.repos.runs.get(run_id) or {}
        except Exception:                # noqa: BLE001 - built-ins must never fail a step
            run_row = {}
        actor, actor_id, actor_source = self._run_actor(run_id, run_row)
        return {
            "run_id": run_id,
            "workflow": wf.name,
            "workspace": str(workspace),
            "artifacts_dir": str(settings.artifacts_dir(run_id)),
            "clearflight_home": str(settings.root),
            "clearflight_examples": str(settings.root / "examples"),
            "now": now or datetime.now().astimezone().isoformat(),
            "component": str((params or {}).get("component") or ""),
            "application_id": self._run_application(run_id, run_row),
            "user": actor,
            "user_id": actor_id,
            "user_source": actor_source,
        }

    def _init_context(self, run_id: str, wf: Workflow, params: Dict[str, Any],
                      variables: Dict[str, Any]) -> Dict[str, Any]:
        """Persist the initial variables (vars / params / built-ins) and return the view ctx_view.

        **Semantics (settled, see review #13)**: `ctx.vars` is exactly the **input
        variables** (`wf.vars` + launch params), `ctx.env` is built-in run metadata, and
        `ctx.steps` / `ctx.stages` are step outputs. The first two are frozen when the run
        starts and never updated afterwards — a step's register / ansible_facts neither enter
        `ctx.vars` nor can overwrite them (protected by `_protected`). So `ctx.vars` always
        equals "who started this run, with which parameters", and can safely serve as a
        troubleshooting baseline without worrying about mid-run rewrites.
        """
        # params may carry secrets, mask them before persisting
        init_entries = redact.mask_value_in(dict(variables), run_id)
        seq0 = self._next_seq(run_id, len(init_entries))
        self.repos.contexts.init(run_id, init_entries, seq0=seq0)
        builtins = {k: v for k, v in variables.items() if k in BUILTIN_KEYS}
        view = {
            "vars": {k: v for k, v in variables.items() if k not in BUILTIN_KEYS},
            "run": builtins,
            # Same mapping under the pre-2.16 name, kept as an alias for existing workflows
            "env": dict(builtins),
            "steps": {},
            "stages": {},
            "artifacts": dict(variables.get("artifacts") or {}),
            "inputs": self.repos.contexts.inputs_view(run_id),
        }
        self._log(run_id, "info",
                        f"context initialized: {len(variables)} variables")
        return view

    def _ctx_payload(self, step: Step, status: str, result: Optional[ModuleResult],
                     run_id: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Build the context entries a step will persist (values already masked).

        - `step.name` -> full state object (with status / failed / msg), for `ctx.steps.*`
        - `step.register` -> pure module result, keeping the existing `{{ ver }}` semantics

        Uses the same "input variable" protection as `_ctx_vars_delta`: when register / facts
        hit an input variable it is not persisted, otherwise rebuilding the variable table
        from the DB on rerun would read the overwritten value back, so the first run and the
        rerun would diverge.
        """
        entries: Dict[str, Any] = {}
        state: Dict[str, Any] = {}
        if result is not None:
            state.update(redact.mask_value_in(result.to_dict(), run_id))
        state["status"] = status
        state["failed"] = status in ("failed", "canceled", "ignored")
        state["step"] = step.name
        if result is not None and result.msg:
            state["msg"] = redact.mask_text(run_id, str(result.msg)[:500])
        # the entry keyed by the step name only serves ctx.steps.*; write it even if it
        # collides with an input variable — it never enters the `{{ key }}` variable table
        # (excluded by the step_names rule when rebuilding on rerun)
        entries[step.name] = state
        guard = self._guard_keys(run_id)
        if step.register and step.register != step.name:
            if step.register in guard:
                self._warn_protected(run_id, step, step.register, "register")
            else:
                entries[step.register] = dict(state)
        # ansible_facts semantically are "variables produced by this step", so they get
        # their own key; otherwise results of modules like set_fact would be buried in
        # result.ansible_facts and unreachable
        facts = (result.data or {}).get("ansible_facts") if result else None
        if isinstance(facts, dict):
            for k, v in redact.mask_value_in(facts, run_id).items():
                if k in guard:
                    self._warn_protected(run_id, step, k, "ansible_facts")
                    continue
                if k not in entries:
                    entries[k] = v
        if extra:
            # `outputs` get their own rows, next to register / facts. They must be in the DB,
            # not only in this thread's variable table: the scheduler rebuilds `variables` from
            # `run_contexts` at the start of every layer, so an in-memory-only write would be
            # visible to a sibling step and invisible to the next layer.
            entries.update(extra)
        return entries

    def _ctx_vars_delta(self, step: Step, result: Optional[ModuleResult],
                        run_id: str, scope: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Put register / ansible_facts / outputs into the variable table (flat `{{ key }}`).

        Keys in the "input variables" set are dropped: wf.vars / launch params / built-ins are
        facts given by the initiator, and if a step overwrote them downstream steps and reruns
        would read different values.

        `outputs` is rendered last, and with this step's own `register` value already in scope,
        so both `outputs: {next: "{{ ver.next_version }}"}` (referring to the module result)
        and plain `outputs: {tag: "{{ run_id }}-1"}` work — that is the whole point of having
        one field instead of "register here, set_fact in another step".
        """
        delta: Dict[str, Any] = {}
        guard = self._guard_keys(run_id)
        if step.register and result is not None:
            if step.register in guard:
                self._warn_protected(run_id, step, step.register, "register")
            else:
                delta[step.register] = redact.mask_value_in(result.to_dict(), run_id)
        facts = (result.data or {}).get("ansible_facts") if result else None
        if isinstance(facts, dict):
            for k, v in redact.mask_value_in(facts, run_id).items():
                if k in guard:
                    self._warn_protected(run_id, step, k, "ansible_facts")
                    continue
                delta[k] = v
        if step.outputs:
            out_scope = dict(scope or {})
            out_scope.update(delta)
            for key, raw in step.outputs.items():
                name = str(key)
                if name in guard:
                    self._warn_protected(run_id, step, name, "outputs")
                    continue
                delta[name] = redact.mask_value_in(
                    templating.render_value(raw, out_scope), run_id)
        return delta

    @staticmethod
    def _outputs_of(step: Step, delta: Dict[str, Any]) -> Dict[str, Any]:
        """The part of a step's delta that came from `outputs` (already rendered and masked)."""
        if not step.outputs:
            return {}
        return {str(k): delta[str(k)] for k in step.outputs if str(k) in delta}

    def _add_artifact_vars(self, res: "StepResult", variables: Dict[str, Any],
                           stage_name: str, named: Dict[str, List[str]]) -> None:
        """Expose named artifacts as `{{ artifacts.<stage>.<name> }}` for later steps.

        Goes through `vars_delta` rather than writing `variables` directly: a parallel layer
        runs steps on separate threads, and the merge point is the one place where "who wins"
        is defined. `_merge_layer` merges this key instead of replacing it, so two steps of the
        same layer can each contribute names.
        """
        if not named:
            return
        cur = variables.get("artifacts")
        current = cur if isinstance(cur, dict) else {}
        stage_map = current.get(stage_name)
        merged = dict(stage_map) if isinstance(stage_map, dict) else {}
        for label, paths in named.items():
            # Always a list, even for a glob that matched one file: "sometimes a string,
            # sometimes a list depending on how many files happened to match" is the kind of
            # rule that only shows up in production. Use `| first` for the single-file case.
            merged[label] = list(paths)
        res.vars_delta["artifacts"] = {**current, stage_name: merged}

    # ------------------------------------------------------------ inputs

    def _inputs_ns(self, run_id: str, wf: Workflow,
                   extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Build the `{{ inputs.* }}` namespace.

        Two kinds of keys are provided, covering both reference styles:
        - `inputs['<stage>/<step>'].<key>` — fully qualified, always available
        - `inputs.<step>.<key>` — shorthand, exposed **only when the step name is unique in
          the workflow**; ambiguous same-named steps get no shorthand, forcing the qualified
          form instead of silently pointing at the wrong step

        `extra` merges in "this step's own inputs" (referenceable right after submission),
        shaped {'<stage>/<step>': {...}, '<step>': {...}} and built by `_own_inputs`.
        """
        # in-memory view first (the submitting thread just wrote it), the rest from the DB
        merged: Dict[str, Dict[str, Any]] = {}
        view = self._ctx_views.get(run_id)
        if view is not None:
            for slot, values in (view.get("inputs") or {}).items():
                merged[slot] = dict(values)
        for slot, values in self.repos.contexts.inputs_view(run_id).items():
            merged.setdefault(slot, {}).update(values)
        if extra:
            for slot, values in extra.items():
                merged.setdefault(slot, {}).update(values)

        ns: Dict[str, Any] = {}
        for stage in wf.stages:
            for step in stage.steps:
                if not step.inputs:
                    continue
                slot = input_slot(stage.name, step.name)
                if slot in merged:
                    ns[slot] = merged[slot]
                # expose the shorthand only when the step name is unique, to avoid ambiguity
                if find_step_by_name(wf, step.name) is step and step.name in merged:
                    ns[step.name] = merged[step.name]
        # keep slots not declared in the workflow either (theoretically none), for debugging
        for slot, values in merged.items():
            ns.setdefault(slot, values)
        return ns

    def _own_inputs(self, run_id: str, stage_id: str, stage_name: str,
                    step: Step) -> Dict[str, Any]:
        """Fetch the inputs this step just submitted, as a dict mergeable into `inputs`.

        Provides both the qualified '<stage>/<step>' key and the shorthand (when the step name
        is unique), consistent with the exposure rules of `_inputs_ns`.
        """
        # Read from the context table, not from memory: after a restart or on another instance
        # the in-process map is empty, and this is the read that decides what the step runs with.
        values = self.repos.contexts.inputs_by_step(run_id, stage_name, step.name)
        wf = self._run_workflows.get(run_id)
        out: Dict[str, Any] = {input_slot(stage_name, step.name): dict(values)}
        if wf is not None and find_step_by_name(wf, step.name) is step:
            out[step.name] = dict(values)
        return out

    def _record_context(self, run_id: str, stage: str, step_name: str, status: str,
                        entries: Dict[str, Any], ctx_view: Dict[str, Any]) -> None:
        """Persist a step's context entries and update the in-memory view in place.

        Only called on the main thread (in _run_steps), to avoid concurrent DB writes.
        """
        if not entries:
            return
        seq0 = self._next_seq(run_id, len(entries))
        self.repos.contexts.upsert_many(run_id, "step", stage, step_name, status,
                                        seq0, entries)
        state = entries.get(step_name)
        if state is not None:
            ctx_view["steps"][step_name] = state
            ctx_view["stages"].setdefault(stage, {})[step_name] = state
        # warn when a same-named key is overwritten, so users do not assume they got the
        # previous stage's value
        for key in entries:
            if key == step_name:
                continue
            prev = ctx_view["steps"].get(key)
            # `steps` holds two shapes: the step's state object (key == step name) and the flat
            # value of a register / set_fact / outputs key. Only the former can name its origin;
            # calling `.get` on a string is what used to kill the layer task.
            if isinstance(prev, dict) and prev.get("step") not in (None, step_name):
                self._log(
                    run_id, "warn",
                    f"context key `{key}` overwritten by stage[{stage}] step[{step_name}]"
                    f" (previous value came from step[{prev.get('step')}])",
                    stage=stage, step=step_name,
                )

    # ------------------------------------------------------------ credentials

    def _wf_credential_names(self, wf: Workflow) -> List[str]:
        names: List[str] = list(wf.credentials or [])
        for stage in wf.stages:
            names += list(stage.credentials or [])
            for step in stage.steps:
                names += list(step.credentials or [])
        out: List[str] = []
        for n in names:
            if n and n not in out:
                out.append(n)
        return out

    def _wf_user_credential_names(self, wf: Workflow) -> List[str]:
        names: List[str] = list(wf.user_credentials or [])
        for stage in wf.stages:
            names += list(stage.user_credentials or [])
            for step in stage.steps:
                names += list(step.user_credentials or [])
        out: List[str] = []
        for n in names:
            if n and n not in out:
                out.append(n)
        return out

    def _resolve_tools(self, wf: Workflow, variables: Dict[str, Any],
                       run_user: Optional[str] = None) -> Tuple[Dict[str, str], str]:
        """Render and check the workflow's `tools:` block; returns (paths, error).

        Runs before the first step on purpose. A declared tool is a promise about this host,
        and a run that discovers "npm is not installed" in stage four has already spent the
        build time of stages one through three -- while the log line that would explain it is
        a `command not found` from inside a shell script.

        The permission check uses the *step* user (`check_executable`), not root: the service
        is usually root, and root can execute a file a demoted step cannot.
        """
        declared = getattr(wf, "tools", None) or {}
        if not declared:
            return {}, ""
        paths: Dict[str, str] = {}
        problems: List[str] = []
        for name, raw in declared.items():
            try:
                value = str(templating.render_value(raw, variables)).strip()
            except Exception as exc:
                problems.append(f"tools.{name}: cannot render {raw!r}: {exc}")
                continue
            shape = toolchain.check_path_shape(value, what=f"tools.{name}")
            if shape:
                problems.append(shape)
                continue
            why = toolchain.check_executable(
                value, run_user if run_user is not None else (self._run_user or ""))
            if why:
                problems.append(f"tools.{name} = {value} {why}")
                continue
            paths[name] = value
        if problems:
            return {}, ("tool preflight failed: " + "; ".join(problems)
                        + ". Install the tool on this runner, or correct the path in the "
                          "workflow's `tools:` block.")
        return paths, ""

    def _preflight_credentials(self, run_id: str, wf: Workflow) -> str:
        """Return the error description (empty means passed). Failure must come before the
        first step, to avoid wasted work.

        A personal credential is checked against the run's initiator, so the check needs the
        identity triple. `token` / CLI runs carry no `actor_id`: they are refused rather than
        falling back to somebody's token, because "an operational token inherits every
        personal credential" is one leaked string away from a full compromise.
        """
        names = self._wf_credential_names(wf)
        user_names = self._wf_user_credential_names(wf)
        if not names and not user_names:
            return ""
        actor, actor_id, _source = self._run_actor(run_id)
        label = self._user_label(actor, actor_id)
        try:
            self.creds.verify(names, application_id=self._run_application(run_id),
                              user_names=user_names, user_id=actor_id,
                              user_label=label)
        except Exception as exc:
            return str(exc)
        shown = list(names)
        if user_names:
            shown += [f"{n} ← user:{label or actor_id}" for n in user_names]
        self._log(run_id, "info",
                        f"credential preflight passed: {', '.join(shown)}")
        return ""

    def _run_application(self, run_id: str,
                         run: Optional[Dict[str, Any]] = None) -> str:
        """Read application_id back from the run record (the async thread has no request
        context, so only the persisted value is available)."""
        if run is not None:
            return run.get("application_id") or "default"
        try:
            row = self.repos.runs.get(run_id)
            return (row or {}).get("application_id") or "default"
        except Exception:
            return "default"

    def _user_label(self, actor: str, actor_id: str) -> str:
        """A human name for error messages: a schedule's `actor` is `schedule:<name>`, so the
        owner's username is looked up from the id instead of printing the label."""
        if actor_id and (not actor or actor.startswith("schedule:")):
            try:
                user = self.repos.users.get(actor_id) or {}
                if user.get("username"):
                    return str(user["username"])
            except Exception:      # pragma: no cover - reporting must not fail preflight
                pass
        return actor

    def _run_actor(self, run_id: str,
                   run: Optional[Dict[str, Any]] = None) -> Tuple[str, str, str]:
        """Read the initiator triple (actor, actor_id, actor_source) back from the run record.

        Empty strings when unavailable: tests hitting the engine directly, and callers passing
        no identity (internal entry points other than the CLI) all fall into this case. Empty
        strings let `{{ user }}` render empty instead of raising an undefined error.
        """
        if run is None:
            try:
                run = self.repos.runs.get(run_id) or {}
            except Exception:
                return "", "", ""
        return (run.get("actor") or "", run.get("actor_id") or "",
                run.get("actor_source") or "")

    def _bind_credentials(self, run_id: str, names: List[str],
                          user_names: Optional[List[str]] = None
                          ) -> Optional["Resolved"]:
        """Resolve credentials and register plaintexts with redact. None when nothing is bound
        (zero-cost path)."""
        names = [n for n in names or [] if n]
        user_names = [n for n in user_names or [] if n]
        if not names and not user_names:
            return None
        out: List[str] = []
        for n in names:
            if n not in out:
                out.append(n)
        personal: List[str] = []
        for n in user_names:
            if n not in personal:
                personal.append(n)
        actor, actor_id, _source = self._run_actor(run_id)
        resolved = self.creds.resolve(out, run_id=run_id,
                                      application_id=self._run_application(run_id),
                                      user_names=personal, user_id=actor_id,
                                      user_label=self._user_label(actor, actor_id))
        try:
            cred_identity = self._identity_for_run(run_id)
        except Exception:  # noqa: BLE001 - resolved again (and fails the step) at execution
            cred_identity = self._legacy_identity()
        if resolved.files and cred_identity is not None:
            # Credential files are 0600 and created by the service process (root), while the
            # privilege-dropped step runs as another identity — without chown, the files pointed at by
            # CLEARFLIGHT_CRED_FILE_* cannot be opened at all. Used only by this run, readable only by
            # the run identity (0600 + owner switched to that uid).
            for path in resolved.files.values():
                self._chown(Path(path), cred_identity)
            cred_dir = Path(self.settings.credentials_dir(run_id))
            self._chown(cred_dir, cred_identity)
            if cred_identity.is_app:
                try:
                    os.chmod(cred_dir, 0o700)
                except OSError:
                    pass
        if resolved.warnings:
            for w in resolved.warnings:
                self._log(run_id, "warn", w)
        return resolved

    def _artifact_patterns(self, items: Any,
                           scope: Dict[str, Any]) -> Tuple[List[str], List[str]]:
        """Render artifact declarations into parallel `(patterns, labels)` lists."""
        patterns: List[str] = []
        labels: List[str] = []
        for label, path in artifact_entries(items):
            patterns.append(templating.render_value(path, scope))
            labels.append(label or "")
        return patterns, labels

    def _warn_renamed_ctx(self, run_id: str, where: str, *values: Any) -> None:
        """Warn once per run when a workflow still uses a renamed `ctx.*` name.

        Source-text check, so it fires before the step runs (even when the step is later
        skipped by `when`) and costs nothing at render time. One line per name per run: a
        workflow that says `ctx.env` forty times should not fill the log with forty warnings.
        """
        try:
            found = templating.deprecated_refs(*values)
        except Exception:   # noqa: BLE001 - a warning must never break a step
            return
        seen = self._renamed_warned.setdefault(run_id, set())
        for old in found:
            if old in seen:
                continue
            seen.add(old)
            new = templating.RENAMED_CTX.get(old, "")
            self._log(run_id, "warn",
                            f"`{old}` is deprecated (first seen at {where}); use `{new}` "
                            f"instead. `{old}` still works in 2.16 and will be removed in 3.0.")

    def _fail_on_artifact_rejected(
        self, run_id: str, stage_id: str, step_id: str,
        step: Step, stage: Stage, result: ModuleResult, exc: Exception,
    ) -> StepResult:
        """Turn "this batch of artifacts was rejected" into a failed step with a readable one.

        The step row was already written as success just before collection; it is rewritten
        here, so the UI and the run verdict agree with the log line. Two kinds of rejection
        land here: content carrying a credential, and a destination outside the artifacts
        root. Both mean the declared files were not collected, so the step must not report
        success.
        """
        msg = str(exc)
        self._log(run_id, "error", msg, stage=stage.name, step=step.name)
        self._update_step(run_id, stage_id, step_id, status="failed", finished_at=_now(),
                          message=redact.mask_text(run_id, msg[:500]))
        res = StepResult("failed")
        res.ctx = self._ctx_payload(step, "failed", result, run_id)
        return res

    def _harden_artifacts(self, run_id: str, records: List[Dict[str, Any]]) -> None:
        """Keep collected artifact bytes inside this run's application.

        The collector copies as root with `copy2`, preserving the workspace file's mode -- a
        0644 file under a traversable directory is readable by every other UID. Hand the
        copies to the run identity and make directories/files owner-only; the service still
        reads them as root (API preview, artifact broker, UI export).
        """
        if not records:
            return
        try:
            identity = self._identity_for_run(run_id)
        except Exception:  # noqa: BLE001 - collection already succeeded; do not crash
            return
        if identity is None or not identity.is_app:
            return
        base = Path(self.settings.artifacts_dir(run_id))
        dirs: Set[Path] = set()
        for rec in records:
            rel = str(rec.get("rel_path") or "")
            if not rel:
                continue
            path = base / rel
            try:
                if path.exists():
                    os.chmod(path, 0o600)
                    hostenv.chown(path, user=identity.uid, group=identity.gid)
            except OSError as exc:
                _log.warning("cannot restrict artifact %s: %s", path, exc)
            parent = path.parent
            while parent != base and base in parent.parents:
                dirs.add(parent)
                parent = parent.parent
        for directory in sorted(dirs, key=lambda p: len(p.parts)):
            try:
                os.chmod(directory, 0o700)
                hostenv.chown(directory, user=identity.uid, group=identity.gid)
            except OSError:
                continue

    def _finish_step_artifacts(self, run_id: str, stage_id: str, step_id: str, step: Step,
                               stage: Stage, variables: Dict[str, Any],
                               workspace: Path) -> Dict[str, List[str]]:
        """Collect this step's artifacts and store any report it produced.

        Called at every terminal state of a step, which is the point of the whole arrangement:
        the light exists as soon as the step that produced it finished. Writing it after the
        last step of the stage returned meant an approval gate holding the next step for two
        days also held the report -- and a restart during the wait lost it for good, because
        it only ever lived in a file on one machine.

        A step that declares no artifacts still reaches the stage-level branch below: no row
        of its own can be stale in that case, but the stage-level one may be.
        """
        named: Dict[str, List[str]] = {}
        if step.artifacts:
            patterns, labels = self._artifact_patterns(step.artifacts, variables)
            saved = artifacts_mod.collect(
                run_id, stage_id, step_id, patterns, str(workspace), prefix=step_id,
                repos=self.repos, settings=self.settings,
                capture={reports_mod.FILENAME: reports_mod.MAX_FILE_BYTES}, labels=labels,
            )
            self._harden_artifacts(run_id, saved)
            for rec in saved:
                events.emit(run_id, "artifact", artifact=rec)
                if rec.get("label"):
                    named.setdefault(rec["label"], []).append(rec.get("name") or "")
            reports_mod.ingest(run_id, stage_id, step_id, saved, self.repos)

        # A stage-level declaration says "the stage as a whole thinks this", so it lives on
        # the `step_id=''` row and is refreshed from whatever the workspace holds right now.
        # `capture_files` reads without collecting: collecting the stage's artifacts per step
        # would copy the same files again and insert a second `artifacts` row for each.
        if stage.artifacts:
            patterns = [templating.render_value(p, variables)
                        for _, p in artifact_entries(stage.artifacts)]
            caps = artifacts_mod.capture_files(
                patterns, workspace, {reports_mod.FILENAME: reports_mod.MAX_FILE_BYTES},
                run_id=run_id)
            reports_mod.ingest_captured(run_id, stage_id, "",
                                        caps.get(reports_mod.FILENAME), self.repos)
        return named

    def _on_line(self, run_id: str, stage: str, step: str, stream: str, line: str) -> None:
        level = "error" if stream == "stderr" else "info"
        rec = self._log(run_id, level, line, stage=stage, step=step, stream=stream)
        events.emit(run_id, "log", log=rec)

    # ------------------------------------------------------------ backend choice

    def _forced_backend(self, run_id: str) -> str:
        """Backend pinned on the run row when it cannot be served by the instance default.

        Only "local" needs overriding: "ansible" still falls back to local when ansible is
        unavailable, so letting the instance logic run keeps that behaviour.
        """
        if not run_id:
            return ""
        try:
            row = self.repos.runs.get(run_id) or {}
        except Exception:
            return ""
        return "local" if (row.get("backend") or "") == "local" else ""

    def _pick_backend(self, step: Step, args: Dict[str, Any], run_id: str = "") -> str:
        forced = self._forced_backend(run_id)
        if forced:
            return forced
        if step.playbook:
            return self._effective_backend()
        name = str(step.module or "").split(".")[-1]
        # custom modules first: if the user placed a file with that name, follow it
        # (otherwise modules/debug.py would be silently swallowed by LOCAL_FIRST)
        if modules.is_custom(name):
            return self._effective_backend()
        if name in LOCAL_FIRST:
            return "local"
        if any(isinstance(v, (dict, list)) for v in (args or {}).values()):
            # Complex nested arguments go to the built-in executor, avoiding ad-hoc `-a k=v`
            # serialization ambiguity. Custom modules pass arguments as JSON and have no such
            # ambiguity, but can_execute has already excluded what local does not understand,
            # so leave this as is.
            return "local"
        return self._effective_backend()

    def _resolve_playbook(self, step: Step, workspace: Path, wf_dir: Optional[str]) -> Optional[str]:
        """Playbook path: relative to the workspace first, then to the workflow file's directory.

        An absolute path must fall inside the allowlist (so workflow YAML cannot point at
        arbitrary files).
        """
        if not step.playbook:
            return None
        p = Path(str(templating.render_value(step.playbook, {}))).expanduser()
        if p.is_absolute():
            return str(self._paths.within(p, must_exist=True, label="playbook file"))
        cand = workspace / p
        if cand.exists():
            return str(cand)
        if wf_dir:
            cand2 = Path(wf_dir) / p
            if cand2.exists():
                return str(cand2)
        return str(cand)

    def _check_module_paths(self, module: str, args: Dict[str, Any],
                            workspace: str) -> Optional[str]:
        """Validate the path arguments of declarative file modules, preventing absolute
        paths / .. escaping the allowlist.

        Returns an error message (on violation) or None (passed). Covers both the ansible and
        local backends.
        """
        name = str(module or "").split(".")[-1]
        keys = _PATH_KEYS_BY_MODULE.get(name)
        if not keys:
            return None
        ws = Path(workspace).resolve()
        allowed = [ws, *self._paths.roots()]
        for key in keys:
            raw = args.get(key)
            if raw is None or raw == "":
                continue
            vals = raw if isinstance(raw, (list, tuple)) else [raw]
            for v in vals:
                p = Path(str(v)).expanduser()
                target = (p if p.is_absolute() else ws / p).resolve()
                if any(target == r or r in target.parents for r in allowed):
                    continue
                return f"Path traversal in {key} of module {name} (not allowed): {target}"
        return None

    def _check_forbidden_command(self, module: str, args: Dict[str, Any]) -> Optional[str]:
        """Forbid privilege-escalation commands (sudo/su/doas): a step may not escalate to root.

        Best-effort interception: only the first word of the command is recognized; under shell
        semantics no 100% prevention is possible (e.g. `sh -c 'sudo ...'`). The real hard
        guarantee is "no sudoers entry" — even if the check is bypassed, sudo fails for lack of
        permission.
        """
        name = str(module or "").split(".")[-1]
        if name not in ("command", "shell", "raw", "script"):
            return None
        cmd = args.get("cmd") if isinstance(args, dict) else None
        if cmd is None and isinstance(args, dict):
            cmd = args.get("_raw_params")
        if not cmd:
            return None
        if isinstance(cmd, list):
            first = str(cmd[0]).rsplit("/", 1)[-1] if cmd else ""
        else:
            text = str(cmd).strip()
            first = text.split()[0].strip("\"'") if text else ""
            first = first.rsplit("/", 1)[-1]
        if first in _FORBIDDEN_LEADING:
            return f"Privilege escalation not allowed: {first} (steps may not escalate to root)"
        return None

    def _invoke(self, step: Step, args: Dict[str, Any], ctx: ExecContext,
                playbook_path: Optional[str] = None) -> ModuleResult:
        backend = self._pick_backend(step, args, ctx.run_id)
        if step.playbook:
            path = playbook_path or step.playbook
            mod = backend_ansible if backend == "ansible" else backend_local
            result = mod.run_playbook(path, ctx)
            result.backend = backend
            if getattr(result, "data", {}).get("_no_result") and backend == "ansible":
                result = backend_local.run_playbook(path, ctx)
            return result

        # path allowlist check (declarative file modules), covering ansible and local backends
        if step.module:
            err = self._check_module_paths(step.module, args, ctx.workspace)
            if err:
                return ModuleResult(failed=True, rc=1, backend=backend, msg=err)
            # forbid privilege-escalation commands (sudo/su/doas)
            err = self._check_forbidden_command(step.module, args)
            if err:
                return ModuleResult(failed=True, rc=1, backend=backend, msg=err)

        if backend == "ansible":
            result = backend_ansible.execute(step.module, args, ctx)
            # Fallback: retry once with the built-in executor when no structured result is
            # available. But when the built-in executor does not know the module at all, the
            # fallback would only mask the real error (module missing / interpreter not found)
            # as "module not supported", so check first.
            degradable = (result.data.get("_no_result")
                          or (result.failed and result.rc in (124, 127)))
            if degradable and not backend_local.can_execute(str(step.module or "")):
                self._log(
                    ctx.run_id, "warn",
                    "The built-in executor does not support this module either, keeping the "
                    "original ansible error (no fallback)",
                    stage=ctx.stage, step=ctx.step,
                )
                return result
            if degradable:
                self._log(
                    ctx.run_id, "warn",
                    f"ansible backend returned no valid result, falling back to the built-in "
                    f"executor: {result.msg}",
                    stage=ctx.stage, step=ctx.step,
                )
                incr("backend_fallback", module=str(step.module or ""))
                fallback = backend_local.execute(step.module, args, ctx)
                fallback.msg = (fallback.msg + " (fallback:local)").strip()
                return fallback
            return result
        return backend_local.execute(step.module, args, ctx)

    # ------------------------------------------------------------ events

    def _emit_stage(self, run_id: str, stage_id: str) -> None:
        row = self.repos.stages.get(stage_id)
        if row:
            row["steps"] = self.repos.steps.list_by_stage(stage_id)
            events.emit(run_id, "stage", stage=row)

    def _emit_step(self, run_id: str, stage_id: str, step_id: str,
                   row: Optional[Dict[str, Any]] = None) -> None:
        """Broadcast this step's row.

        `row` is what `steps.update` just returned: passing it avoids the SELECT that used
        to follow every status change.
        """
        if row is None:
            row = self.repos.steps.get(step_id)
        if row:
            events.emit(run_id, "step", step=row, stage_id=stage_id)

    def _update_step(self, run_id: str, stage_id: str, step_id: str,
                     **fields: Any) -> Optional[Dict[str, Any]]:
        """Write the step and broadcast it in one call (`UPDATE ... RETURNING` has the row)."""
        fields = {k: (strip_nul(v) if isinstance(v, str) else v) for k, v in fields.items()}
        row = self.repos.steps.update(step_id, **fields)
        if row:
            events.emit(run_id, "step", step=row, stage_id=stage_id)
        return row


def _dump(value: Any, run_id: str = "") -> str:
    """Serialize and mask (for persistence).

    Execution works on real values; only here (and in the stdout/stderr columns) are values
    replaced, so a step itself always sees plaintext while the DB and the UI never do.
    """
    import json

    try:
        return json.dumps(strip_nul_deep(redact.mask_value_in(value, run_id)),
                          ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "{}"


def _mask(text: Any, run_id: str, keep: int = 8000) -> str:
    """stdout/stderr persistence: truncate the tail + strip NUL + mask."""
    if not text:
        return ""
    return strip_nul(redact.mask_text(run_id, str(text)[-keep:]))


def _ctx_snapshot(ctx_view: Dict[str, Any]) -> Dict[str, Any]:
    """ctx snapshot for parallel steps: a two-level shallow copy, values are never mutated.

    Keeps the existing "parallel steps are isolated from each other" semantics — the
    variables they get are snapshots too.
    """
    # Listed explicitly instead of copied wholesale: a key added to `tree()` must be a
    # deliberate decision here too (2.16 lost `run` for a whole test run because this was
    # a hand-written literal).
    snapshot: Dict[str, Any] = {}
    for key in ("vars", "run", "env", "steps", "stages", "artifacts", "inputs"):
        value = ctx_view.get(key) or {}
        if key in ("stages", "artifacts", "inputs"):
            snapshot[key] = {k: dict(v) if isinstance(v, dict) else v
                             for k, v in value.items()}
        else:
            snapshot[key] = dict(value)
    return snapshot


def results_context(results: Dict[str, str]) -> Dict[str, Any]:
    """Expose stage results to templates: stages.build.status / build_status etc."""
    ctx: Dict[str, Any] = {"stages": {k: {"status": v} for k, v in results.items()}}
    for k, v in results.items():
        ctx[f"{k}_status"] = v
    ctx["always"] = lambda: True
    ctx["failed"] = lambda: any(v == "failed" for v in results.values())
    ctx["success"] = lambda: not any(v == "failed" for v in results.values())
    return ctx


_ENGINE: Optional[Engine] = None
_ENGINE_LOCK = threading.Lock()


def get_engine() -> Engine:
    global _ENGINE
    if _ENGINE is None:
        with _ENGINE_LOCK:
            if _ENGINE is None:
                _ENGINE = Engine()
    return _ENGINE


def reset_engine() -> None:
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            _ENGINE.shutdown(wait=False)
        _ENGINE = None
