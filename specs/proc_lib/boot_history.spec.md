# boot_history — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
Prove from this machine's system journal that a boot named by a job record is an earlier boot of this host that ended after the job was launched. Part of the engine whose contract is `specs/proc_lib/core.spec.md`; `procfs.ended_in_earlier_boot` combines it with a verified empty session.

## Rationale / Key decisions
- **A boot ID that differs from the current one proves nothing.** It can belong to another host or namespace, be invented or be damaged. The one positive evidence is the local journal: it holds entries of the current boot and of the named boot, both written by this machine (`_MACHINE_ID` equals `/etc/machine-id`).
- **The last entry of the named boot is the answer.** `journalctl --boot=<id> --lines=1 --output=json` returns it in one short call; its `_BOOT_ID` and `_MACHINE_ID` must equal what was asked (journalctl resolves some descriptors such as `0` to the current boot, so the reply is checked, not trusted). It must lie before the current boot's newest entry. The caller compares it with the launch time (not before) and the clock (not after).
- **Read each boot once per process, outside the registry lock.** Boots never change after they end, so a result is kept for the life of the process; a failed read is retried only after `FAILURE_RETRY_SECONDS`. `probe=False` returns what is already known and starts nothing, for a caller that holds the lock.
- **Every failure is "not proven".** A missing program, a timeout (`JOURNAL_TIMEOUT_SECONDS`), another machine, malformed output or a journal without the current boot all leave the record running. The function returns `None`, never a guess.

## Rejected alternatives
- **`journalctl --list-boots` and its dates.** Rejected: the output is text with a locale-dependent zone abbreviation, not an epoch.
- **Treating a differing boot ID, an absent PID, the age of the record or a `.rc` sidecar as proof.** Rejected: each can be produced by another host, a reused PID or a leftover file.

## Acceptance criteria
- GIVEN both boots in this machine's journal and the named boot ending before the current one WHEN asked THEN the last entry's epoch time is returned and each boot is read once (`test_earlier_boot.py`).
- GIVEN another machine's entry, a reply for another boot, no current-boot entry, a boot ending after the current one, a malformed or the current boot ID WHEN asked THEN `None` (`test_earlier_boot.py`).
- GIVEN `probe=False` and nothing read yet WHEN asked THEN `None` and no program starts (`test_earlier_boot.py`).
- GIVEN a timeout or a missing program WHEN asked twice THEN `None` and the second ask starts nothing inside the retry window (`test_earlier_boot.py`).

## State
Process-lifetime results per boot ID; read-only access to `/etc/machine-id` and the journal through one `journalctl` call per boot.

## Methods
- `earlier_boot_last_entry(boot, probe=True)` — epoch seconds of the named earlier boot's last journal entry, or `None` when not proven.
- `forget_boot_evidence()` — drop what was read (tests, and a caller that must re-ask).

## Invariants
- Standard library only; the called program has a two-second limit and no shell.
- It grants no authority over any process.

## Formulas
n/a

## I/O contracts
Input: a boot ID with or without dashes. Output: a float or `None`. The program's argument list is fixed apart from `--boot=<32 hex digits>`.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| earlier_boot_last_entry | function | |
| forget_boot_evidence | function | |

## Dependencies
- Python standard library; `procfs.boot_id`; the `journalctl` program of the host.

## Test cases
- Fake journal evidence for the engine paths and a faked `subprocess.run` for the reader: `test_earlier_boot.py`.
