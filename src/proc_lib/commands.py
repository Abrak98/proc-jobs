# spec: specs/proc_lib/commands.spec.md
"""proc engine — the `cmd_*` subcommand implementations behind `proc`.

Exit codes are defined in :mod:`proc_lib.registry`, which carries the table.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import sys
import time
import types
from datetime import datetime
from pathlib import Path

from proc_lib import cost
from proc_lib.corelink import core
from proc_lib.procfs import (
    is_alive,
    session_alive,
    session_members,
)
from proc_lib.registry import (
    ENV_JOB_NAME,
    EXIT_HOOK_MISSING,
    EXIT_JOB_FAILED,
    EXIT_KILL_SURVIVORS,
    EXIT_LAUNCHER,
    EXIT_NOTFOUND,
    EXIT_USAGE,
    EXIT_WAIT_TIMEOUT,
    EXITED,
    FOLLOW_HARD_CAP_SECONDS,
    KILLED,
    LIVE,
    LOCK_SECONDS,
    RUNNING,
    SCHEDULED,
    TERMINAL,
    all_metas,
    archive_record,
    current_record,
    ensure_base,
    history_day_folders,
    history_record,
    history_root,
    index_locked,
    iso_utc,
    live_entry,
    live_index,
    load_record,
    log_path,
    meta_path,
    rc_path,
    read_json,
    read_rc,
    read_rc_file,
    rebuild_index,
    reconcile,
    reconcile_and_save,
    save_record,
    schedenv_path,
    session_add,
    session_names,
    utc_day,
    write_index,
)
from proc_lib.render import (
    cmd_str,
    elapsed,
    error_line,
    iso_short,
    job_succeeded,
    list_json,
    status_json,
    status_lines,
    verdict_line,
)
from proc_lib.spawn import (
    LaunchError,
    drop_schedenv,
    masked_env,
    owner_from_env,
    parse_env,
    read_schedenv,
    run_spec,
    set_next_run,
    spawn_job,
    write_schedenv,
)

__all__ = [
    "cmd_archive",
    "cmd_clean",
    "cmd_hook",
    "cmd_kill",
    "cmd_launch_due",
    "cmd_launcher",
    "cmd_list",
    "cmd_logs",
    "cmd_reindex",
    "cmd_reschedule",
    "cmd_rm",
    "cmd_start",
    "cmd_status",
    "cmd_wait",
]


def _parse_zoned(text: str, flag: str = "--at") -> float:
    msg = (
        f"{flag} expects an ISO 8601 time with a zone (2026-10-23T13:19:00Z, ...+03:00), "
        f"got {text!r}"
    )
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(msg) from None
    if when.tzinfo is None:
        raise ValueError(msg)
    return when.timestamp()


def _parse_at(text: str) -> float:
    return _parse_zoned(text, "--at")


_LINE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})")


def _line_time(line: str) -> float | None:
    mt = _LINE_TIME.match(line)
    if mt is None:
        return None
    try:
        return _parse_zoned(mt.group(0))
    except ValueError:
        return None


def _since_filter(lines: list[str], since: float, mtime: float) -> list[str]:
    times = [_line_time(ln) for ln in lines]
    if all(t is None for t in times):
        return lines if mtime > since else []
    kept: list[str] = []
    cur: float | None = None
    for ln, t in zip(lines, times, strict=True):
        if t is not None:
            cur = t
        if cur is not None and cur > since:
            kept.append(ln)
    return kept


def _ensure_launcher() -> bool:
    from proc_lib import launcher

    try:
        launcher.ensure(core.BASE)
    except launcher.LauncherError as e:
        error_line(f"scheduled start needs a launcher and none works: {e}")
        return False
    return True


def _ensure_claude_hook() -> None:
    from proc_lib import hook_judge

    note = hook_judge.ensure(core.BASE)
    if note:
        print(note, file=sys.stderr)


def _note_session(meta: dict) -> None:
    session = (meta.get("owner") or {}).get("session")
    if session:
        session_add(session, meta["name"])


def cmd_start(args) -> int:
    name = args.name
    cmd = args.cmd
    if not cmd:
        error_line("no command given after '--'")
        return EXIT_USAGE
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        error_line("no command given after '--'")
        return EXIT_USAGE

    cwd = args.cwd or os.getcwd()
    if not os.path.isdir(cwd):
        error_line(f"cwd does not exist: {cwd}")
        return EXIT_USAGE
    _ensure_claude_hook()

    try:
        job_env = parse_env(getattr(args, "env", None) or [])
    except ValueError as e:
        error_line(str(e))
        return EXIT_USAGE

    at = getattr(args, "at", None)
    at_ts = None
    if at is not None:
        try:
            at_ts = _parse_at(at)
        except ValueError as e:
            error_line(str(e))
            return EXIT_USAGE
        if not _ensure_launcher():
            return EXIT_LAUNCHER
    heavy = bool(getattr(args, "heavy", False))
    force_concurrent = bool(getattr(args, "force_concurrent", False))
    owner = owner_from_env()

    def op():
        existing = load_record(name)
        if existing is not None:
            existing = reconcile(existing)
            save_record(existing)
            status = existing.get("status")
            if at_ts is not None and status == RUNNING and os.environ.get(ENV_JOB_NAME) == name:
                spec = run_spec(
                    cmd, cwd, args.timeout, masked_env(job_env), heavy, force_concurrent, at_ts
                )
                set_next_run(existing, spec, dict(os.environ) | job_env)
                save_record(existing)
                print(f"'{name}' will run again at {iso_short(at_ts)} once this run ends")
                return 0
            if status == RUNNING:
                error_line(
                    f"job '{name}' is already running (pid {existing.get('pid')}); "
                    f"kill it or choose another name"
                )
                return EXIT_USAGE
            if status == SCHEDULED:
                error_line(
                    f"job '{name}' is already scheduled for "
                    f"{iso_short(existing['scheduled_ts'])}; `proc reschedule {name} --at ...` "
                    f"moves it, `proc kill {name}` cancels it"
                )
                return EXIT_USAGE
            error_line(
                f"job '{name}' already exists with status "
                f"'{status}'; run `proc rm {name}` first "
                f"(won't overwrite its log)"
            )
            return EXIT_USAGE

        if at_ts is not None:
            logp = log_path(name)
            meta = run_spec(
                cmd, cwd, args.timeout, masked_env(job_env), heavy, force_concurrent, at_ts
            ) | {
                "name": name,
                "pid": None,
                "pgid": None,
                "start_ts": None,
                "start_iso": None,
                "pid_starttime": None,
                "status": SCHEDULED,
                "exit_code": None,
                "end_ts": None,
                "log_path": str(logp),
                "rc_path": str(rc_path(name)),
            }
            if owner:
                meta["owner"] = owner
            write_schedenv(name, dict(os.environ) | job_env)
            save_record(meta)
            _note_session(meta)
            _diag(f"scheduled {name} for {iso_short(at_ts)}")
            print(f"scheduled '{name}' for {iso_short(at_ts)}")
            print(f"log: {logp}")
            return 0

        if heavy:
            from proc_lib import heavy_job_lock

            try:
                heavy_job_lock.check_free(name, force_concurrent)
            except heavy_job_lock.HeavyJobBusy as e:
                error_line(str(e))
                return EXIT_USAGE

        try:
            meta = spawn_job(
                name,
                cmd,
                cwd,
                args.timeout,
                heavy,
                os.environ | job_env,
                masked_env(job_env),
            )
        except LaunchError as e:
            error_line(str(e))
            return EXIT_USAGE
        if owner:
            meta["owner"] = owner
        save_record(meta)
        _note_session(meta)
        _diag(f"started {name} pid={meta['pid']} pgid={meta['pgid']}")
        print(f"started '{name}' pid={meta['pid']} pgid={meta['pgid']}")
        print(f"log: {meta['log_path']}")
        return 0

    return core.with_lock(op)


def _diag(message: str) -> None:
    from proc_lib import project_log

    with contextlib.suppress(OSError):
        project_log.configure(core.BASE / "logs")
        project_log.get_logger("commands").info(message)


def cmd_reschedule(args) -> int:
    """Move a scheduled job's start, or let a running job set its own next run
    (same command, cwd, timeout and environment) from inside itself."""
    try:
        at_ts = _parse_at(args.at)
    except ValueError as e:
        error_line(str(e))
        return EXIT_USAGE
    if not _ensure_launcher():
        return EXIT_LAUNCHER
    name = args.name

    def op():
        m = load_record(name)
        if m is None:
            error_line(f"no such job: {name}")
            return EXIT_NOTFOUND
        reconcile(m)
        status = m.get("status")
        if status == SCHEDULED:
            m["scheduled_ts"] = at_ts
            m["scheduled_iso"] = iso_utc(at_ts)
        elif status == RUNNING:
            if os.environ.get(ENV_JOB_NAME) != name:
                error_line(f"job '{name}' is running; only the job itself may set its next run")
                return EXIT_USAGE
            spec = run_spec(
                m["cmd"],
                m["cwd"],
                m.get("timeout"),
                m.get("env") or {},
                bool(m.get("heavy")),
                False,
                at_ts,
            )
            set_next_run(m, spec, dict(os.environ))
        else:
            error_line(f"job '{name}' is {status}; `proc rm {name}` and start it again with --at")
            return EXIT_USAGE
        save_record(m)
        print(f"'{name}' will run at {iso_short(at_ts)}")
        return 0

    return core.with_lock(op)


def _launch_one(name: str, now: float) -> str | None:
    m = load_record(name)
    if m is None:
        core.index_set(name, None)
        return None
    if m.get("status") != SCHEDULED or m["scheduled_ts"] > now:
        core.index_set(name, live_entry(m))
        return None
    if m.get("heavy"):
        from proc_lib import heavy_job_lock

        try:
            heavy_job_lock.check_free(name, bool(m.get("force_concurrent")))
        except heavy_job_lock.HeavyJobBusy as e:
            print(f"deferred '{name}': {e}")
            return None
    try:
        new = spawn_job(
            name,
            m["cmd"],
            m["cwd"],
            m.get("timeout"),
            bool(m.get("heavy")),
            read_schedenv(name),
            m.get("env") or {},
            scope=True,
        )
    except LaunchError as e:
        m.update(status=EXITED, exit_code=None, end_ts=core.now(), launch_error=str(e))
        with open(m["log_path"], "a") as fh:
            fh.write(f"proc: scheduled start failed: {e}\n")
        save_record(m)
        drop_schedenv(name)
        print(f"failed '{name}': {e}")
        return "failed"
    new["scheduled_for"] = m["scheduled_iso"]
    if m.get("owner"):
        new["owner"] = m["owner"]
    save_record(new)
    drop_schedenv(name)
    print(f"launched '{name}' pid={new['pid']}")
    return "launched"


def cmd_launch_due(args) -> int:
    """Start every scheduled job whose time has come, exactly once.

    Run once a minute by the launcher backend (see launcher.py). It finds the work in
    the live index (a few KB), never opening a record that is not due or dead, and
    takes the registry lock only around each state flip. Each flip re-reads its record
    under the lock and acts only if it is still scheduled and due, so two overlapping
    passes can never start the same entry twice. Running jobs whose process has gone
    are finalised here too, which is what removes them from the index when nobody
    else asks about them. The pass ends by writing its cost line (see cost.py)."""
    probe = cost.Probe()
    jobs = live_index()
    entries = len(jobs)
    finalised = 0
    dead = [
        n
        for n, e in jobs.items()
        if e.get("status") == RUNNING and not is_alive(e.get("pid"), e.get("st"))
    ]
    for name in dead:
        core.with_lock(lambda name=name: reconcile_and_save(name))
        finalised += 1
    if dead:
        jobs = live_index()
    now = core.now()
    due = sorted(
        (e.get("scheduled_ts") or 0, n)
        for n, e in jobs.items()
        if e.get("status") == SCHEDULED and (e.get("scheduled_ts") or 0) <= now
    )
    launched = failed = 0
    for _, name in due:
        outcome = core.with_lock(lambda name=name: _launch_one(name, now))
        launched += outcome == "launched"
        failed += outcome == "failed"
    cost.finish_launch_due(
        core.BASE,
        probe,
        entries=entries,
        launched=launched,
        failed=failed,
        finalised=finalised,
        lock_wait_s=LOCK_SECONDS["wait"],
        lock_hold_s=LOCK_SECONDS["hold"],
    )
    return 0


def cmd_launcher(args) -> int:
    """install / status / uninstall the per-minute launcher backend."""
    from proc_lib import launcher

    try:
        if args.action == "install":
            st = launcher.install(core.BASE)
        elif args.action == "uninstall":
            st = launcher.uninstall()
        else:
            st = launcher.status()
    except launcher.LauncherError as e:
        error_line(str(e))
        return EXIT_LAUNCHER
    print(st.line())
    return 0 if st.ok or args.action == "uninstall" else EXIT_LAUNCHER


def cmd_hook(args) -> int:
    """install / uninstall / status of the Claude Code hook, or `unwrap` (the hook itself)."""
    from proc_lib import claude_hook, hook_judge

    if args.action == "unwrap":
        return claude_hook.main()
    dirs = [Path(d) for d in args.config_dir] or hook_judge.default_config_dirs()
    code = 0
    for d in dirs:
        try:
            if args.action == "install":
                st = hook_judge.install(d, core.BASE)
            elif args.action == "uninstall":
                st = hook_judge.uninstall(d, core.BASE)
            else:
                st = hook_judge.status(d)
        except (OSError, ValueError) as e:
            error_line(f"{hook_judge.settings_path(d)}: {e}")
            return EXIT_USAGE
        print(st.line())
        if args.action != "uninstall" and not st.installed:
            code = EXIT_HOOK_MISSING
    return code


def _entry_meta(name: str, e: dict) -> dict:
    meta = {
        "name": name,
        "status": e.get("status"),
        "pid": e.get("pid"),
        "pid_starttime": e.get("st"),
        "owner": e.get("owner") or {},
        "start_ts": e.get("start"),
    }
    if e.get("status") == SCHEDULED:
        meta["scheduled_ts"] = e.get("scheduled_ts")
    return meta


def _list_source(args, from_records: bool) -> tuple[list[dict], set[str]]:
    session = getattr(args, "session", None)
    want: set[str] = set()
    if getattr(args, "running", False):
        want.add(RUNNING)
    if getattr(args, "scheduled", False):
        want.add(SCHEDULED)
    if session and not want:
        names = session_names(session)
        return [m for n in names if (m := load_record(n)) is not None], want
    if getattr(args, "all", False) and not want:
        return all_metas(history=True), want
    if not want:
        want = set(LIVE)
    entries = {
        n: e
        for n, e in live_index().items()
        if e.get("status") in want
        and (not session or (e.get("owner") or {}).get("session") == session)
    }
    if from_records:
        return [m for n in entries if (m := load_record(n)) is not None], want
    return [_entry_meta(n, e) for n, e in entries.items()], want


def _settle(metas: list[dict]) -> list[dict]:
    stale = [
        m["name"]
        for m in metas
        if m.get("status") == RUNNING and not is_alive(m.get("pid"), m.get("pid_starttime"))
    ]
    if not stale:
        return metas

    def op():
        return {n: reconcile_and_save(n) for n in stale}

    fresh = core.with_lock(op)
    return [fresh.get(m["name"]) or m for m in metas]


def cmd_reindex(args) -> int:
    """Rebuild the live index and the per-session lists from every record."""
    jobs = core.with_lock(rebuild_index)
    print(f"reindexed: {len(jobs)} live job(s)")
    return 0


def _exited_since(hours: float) -> list[dict]:
    dead = [
        n
        for n, e in live_index().items()
        if e.get("status") == RUNNING and not is_alive(e.get("pid"), e.get("st"))
    ]
    if dead:
        core.with_lock(lambda: [reconcile_and_save(n) for n in dead])
    cutoff = core.now() - hours * 3600
    first = utc_day(cutoff)
    metas = []
    seen: set[str] = set()
    folders = [core.BASE] + [
        history_root() / d for d in reversed(history_day_folders()) if d >= first
    ]
    for folder in folders:
        with os.scandir(folder) as it:
            for e in it:
                if (
                    not e.name.endswith(".json")
                    or e.name.startswith(".")
                    or e.stat().st_mtime < cutoff
                ):
                    continue
                m = read_json(Path(e.path))
                if not m or m.get("name") in seen:
                    continue
                if m.get("status") in TERMINAL and (m.get("end_ts") or 0) >= cutoff:
                    seen.add(m.get("name"))
                    metas.append(m)
    return metas


def _list_exited(args) -> list[dict] | None:
    since = getattr(args, "since", None)
    clash = [
        f
        for f in ("all", "running", "scheduled", "session")
        if getattr(args, f, None) not in (None, False)
    ]
    if getattr(args, "exited", False):
        if since is None or since <= 0:
            error_line("--exited needs --since HOURS (a positive number)")
            return None
        if clash:
            error_line(f"--exited cannot be combined with --{clash[0]}")
            return None
        return _exited_since(since)
    if since is not None:
        error_line("--since belongs to --exited")
        return None
    return []


def cmd_list(args) -> int:
    as_json = getattr(args, "json", False)
    full = getattr(args, "full", False)
    exited = getattr(args, "exited", False)
    if exited or getattr(args, "since", None) is not None:
        metas = _list_exited(args)
        if metas is None:
            return EXIT_USAGE
        want: set[str] = set()
    else:
        metas, want = _list_source(args, from_records=full or not as_json)
        metas = _settle(metas)
    if want:
        metas = [m for m in metas if m.get("status") in want]

    def sort_key(m):
        status = m.get("status")
        if status == RUNNING:
            return (0, -(m.get("start_ts") or 0))
        if status == SCHEDULED:
            return (1, m["scheduled_ts"])
        return (2, -(m.get("start_ts") or 0))

    metas.sort(key=sort_key)
    if as_json:
        render = status_json if full else list_json
        print(json.dumps([render(m) for m in metas], indent=2 if full else None))
        return 0
    if not metas:
        print("no jobs")
        return 0

    rows = []
    for m in metas:
        cmd = cmd_str(m)
        if len(cmd) > 50:
            cmd = cmd[:47] + "..."
        to = m.get("timeout")
        rows.append(
            [
                m.get("name", "?"),
                str(m.get("pid") or "-"),
                m.get("status", "?"),
                elapsed(m),
                ("-" if to is None else f"{to}s"),
                iso_short(m["scheduled_ts"]) if m.get("status") == SCHEDULED else "-",
                cmd,
            ]
        )
    headers = ["NAME", "PID", "STATUS", "ELAPSED", "TIMEOUT", "START", "CMD"]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    fmt = "  ".join("{:<" + str(w) + "}" for w in widths)
    print(fmt.format(*headers))
    for r in rows:
        print(fmt.format(*r))
    return 0


def cmd_status(args) -> int:
    m = current_record(args.name)
    if m is None:
        error_line(f"no such job: {args.name}")
        return EXIT_NOTFOUND
    if getattr(args, "json", False):
        print(json.dumps(status_json(m), indent=2))
    else:
        print("\n".join(status_lines(m)))
    return 0


def cmd_logs(args) -> int:
    m = load_record(args.name)
    if m is None:
        error_line(f"no such job: {args.name}")
        return EXIT_NOTFOUND
    logp = Path(m.get("log_path") or log_path(args.name))
    if not logp.exists():
        error_line(f"no log file for job: {args.name}")
        return EXIT_NOTFOUND

    since_ts = None
    if getattr(args, "since", None) is not None:
        try:
            since_ts = _parse_zoned(args.since, "--since")
        except ValueError as e:
            error_line(str(e))
            return EXIT_USAGE

    def _initial(lines: list[str]) -> list[str]:
        if since_ts is not None:
            lines = _since_filter(lines, since_ts, logp.stat().st_mtime)
        if args.tail is not None and args.tail >= 0:
            lines = lines[-args.tail :] if args.tail else []
        return lines

    if not args.follow:
        with open(logp, errors="replace") as fh:
            lines = fh.readlines()
        lines = _initial(lines)
        sys.stdout.write("".join(lines))
        if lines and not lines[-1].endswith("\n"):
            sys.stdout.write("\n")
        return 0

    started = core.now()
    with open(logp, errors="replace") as fh:
        if args.tail is not None or since_ts is not None:
            sys.stdout.write("".join(_initial(fh.readlines())))
            sys.stdout.flush()
        else:
            sys.stdout.write(fh.read())
            sys.stdout.flush()
        while True:
            chunk = fh.read()
            if chunk:
                sys.stdout.write(chunk)
                sys.stdout.flush()
            cur = current_record(args.name)
            status = cur.get("status") if cur else None
            if status in TERMINAL:
                tail = fh.read()
                if tail:
                    sys.stdout.write(tail)
                    sys.stdout.flush()
                print(f"\n-- job {status} --", file=sys.stderr)
                return 0
            if core.now() - started > FOLLOW_HARD_CAP_SECONDS:
                print("\n-- follow auto-stopped after 600s cap --", file=sys.stderr)
                return EXIT_WAIT_TIMEOUT
            time.sleep(0.5)


def cmd_wait(args) -> int:
    m = load_record(args.name)
    if m is None:
        error_line(f"no such job: {args.name}")
        return EXIT_NOTFOUND
    deadline = core.now() + (args.timeout if args.timeout is not None else 3600)
    while True:
        cur = current_record(args.name)
        if cur is None:
            error_line(f"no such job: {args.name}")
            return EXIT_NOTFOUND
        status = cur.get("status")
        if status in TERMINAL:
            print(verdict_line(cur))
            return 0 if job_succeeded(cur) else EXIT_JOB_FAILED
        if core.now() >= deadline:
            print(f"{verdict_line(cur)} (wait timed out)")
            return EXIT_WAIT_TIMEOUT
        time.sleep(0.5)


def cmd_kill(args) -> int:
    def op():
        m = load_record(args.name)
        if m is None:
            return ("notfound", None)
        before = m.get("status")
        reconcile(m)
        if m.get("status") != before:
            save_record(m)
        if m.get("status") in TERMINAL:
            return ("already", m)
        if m.get("status") == SCHEDULED:
            m.update(status=KILLED, end_ts=core.now())
            save_record(m)
            drop_schedenv(args.name)
            return ("cancelled", m)
        if m.pop("next_run", None):
            drop_schedenv(args.name)
            save_record(m)

        pid = m.get("pid")
        sid = pid
        if not is_alive(pid, m.get("pid_starttime")):
            reconcile(m)
            save_record(m)
            return ("already", m)

        sig = signal.SIGKILL if args.force else signal.SIGTERM
        signaled = core.signal_session(sid, sig)
        if signaled == 0:
            m["status"] = KILLED
            m["end_ts"] = core.now()
            ec = read_rc(m)
            if ec is not None:
                m["exit_code"] = ec
            save_record(m)
            return ("gone", m)
        return ("signaled", m, sig)

    res = core.with_lock(op)
    tag = res[0]
    _diag(f"kill {args.name}: {tag}")
    if tag == "notfound":
        error_line(f"no such job: {args.name}")
        return EXIT_NOTFOUND
    if tag == "already":
        m = res[1]
        ec = m.get("exit_code")
        print(f"{args.name}: already {m.get('status')} (exit_code={ec})")
        return 0
    if tag == "gone":
        print(f"{args.name}: process already gone -> marked killed")
        return 0
    if tag == "cancelled":
        print(f"{args.name}: scheduled start cancelled")
        return 0

    m = res[1]
    sig = res[2]
    sid = m.get("pid")

    if sig == signal.SIGTERM:
        deadline = core.now() + core.KILL_GRACE_SECONDS
        while core.now() < deadline:
            if not session_alive(sid):
                break
            core.signal_session(sid, signal.SIGTERM)
            time.sleep(0.2)
    for _ in range(core.KILL_DRAIN_POLLS):
        if not session_alive(sid):
            break
        core.signal_session(sid, signal.SIGKILL)
        time.sleep(0.1)

    def finalize():
        cur = load_record(args.name) or m
        if cur.pop("next_run", None):
            drop_schedenv(args.name)
        survivors = session_members(sid)
        if survivors:
            cur["kill_survivors"] = survivors
            save_record(cur)
            return survivors
        cur.pop("kill_survivors", None)
        cur["status"] = KILLED
        cur["end_ts"] = core.now()
        ec, job_cost = read_rc_file(cur)
        if ec is not None:
            cur["exit_code"] = ec
        if job_cost:
            cur["cost"] = job_cost
        save_record(cur)
        return []

    survivors = core.with_lock(finalize)
    if survivors:
        error_line(
            f"{args.name}: NOT killed - session {sid} still has live members "
            f"after SIGKILL: pids {', '.join(map(str, survivors))}"
        )
        return EXIT_KILL_SURVIVORS
    print(f"{args.name}: killed (sid {sid})")
    return 0


def _job_files(name: str, m: dict | None) -> list[Path]:
    hp = history_record(name)
    homes = [core.BASE] + ([hp.parent] if hp else [])
    files = [meta_path(name)] + ([hp] if hp else [])
    files += [Path(m[k]) for k in ("log_path", "rc_path") if m and m.get(k)]
    for h in homes:
        files += [h / f"{name}.log", h / f"{name}.rc", h / f"{name}.rss"]
    return list(dict.fromkeys(files))


def _rm_one(name: str, force: bool) -> int:
    def op():
        m = load_record(name)
        if m is None:
            return ("notfound", None)
        before = m.get("status")
        reconcile(m)
        if m.get("status") != before:
            save_record(m)
        if m.get("status") == RUNNING and not force:
            return ("running", m)
        return ("ok", m)

    res = core.with_lock(op)
    tag, m = res
    if tag == "notfound":
        error_line(f"no such job: {name}")
        return EXIT_NOTFOUND
    if tag == "running":
        error_line(
            f"job '{name}' is still running; use `proc kill {name}` "
            f"first or `proc rm --force {name}`"
        )
        return EXIT_USAGE

    if m.get("status") == RUNNING and force:
        kargs = types.SimpleNamespace(name=name, force=True)
        krc = cmd_kill(kargs)
        if krc not in (0, EXIT_NOTFOUND):
            return krc

    def do_remove():
        hlock = core.BASE / "heavy_job" / f"{name}.lock"
        for f in (*_job_files(name, m), hlock, schedenv_path(name)):
            try:
                f.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                error_line(f"could not remove {f}: {e}")
        core.index_set(name, None)
        return True

    core.with_lock(do_remove)
    print(f"removed '{name}'")
    return 0


def cmd_rm(args) -> int:
    names = args.name if isinstance(args.name, list) else [args.name]
    worst = 0
    for name in names:
        rc = _rm_one(name, args.force)
        if rc != 0 and worst == 0:
            worst = rc
    return worst


def cmd_clean(args) -> int:
    """Remove terminal jobs whose end is older than the cutoff (default 24 h).

    The scan reads records without the registry lock; each removal re-reads its record
    under the lock and removes it only if it is still terminal and old, so the lock is
    held per removal, not for the whole scan. Only records stored as terminal are
    considered: a job still marked running is the reconcile's business (launch-due
    finalises it within a minute)."""
    hours = args.older_than if args.older_than is not None else 24
    cutoff = core.now() - hours * 3600

    def expired(m) -> bool:
        if not m or m.get("status") not in TERMINAL:
            return False
        return (m.get("end_ts") or m.get("start_ts") or 0) <= cutoff

    def remove(name: str) -> bool:
        m = load_record(name)
        if not expired(m):
            return False
        for f in _job_files(name, m):
            with contextlib.suppress(FileNotFoundError):
                f.unlink()
        core.index_set(name, None)
        return True

    removed = []
    for m in all_metas(history=True):
        if expired(m) and core.with_lock(lambda n=m["name"]: remove(n)):
            removed.append(m["name"])
    print(f"removed {len(removed)} terminal job(s) older than {hours}h")
    for n in removed:
        print(f"  - {n}")
    return 0


def cmd_archive(args) -> int:
    """Move every finished record still in the live folder, with its log and sidecars,
    into its history day folder (records past the retention bound are deleted): the one-time
    move of a registry that grew before history existed, by the same `archive_record` a job's end
    uses. A single pass over the live folder, the lock held per record; a record that
    changed meanwhile (no longer finished) is left."""
    moved: list[str] = []
    ensure_base()

    def one(name: str) -> bool:
        m = read_json(meta_path(name))
        if not m or m.get("status") not in TERMINAL or m.get("name") != name:
            return False
        archive_record(m)
        return True

    with os.scandir(core.BASE) as it:
        names = sorted(e.name[:-5] for e in it if e.name.endswith(".json") and e.is_file())
    for name in names:
        if core.with_lock(lambda name=name: one(name)):
            moved.append(name)

    def forget():
        jobs = index_locked()
        gone = [n for n in moved if n in jobs]
        for n in gone:
            del jobs[n]
        if gone:
            write_index(jobs)

    core.with_lock(forget)
    kept = len(names) - len(moved)
    print(f"archived {len(moved)} finished job(s); live folder keeps {kept} record(s)")
    return 0
