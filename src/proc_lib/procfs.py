# spec: specs/proc_lib/procfs.spec.md
"""proc engine — /proc reading, the PID-reuse guard, session scan and signaling.

Every signal `proc` sends goes through this module: only to a process the registry
recorded, only after its `/proc` starttime (and, for session members, session id) is
re-checked just before the signal. See specs/proc_lib/core.spec.md for the contract.
"""

from __future__ import annotations

import errno
import os
import signal
import time

from proc_lib.corelink import core

__all__ = [
    "capture_starttime",
    "is_alive",
    "read_member",
    "read_starttime",
    "session_alive",
    "session_members",
    "session_scan",
    "signal_member",
    "signal_session",
]


_DEAD_STATES = {"Z", "X", "x"}


def _read_stat(pid: int | None) -> tuple[int | None, str | None]:
    if pid is None:
        return (None, None)
    try:
        with open(f"/proc/{pid}/stat") as fh:
            data = fh.read()
    except (FileNotFoundError, ProcessLookupError, OSError):
        return (None, None)
    rparen = data.rfind(")")
    if rparen == -1:
        return (None, None)
    tail = data[rparen + 2 :].split()
    state = tail[0] if tail else None
    try:
        return (int(tail[19]), state)
    except (IndexError, ValueError):
        return (None, state)


def read_starttime(pid: int | None) -> int | None:
    return _read_stat(pid)[0]


def capture_starttime(pid: int, attempts: int = 6, delay: float = 0.01):
    for _ in range(attempts):
        st = read_starttime(pid)
        if st is not None:
            return st
        time.sleep(delay)
    return None


def is_alive(pid: int | None, starttime: int | None) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError as e:
        if e.errno == errno.ESRCH:
            return False
    cur, state = _read_stat(pid)
    if cur is None:
        return False
    if state in _DEAD_STATES:
        return False
    if starttime is None:
        return False
    return cur == starttime


def read_member(pid: int) -> tuple[int, int, str] | None:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            data = fh.read()
        after = data.rsplit(")", 1)[1].split()
        return (int(after[19]), int(after[3]), after[0])
    except (OSError, ValueError, IndexError):
        return None


def session_scan(sid: int | None) -> list[tuple[int, int]]:
    if not sid or sid <= 0:
        return []
    members = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        m = read_member(int(entry))
        if m is None or m[2] in _DEAD_STATES:
            continue
        if m[1] == sid:
            members.append((int(entry), m[0]))
    return members


def session_members(sid: int | None) -> list[int]:
    return [pid for pid, _ in core.session_scan(sid)]


def session_alive(sid: int | None) -> bool:
    return bool(session_members(sid))


def signal_member(pid: int, starttime: int, sid: int, sig: int) -> bool:
    fd = None
    try:
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return False
        except (AttributeError, OSError):
            fd = None
        cur = read_member(pid)
        if cur is None or cur[0] != starttime or cur[1] != sid or cur[2] in _DEAD_STATES:
            return False
        if fd is not None:
            signal.pidfd_send_signal(fd, sig)
        else:
            os.kill(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    finally:
        if fd is not None:
            os.close(fd)


def signal_session(sid: int | None, sig: int) -> int:
    if not sid or sid <= 0:
        return 0
    n = 0
    for pid, starttime in core.session_scan(sid):
        if signal_member(pid, starttime, sid, sig):
            n += 1
    return n
