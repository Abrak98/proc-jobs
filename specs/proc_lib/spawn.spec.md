# spawn — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
Start a detached job for the engine (`specs/proc_lib/core.spec.md`): the bash wrapper that records the exit code and cost, the spawn itself, the schedule sidecars and next-run bookkeeping, and the masking of secret `--env` values. Shared by `start` (now) and the launcher (at the scheduled time).

## Rationale / Key decisions
- **The wrapper, not a parent, reports the exit code**: `proc` never stays the job's parent, so the wrapper writes `$?`, `times`, `/proc/<pid>/io` and peak RSS to the `.rc` sidecar (`core.spec.md`).
- **Replaceable names are read through `core`**: `gnu_time`, `SCOPE_OK` and the clock, so a replacement set on `proc_lib.core` reaches the spawn.
- **Secrets never reach the registry**: values of keys that look like secrets are stored masked; the job gets the real value through its environment.
- **`timeout` exit 124 is what labels a job `timeout`.** The wrapper records the inner command's status, and coreutils `timeout` exits 124 when its deadline fires, so `reconcile` tells a timed-out job from one that exited 124 by itself only through the recorded `timeout` setting.
- **The log file is opened in the parent and handed to the child.** `spawn_job` closes its own copy explicitly once `Popen` has returned: a `with` block cannot span the handoff, and a descriptor left open would keep the log open for the life of the caller.
- **The starttime is captured with a short retry.** A job that lives more than a few milliseconds always yields one; the retry hardens the PID-reuse guard against a transient `/proc` race at launch. A job that exits faster is finalised from its `.rc`.
- **The launcher selects the bus, not the saved job environment.** The scope probe and
  `systemd-run` receive only the launcher's user bus variables. A bootstrap in the scope reads
  the saved environment and wrapper arguments from an anonymous file on stdin, restores
  `/dev/null` on stdin and execs the wrapper. This neither exposes the saved environment in
  scope arguments nor lets systemd expand the wrapper's shell syntax.

- **A launch owns one anonymous guard.** `spawn_job` passes a unique memfd into
  the wrapper and records the FD, device, inode, launch ID, boot ID and PID namespace.
  In a scope the guard stays separate from the stdin payload: it passes through both execs
  and is inherited by descendants unless they close the FD. The launcher closes its copies
  of the guard and payload after the spawn attempt, including on failure. The guard carries
  no data and creates no sidecar.

## Rejected alternatives
- **`exec`-ing the job from the wrapper.** Rejected: the `.rc` line must run after the job.

## Acceptance criteria
- GIVEN `--timeout` WHEN the job is spawned THEN it is wrapped in coreutils `timeout` (`test_lifecycle.py`).
- GIVEN a secret-looking `--env` key WHEN recorded THEN the value is masked (`test_agent_surface.py`).
- GIVEN a scheduled job WHEN the launcher starts it THEN its saved environment is used and the sidecar removed (`test_scheduled.py`).
- GIVEN a working scope transport WHEN two jobs are due THEN each runs with its own saved
  values and absences, regardless of the bus settings required by the launcher
  (`test_scheduled.py`).
- GIVEN a scoped launch WHEN the wrapper runs the command THEN the command inherits the
  recorded guard, not the stdin payload, and the launcher retains neither descriptor
  (`test_scheduled.py`).

## State
`$PROC_HOME/<job>.schedenv` (0600), the `.rc` and `.rss` sidecars it makes the wrapper write.

## Methods
- `wrapper_script(quoted, rcp, time_bin, rssp)`, `gnu_time()`, `scope_prefix(name)`, `spawn_job(...)` — the process start.
- `write_schedenv`, `read_schedenv`, `drop_schedenv`, `run_spec`, `set_next_run` — schedule data (`run_spec` also carries `need_mb` and `start_anyway` when given). `write_schedenv` writes through `registry.write_durably` with mode 0600; `read_schedenv`'s `LaunchError` names the sidecar path.
- `parse_env`, `masked_env`, `is_secret_key`, `owner_from_env` — the environment of a start.
  `is_secret_key` is exported because `proc_lib.worker` (`specs/proc_lib/worker.spec.md`) applies
  the same secret-key rule when it refuses a secret value in a worker's argv.
- `LaunchError` — an operator-facing spawn failure.

## Invariants
- `spawn_job` returns at once after the fork; it never waits for the job.
- The scope helper and bootstrap exec in place, preserving the recorded PID, kernel starttime
  and session. Only the job wrapper writes completion evidence; if the scope helper fails
  after spawning, the job has no successful exit code and is not retried.
- `.schedenv` is written durably (temp → flush → fsync → replace → folder fsync) and stays mode 0600.
- Standard library only; `subprocess`, `shutil` and `heavy_job_lock` are imported where used.

## Formulas
n/a

## I/O contracts
Those of `specs/proc_lib/core.spec.md`; nothing is added or changed by the split.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| LaunchError | class | |

## Dependencies
- `proc_lib.registry` (`specs/proc_lib/registry.spec.md`) — paths and constants; `proc_lib.procfs` (`specs/proc_lib/procfs.spec.md`) — `capture_starttime`; `proc_lib.heavy_job_lock` (`specs/proc_lib/heavy_job_lock.spec.md`) — claim for `--heavy`; `proc_lib.corelink` — the replaceable names.

## Test cases
- GIVEN a job THEN `.rc` holds its exit code and cost (`test_peak_rss.py`, `test_lifecycle.py`).
- GIVEN no systemd scope THEN the job starts unscoped (`test_scheduled.py`).
- GIVEN an available scope probe but a failed scope start THEN the job does not run, gets no
  successful exit code and is not tried again (`test_scheduled.py`).
- GIVEN a scheduled environment WHEN written THEN it fsyncs before and after the replace, reads back whole and is mode 0600 (`test_registry.py`).
