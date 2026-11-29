# spec: specs/proc_lib/render.spec.md
"""proc engine — text and JSON views of a job record (verdict line, status, list, cost)."""

from __future__ import annotations

import shlex
import sys
from datetime import UTC, datetime

from proc_lib.corelink import core
from proc_lib.registry import (
    EXITED,
    KILLED,
    OVERDUE_WARN_SECONDS,
    RSS_NOTE_OLD,
    RUNNING,
    SCHEDULED,
    TERMINAL,
    TIMEOUT,
    iso_utc,
)

__all__ = [
    "cmd_str",
    "cost_text",
    "elapsed",
    "error_line",
    "iso_short",
    "job_succeeded",
    "list_json",
    "status_json",
    "status_lines",
    "verdict_line",
]


def elapsed(meta: dict) -> str:
    secs = _elapsed_seconds(meta)
    if secs is None:
        return "-"
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}"


def cmd_str(meta: dict) -> str:
    return " ".join(meta.get("cmd") or [])


def _elapsed_seconds(meta: dict) -> int | None:
    start = meta.get("start_ts")
    if start is None:
        return None
    end = meta.get("end_ts") if meta.get("status") in TERMINAL else None
    return max(0, int((end if end else core.now()) - start))


def _human_duration(secs: int) -> str:
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def verdict_line(meta: dict) -> str:
    name = meta.get("name", "?")
    status = meta.get("status", "?")
    if status == SCHEDULED:
        return f"{name}: scheduled for {iso_short(meta['scheduled_ts'])} ({_until(meta)})"
    if status == KILLED and meta.get("start_ts") is None:
        return f"{name}: cancelled before start"
    secs = _elapsed_seconds(meta)
    dur = "?" if secs is None else _human_duration(secs)
    if status == RUNNING:
        return f"{name}: running pid={meta.get('pid')} for {dur}"
    rc = meta.get("exit_code")
    rc_s = "?" if rc is None else str(rc)
    if status == EXITED:
        return f"{name}: exited rc={rc_s} after {dur}"
    if status == TIMEOUT:
        return f"{name}: killed (timeout) after {dur}"
    if status == KILLED:
        return f"{name}: killed (proc kill) after {dur}"
    return f"{name}: {status} after {dur}"


def iso_short(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _until(meta: dict) -> str:
    delta = int(meta["scheduled_ts"] - core.now())
    return f"in {_human_duration(delta)}" if delta >= 0 else f"overdue {_human_duration(-delta)}"


def job_succeeded(meta: dict) -> bool:
    return meta.get("status") == EXITED and meta.get("exit_code") == 0


def status_json(meta: dict) -> dict:
    head = {
        "name": meta.get("name"),
        "status": meta.get("status"),
        "alive": meta.get("status") == RUNNING,
        "exit_code": meta.get("exit_code"),
        "pid": meta.get("pid"),
        "elapsed_s": _elapsed_seconds(meta),
        "log_path": meta.get("log_path"),
    }
    return head | {k: v for k, v in meta.items() if k not in head}


def list_json(meta: dict) -> dict:
    row = {
        "name": meta.get("name"),
        "status": meta.get("status"),
        "alive": meta.get("status") == RUNNING,
        "exit_code": meta.get("exit_code"),
        "pid": meta.get("pid"),
        "pid_starttime": meta.get("pid_starttime"),
        "owner": meta.get("owner") or {},
        "start_ts": meta.get("start_ts"),
        "elapsed_s": _elapsed_seconds(meta),
    }
    if meta.get("status") == SCHEDULED:
        row["scheduled_ts"] = meta.get("scheduled_ts")
    return row


def status_lines(meta: dict) -> list[str]:
    lines = [verdict_line(meta), f"  log: {meta.get('log_path')}"]
    lines.append(f"  cmd: {shlex.join(meta.get('cmd') or [])}")
    lines.append(f"  cwd: {meta.get('cwd')}")
    if meta.get("status") == SCHEDULED and meta["scheduled_ts"] < core.now() - OVERDUE_WARN_SECONDS:
        lines.append("  overdue: the launcher has not started it; check `proc launcher status`")
    if meta.get("owner"):
        lines.append("  owner: " + " ".join(f"{k}={v}" for k, v in meta["owner"].items()))
    if meta.get("start_iso"):
        lines.append(f"  started: {meta['start_iso']}")
    if meta.get("next_run"):
        lines.append(f"  next run: {iso_short(meta['next_run']['at_ts'])}")
    if meta.get("end_ts") is not None:
        lines.append(f"  ended: {iso_utc(meta['end_ts'])}")
    to = meta.get("timeout")
    lines.append(f"  timeout: {'none' if to is None else f'{to}s'}")
    job_env = meta.get("env") or {}
    if job_env:
        lines.append("  env: " + " ".join(f"{k}={v}" for k, v in job_env.items()))
    lines.append(f"  status: {meta.get('status')}  exit_code: {meta.get('exit_code')}")
    if meta.get("cost"):
        lines.append("  cost: " + cost_text(meta["cost"]))
    return lines


def cost_text(c: dict) -> str:
    parts = []
    if "cpu_user_s" in c:
        parts.append(f"cpu user {c['cpu_user_s']}s sys {c.get('cpu_sys_s', 0)}s")
    for label, key in (
        ("rchar", "rchar"),
        ("read from disk", "read_bytes"),
        ("wchar", "wchar"),
        ("written to disk", "write_bytes"),
    ):
        if key in c:
            parts.append(f"{label} {c[key] / 1048576:.1f} MB")
    if "maxrss_kb" in c:
        parts.append(f"peak RSS {c['maxrss_kb'] / 1024:.1f} MB")
    else:
        parts.append(f"peak RSS not recorded ({c.get('maxrss_note') or RSS_NOTE_OLD})")
    return ", ".join(parts)


def error_line(msg: str) -> None:
    print(f"proc: {msg}", file=sys.stderr)
