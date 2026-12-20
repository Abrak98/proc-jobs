# procfs — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
Read `/proc` and signal processes safely: the PID-reuse guard (`is_alive`), the session scan, and the only code that sends a signal. Part of the engine whose contract is `specs/proc_lib/core.spec.md`; split out of `core` so the safety-critical signaling code is one small module.

## Rationale / Key decisions
- **A SID is a number, not an identity.** Match the record's boot ID and PID namespace
  before inspecting any PID. The procfs mount must also describe the caller's namespace
  (one PID in `NSpid`), or a pidfd would address a different process table.
- **A launch guard binds witnesses to one run.** The launcher passes an anonymous memfd
  into the detached wrapper. The record stores its FD number, device, inode and unique
  name. A live leader is a witness only with matching starttime, SID and guard. After
  the leader exits, each remaining member must independently hold that same guard and
  still belong to the recorded SID. A conflicting leader invalidates the observation.
  A process that detaches with `setsid()` or closes the guard is not a witness.
- **Unverified is not dead.** A legacy record without boot and namespace evidence, a
  conflicting member, or an unreadable guard leaves ownership unknown. A visible empty
  session is conclusive only if the kernel's cumulative process creation counter
  is unchanged from before enumeration through the last check. A fork could
  otherwise hide a new child when its parent exits before the per-PID read. After
  a bounded observation window without a stable scan, the result is unknown. A zombie thread
  group leader with other tasks keeps the session unverified; it is not signaled.
  Descriptor exhaustion propagates instead of impersonating an empty process table.
- **Only pidfds carry signals.** Open the pidfd before the final membership and ownership
  checks. PID reuse after that point cannot redirect the signal. An unsupported kernel
  cannot safely signal; there is no numeric PID fallback.
- **Use sessions, not groups.** A `timeout` worker can use another process group while
  remaining in the same session. Dead and zombie processes are not live members.

## Rejected alternatives
- **Bare SID, a later birth time, or the name of a job:** each can belong to an unrelated
  session when the original leader has been reaped and its PID reused.
- **Signal by a bare PID after verifying `stat`:** reuse between the read and the syscall
  can still redirect the signal.

## Acceptance criteria
- GIVEN a process with a non-UTF-8 name WHEN scanning its session THEN the name
  cannot conceal a live member and malformed stat evidence aborts the scan
  (`test_safety.py`).
- GIVEN another boot's record WHEN the journal does not prove its end THEN `job_alive` is `None`
  and no signal is sent (`test_earlier_boot.py`, `test_safety.py`).
- GIVEN a pre-guard local session WHEN its PID is present, a member survives or the
  namespace differs THEN explicit end confirmation fails without signaling (`test_safety.py`).
- GIVEN a replacement session or a foreign namespace with matching PIDs WHEN a job is
  read or stopped THEN no foreign member is attributed or signaled (`test_safety.py`).
- GIVEN an empty enumeration for concurrent kill settlement WHEN the final leader
  observation within the fork-counter window finds a live task or a mismatched
  leader (even in a different SID) THEN there is no verified empty session
  (`test_safety.py`).
- GIVEN a PID reused after scanning, a changed SID, or a zombie WHEN signaling THEN
  that process receives nothing (`test_safety.py`).
- GIVEN the recorded leader is gone and a guarded descendant remains WHEN read or
  stopped THEN the descendant is still managed (`test_safety.py`, `test_job_tree.py`).
- GIVEN multiple verified descendants WHEN any member's CPU counters cannot be read or
  its identity can no longer be verified THEN no CPU sample is returned (`test_safety.py`).

## State
Read-only access to the local boot ID and procfs namespace, status, stat and FD links.
No registry writes.

## Methods
- `legacy_session_empty(meta)` — for explicit migration on the original host only.
  Require a matching PID namespace, an unrestricted local procfs view, an absent
  leader PID and a stable empty session scan. Never verify a live member this way.
- `leader_visible(meta)` — whether the recorded leader PID is a live, non-zombie process whose
  starttime matches the record (any live process when no starttime was recorded). No ownership.
- `read_member(pid)`, `read_starttime(pid)`, `capture_starttime(pid)`, `is_alive(pid, starttime)`
  — process observations, not authority to signal a job.
- `pid_namespace()`, `boot_id()`, `launch_guard_name(launch_id)` — launch identity inputs.
- `session_scan(sid)` — raw process discovery, replaceable through `core`.
- `job_members(meta)` — verified live `(pid, starttime)` pairs, empty for a visible empty
  session, or `None` when unverified. With `require_original_leader=True`, an empty
  result also requires that the leader PID is absent or still has the recorded
  starttime and SID, is dead and has no other threads. The leader and thread
  checks occur after enumeration and before the closing fork-counter read.
- `ended_in_earlier_boot(meta, probe=True)` — whether a complete modern launch (PID, starttime,
  start time, boot ID, namespace, launch ID, guard) of another boot is proven ended: the
  journal evidence (`core.earlier_boot_last_entry`) puts the recorded boot's end between the
  launch and now, this boot's procfs is unrestricted with a single-level PID view, and the
  session scan is verified empty. A live session leader with another starttime, or any member,
  is not an empty session. Confers no ownership; with `probe=False` it starts no program.
- `job_alive(meta, probe=True)` — `True` for verified liveness, `False` for ended (a verified
  empty session in the recorded view, or `ended_in_earlier_boot`), `None` for unknown.
- `session_peak_kb(meta)`, `session_cpu_ticks(meta)` — live RSS and CPU counters from
  verified members; `None` when no confirmed sample exists.
  CPU is a total over the verified scan, not a sum of the readable subset. Each stat
  sample includes matching starttime and SID, and each sampled member is revalidated.
- `signal_session(meta, sig)` — count of members signaled through pidfds, or `None` if
  ownership or safe signal delivery could not be verified.

## Invariants
- No signal is sent without launch identity, a validated member, and an open pidfd.
- Standard library only; the raw SID scan grants no authority.

## Formulas
n/a

## I/O contracts
Those of `specs/proc_lib/core.spec.md`; nothing is added or changed by the split.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| is_alive | function | |
| boot_id | field | |
| launch_id | field | |
| launch_guard | field | |
| job_members | function | |
| ended_in_earlier_boot | function | |
| signal_session | function | |

## Dependencies
- Python standard library; `proc_lib.corelink` for the replaceable `session_scan`.

## Test cases
- Recycled SID, same-tick PID, foreign namespace, other boot, old record, PID reuse
  during signal preparation, no pidfd support, zombie and mismatched SID: `test_safety.py`.
- Real exited wrapper and a surviving guarded descendant: `test_job_tree.py`.
- Live CPU counters and no confirmed sample: `test_worker.py`.
