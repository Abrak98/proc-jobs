# memory_check — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
Tell, before a job starts, that the machine lacks the memory the job is expected to need: compare `MemAvailable` with the amount the caller gave (`--need-mb`) or, when none is given, with the largest peak among the job's last recorded runs of the same name, and answer with one refusal line naming both numbers. Part of the engine whose contract is `specs/proc_lib/core.spec.md`.

## Rationale / Key decisions
- **`MemAvailable`, not `MemFree`.** It is the kernel's estimate of what a new workload can use without swapping, page cache included; `MemFree` would refuse on a machine that is merely caching.
- **The expected need is the amount the caller gave, else the largest of the last `PEAKS_KEPT` (5) recorded peaks of the same name, else unknown.** A caller who knows the need says it; a job that has run before is measured by its own history; a job with neither is started unchecked, because a refusal with no number behind it would be a guess. The largest, not the mean, because the check exists to avoid the one run that runs out of memory.
- **The peaks are kept per name under `$PROC_HOME/peaks/<name>.json`** (`registry.record_peak_kb`, written when a job's `.rc` is folded into its record), not read from old records: starting a name needs its previous record removed (`rm`), so the record is gone exactly when the next start asks for it.
- **A refusal is exit 9 (`EXIT_NO_MEMORY`) and a one-line message**, and `--start-anyway` skips the check. The two are separate from `--heavy`, which is a lock between cooperating jobs and not a memory figure.
- **A scheduled job is checked when the launcher starts it, not when it is registered**, because memory now says nothing about memory later; one that does not fit is deferred and tried again on the next pass, as a busy `--heavy` lock is. `need_mb` and `start_anyway` are stored in its entry.
- **An unreadable `MemAvailable` stops the start with the cause** (`MemoryCheckError`); there is no default figure standing in for it.

## Rejected alternatives
- **Checking `MemFree` or total RAM.** Rejected: neither says what a new job can get.
- **Waiting for memory inside `start`.** Rejected: `start` returns at once (hard invariant 2); the caller decides whether to wait, retry or pass `--start-anyway`.

## Acceptance criteria
- GIVEN a job with no recorded peak and no `--need-mb` WHEN started THEN it starts unchecked (`test_memory_check.py`).
- GIVEN an amount that fits WHEN started THEN it starts; GIVEN one that does not fit THEN nothing starts, the exit code is 9 and stderr is one line naming both MB figures (`test_memory_check.py`).
- GIVEN a recorded peak and no `--need-mb` WHEN started THEN the largest of the last 5 peaks is the need (`test_memory_check.py`).
- GIVEN `--start-anyway` WHEN the amount does not fit THEN the job starts (`test_memory_check.py`).
- GIVEN a scheduled job that does not fit WHEN the launcher runs THEN it stays scheduled and starts on the first pass where it fits (`test_memory_check.py`).

## State
None; reads `/proc/meminfo` and, through `registry`, `$PROC_HOME/peaks/`.

## Methods
- `available_kb() -> int` — `MemAvailable` in kB; raises `MemoryCheckError` when unreadable.
- `expected_need(name, need_mb) -> ExpectedNeed | None` — the amount (kB) and where it comes from.
- `shortfall(name, need_mb) -> str | None` — the refusal line, or `None` when the job fits or its need is unknown.

## Invariants
- Standard library only; reads no file other than `MEMINFO` and the peak file of the name asked for.
- Never blocks and never sends a signal.

## Formulas
refuse when `expected_need.kb > available_kb()`.

## I/O contracts
The refusal line: `not starting 'NAME': it needs about N MB (SOURCE) but M MB is available (MemAvailable); --start-anyway starts it regardless`.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| shortfall | function | |
| MemoryCheckError | class | |

## Dependencies
- `proc_lib.registry` (`specs/proc_lib/registry.spec.md`) — `recent_peaks_kb`.

## Test cases
- GIVEN `MEMINFO` pointing at a missing file THEN `proc start --need-mb 1` exits 2 naming the cause and starts nothing (`test_memory_check.py`).
