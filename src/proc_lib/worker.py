# spec: specs/proc_lib/worker.spec.md
"""proc engine — model-worker jobs: start checks, stream counters, live view.

A worker is an ordinary proc job started with ``proc start --worker HARNESS --model M``;
the harness's stdout JSON stream is the job's log. This module validates the start,
parses that stream incrementally, counts the worktree's changed lines, and builds the
live view `list` and `status` show. It reads only, and sends no signal.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from proc_lib import procfs
from proc_lib.corelink import core
from proc_lib.registry import TERMINAL, session_unsettled
from proc_lib.spawn import is_secret_key

__all__ = [
    "DIFF_TTL_SECONDS",
    "GIT_TIMEOUT_SECONDS",
    "HARNESSES",
    "QUIET_SECONDS",
    "READ_CAP_BYTES",
    "STALL_SECONDS",
    "WorkerError",
    "check_start",
    "feed_lines",
    "redact",
    "sidecar_path",
    "snapshot",
]


HARNESSES = ("claude", "codex")
QUIET_SECONDS = 120
STALL_SECONDS = 600
DIFF_TTL_SECONDS = 30
GIT_TIMEOUT_SECONDS = 10
READ_CAP_BYTES = 16 * 1024 * 1024
ACTION_CHARS = 80
UNTRACKED_FILE_CAP_BYTES = 1024 * 1024
TOKEN_PATTERN = (
    r"(?:sk-ant-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,}|xox[bpas]-[A-Za-z0-9-]{10,})"
)
_TOKEN_RE = re.compile(TOKEN_PATTERN)
_SECRET_MIN_CHARS = 8
_FILE_PATH_TOOLS = frozenset({"Edit", "Write", "Read", "NotebookEdit", "MultiEdit"})
_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_AGENT_TOOLS = frozenset({"Agent", "Task"})
_SKIPPED_ITEMS = frozenset({"agent_message", "reasoning"})
_GIT_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)


class WorkerError(Exception): ...


def _secret_values(env) -> list[str]:
    values: list[str] = []
    for key, value in (env or {}).items():
        if (
            isinstance(value, str)
            and len(value) >= _SECRET_MIN_CHARS
            and is_secret_key(key)
            and value not in values
        ):
            values.append(value)
    return values


def _redact(text: str, env) -> str:
    if not text:
        return text
    out = text
    for value in _secret_values(env):
        out = out.replace(value, "***")
    return _TOKEN_RE.sub("***", out)


def redact(text: str, env) -> str:
    """Replace secret environment values and token-shaped strings with ``***``."""
    return _redact(text, env)


def _secret_value_in(element: str, env) -> str | None:
    for key, value in (env or {}).items():
        if (
            isinstance(value, str)
            and len(value) >= _SECRET_MIN_CHARS
            and is_secret_key(key)
            and value in element
        ):
            return key
    return None


def _visible_action(text: str, env) -> str:
    longest = max((len(value) for value in _secret_values(env)), default=0)
    window = ACTION_CHARS + max(0, longest - 1)
    return _redact(text[:window], env)[:ACTION_CHARS]


def _stream_flag_error(harness: str, cmd: list[str]) -> str | None:
    if harness == "claude":
        found = None
        for i, word in enumerate(cmd):
            if word == "--output-format" and i + 1 < len(cmd):
                found = cmd[i + 1]
            elif word.startswith("--output-format="):
                found = word.split("=", 1)[1]
        if found != "stream-json":
            return "claude argv needs --output-format stream-json"
        if "--verbose" not in cmd:
            return "claude argv needs --verbose"
        return None
    if "--json" not in cmd:
        return "codex argv needs --json"
    return None


def _declared_model(cmd: list[str]) -> str | None:
    declared = None
    for i, word in enumerate(cmd):
        if word == "--model" and i + 1 < len(cmd):
            declared = cmd[i + 1]
        elif word.startswith("--model="):
            declared = word.split("=", 1)[1]
    return declared


def _git(args: list[str], cwd: str, what: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
            env={k: v for k, v in os.environ.items() if k not in _GIT_ENV},
        )
    except subprocess.TimeoutExpired as e:
        raise WorkerError(f"{what} timed out after {GIT_TIMEOUT_SECONDS}s") from e
    except OSError as e:
        raise WorkerError(f"{what} failed: {e}") from e


def _git_reason(result: subprocess.CompletedProcess) -> str:
    return (
        (result.stderr or "").strip()
        or (result.stdout or "").strip()
        or f"exit {result.returncode}"
    )


def check_start(
    harness: str, model: str | None, effort: str | None, cmd: list[str], cwd: str, env
) -> dict:
    """Validate a worker start and return the record's ``worker`` block, or raise `WorkerError`."""
    if harness not in HARNESSES:
        raise WorkerError(
            f"unknown worker harness {harness!r}; expected one of {', '.join(HARNESSES)}"
        )
    if not model:
        raise WorkerError("worker needs a model: pass --model")
    flag_error = _stream_flag_error(harness, cmd)
    if flag_error:
        raise WorkerError(flag_error)
    declared = _declared_model(cmd)
    if declared is not None and declared != model:
        raise WorkerError(f"argv runs model {declared} but --model says {model}")
    for i, element in enumerate(cmd):
        if redact(element, env) == element:
            continue
        key = _secret_value_in(element, env)
        if key is not None:
            raise WorkerError(f"argv[{i}] carries the value of secret variable {key}")
        raise WorkerError(f"argv[{i}] carries a token-shaped string")

    what = f"git -C {cwd} rev-parse"
    result = _git(
        [
            "-C",
            cwd,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-dir",
            "--git-common-dir",
        ],
        cwd,
        what,
    )
    if result.returncode != 0:
        raise WorkerError(
            f"worker cwd must be inside a linked git worktree: {cwd}: {_git_reason(result)}"
        )
    lines = result.stdout.splitlines()
    if len(lines) < 3:
        raise WorkerError(
            f"worker cwd must be inside a linked git worktree: {cwd}: unexpected git output"
        )
    toplevel, git_dir, common_dir = lines[0], lines[1], lines[2]
    if os.path.realpath(git_dir) == os.path.realpath(common_dir):
        raise WorkerError(
            f"worker cwd {cwd} is a main checkout, not a linked worktree (git worktree add)"
        )
    head = _git(
        ["-C", toplevel, "rev-parse", "HEAD"], toplevel, f"git -C {toplevel} rev-parse HEAD"
    )
    if head.returncode != 0:
        raise WorkerError(f"worker cwd {cwd}: cannot read HEAD: {_git_reason(head)}")
    return {
        "harness": harness,
        "binary": os.path.basename(cmd[0]) if cmd else "",
        "model": model,
        "effort": effort or None,
        "worktree": toplevel,
        "base": head.stdout.strip(),
    }


def _text(value: object) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _action_text(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ")


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _basename(value: object) -> str:
    return os.path.basename(_text(value))


def _claude_action(name: str, inp: dict) -> str:
    if name == "Bash":
        return _action_text(f"Bash: {_text(inp.get('command'))}")
    if name in _FILE_PATH_TOOLS:
        path = (
            inp.get("file_path") if inp.get("file_path") is not None else inp.get("notebook_path")
        )
        return _action_text(f"{name}: {_basename(path)}")
    if name in _SEARCH_TOOLS:
        return _action_text(f"{name}: {_text(inp.get('pattern'))}")
    if name in _AGENT_TOOLS:
        return _action_text(f"{name}: {_text(inp.get('description'))}")
    first = next((value for value in inp.values() if isinstance(value, str)), None)
    return _action_text(f"{name}: {first}" if first is not None else name)


def _claude_tool_use(block: dict, counters: dict) -> None:
    name = _text(block.get("name")) or "?"
    inp = block.get("input")
    counters["tool_calls"][name] = counters["tool_calls"].get(name, 0) + 1
    counters["tool_calls_total"] += 1
    counters["last_action"] = _claude_action(name, inp if isinstance(inp, dict) else {})
    counters["actions_seen"] += 1


def _claude_usage(message: dict, counters: dict) -> None:
    usage = message.get("usage")
    if isinstance(usage, dict):
        counters["context_tokens"] = (
            _int(usage.get("input_tokens"))
            + _int(usage.get("cache_creation_input_tokens"))
            + _int(usage.get("cache_read_input_tokens"))
        )


def _feed_claude(obj: dict, counters: dict) -> None:
    kind = obj.get("type")
    if kind == "system" and obj.get("subtype") == "init":
        counters["session_id"] = obj.get("session_id")
        return
    if kind == "assistant":
        message = obj.get("message")
        if not isinstance(message, dict):
            return
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                _claude_tool_use(block, counters)
        _claude_usage(message, counters)
        return
    if kind == "result":
        cost = _number(obj.get("total_cost_usd"))
        if cost is not None:
            counters["cost_usd"] = cost
        counters["turns"] = _int(obj.get("num_turns"))
        usage = obj.get("usage")
        if isinstance(usage, dict):
            counters["tokens_in"] = (
                _int(usage.get("input_tokens"))
                + _int(usage.get("cache_creation_input_tokens"))
                + _int(usage.get("cache_read_input_tokens"))
            )
            counters["tokens_out"] = _int(usage.get("output_tokens"))
        counters["result"] = "error" if obj.get("is_error") else "success"


def _codex_key(itype: str, item: dict) -> str:
    if itype == "command_execution":
        return "shell"
    if itype == "file_change":
        return "file_change"
    if itype == "mcp_tool_call":
        return f"mcp:{_text(item.get('server'))}.{_text(item.get('tool'))}"
    if itype == "web_search":
        return "web_search"
    if itype == "collab_tool_call":
        return f"collab:{_text(item.get('tool'))}"
    return itype


def _codex_action(itype: str, item: dict) -> str:
    if itype == "command_execution":
        return _action_text(f"shell: {_text(item.get('command'))}")
    if itype == "file_change":
        changes = item.get("changes")
        changes = changes if isinstance(changes, list) else []
        first = changes[0].get("path") if changes and isinstance(changes[0], dict) else ""
        text = f"file_change: {_basename(first)}"
        if len(changes) > 1:
            text += f" (+{len(changes) - 1} more)"
        return _action_text(text)
    if itype == "mcp_tool_call":
        return _action_text(f"mcp: {_text(item.get('server'))}.{_text(item.get('tool'))}")
    if itype == "web_search":
        return _action_text(f"web_search: {_text(item.get('query'))}")
    if itype == "collab_tool_call":
        return _action_text(f"collab: {_text(item.get('tool'))}")
    return _action_text(itype)


def _feed_codex(obj: dict, counters: dict) -> None:
    kind = obj.get("type")
    if kind == "thread.started":
        counters["session_id"] = obj.get("thread_id")
        return
    item = obj.get("item")
    item = item if isinstance(item, dict) else {}
    itype = _text(item.get("type"))
    if kind == "item.started":
        if itype not in _SKIPPED_ITEMS:
            counters["last_action"] = _codex_action(itype, item)
            counters["actions_seen"] += 1
        return
    if kind == "item.completed":
        if itype not in _SKIPPED_ITEMS:
            key = _codex_key(itype, item)
            counters["tool_calls"][key] = counters["tool_calls"].get(key, 0) + 1
            counters["tool_calls_total"] += 1
        return
    if kind == "turn.completed":
        usage = obj.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        counters["tokens_in"] += _int(usage.get("input_tokens"))
        counters["tokens_out"] += _int(usage.get("output_tokens"))
        counters["turns"] += 1
        counters["result"] = "success"
        return
    if kind in ("turn.failed", "error"):
        counters["result"] = "error"


def _fresh_counters(counters: dict) -> dict:
    counters.setdefault("session_id", None)
    counters.setdefault("last_action", None)
    counters.setdefault("context_tokens", None)
    counters.setdefault("tokens_in", 0)
    counters.setdefault("tokens_out", 0)
    counters.setdefault("turns", 0)
    counters.setdefault("tool_calls", {})
    counters.setdefault("tool_calls_total", 0)
    counters.setdefault("cost_usd", None)
    counters.setdefault("result", None)
    counters.setdefault("unparsed_lines", 0)
    counters.setdefault("actions_seen", 0)
    if not isinstance(counters["tool_calls"], dict):
        counters["tool_calls"] = {}
    return counters


def feed_lines(harness: str, lines: list[str], counters: dict) -> dict:
    """Parse complete JSONL lines of `harness` into `counters`; pure, no clock read."""
    counters = _fresh_counters(counters)
    feed = _feed_claude if harness == "claude" else _feed_codex
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            counters["unparsed_lines"] += 1
            continue
        if not isinstance(obj, dict):
            counters["unparsed_lines"] += 1
            continue
        feed(obj, counters)
    return counters


def sidecar_path(meta: dict) -> Path:
    return Path(meta["log_path"]).parent / f"{meta['name']}.worker"


def _fresh_state() -> dict:
    return {
        "inode": None,
        "offset": 0,
        "counters": _fresh_counters({}),
        "last_action_ts": None,
        "diff": {
            "ts": None,
            "files_changed": None,
            "lines_added": None,
            "lines_removed": None,
            "error": None,
        },
        "cpu": {"ticks": None, "ts": None},
        "final": False,
        "view": None,
    }


def _load_state(path: Path) -> dict:
    try:
        with open(path) as fh:
            state = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return _fresh_state()
    if not isinstance(state, dict):
        return _fresh_state()
    fresh = _fresh_state()
    fresh.update(state)
    if not isinstance(fresh.get("counters"), dict):
        fresh["counters"] = _fresh_counters({})
    if not isinstance(fresh.get("diff"), dict):
        fresh["diff"] = _fresh_state()["diff"]
    if not isinstance(fresh.get("cpu"), dict):
        fresh["cpu"] = _fresh_state()["cpu"]
    return fresh


def _write_state(path: Path, state: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def _read_log(path: Path, state: dict, harness: str, ended: bool) -> float | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    counters = state["counters"]
    if state.get("inode") != stat.st_ino or stat.st_size < state.get("offset", 0):
        state["inode"] = stat.st_ino
        state["offset"] = 0
        counters = _fresh_counters({})
        state["counters"] = counters
        before = 0
    else:
        before = _int(counters.get("actions_seen"))
    lines: list[str] = []
    try:
        with open(path, "rb") as fh:
            fh.seek(state["offset"])
            chunk = fh.read(READ_CAP_BYTES)
    except OSError:
        return stat.st_mtime
    end = chunk.rfind(b"\n")
    if ended and state["offset"] + len(chunk) >= stat.st_size:
        end = len(chunk) - 1
    if end >= 0:
        complete = chunk[: end + 1]
        state["offset"] += len(complete)
        lines = complete.decode("utf-8", "replace").splitlines()
    feed_lines(harness, lines, counters)
    if _int(counters.get("actions_seen")) > before:
        state["last_action_ts"] = stat.st_mtime
    return stat.st_mtime


def _numstat(worktree: str, base: str) -> tuple[int, int, int]:
    result = _git(
        ["-C", worktree, "diff", "--numstat", base],
        worktree,
        f"git diff --numstat {base}",
    )
    if result.returncode != 0:
        raise WorkerError(f"git diff --numstat {base} failed: {_git_reason(result)}")
    files = added = removed = 0
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        if parts[0].isdigit():
            added += int(parts[0])
        if parts[1].isdigit():
            removed += int(parts[1])
    return files, added, removed


def _untracked(worktree: str) -> tuple[int, int]:
    result = _git(
        ["-C", worktree, "ls-files", "--others", "--exclude-standard", "-z"],
        worktree,
        "git ls-files --others --exclude-standard",
    )
    if result.returncode != 0:
        raise WorkerError(f"git ls-files --others --exclude-standard failed: {_git_reason(result)}")
    files = added = 0
    root = Path(worktree)
    for name in result.stdout.split("\0"):
        if not name:
            continue
        files += 1
        path = root / name
        try:
            if path.stat().st_size > UNTRACKED_FILE_CAP_BYTES:
                continue
            with open(path, "rb") as fh:
                added += fh.read().count(b"\n")
        except OSError:
            continue
    return files, added


def _diff_counts(worktree: str, base: str) -> tuple[int, int, int]:
    files, added, removed = _numstat(worktree, base)
    extra_files, extra_added = _untracked(worktree)
    return files + extra_files, added + extra_added, removed


def _state_word(age: float, cpu_grew: bool | None) -> str:
    if age < QUIET_SECONDS:
        return "active"
    if cpu_grew is True:
        return "busy"
    if age >= STALL_SECONDS and cpu_grew is False:
        return "stalled"
    return "quiet"


def _view(meta: dict, state: dict, heartbeat_ts: float | None, behind: int) -> dict:
    counters = state["counters"]
    block = meta["worker"]
    age = None
    if heartbeat_ts is not None:
        age = max(0, int(core.now() - heartbeat_ts))
    last_action = counters.get("last_action")
    diff = state["diff"]
    return {
        "harness": block.get("harness"),
        "binary": block.get("binary"),
        "model": block.get("model"),
        "effort": block.get("effort"),
        "worktree": block.get("worktree"),
        "base": block.get("base"),
        "state": state["state_word"],
        "heartbeat_ts": heartbeat_ts,
        "heartbeat_age_s": age,
        "last_action": last_action or None,
        "last_action_ts": state.get("last_action_ts"),
        "session_id": counters.get("session_id"),
        "context_tokens": counters.get("context_tokens"),
        "tokens_in": counters.get("tokens_in"),
        "tokens_out": counters.get("tokens_out"),
        "turns": counters.get("turns"),
        "tool_calls": dict(counters.get("tool_calls") or {}),
        "tool_calls_total": _int(counters.get("tool_calls_total")),
        "files_changed": diff.get("files_changed"),
        "lines_added": diff.get("lines_added"),
        "lines_removed": diff.get("lines_removed"),
        "diff_ts": diff.get("ts"),
        "diff_error": diff.get("error"),
        "cost_usd": counters.get("cost_usd"),
        "result": counters.get("result"),
        "unparsed_lines": _int(counters.get("unparsed_lines")),
        "behind_bytes": behind,
    }


def snapshot(meta: dict, env=None) -> dict:
    """Build the live view of a worker job from its log stream, worktree diff and process state."""
    env = os.environ if env is None else env
    path = sidecar_path(meta)
    ended = meta.get("status") in TERMINAL and not session_unsettled(meta)
    state = _load_state(path)
    if state.get("final"):
        if ended:
            return state["view"]
        state = _fresh_state()

    block = meta["worker"]
    harness = block.get("harness")
    now = core.now()
    logp = Path(meta.get("log_path") or "")
    heartbeat_ts = _read_log(logp, state, harness, ended)
    counters = state["counters"]
    if counters.get("last_action") is not None:
        counters["last_action"] = _visible_action(counters["last_action"], env)
    behind = 0
    try:
        behind = max(0, logp.stat().st_size - _int(state.get("offset")))
    except OSError:
        behind = 0

    diff = state["diff"]
    worktree = block.get("worktree")
    if ended or diff.get("ts") is None or now - diff["ts"] >= DIFF_TTL_SECONDS:
        if not worktree or not os.path.isdir(worktree):
            diff["error"] = f"worktree {worktree} no longer exists"
        else:
            try:
                files, added, removed = _diff_counts(worktree, block.get("base"))
            except (WorkerError, OSError) as e:
                diff["error"] = str(e)
            else:
                diff.update(
                    files_changed=files,
                    lines_added=added,
                    lines_removed=removed,
                    ts=now,
                    error=None,
                )

    ticks = None
    if ended:
        state["state_word"] = "ended"
    else:
        cpu = state["cpu"]
        ticks = procfs.session_cpu_ticks(meta)
        stored = cpu.get("ticks")
        cpu_grew = (
            ticks > stored
            if ticks is not None and isinstance(stored, int) and ticks >= stored
            else None
        )
        cpu["ticks"] = ticks
        cpu["ts"] = now
        clock_from = heartbeat_ts if heartbeat_ts is not None else meta.get("start_ts")
        age = max(0.0, now - clock_from) if isinstance(clock_from, (int, float)) else 0.0
        state["state_word"] = _state_word(age, cpu_grew)

    view = _view(meta, state, heartbeat_ts, behind)
    if ended and behind == 0:
        state["final"] = True
        state["view"] = view
    if ended or ticks is not None:
        _write_state(path, state)
    return view
