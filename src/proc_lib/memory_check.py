# spec: specs/proc_lib/memory_check.spec.md
"""proc engine — the memory check before a job starts.

Compares the memory available now (``MemAvailable`` in ``/proc/meminfo``) with what the job
is expected to need: the amount the caller gave, else the largest peak among the job's last
recorded runs of the same name. A job with neither is not checked.
"""

from __future__ import annotations

from dataclasses import dataclass

from proc_lib.registry import recent_peaks_kb

__all__ = [
    "MEMINFO",
    "ExpectedNeed",
    "MemoryCheckError",
    "available_kb",
    "expected_need",
    "shortfall",
]

MEMINFO = "/proc/meminfo"


class MemoryCheckError(RuntimeError):
    """The available memory could not be read."""


@dataclass(frozen=True)
class ExpectedNeed:
    kb: int
    source: str


def available_kb() -> int:
    try:
        with open(MEMINFO) as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError) as e:
        raise MemoryCheckError(f"cannot read MemAvailable from {MEMINFO}: {e}") from e
    raise MemoryCheckError(f"{MEMINFO} has no MemAvailable line")


def expected_need(name: str, need_mb: int | None) -> ExpectedNeed | None:
    if need_mb is not None:
        return ExpectedNeed(need_mb * 1024, "given by --need-mb")
    peaks = recent_peaks_kb(name)
    if not peaks:
        return None
    runs = f"{len(peaks)} run{'s' if len(peaks) != 1 else ''}"
    return ExpectedNeed(max(peaks), f"the peak of its last {runs}")


def shortfall(name: str, need_mb: int | None) -> str | None:
    need = expected_need(name, need_mb)
    if need is None:
        return None
    avail = available_kb()
    if need.kb <= avail:
        return None
    return (
        f"not starting '{name}': it needs about {need.kb // 1024} MB ({need.source}) "
        f"but {avail // 1024} MB is available (MemAvailable); "
        f"--start-anyway starts it regardless"
    )
