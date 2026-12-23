# spec: specs/proc_lib/core.spec.md
"""proc engine — the process-wide settings the engine modules read at call time.

State lives under ``$PROC_HOME`` (default ``~/.local/state/proc``). The base dir is
read once at import; tests isolate it by setting ``PROC_HOME`` before import or
by monkeypatching :data:`BASE`. Every path helper reads :data:`BASE` at call
time, so a monkeypatch takes effect immediately.

stdlib-only by design: a process supervisor must not depend on anything that
could itself break the very runs it manages. Modules only some commands need
(subprocess, shutil, launcher, claude_hook, hook_judge, heavy_job_lock) are imported inside the
functions that use them: the minute-by-minute `launch-due` pass reads their bytecode
only when it actually starts a job.

The engine is split by responsibility; each piece owns its names and lists them in its own
``__all__``:

  boot_history  proof from the local journal that a boot ended before this one
  procfs     /proc reading, the PID-reuse guard, session scan and signaling
  registry   records, history, live index, registry lock, reconcile
  render     status/list text and JSON, durations, the error line
  spawn      wrapper script, start of a detached job, schedule sidecars, env masking
  commands   the ``cmd_*`` subcommand implementations
  worker     model-worker jobs: start checks, stream counters, live view

This module holds what a caller may replace: ``BASE``, ``now``, ``SCOPE_OK``,
``KILL_GRACE_SECONDS``, ``KILL_DRAIN_POLLS``, and the functions ``with_lock``, ``index_set``,
``signal_session``, ``session_scan``, ``earlier_boot_last_entry`` and ``gnu_time`` (imported from
their owners). The
pieces read them through this module at call time (:mod:`proc_lib.corelink`), so a
monkeypatch here takes effect in all of them.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from proc_lib.boot_history import earlier_boot_last_entry as earlier_boot_last_entry
from proc_lib.procfs import session_scan as session_scan
from proc_lib.procfs import signal_session as signal_session
from proc_lib.registry import index_set as index_set
from proc_lib.registry import with_lock as with_lock
from proc_lib.spawn import gnu_time as gnu_time

__all__ = [
    "BASE",
    "KILL_DRAIN_POLLS",
    "KILL_GRACE_SECONDS",
    "SCOPE_OK",
    "now",
]

KILL_GRACE_SECONDS = 10.0
KILL_DRAIN_POLLS = 50
SCOPE_OK: bool | None = None


def _default_base() -> Path:
    return Path(os.environ.get("PROC_HOME") or os.path.expanduser("~/.local/state/proc"))


BASE = _default_base()


def now() -> float:
    return time.time()
