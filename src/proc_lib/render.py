# spec: specs/proc_lib/render.spec.md
"""proc engine — text and JSON views of a job record (verdict line, status, list, cost)."""

from __future__ import annotations

import shlex
import sys
from datetime import UTC, datetime

from proc_lib.corelink import core
from proc_lib.procfs import job_alive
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
    session_unsettled,
)

__all__ = [
    "cmd_str",
    "cost_text",
    "elapsed",
    "error_line",
    "iso_short",
    "job_succeeded",
    "list_json",
    "peak_text",
    "status_json",
    "status_lines",
    "verdict_line",
    "worker_cell",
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
    if meta.get("status") not in TERMINAL:
        return max(0, int(core.now() - start))
    end = meta.get("end_ts")
    return None if end is None else max(0, int(end - start))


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
    if status in TERMINAL and session_unsettled(meta):
        return f"{name}: recorded {status}; session unverified"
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
    return (
        meta.get("status") == EXITED and meta.get("exit_code") == 0 and not session_unsettled(meta)
    )


def status_json(meta: dict, worker_view: dict | None = None) -> dict:
    head = {
        "name": meta.get("name"),
        "status": meta.get("status"),
        "alive": job_alive(meta) if session_unsettled(meta) else False,
        "exit_code": meta.get("exit_code"),
        "pid": meta.get("pid"),
        "elapsed_s": _elapsed_seconds(meta),
        "log_path": meta.get("log_path"),
    }
    out = head | {
        k: v
        for k, v in meta.items()
        if k not in head and k not in ("launch_id", "launch_guard", "session_ended")
    }
    if worker_view is not None:
        out["worker"] = worker_view
    return out


def peak_text(kb: int | None) -> str:
    return "-" if kb is None else f"{kb / 1024:.0f} MB"


def list_json(meta: dict, peak_kb: int | None = None, worker_view: dict | None = None) -> dict:
    row = {
        "name": meta.get("name"),
        "status": meta.get("status"),
        "alive": job_alive(meta) if session_unsettled(meta) else False,
        "exit_code": meta.get("exit_code"),
        "pid": meta.get("pid"),
        "pid_starttime": meta.get("pid_starttime"),
        "owner": meta.get("owner") or {},
        "start_ts": meta.get("start_ts"),
        "elapsed_s": _elapsed_seconds(meta),
    }
    if meta.get("status") == SCHEDULED:
        row["scheduled_ts"] = meta.get("scheduled_ts")
    if peak_kb is not None:
        row["peak_rss_kb"] = peak_kb
    if worker_view is not None:
        row["worker"] = worker_view
    return row


def _age_text(ts) -> str:
    if not isinstance(ts, (int, float)):
        return "-"
    return f"{max(0, int(core.now() - ts))}s ago"


def _dash(value) -> str:
    return "-" if value is None else str(value)


def _cost_text(view: dict) -> str:
    cost = view.get("cost_usd")
    return f"${cost:.2f}" if isinstance(cost, (int, float)) else "not reported by the harness"


def _worker_lines(view: dict) -> list[str]:
    effort = view.get("effort") or "-"
    total = view.get("tool_calls_total") or 0
    calls = sorted((view.get("tool_calls") or {}).items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    tool_text = ", ".join(f"{name} {n}" for name, n in calls)
    context = view.get("context_tokens")
    context_text = "-" if context is None else str(context)
    if view.get("diff_error"):
        diff_text = f"  diff: - ({view['diff_error']})"
    else:
        diff_text = (
            f"  diff: {_dash(view.get('files_changed'))} files "
            f"+{_dash(view.get('lines_added'))} -{_dash(view.get('lines_removed'))}"
        )
    state_age = view.get("heartbeat_age_s")
    state_age_text = "-" if state_age is None else str(state_age)
    action = view.get("last_action") or "-"
    return [
        f"  worker: {view.get('harness')} {view.get('model')} "
        f"effort={effort} binary={view.get('binary')}",
        f"  worktree: {view.get('worktree')} (diff base {str(view.get('base') or '')[:12]})",
        f"  state: {view.get('state')}, last output {state_age_text}s ago",
        f"  last action: {action} ({_age_text(view.get('last_action_ts'))})",
        f"  context: {context_text} tokens; tool calls {total}"
        + (f" ({tool_text})" if tool_text else ""),
        diff_text,
        f"  cost: {_cost_text(view)}",
    ]


def worker_cell(view: dict | None) -> str:
    if view is None:
        return "-"
    context = view.get("context_tokens")
    context_text = f"{round(context / 1000)}k" if isinstance(context, int) else "-"
    added = _dash(view.get("lines_added"))
    removed = _dash(view.get("lines_removed"))
    files = _dash(view.get("files_changed"))
    cost = view.get("cost_usd")
    cost_text = f"${cost:.2f}" if isinstance(cost, (int, float)) else "-"
    return (
        f"{view.get('harness')}/{view.get('model')} {view.get('state')} ctx {context_text} "
        f"tools {view.get('tool_calls_total') or 0} +{added}/-{removed} {files}f {cost_text}"
    )


def status_lines(meta: dict, worker_view: dict | None = None) -> list[str]:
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
    if meta.get("end_reason"):
        lines.append(f"  end reason: {meta['end_reason']}")
    to = meta.get("timeout")
    lines.append(f"  timeout: {'none' if to is None else f'{to}s'}")
    job_env = meta.get("env") or {}
    if job_env:
        lines.append("  env: " + " ".join(f"{k}={v}" for k, v in job_env.items()))
    lines.append(f"  status: {meta.get('status')}  exit_code: {meta.get('exit_code')}")
    if meta.get("cost"):
        lines.append("  cost: " + cost_text(meta["cost"]))
    if worker_view is not None:
        lines.extend(_worker_lines(worker_view))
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
