# procfs — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
Read `/proc` and signal processes safely: the PID-reuse guard (`is_alive`), the session scan, and the only code that sends a signal. Part of the engine whose contract is `specs/proc_lib/core.spec.md`; split out of `core` so the safety-critical signaling code is one small module.

## Rationale / Key decisions
- **Identity is `/proc` starttime, checked again right before every signal.** `is_alive` fails closed when no starttime was captured; `signal_member` pins the process with a pidfd where the kernel has one, re-reads starttime and session and signals through the pidfd, else through a verified `os.kill`. Unchanged from the engine's contract (`core.spec.md`, Invariants).
- **Session, not process group.** `timeout` moves the real command into its own group, so the session id (inherited by every descendant, not changed by reparenting) is what finds the whole job.
- **Replaceable names are read through `core`.** `session_scan` is called as `core.session_scan` so a replacement set on `proc_lib.core` reaches `session_members` and `signal_session`.
- **A zombie or dead process is not alive.** A process in state `Z` or `X` still has a `/proc` entry and answers `kill(pid, 0)`, so an exited job whose parent has not reaped it (`proc` running in-process, or the brief window before init reaps the wrapper) would read as running forever; the scan and `is_alive` skip those states.
- **A pid whose starttime was never captured is not ours.** `is_alive` returns False for it: the only job without a captured starttime is one that exited within milliseconds of launch, which is terminal, so the answer is also correct for liveness.

## Rejected alternatives
- **Signaling by a bare pid or a `--pid` flag.** Rejected: `proc` signals only what it launched (`CLAUDE.md`, hard invariant 1).

## Acceptance criteria
- GIVEN a reused, mismatched or zombie pid WHEN `is_alive` or `signal_session` runs THEN nothing is signaled (`test_safety.py`, `test_kill.py`).
- GIVEN a session member that exited and whose pid was reused after the scan WHEN `signal_session` runs THEN it is left alone (`test_kill.py`).

## State
None; reads `/proc/<pid>/stat` only.

## Methods
- `_read_stat(pid)`, `read_starttime(pid)`, `capture_starttime(pid)`, `is_alive(pid, starttime) -> bool` — liveness with the PID-reuse guard.
- `read_member(pid)`, `session_scan(sid)`, `session_members(sid)`, `session_alive(sid)` — the live members of a session.
- `signal_member(pid, starttime, sid, sig) -> bool`, `signal_session(sid, sig) -> int` — the verified signal; the count of processes signaled.

## Invariants
- Never signals a process that is not a recorded, re-verified member of the session asked for.
- Standard library only; imports nothing from the package at load time.

## Formulas
n/a

## I/O contracts
Those of `specs/proc_lib/core.spec.md`; nothing is added or changed by the split.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| is_alive | function | |
| signal_session | function | |

## Dependencies
- Python standard library; `proc_lib.corelink` for the replaceable `session_scan`.

## Test cases
- GIVEN a pid whose starttime differs from the stored one THEN `is_alive` is false (`test_safety.py`).
- GIVEN a zombie THEN it is not alive and not signaled (`test_safety.py`).
- GIVEN a member whose starttime changes after the scan THEN no signal is sent (`test_kill.py`).
