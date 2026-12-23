# spec: specs/proc_lib/procfs.spec.md
"""proc engine — /proc reading, the PID-reuse guard, session scan and signaling.

Every signal `proc` sends goes through this module: only to a process the registry
recorded, only after its `/proc` starttime (and, for session members, session id) is
re-checked just before the signal. See specs/proc_lib/core.spec.md for the contract.
"""

from __future__ import annotations

import errno
import functools
import os
import signal
import time
from pathlib import Path

from proc_lib.corelink import core

__all__ = [
    "boot_id",
    "capture_starttime",
    "ended_in_earlier_boot",
    "is_alive",
    "job_alive",
    "job_members",
    "launch_guard_name",
    "legacy_session_empty",
    "leader_visible",
    "pid_namespace",
    "read_member",
    "read_starttime",
    "session_cpu_ticks",
    "session_peak_kb",
    "session_scan",
    "signal_session",
]


_DEAD_STATES = {"Z", "X", "x"}


def read_starttime(pid: int | None) -> int | None:
    member = read_member(pid) if pid is not None else None
    return member[0] if member is not None else None


def capture_starttime(pid: int, attempts: int = 6, delay: float = 0.01):
    for _ in range(attempts):
        st = read_starttime(pid)
        if st is not None:
            return st
        time.sleep(delay)
    return None


def is_alive(pid: int | None, starttime: int | None) -> bool:
    member = read_member(pid) if pid is not None else None
    return member is not None and member[0] == starttime and member[2] not in _DEAD_STATES


@functools.cache
def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def pid_namespace() -> str:
    return os.readlink("/proc/self/ns/pid")


def _local_view(meta: dict) -> bool:
    return meta.get("boot_id") == boot_id() and _local_pid_view(meta)


def _local_pid_view(meta: dict) -> bool:
    return meta.get("pid_ns") == pid_namespace() and _single_level_pid_view()


def launch_guard_name(launch_id: str) -> str:
    return f"proc-session-{launch_id}"


def _has_launch_guard(meta: dict, pid: int) -> bool:
    guard, launch_id = meta.get("launch_guard"), meta.get("launch_id")
    if not isinstance(guard, list) or len(guard) != 3 or not launch_id:
        return False
    fd, device, inode = guard
    if type(fd) is not int or fd < 3:
        return False
    try:
        probe = os.open(f"/proc/{pid}/fd/{fd}", os.O_PATH)
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False
    try:
        stat = os.fstat(probe)
        return (stat.st_dev, stat.st_ino) == (device, inode) and os.readlink(
            f"/proc/self/fd/{probe}"
        ) == f"/memfd:{launch_guard_name(launch_id)} (deleted)"
    finally:
        os.close(probe)


def _matches(pid: int, starttime: int, sid: int) -> bool:
    member = read_member(pid)
    return member is not None and member[:2] == (starttime, sid) and member[2] not in _DEAD_STATES


def _owns_leader(meta: dict) -> bool:
    sid, starttime = meta["pid"], meta.get("pid_starttime")
    return (
        starttime is not None
        and _matches(sid, starttime, sid)
        and _has_launch_guard(meta, sid)
        and _matches(sid, starttime, sid)
    )


def _owns_member(meta: dict, pid: int, starttime: int) -> bool:
    sid = meta["pid"]
    leader = read_member(sid)
    if leader is not None and leader[:2] != (meta.get("pid_starttime"), sid):
        return False
    return (
        starttime >= (meta.get("pid_starttime") or 0)
        and _matches(pid, starttime, sid)
        and (_owns_leader(meta) or (pid != sid and _has_launch_guard(meta, pid)))
        and _matches(pid, starttime, sid)
    )


def _verify_scan(
    meta: dict, members: list[tuple[int, int]], *, require_original_leader: bool
) -> list[tuple[int, int]] | None:
    sid = meta["pid"]
    if any(not _owns_member(meta, pid, starttime) for pid, starttime in members):
        return None
    leader = read_member(sid)
    if require_original_leader and not members and leader is not None:
        if leader[:2] != (meta.get("pid_starttime"), sid) or _has_live_tasks(sid, leader[2]):
            return None
        return members
    if leader is not None and leader[1] == sid:
        if leader[0] != meta.get("pid_starttime"):
            return None
        if leader[2] not in _DEAD_STATES and (sid, leader[0]) not in members:
            return None
    return members


def _fork_count() -> int:
    with open("/proc/stat") as fh:
        for line in fh:
            if line.startswith("processes "):
                try:
                    return int(line.partition(" ")[2])
                except ValueError as error:
                    raise ValueError(
                        f"invalid /proc/stat process counter: {line.rstrip()!r}"
                    ) from error
    raise ValueError("/proc/stat has no process creation counter")


def _job_members(
    meta: dict, *, require_original_leader: bool = False
) -> list[tuple[int, int]] | None:
    sid = meta["pid"]
    deadline = time.monotonic() + 0.05
    while True:
        forks = _fork_count()
        members = _verify_scan(
            meta, core.session_scan(sid), require_original_leader=require_original_leader
        )
        if members != [] or _fork_count() == forks:
            return members
        if time.monotonic() >= deadline:
            return None


def _unrestricted_local_procfs() -> bool:
    with open("/proc/self/mountinfo") as mounts:
        views = [line for line in mounts if line.split()[4] == "/proc"]
    return len(views) == 1 and " - proc " in views[0] and "hidepid=" not in views[0]


def _single_level_pid_view() -> bool:
    with open("/proc/self/status") as fh:
        return any(line.split() == ["NSpid:", str(os.getpid())] for line in fh)


def legacy_session_empty(meta: dict) -> bool:
    """Prove absence on the original host without granting ownership of any process."""
    sid = meta.get("pid")
    if type(sid) is not int or sid <= 1 or meta.get("pgid") != sid or not _local_pid_view(meta):
        return False
    if not _unrestricted_local_procfs():
        return False
    try:
        os.stat(f"/proc/{sid}")
    except FileNotFoundError:
        return _job_members(meta) == []
    return False


def _complete_modern_identity(meta: dict) -> bool:
    sid, guard = meta.get("pid"), meta.get("launch_guard")
    return (
        type(sid) is int
        and sid > 1
        and type(meta.get("pid_starttime")) is int
        and meta["pid_starttime"] > 0
        and type(meta.get("start_ts")) in (int, float)
        and meta["start_ts"] > 0
        and isinstance(meta.get("boot_id"), str)
        and isinstance(meta.get("pid_ns"), str)
        and isinstance(meta.get("launch_id"), str)
        and bool(meta["launch_id"])
        and isinstance(guard, list)
        and len(guard) == 3
        and all(type(item) is int for item in guard)
    )


def ended_in_earlier_boot(meta: dict, *, probe: bool = True) -> bool:
    """Prove that a complete modern launch ran in an earlier boot of this host and left no session.

    Requires the local journal to show the recorded boot ending after the launch, an
    unrestricted single-level procfs view in this boot, and a verified empty session.
    Confers no ownership of any process and never authorizes a signal.
    """
    if not _complete_modern_identity(meta) or meta["boot_id"] == boot_id():
        return False
    if not (_single_level_pid_view() and _unrestricted_local_procfs()):
        return False
    last_entry = core.earlier_boot_last_entry(meta["boot_id"], probe=probe)
    if last_entry is None or not meta["start_ts"] <= last_entry <= core.now():
        return False
    return _job_members(meta) == []


def leader_visible(meta: dict) -> bool:
    """Return whether the recorded leader PID is a live process that may be the recorded one.

    A different starttime means the PID was reused; a recorded starttime of None cannot
    rule that out, so any live process at the PID counts as visible. Confers no ownership.
    """
    sid = meta.get("pid")
    member = read_member(sid) if type(sid) is int and sid > 0 else None
    if member is None or member[2] in _DEAD_STATES:
        return False
    recorded = meta.get("pid_starttime")
    return recorded is None or member[0] == recorded


def job_members(
    meta: dict, *, require_original_leader: bool = False
) -> list[tuple[int, int]] | None:
    """Return verified live members, [] for an empty session, or None when ownership is unknown."""
    sid = meta.get("pid")
    if type(sid) is not int or sid <= 0 or not _local_view(meta):
        return None
    return _job_members(meta, require_original_leader=require_original_leader)


def job_alive(meta: dict, *, probe: bool = True) -> bool | None:
    """Report live, ended, or unverified without treating an unverified view as an exit.

    A record of another boot is ended only when `ended_in_earlier_boot` proves it. With
    ``probe=False`` no program is started to gather that proof (for a caller holding the
    registry lock).
    """
    sid = meta.get("pid")
    if type(sid) is not int or sid <= 0:
        return None
    if not _local_view(meta):
        return False if ended_in_earlier_boot(meta, probe=probe) else None
    if _owns_leader(meta):
        return True
    members = _job_members(meta)
    return None if members is None else bool(members)


def read_member(pid: int) -> tuple[int, int, str] | None:
    try:
        with open(f"/proc/{pid}/stat", errors="surrogateescape") as fh:
            data = fh.read()
        after = data.rsplit(")", 1)[1].split()
        return (int(after[19]), int(after[3]), after[0])
    except (FileNotFoundError, ProcessLookupError):
        return None
    except (ValueError, IndexError) as error:
        raise ValueError(f"invalid /proc/{pid}/stat") from error


def _has_other_threads(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/status", errors="surrogateescape") as status:
            for line in status:
                if line.startswith("Threads:"):
                    threads = int(line.partition(":")[2])
                    if threads > 0:
                        return threads > 1
                    raise ValueError(f"invalid thread count in /proc/{pid}/status: {threads}")
    except (FileNotFoundError, ProcessLookupError):
        return False
    except ValueError as error:
        raise ValueError(f"invalid /proc/{pid}/status thread count") from error
    raise ValueError(f"/proc/{pid}/status has no thread count")


def _has_live_tasks(pid: int, state: str) -> bool:
    return state not in _DEAD_STATES or _has_other_threads(pid)


def session_scan(sid: int | None) -> list[tuple[int, int]]:
    if not sid or sid <= 0:
        return []
    members = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        member = read_member(pid)
        if member is None or member[1] != sid:
            continue
        if _has_live_tasks(pid, member[2]):
            members.append((pid, member[0]))
    return members


def _peak_kb(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return 0
    return 0


def session_peak_kb(meta: dict) -> int | None:
    members = job_members(meta)
    if not members:
        return None
    peaks = [
        peak
        for pid, starttime in members
        if (peak := _peak_kb(pid)) and _owns_member(meta, pid, starttime)
    ]
    return sum(peaks) if peaks else None


def _cpu_ticks(pid: int, starttime: int, sid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", errors="surrogateescape") as fh:
            tail = fh.read().rsplit(")", 1)[1].split()
        if (int(tail[19]), int(tail[3])) != (starttime, sid) or tail[0] in _DEAD_STATES:
            return None
        return int(tail[11]) + int(tail[12])
    except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError, IndexError):
        return None


def session_cpu_ticks(meta: dict) -> int | None:
    """Sample the whole verified membership or return None without a partial total."""
    try:
        members = job_members(meta)
        if not members:
            return None
        total = 0
        for pid, starttime in members:
            ticks = _cpu_ticks(pid, starttime, meta["pid"])
            if ticks is None or not _owns_member(meta, pid, starttime):
                return None
            total += ticks
    except PermissionError:
        return None
    return total


def _signal_member(meta: dict, pid: int, starttime: int, sig: int) -> bool:
    try:
        fd = os.pidfd_open(pid)
    except (ProcessLookupError, PermissionError):
        return False
    try:
        if not _owns_member(meta, pid, starttime):
            return False
        signal.pidfd_send_signal(fd, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    finally:
        os.close(fd)


def signal_session(meta: dict, sig: int) -> int | None:
    """Signal verified members through pidfds, or return None if the session cannot be verified."""
    members = job_members(meta)
    if members is None:
        return None
    try:
        return sum(
            _signal_member(meta, pid, starttime, sig)
            for pid, starttime in sorted(members, key=lambda member: member[0] == meta["pid"])
        )
    except OSError as error:
        if error.errno == errno.ENOSYS:
            return None
        raise
