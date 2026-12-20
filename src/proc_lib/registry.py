# spec: specs/proc_lib/registry.spec.md
"""proc engine — the job registry: paths, records, history, live index, lock, reconcile.

One `<name>.json` per job under `$PROC_HOME`, the daily move of finished jobs into
`history/<UTC day>/`, the `.live-index` and per-session lists, the registry `flock`, and
the reconcile that brings a recorded status in line with the process. Paths read
`core.BASE` at call time.

Exit codes of `proc`:
  0  success / terminal reached
  2  usage error or conflict (e.g. duplicate running name, rm on running job)
  3  wait/follow timed out while job still running
  4  named job not found in registry
  5  wait: job reached a terminal status other than `exited` with rc 0
  6  no launcher backend (systemd user timer / cron) can fire scheduled jobs
  7  the Claude Code hook is not installed where it was required
  8  kill: a member of the job's session survived SIGKILL
  9  start: the memory available now is below what the job is expected to need
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from proc_lib import cost
from proc_lib.corelink import core
from proc_lib.procfs import (
    boot_id,
    job_alive,
    leader_visible,
    legacy_session_empty,
)

__all__ = [
    "ENV_JOB_NAME",
    "ENV_OWNER_PROJECT",
    "ENV_OWNER_SESSION",
    "EXITED",
    "EXIT_HOOK_MISSING",
    "EXIT_JOB_FAILED",
    "EXIT_KILL_SURVIVORS",
    "EXIT_LAUNCHER",
    "EXIT_NOTFOUND",
    "EXIT_NO_MEMORY",
    "EXIT_USAGE",
    "EXIT_WAIT_TIMEOUT",
    "FOLLOW_HARD_CAP_SECONDS",
    "HISTORY_DAYS_CONFIG",
    "HISTORY_DAYS_DEFAULT",
    "HISTORY_DIR",
    "HISTORY_STAMP",
    "KILLED",
    "LIVE",
    "LOCK_SECONDS",
    "OVERDUE_WARN_SECONDS",
    "PEAKS_KEPT",
    "RSS_NOTE_NO_FIGURE",
    "RSS_NOTE_NO_TIME",
    "RSS_NOTE_OLD",
    "RUNNING",
    "SCHEDULED",
    "TERMINAL",
    "TIMEOUT",
    "all_metas",
    "archive_record",
    "confirm_legacy_end",
    "current_record",
    "ensure_base",
    "history_day_folders",
    "history_days_bound",
    "history_record",
    "history_root",
    "housekeeping",
    "index_locked",
    "index_set",
    "iso_utc",
    "live_entry",
    "live_index",
    "load_record",
    "log_path",
    "meta_path",
    "parse_rc",
    "rc_path",
    "read_json",
    "read_record",
    "recent_peaks_kb",
    "read_rc",
    "read_rc_file",
    "rebuild_index",
    "record_digest",
    "session_unsettled",
    "reconcile",
    "warm_boot_evidence",
    "reconcile_and_save",
    "record_peak_kb",
    "rss_path",
    "save_record",
    "schedenv_path",
    "session_add",
    "session_names",
    "settle_record",
    "utc_day",
    "with_lock",
    "worker_path",
    "write_durably",
    "write_index",
]


SCHEDULED = "scheduled"
RUNNING = "running"
EXITED = "exited"
KILLED = "killed"
TIMEOUT = "timeout"
LOST = "lost"
TERMINAL = {EXITED, KILLED, TIMEOUT, LOST}

EXIT_USAGE = 2
EXIT_WAIT_TIMEOUT = 3
EXIT_NOTFOUND = 4
EXIT_JOB_FAILED = 5
EXIT_LAUNCHER = 6
EXIT_HOOK_MISSING = 7
EXIT_KILL_SURVIVORS = 8
EXIT_NO_MEMORY = 9

ENV_JOB_NAME = "PROC_JOB_NAME"
ENV_OWNER_SESSION = "CLAUDE_CODE_SESSION_ID"
ENV_OWNER_PROJECT = "COORD_PROJECT"


OVERDUE_WARN_SECONDS = 180.0
FOLLOW_HARD_CAP_SECONDS = 600.0


PEAKS_DIR = "peaks"
PEAKS_KEPT = 5
HISTORY_DIR = "history"
HISTORY_STAMP = ".swept"
HISTORY_DAYS_DEFAULT = 14
HISTORY_DAYS_ENV = "PROC_HISTORY_DAYS"
HISTORY_DAYS_CONFIG = "history_days"
_DAY_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def _lockfile() -> Path:
    return core.BASE / ".lock"


def ensure_base() -> None:
    core.BASE.mkdir(parents=True, exist_ok=True)


def meta_path(name: str) -> Path:
    return core.BASE / f"{name}.json"


def log_path(name: str) -> Path:
    return core.BASE / f"{name}.log"


def rc_path(name: str) -> Path:
    return core.BASE / f"{name}.rc"


def schedenv_path(name: str) -> Path:
    return core.BASE / f"{name}.schedenv"


def worker_path(name: str) -> Path:
    return core.BASE / f"{name}.worker"


def read_json(p: Path):
    try:
        with open(p) as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return None


_UNREADABLE_REPORTED: set[str] = set()


def _open_legacy_file(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def read_record(p: Path, *, legacy_evidence: bool = False):
    """Read a job record; an unreadable one is reported once per path per process and skipped."""
    try:
        with open(p, encoding="utf-8", opener=_open_legacy_file if legacy_evidence else None) as fh:
            if legacy_evidence and not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise ValueError("expected a regular file")
            record = json.load(fh)
            if not isinstance(record, dict):
                raise ValueError("expected a JSON object")
            return record
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as e:
        key = str(p)
        if key not in _UNREADABLE_REPORTED:
            _UNREADABLE_REPORTED.add(key)
            print(f"proc: record {p} is unreadable ({e}); it is skipped", file=sys.stderr)
        return None


def write_durably(path: Path, text: str, mode: int = 0o666) -> None:
    """Write `text` to `path` so an unclean stop cannot leave a truncated or empty file.

    The bytes go to a sibling temp file, are flushed and fsynced, the temp file is
    renamed over `path`, and the containing folder is fsynced so the rename survives.
    Any OSError propagates unchanged.
    """
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def load_record(name: str):
    m = read_record(meta_path(name))
    if m is not None:
        return m
    hp = history_record(name)
    return read_record(hp) if hp is not None else None


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


def history_root() -> Path:
    return core.BASE / HISTORY_DIR


def history_day_folders() -> list[str]:
    try:
        with os.scandir(history_root()) as it:
            return sorted(e.name for e in it if _DAY_NAME.match(e.name) and e.is_dir())
    except OSError:
        return []


def history_record(name: str) -> Path | None:
    for day in reversed(history_day_folders()):
        p = history_root() / day / f"{name}.json"
        if p.exists():
            return p
    return None


def history_days_bound() -> int:
    if cost.is_default_home(core.BASE):
        text = os.environ.get(HISTORY_DAYS_ENV, "").strip()
        cfg = Path(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"))
        cfg = cfg / "proc" / HISTORY_DAYS_CONFIG
    else:
        text = ""
        cfg = core.BASE / HISTORY_DAYS_CONFIG
    if not text:
        try:
            text = next(
                (
                    ln.strip()
                    for ln in cfg.read_text().splitlines()
                    if ln.strip()[:1] not in ("", "#")
                ),
                "",
            )
        except OSError:
            text = ""
    try:
        days = int(text)
    except ValueError:
        return HISTORY_DAYS_DEFAULT
    return days if days >= 1 else HISTORY_DAYS_DEFAULT


def housekeeping(now: float | None = None) -> None:
    """The first proc call of a UTC day moves the finished jobs that ended before the
    previous UTC day began into their history day folders (`archive_record`, the lock held per
    record) and deletes the day folders older than the retention bound once all records
    in them are settled. So a finished job keeps its flat path for at least 24 h and the live
    folder holds about two days of finished jobs. The stamp is taken before the sweep, so a
    concurrent call skips it; a sweep that dies is finished by the next day's. A registry
    that does not exist yet is left untouched. Never raises: housekeeping is not a reason
    for a command to fail."""
    root = history_root()
    try:
        if not core.BASE.is_dir():
            return
        t = now if now is not None else core.now()
        today = utc_day(t)
        stamp = root / HISTORY_STAMP
        try:
            if stamp.read_text() == today:
                return
        except OSError:
            pass
        root.mkdir(exist_ok=True)
        tmp = stamp.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(today)
        os.replace(tmp, stamp)
        cutoff = utc_day(t - history_days_bound() * 86400)
        for day in history_day_folders():
            if day < cutoff:
                core.with_lock(lambda day=day: _expire_history_day(root / day))
        _move_ended_before(utc_day(t - 86400), t)
    except OSError:
        return


def _expire_history_day(folder: Path) -> None:
    import shutil

    for path in folder.glob("*.json"):
        meta = read_record(path)
        if (
            not meta
            or meta.get("status") not in TERMINAL
            or session_unsettled(meta)
            or meta.get("next_run")
        ):
            return
    shutil.rmtree(folder)


def _move_ended_before(first_kept_day: str, now: float | None = None) -> None:
    with os.scandir(core.BASE) as it:
        names = sorted(
            e.name[:-5]
            for e in it
            if e.name.endswith(".json") and not e.name.startswith(".") and e.is_file()
        )

    def one(name: str) -> None:
        m = read_record(meta_path(name))
        if not m or m.get("name") != name or m.get("status") not in TERMINAL:
            return
        if utc_day(m.get("end_ts") or m.get("start_ts") or core.now()) < first_kept_day:
            archive_record(m, now, first_kept_day=first_kept_day)

    for name in names:
        core.with_lock(lambda name=name: one(name))


def archive_record(
    meta: dict, now: float | None = None, *, first_kept_day: str | None = None
) -> bool:
    name = meta["name"]
    before = meta.copy()
    reconcile(meta)
    if meta != before:
        save_record(meta)
    if meta.get("status") not in TERMINAL or session_unsettled(meta) or meta.get("next_run"):
        return False
    end = meta.get("end_ts") or meta.get("start_ts") or core.now()
    day = utc_day(end)
    if first_kept_day is not None and day >= first_kept_day:
        return False
    live = {"log_path": log_path(name), "rc_path": rc_path(name)}
    sidecars = [*live.values(), rss_path(name), worker_path(name)]
    if day < utc_day((now if now is not None else core.now()) - history_days_bound() * 86400):
        for f in (*sidecars, meta_path(name), schedenv_path(name)):
            with contextlib.suppress(FileNotFoundError):
                f.unlink()
        core.index_set(name, None)
        return True
    dest = history_root() / day
    dest.mkdir(parents=True, exist_ok=True)
    prev = history_record(name)
    prev_home = prev.parent if prev is not None and prev.parent != dest else None
    for home in ([prev_home] if prev_home else []) + [core.BASE]:
        for ext in ("log", "rc", "rss", "worker"):
            with contextlib.suppress(FileNotFoundError):
                os.replace(home / f"{name}.{ext}", dest / f"{name}.{ext}")
    for key, f in live.items():
        cur = meta.get(key)
        if cur is None or Path(cur) in (f, *([prev_home / f.name] if prev_home else [])):
            meta[key] = str(dest / f.name)
    p = dest / f"{name}.json"
    write_durably(p, json.dumps(meta, indent=2))
    with contextlib.suppress(FileNotFoundError):
        meta_path(name).unlink()
    if prev_home:
        with contextlib.suppress(FileNotFoundError):
            (prev_home / f"{name}.json").unlink()
    core.index_set(name, None)
    return True


def save_record(meta: dict) -> None:
    name = meta["name"]
    entry = live_entry(meta)
    if entry is not None:
        core.index_set(name, entry)
    p = meta_path(name)
    write_durably(p, json.dumps(meta, indent=2))
    if entry is None:
        core.index_set(name, None)


def all_metas(history: bool = False):
    metas: list[dict] = []
    if not core.BASE.exists():
        return metas
    seen: set[str] = set()
    sources = [core.BASE]
    if history:
        sources += [history_root() / d for d in reversed(history_day_folders())]
    for src in sources:
        for p in sorted(src.glob("*.json")):
            m = read_record(p)
            if m is None or m.get("name") in seen:
                continue
            seen.add(m.get("name"))
            metas.append(m)
    return metas


INDEX_VERSION = 4
LIVE = (RUNNING, SCHEDULED)


def _index_path() -> Path:
    return core.BASE / ".live-index"


def _sessions_dir() -> Path:
    return core.BASE / "sessions"


def _snapshot_json(snapshot: dict | None) -> str:
    return json.dumps(snapshot, sort_keys=True)


def record_digest(meta: dict) -> str:
    return hashlib.sha256(_snapshot_json(meta).encode()).hexdigest()


def live_entry(meta: dict) -> dict | None:
    status = meta.get("status")
    if status not in LIVE:
        return None
    entry: dict = {"status": status}
    if status == SCHEDULED:
        entry["scheduled_ts"] = meta.get("scheduled_ts")
    else:
        entry["pid"] = meta.get("pid")
        entry["st"] = meta.get("pid_starttime")
        entry["start"] = meta.get("start_ts")
        entry["record_digest"] = record_digest(meta)
        for field in ("pid_ns", "boot_id", "launch_id", "launch_guard"):
            if field in meta:
                entry[field] = meta[field]
        if meta.get("next_run"):
            entry["nxt"] = True
    if meta.get("owner"):
        entry["owner"] = meta["owner"]
    if isinstance(meta.get("worker"), dict):
        entry["wk"] = meta["worker"].get("harness")
    return entry


def _read_index() -> dict | None:
    try:
        with open(_index_path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
        return None
    jobs = data.get("jobs")
    return jobs if isinstance(jobs, dict) else None


def write_index(jobs: dict) -> None:
    p = _index_path()
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w") as fh:
        json.dump({"version": INDEX_VERSION, "jobs": jobs}, fh, separators=(",", ":"))
    os.replace(tmp, p)


def _safe_session(session: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session)[:200]
    return "_" + safe if safe.startswith(".") else safe


def _write_session_file(session: str, names: list[str]) -> None:
    d = _sessions_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / _safe_session(session)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text("".join(f"{n}\n" for n in names))
    os.replace(tmp, p)


def rebuild_index() -> dict:
    jobs: dict = {}
    sessions: dict[str, list[str]] = {}
    for m in all_metas(history=True):
        name = m.get("name")
        if not name:
            continue
        entry = live_entry(m)
        if entry is not None:
            jobs[name] = entry
        session = (m.get("owner") or {}).get("session")
        if session:
            sessions.setdefault(session, []).append(name)
    write_index(jobs)
    for session, names in sessions.items():
        _write_session_file(session, names)
    return jobs


def index_locked() -> dict:
    jobs = _read_index()
    return jobs if jobs is not None else rebuild_index()


def index_set(name: str, entry: dict | None) -> None:
    jobs = index_locked()
    if entry is None:
        if name not in jobs:
            return
        del jobs[name]
    else:
        if _snapshot_json(jobs.get(name)) == _snapshot_json(entry):
            return
        jobs[name] = entry
    write_index(jobs)


def live_index() -> dict:
    jobs = _read_index()
    return jobs if jobs is not None else core.with_lock(index_locked)


def session_add(session: str, name: str) -> None:
    d = _sessions_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(d / _safe_session(session)), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, f"{name}\n".encode())
    finally:
        os.close(fd)


def session_names(session: str) -> list[str]:
    try:
        text = (_sessions_dir() / _safe_session(session)).read_text()
    except OSError:
        return []
    return list(dict.fromkeys(ln for ln in text.splitlines() if ln))


LOCK_SECONDS = {"wait": 0.0, "hold": 0.0}


def with_lock(fn):
    ensure_base()
    lock_fd = os.open(str(_lockfile()), os.O_CREAT | os.O_RDWR, 0o644)
    asked = time.monotonic()
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        got = time.monotonic()
        LOCK_SECONDS["wait"] += got - asked
        try:
            return fn()
        finally:
            LOCK_SECONDS["hold"] += time.monotonic() - got
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


_TIMES_LINE = re.compile(r"^(\d+)m([\d.,]+)s (\d+)m([\d.,]+)s$")
_IO_KEYS = ("rchar", "wchar", "syscr", "syscw", "read_bytes", "write_bytes")


RSS_NOTE_NO_TIME = "GNU time is not installed"
RSS_NOTE_NO_FIGURE = "GNU time left no figure, killed before it could report"
RSS_NOTE_OLD = "job started before peak RSS was recorded"


def rss_path(name: str) -> Path:
    return core.BASE / f"{name}.rss"


def _seconds(minutes: str, seconds: str) -> float:
    return round(int(minutes) * 60 + float(seconds.replace(",", ".")), 3)


def parse_rc(text: str) -> tuple[int | None, dict | None]:
    lines = text.splitlines()
    try:
        rc = int(lines[0].strip()) if lines and lines[0].strip() else None
    except ValueError:
        rc = None
    cost: dict = {}
    times = [m for ln in lines[1:] if (m := _TIMES_LINE.match(ln.strip()))]
    if len(times) >= 2:
        child = times[1]
        cost["cpu_user_s"] = _seconds(child.group(1), child.group(2))
        cost["cpu_sys_s"] = _seconds(child.group(3), child.group(4))
    for ln in lines[1:]:
        if ln.startswith("io "):
            key, _, val = ln[3:].partition(":")
            if key in _IO_KEYS and val.strip().isdigit():
                cost[key] = int(val)
        elif ln.startswith("maxrss_kb ") and ln[10:].strip().isdigit():
            cost["maxrss_kb"] = int(ln[10:])
        elif ln.startswith("maxrss_note "):
            cost["maxrss_note"] = ln[12:].strip()
    return rc, cost or None


def read_rc_file(meta: dict) -> tuple[int | None, dict | None]:
    rp = meta.get("rc_path") or str(rc_path(meta.get("name", "")))
    try:
        with open(rp) as fh:
            return parse_rc(fh.read())
    except (FileNotFoundError, OSError):
        return (None, None)


def read_rc(meta: dict):
    return read_rc_file(meta)[0]


def peaks_path(name: str) -> Path:
    return core.BASE / PEAKS_DIR / f"{name}.json"


def recent_peaks_kb(name: str) -> list[int]:
    data = read_json(peaks_path(name))
    if not isinstance(data, list):
        return []
    return [v for v in data if isinstance(v, int) and v > 0]


def record_peak_kb(name: str, kb: int) -> None:
    peaks = [*recent_peaks_kb(name), kb][-PEAKS_KEPT:]
    p = peaks_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(peaks))
    os.replace(tmp, p)


_UNVERIFIED_REPORTED: set[tuple[str, str | None]] = set()


def _report_unverified(meta: dict) -> None:
    name = meta.get("name", "?")
    key = (name, meta.get("launch_id"))
    if key not in _UNVERIFIED_REPORTED:
        _UNVERIFIED_REPORTED.add(key)
        print(
            f"proc: job '{name}' (pid={meta.get('pid')}, pid_ns={meta.get('pid_ns')}): "
            "cannot see it or verify session ownership; its record is left unchanged",
            file=sys.stderr,
        )


def session_unsettled(meta: dict) -> bool:
    """Return whether the registry still needs process evidence before treating a run as ended."""
    status = meta.get("status")
    if status == RUNNING:
        return True
    if status not in TERMINAL or meta.get("pid") is None or meta.get("session_ended") is True:
        return False
    return not _identityless_and_gone(meta)


def _identityless_and_gone(meta: dict) -> bool:
    return (
        meta.get("boot_id") is None
        and meta.get("launch_id") is None
        and not meta.get("next_run")
        and not leader_visible(meta)
    )


def warm_boot_evidence(name: str) -> None:
    """Gather the journal proof for a running record before the caller takes the registry lock."""
    meta = load_record(name)
    if meta is not None and meta.get("status") == RUNNING and meta.get("boot_id") != boot_id():
        job_alive(meta)


def reconcile(meta: dict) -> dict:
    if session_unsettled(meta):
        _apply_observation(meta, job_alive(meta, probe=False))
    return meta


def _apply_observation(meta: dict, alive: bool | None) -> None:
    if alive is None:
        _report_unverified(meta)
        return
    if alive:
        if meta.get("status") in TERMINAL:
            meta.update(status=RUNNING, end_ts=None, exit_code=None)
        return
    reason = _earlier_boot_reason(meta) if meta.get("status") == RUNNING else None
    had_end = meta.get("end_ts") is not None
    _finish_record(meta, *read_rc_file(meta))
    if reason is not None and meta.get("status") != SCHEDULED:
        meta["end_reason"] = reason
        if not had_end:
            meta["end_ts"] = None
        if meta.get("status") == EXITED and meta.get("exit_code") is None:
            meta["status"] = LOST


def _earlier_boot_reason(meta: dict) -> str | None:
    if meta.get("boot_id") in (None, boot_id()):
        return None
    return f"launched in earlier boot {meta['boot_id']}, which the local journal shows ended"


def _finish_record(meta: dict, rc: int | None, job_cost: dict | None) -> None:
    meta["session_ended"] = True
    if job_cost:
        peak_recorded = "maxrss_kb" in (meta.get("cost") or {})
        meta["cost"] = job_cost
        if not peak_recorded and "maxrss_kb" in job_cost and meta.get("name"):
            record_peak_kb(meta["name"], job_cost["maxrss_kb"])
    if meta.get("status") in (RUNNING, EXITED):
        meta["status"] = TIMEOUT if rc == 124 and meta.get("timeout") is not None else EXITED
        if rc is not None:
            meta["exit_code"] = rc
    if meta.get("end_ts") is None:
        meta["end_ts"] = core.now()
    if meta.get("next_run"):
        _apply_next_run(meta)


def reconcile_and_save(name: str):
    m = load_record(name)
    if m is None:
        core.index_set(name, None)
        return None
    before = m.copy()
    reconcile(m)
    if m != before:
        save_record(m)
    elif not session_unsettled(m):
        core.index_set(name, live_entry(m))
    return m


def settle_record(
    name: str, observed: dict, alive: bool, *, indexed: bool = False
) -> tuple[dict | None, bool]:
    """Under the caller's lock, apply liveness to the matching snapshot or repair its index."""
    current = load_record(name)
    entry = live_entry(current) if current is not None else None
    if current is not None and session_unsettled(current):
        matches = _snapshot_json(entry if indexed else current) == _snapshot_json(observed)
        if matches and (not alive or current.get("status") in TERMINAL):
            _apply_observation(current, alive)
            save_record(current)
            return current, True
    core.index_set(name, entry)
    return current, False


def confirm_legacy_end(name: str) -> dict:
    """Settle a named pre-guard job under the caller's registry lock, or refuse."""
    if not name or Path(name).name != name:
        raise ValueError("invalid job name")
    meta = read_record(meta_path(name), legacy_evidence=True)
    if not meta or meta.get("name") != name or not session_unsettled(meta):
        raise ValueError("no matching unsettled flat record")
    if {"next_run", "boot_id", "launch_id", "launch_guard", "session_ended"}.intersection(meta):
        raise ValueError("pending schedule or non-legacy identity")
    sidecar = rc_path(name)
    start = meta.get("start_ts")
    if (
        type(start) not in (int, float)
        or not 0 < start <= core.now()
        or type(meta.get("pid_starttime")) is not int
        or meta["pid_starttime"] <= 0
        or meta.get("rc_path") != str(sidecar)
    ):
        raise ValueError("missing or inconsistent launch and wrapper evidence")
    try:
        with open(sidecar, opener=_open_legacy_file) as receipt:
            receipt_stat = os.fstat(receipt.fileno())
            if not stat.S_ISREG(receipt_stat.st_mode) or receipt_stat.st_mtime < start:
                raise ValueError(f"not regular or stale wrapper evidence: {sidecar}")
            rc, job_cost = parse_rc(receipt.read())
    except OSError as error:
        raise ValueError(f"cannot read wrapper evidence: {error}") from error
    if rc is None or meta.get("exit_code") not in (None, rc):
        raise ValueError("missing or conflicting wrapper exit code")
    if not legacy_session_empty(meta):
        raise ValueError("cannot verify an empty local session")
    _finish_record(meta, rc, job_cost)
    save_record(meta)
    return meta


def current_record(name: str):
    m = load_record(name)
    if m is None or not session_unsettled(m):
        return m
    alive = job_alive(m)
    if alive is None:
        _report_unverified(m)
    elif not alive or m.get("status") in TERMINAL:
        current, _ = core.with_lock(lambda: settle_record(name, m, alive))
        return current
    return m


def _apply_next_run(meta: dict) -> None:
    nxt = meta.pop("next_run")
    for field in ("pid_ns", "boot_id", "launch_id", "launch_guard", "session_ended"):
        meta.pop(field, None)
    meta.update(nxt["spec"])
    meta.update(
        status=SCHEDULED,
        pid=None,
        pgid=None,
        pid_starttime=None,
        start_ts=None,
        start_iso=None,
        end_ts=None,
        exit_code=None,
    )
