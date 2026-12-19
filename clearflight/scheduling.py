"""Run scheduler: the one thread that decides what to advance, and nothing else.

## What it replaces

Before 2.14.0 a run *was* a thread: `submit()` handed a function to a pool and that function
walked the whole workflow, so "where this run is" lived in a stack frame. Everything that went
wrong followed from that:

* an approval gate parked that thread for as long as the approver took -- eight of them and
  `max_active_runs` was exhausted by people, not by work;
* `kill -9` lost the position, leaving the run `running` forever with no way to resume;
* a second instance could not help, because it could not see the first one's progress.

## What it is now

The position is a row: `runs.phase`, `stage_runs.status`, `step_runs.status`, plus the variable
table in `run_contexts`. `Engine._advance()` reads those rows, makes one decision, dispatches at
most one layer and returns. This class just calls it, for every run that still has work.

Three responsibilities, in the order they run on each tick:

1. **Expire gates** -- a parked step past its `gate_deadline` records the timeout and keeps
   waiting (the deadline is cleared so the scan stops matching it). Detecting it is a scan,
   not a polling thread per gate.
2. **Recover orphans** (every ~30s) -- runs whose owner is gone go back to runnable. This is
   what makes a crash survivable instead of terminal.
3. **Dispatch** -- claim the lease, then advance. A run somebody else owns is skipped, not
   waited on.

## The lease

`runs.owner` + `runs.lease_until`. Acquiring is a conditional UPDATE; the winner is the one
whose UPDATE changed a row. Renewed while we work, released when we stop. An expired lease means
"that process is gone" -- which is exactly the condition for taking over.

The remaining multi-instance boundary is not the database any more -- it is the filesystem.
`runs/` and `workspaces/` are still local paths, so two instances can share the *state* but not
the artifacts: a run claimed by instance B will not find instance A's run directory. Until those
move to object storage (or a shared mount), "two instances" means "two instances on one host"
or "resubmit rather than resume across hosts".
"""
from __future__ import annotations

import threading
from typing import Any, Dict

from .core.logging import get_logger
from .engine import LEASE_TTL, owner_alive

_log = get_logger("clearflight.scheduling")

#: How often the loop wakes up on its own (seconds). `wake()` cuts this short, so the number is
#: "worst case latency when a signal is missed", not the normal reaction time.
TICK_SECONDS = 1.0
#: Lease lifetime -- `engine.LEASE_TTL`, not a second copy of it: the fallback driver claims the
#: same lease, and two constants would eventually disagree.
#: Renew every N ticks (~10s with the defaults): three renewals fit in one TTL, so a transient
#: stall does not cost the lease.
RENEW_EVERY = 10
#: How often to look for abandoned runs. Full scan of the active set, so not every tick.
RECOVER_EVERY = 30
#: How often to drop long-idle rate-limit buckets (in ticks, ~1s each). Cheap enough to run
#: once a minute, frequent enough that the buckets cannot pile up unbounded.
SWEEP_EVERY = 60


class RunScheduler:
    def __init__(self, engine: Any, tick_seconds: float = TICK_SECONDS,
                 lease_ttl: int = LEASE_TTL) -> None:
        self.engine = engine
        self.tick_seconds = max(0.05, float(tick_seconds))
        self.lease_ttl = max(5, int(lease_ttl))
        self._wakeup = threading.Event()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._ticks = 0
        self._stats: Dict[str, int] = {"ticks": 0, "dispatched": 0, "expired": 0,
                                       "recovered": 0, "errors": 0}

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping.clear()
        self._thread = threading.Thread(target=self._loop, name="clearflight-scheduler",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping.set()
        self._wakeup.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def wake(self, run_id: str = "") -> None:
        """There may be work now. Called from API threads, layer tasks and `cancel()`."""
        self._wakeup.set()

    @property
    def stats(self) -> Dict[str, int]:
        return dict(self._stats)

    # ------------------------------------------------------------ loop

    def _loop(self) -> None:
        # A restart must not sit idle until the TTL of its own previous life expires: the pid
        # check can prove immediately that those runs have no owner any more.
        self.recover()
        while not self._stopping.is_set():
            try:
                self.tick()
            except Exception as exc:      # noqa: BLE001 - the loop must outlive any one run
                self._stats["errors"] += 1
                _log.exception("scheduler tick failed: %s", exc)
            self._wakeup.wait(self.tick_seconds)
            self._wakeup.clear()

    def tick(self) -> None:
        """One round: expire, occasionally recover, dispatch."""
        self._ticks += 1
        self._stats["ticks"] = self._ticks
        if self._ticks % RECOVER_EVERY == 0:
            self.recover()
        if self._ticks % SWEEP_EVERY == 0:
            self._sweep_rate_limiters()
        self._expire_gates()
        self._dispatch()

    def _sweep_rate_limiters(self) -> None:
        # Imported lazily: `api.deps` pulls in the FastAPI dependency graph, which is not
        # needed by the scheduler itself and would otherwise couple the two modules at import
        # time (and risk a cycle through the services).
        try:
            from .api.deps import sweep_rate_limiters
        except Exception as exc:   # noqa: BLE001 - housekeeping must never kill the tick
            _log.warning("rate-limit sweep unavailable: %s", exc)
            return
        try:
            dropped = sweep_rate_limiters()
        except Exception as exc:   # noqa: BLE001
            _log.warning("rate-limit sweep failed: %s", exc)
            return
        if dropped:
            _log.debug("rate-limit sweep dropped %s idle bucket(s)", dropped)

    # ------------------------------------------------------------ expiry

    def _expire_gates(self) -> None:
        timeout = getattr(self.engine.settings, "manual_gate_timeout", 0) or 0
        try:
            rows = self.engine.repos.steps.expired_gates()
        except Exception as exc:          # noqa: BLE001
            _log.warning("cannot scan expired gates: %s", exc)
            return
        for row in rows:
            message = (f"Approval gate timed out after {int(timeout)}s without a response"
                       if timeout else "Approval gate expired without a response")
            if not self.engine.repos.steps.unpark_expired(row["id"], message):
                continue                  # answered between the scan and the update
            self._stats["expired"] += 1
            run_id = row["run_id"]
            try:
                from . import events, logstore

                logstore.append(run_id, "error", f"[step:{row['name']}] {message}",
                                stage="", step=row["name"],
                                _repos=self.engine.repos, _settings=self.engine.settings)
                events.emit(run_id, "step", stage="", step=row["name"])
            except Exception:             # noqa: BLE001 - notification is best effort
                pass
            self.wake(run_id)

    # ------------------------------------------------------------ recovery

    def recover(self) -> Dict[str, int]:
        """Return abandoned runs to the schedulable set.

        `owner_alive` answers "is that process still there" for this host. For another host we
        assume yes and wait for the lease to lapse -- being wrong in that direction costs time,
        being wrong in the other costs a duplicated execution.
        """
        try:
            result = self.engine.repos.runs.recover_orphans(
                lambda owner: not owner_alive(owner))
        except Exception as exc:          # noqa: BLE001
            _log.warning("recovery scan failed: %s", exc)
            return {"runs": 0, "steps": 0}
        if result.get("runs"):
            self._stats["recovered"] += int(result["runs"])
            _log.warning("Recovered %s interrupted run(s), %s step(s) reset to pending",
                         result["runs"], result.get("steps", 0))
            self.wake()
        return result

    # ------------------------------------------------------------ dispatch

    def _dispatch(self) -> None:
        owner = self.engine.owner
        renew_now = self._ticks % RENEW_EVERY == 0
        try:
            runs = self.engine.repos.runs.list_schedulable()
        except Exception as exc:          # noqa: BLE001
            _log.warning("cannot list schedulable runs: %s", exc)
            return
        for run in runs:
            if self._stopping.is_set():
                return
            run_id = run["id"]
            if run.get("owner") == owner:
                # Already ours: only extend, and only every few ticks. Zero rows updated means
                # the lease was taken from us (paused machine, clock jump) -- stop touching it.
                if renew_now and not self.engine.repos.runs.renew(run_id, owner, self.lease_ttl):
                    _log.warning("lost the lease on run %s, leaving it alone", run_id)
                    continue
            else:
                if not self.engine.repos.runs.claim(run_id, owner, self.lease_ttl,
                                                    can_steal=lambda o: not owner_alive(o)):
                    continue              # another instance is driving it
            try:
                state = self.engine._advance(run_id)
            except Exception as exc:      # noqa: BLE001 - one bad run must not stop the loop
                self._stats["errors"] += 1
                _log.exception("advance failed for run %s: %s", run_id, exc)
                continue
            if state == "busy":
                self._stats["dispatched"] += 1
