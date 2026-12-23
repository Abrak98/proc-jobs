# spec: specs/proc_lib/boot_history.spec.md
"""proc engine — positive proof that a boot is an earlier boot of this host.

The local system journal is the one evidence the engine trusts for it: the journal of
this machine holds entries of the current boot and of the boot a record names, and the
named boot's last entry is the latest moment that boot is known to have run. A boot
identifier that differs from the current one proves nothing by itself: it may belong to
another host, be invented, or be garbage.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from proc_lib.procfs import boot_id

__all__ = [
    "FAILURE_RETRY_SECONDS",
    "JOURNAL_TIMEOUT_SECONDS",
    "MACHINE_ID_PATH",
    "earlier_boot_last_entry",
    "forget_boot_evidence",
]

JOURNAL_TIMEOUT_SECONDS = 2.0
FAILURE_RETRY_SECONDS = 60.0
MACHINE_ID_PATH = Path("/etc/machine-id")

_COMPACT_BOOT_ID = re.compile(r"[0-9a-f]{32}")
_known: dict[str, float] = {}
_failed_at: dict[str, float] = {}


def _compact(boot: object) -> str | None:
    if not isinstance(boot, str):
        return None
    compact = boot.replace("-", "")
    return compact if _COMPACT_BOOT_ID.fullmatch(compact) else None


def _journal_last_entry(compact: str) -> float | None:
    try:
        machine = MACHINE_ID_PATH.read_text().strip()
        done = subprocess.run(
            [
                "journalctl",
                f"--boot={compact}",
                "--lines=1",
                "--output=json",
                "--output-fields=_MACHINE_ID,_BOOT_ID",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=JOURNAL_TIMEOUT_SECONDS,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            check=False,
        )
        if done.returncode != 0:
            return None
        entry = json.loads(done.stdout)
        if entry.get("_BOOT_ID") != compact or entry.get("_MACHINE_ID") != machine:
            return None
        return int(entry["__REALTIME_TIMESTAMP"]) / 1_000_000
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def _last_entry(compact: str, probe: bool) -> float | None:
    if compact in _known:
        return _known[compact]
    if not probe:
        return None
    failed = _failed_at.get(compact)
    if failed is not None and time.monotonic() - failed < FAILURE_RETRY_SECONDS:
        return None
    last = _journal_last_entry(compact)
    if last is None:
        _failed_at[compact] = time.monotonic()
        return None
    _failed_at.pop(compact, None)
    _known[compact] = last
    return last


def earlier_boot_last_entry(boot: object, *, probe: bool = True) -> float | None:
    """Return the epoch time of the last journal entry of an earlier boot of this host, or None.

    None means "not proven": a malformed or current boot identifier, a journal that cannot be
    read in time, one from another machine, one without entries of the current boot, or one
    whose named boot did not end before the current boot's newest entry. With ``probe=False``
    only evidence already read by this process is used and no program is started.
    """
    compact = _compact(boot)
    current = _compact(boot_id())
    if compact is None or current is None or compact == current:
        return None
    current_last = _last_entry(current, probe)
    last = _last_entry(compact, probe)
    if current_last is None or last is None or not last < current_last:
        return None
    return last


def forget_boot_evidence() -> None:
    """Drop everything read so far; the next lookup asks the journal again."""
    _known.clear()
    _failed_at.clear()
