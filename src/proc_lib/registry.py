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
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from proc_lib import cost
from proc_lib.corelink import core
from proc_lib.procfs import is_alive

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
    "RSS_NOTE_NO_FIGURE",
    "RSS_NOTE_NO_TIME",
    "RSS_NOTE_OLD",
    "RUNNING",
    "SCHEDULED",
    "TERMINAL",
    "TIMEOUT",
    "all_metas",
    "archive_record",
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
    "read_rc",
    "read_rc_file",
    "rebuild_index",
    "reconcile",
    "reconcile_and_save",
    "rss_path",
    "save_record",
    "schedenv_path",
    "session_add",
    "session_names",
    "utc_day",
    "with_lock",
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

ENV_JOB_NAME = "PROC_JOB_NAME"
ENV_OWNER_SESSION = "CLAUDE_CODE_SESSION_ID"
ENV_OWNER_PROJECT = "COORD_PROJECT"


OVERDUE_WARN_SECONDS = 180.0
FOLLOW_HARD_CAP_SECONDS = 600.0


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


def read_json(p: Path):
    try:
        with open(p) as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return None


def load_record(name: str):
    m = read_json(meta_path(name))
    if m is not None:
        return m
    hp = history_record(name)
    return read_json(hp) if hp is not None else None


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
    record) and deletes the day folders older than the retention bound, whole (no per-file
    sweep, no timer). So a finished job keeps its flat path for at least 24 h and the live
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
        import shutil

        for day in history_day_folders():
            if day < cutoff:
                shutil.rmtree(root / day, ignore_errors=True)
        _move_ended_before(utc_day(t - 86400), t)
    except OSError:
        return


def _move_ended_before(first_kept_day: str, now: float | None = None) -> None:
    with os.scandir(core.BASE) as it:
        names = sorted(
            e.name[:-5]
            for e in it
            if e.name.endswith(".json") and not e.name.startswith(".") and e.is_file()
        )

    def one(name: str) -> None:
        m = read_json(meta_path(name))
        if not m or m.get("name") != name or m.get("status") not in TERMINAL:
            return
        if utc_day(m.get("end_ts") or m.get("start_ts") or core.now()) < first_kept_day:
            archive_record(m, now)

    for name in names:
        core.with_lock(lambda name=name: one(name))


def archive_record(meta: dict, now: float | None = None) -> None:
    name = meta["name"]
    end = meta.get("end_ts") or meta.get("start_ts") or core.now()
    day = utc_day(end)
    live = {"log_path": log_path(name), "rc_path": rc_path(name)}
    sidecars = [*live.values(), rss_path(name)]
    if day < utc_day((now if now is not None else core.now()) - history_days_bound() * 86400):
        for f in (*sidecars, meta_path(name), schedenv_path(name)):
            with contextlib.suppress(FileNotFoundError):
                f.unlink()
        return
    dest = history_root() / day
    dest.mkdir(parents=True, exist_ok=True)
    prev = history_record(name)
    prev_home = prev.parent if prev is not None and prev.parent != dest else None
    for home in ([prev_home] if prev_home else []) + [core.BASE]:
        for ext in ("log", "rc", "rss"):
            with contextlib.suppress(FileNotFoundError):
                os.replace(home / f"{name}.{ext}", dest / f"{name}.{ext}")
    for key, f in live.items():
        cur = meta.get(key)
        if cur is None or Path(cur) in (f, *([prev_home / f.name] if prev_home else [])):
            meta[key] = str(dest / f.name)
    p = dest / f"{name}.json"
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w") as fh:
        json.dump(meta, fh, indent=2)
    os.replace(tmp, p)
    with contextlib.suppress(FileNotFoundError):
        meta_path(name).unlink()
    if prev_home:
        with contextlib.suppress(FileNotFoundError):
            (prev_home / f"{name}.json").unlink()


def save_record(meta: dict) -> None:
    name = meta["name"]
    entry = live_entry(meta)
    if entry is not None:
        core.index_set(name, entry)
    p = meta_path(name)
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w") as fh:
        json.dump(meta, fh, indent=2)
    os.replace(tmp, p)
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
            m = read_json(p)
            if m is None or m.get("name") in seen:
                continue
            seen.add(m.get("name"))
            metas.append(m)
    return metas


INDEX_VERSION = 2
LIVE = (RUNNING, SCHEDULED)


def _index_path() -> Path:
    return core.BASE / ".live-index"


def _sessions_dir() -> Path:
    return core.BASE / "sessions"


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
        if meta.get("next_run"):
            entry["nxt"] = True
    if meta.get("owner"):
        entry["owner"] = meta["owner"]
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
        if jobs.get(name) == entry:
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


def reconcile(meta: dict) -> dict:
    if meta.get("status") != RUNNING:
        return meta
    if is_alive(meta.get("pid"), meta.get("pid_starttime")):
        return meta
    rc, job_cost = read_rc_file(meta)
    if job_cost:
        meta["cost"] = job_cost
    if rc == 124 and meta.get("timeout") is not None:
        meta["status"] = TIMEOUT
        meta["exit_code"] = rc
    else:
        meta["status"] = EXITED
        if rc is not None:
            meta["exit_code"] = rc
    if meta.get("end_ts") is None:
        meta["end_ts"] = core.now()
    if meta.get("next_run"):
        _apply_next_run(meta)
    return meta


def reconcile_and_save(name: str):
    m = load_record(name)
    if m is None:
        core.index_set(name, None)
        return None
    before = m.get("status")
    reconcile(m)
    if m.get("status") != before:
        save_record(m)
    else:
        core.index_set(name, live_entry(m))
    return m


def current_record(name: str):
    m = load_record(name)
    if (
        m is not None
        and m.get("status") == RUNNING
        and not is_alive(m.get("pid"), m.get("pid_starttime"))
    ):
        return core.with_lock(lambda: reconcile_and_save(name))
    return m


def _apply_next_run(meta: dict) -> None:
    nxt = meta.pop("next_run")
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
