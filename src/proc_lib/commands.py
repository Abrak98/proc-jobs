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
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from proc_lib import cost
from proc_lib.corelink import core
from proc_lib.memory_check import MemoryCheckError, shortfall
from proc_lib.procfs import (
    job_alive,
    job_members,
    session_peak_kb,
)
from proc_lib.registry import (
    ENV_JOB_NAME,
    EXIT_HOOK_MISSING,
    EXIT_JOB_FAILED,
    EXIT_KILL_SURVIVORS,
    EXIT_LAUNCHER,
    EXIT_NO_MEMORY,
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
    confirm_legacy_end,
    current_record,
    ensure_base,
    history_day_folders,
    history_record,
    history_root,
    iso_utc,
    live_entry,
    live_index,
    load_record,
    log_path,
    meta_path,
    rc_path,
    read_json,
    read_rc_file,
    read_record,
    rebuild_index,
    reconcile,
    save_record,
    schedenv_path,
    session_add,
    session_names,
    session_unsettled,
    settle_record,
    utc_day,
    warm_boot_evidence,
)
from proc_lib.render import (
    cmd_str,
    elapsed,
    error_line,
    iso_short,
    job_succeeded,
    list_json,
    peak_text,
    status_json,
    status_lines,
    verdict_line,
    worker_cell,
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


def _inside_job(meta: dict) -> bool:
    return (
        os.environ.get(ENV_JOB_NAME) == meta["name"]
        and os.getsid(0) == meta.get("pid")
        and job_alive(meta) is True
    )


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

    worker = getattr(args, "worker", None)
    model = getattr(args, "model", None)
    effort = getattr(args, "effort", None)
    if (model or effort) and not worker:
        error_line("--model/--effort belong to --worker")
        return EXIT_USAGE
    if worker and getattr(args, "at", None) is not None:
        error_line("--worker cannot be scheduled with --at")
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
    need_mb = getattr(args, "need_mb", None)
    start_anyway = bool(getattr(args, "start_anyway", False))
    if need_mb is not None and need_mb <= 0:
        error_line("--need-mb must be a positive number of MB")
        return EXIT_USAGE
    owner = owner_from_env()

    worker_block = None
    if worker:
        from proc_lib import worker as worker_mod

        try:
            worker_block = worker_mod.check_start(
                worker, model, effort, cmd, cwd, os.environ | job_env
            )
        except worker_mod.WorkerError as e:
            error_line(str(e))
            return EXIT_USAGE

    warm_boot_evidence(name)

    def op():
        existing = load_record(name)
        if existing is not None:
            before = existing.copy()
            reconcile(existing)
            status = existing.get("status")
            if existing != before:
                save_record(existing)
            if at_ts is not None and status == RUNNING and _inside_job(existing):
                spec = run_spec(
                    cmd,
                    cwd,
                    args.timeout,
                    masked_env(job_env),
                    heavy,
                    force_concurrent,
                    at_ts,
                    need_mb,
                    start_anyway,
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
                cmd,
                cwd,
                args.timeout,
                masked_env(job_env),
                heavy,
                force_concurrent,
                at_ts,
                need_mb,
                start_anyway,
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

        if not start_anyway:
            try:
                refusal = shortfall(name, need_mb)
            except MemoryCheckError as e:
                error_line(str(e))
                return EXIT_USAGE
            if refusal:
                error_line(refusal)
                _diag(f"refused {name}: {refusal}")
                return EXIT_NO_MEMORY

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
        if worker_block is not None:
            meta["worker"] = worker_block
        save_record(meta)
        _note_session(meta)
        _diag(f"started {name} pid={meta['pid']} pgid={meta['pgid']}")
        print(f"started '{name}' pid={meta['pid']} pgid={meta['pgid']}")
        print(f"log: {meta['log_path']}")
        if worker_block is not None:
            harness = worker_block["harness"]
            print(f"worker: {harness} {worker_block['model']} in {worker_block['worktree']}")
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
    warm_boot_evidence(name)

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
            if not _inside_job(m):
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
    if not m.get("start_anyway"):
        try:
            refusal = shortfall(name, m.get("need_mb"))
        except MemoryCheckError as e:
            print(f"deferred '{name}': {e}")
            return None
        if refusal:
            print(f"deferred '{name}': {refusal}")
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
    dead = {
        n: e
        for n, e in jobs.items()
        if e.get("status") == RUNNING and job_alive(_entry_meta(n, e)) is False
    }
    for name, entry in dead.items():
        _, applied = core.with_lock(
            lambda name=name, entry=entry: settle_record(name, entry, False, indexed=True)
        )
        finalised += applied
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
    for field in ("pid_ns", "boot_id", "launch_id", "launch_guard"):
        if field in e:
            meta[field] = e[field]
    if e.get("status") == SCHEDULED:
        meta["scheduled_ts"] = e.get("scheduled_ts")
    if e.get("wk"):
        meta["wk"] = e["wk"]
    return meta


def _matches_session(meta: dict, session: str | None) -> bool:
    return not session or (meta.get("owner") or {}).get("session") == session


def _list_source(
    args, from_records: bool, session: str | None
) -> tuple[list[dict], set[str], dict[str, dict] | None]:
    want: set[str] = set()
    if getattr(args, "running", False):
        want.add(RUNNING)
    if getattr(args, "scheduled", False):
        want.add(SCHEDULED)
    if session and not want:
        names = session_names(session)
        return [m for n in names if (m := load_record(n)) is not None], want, None
    if getattr(args, "all", False) and not want:
        return all_metas(history=True), want, None
    if not want:
        want = set(LIVE)
    entries = {
        n: e
        for n, e in live_index().items()
        if e.get("status") in want and _matches_session(e, session)
    }
    if from_records:
        return [m for n in entries if (m := load_record(n)) is not None], want, None
    return [_entry_meta(n, e) for n, e in entries.items()], want, entries


def _settle(metas: list[dict], entries: dict[str, dict] | None = None) -> list[dict]:
    stale = {}
    for meta in metas:
        if session_unsettled(meta):
            alive = job_alive(meta)
            if alive is False or (alive is True and meta.get("status") in TERMINAL):
                name = meta["name"]
                stale[name] = (meta if entries is None else entries[name], alive)
    if not stale:
        return metas

    def op():
        return {
            name: settle_record(name, observed, alive, indexed=entries is not None)[0]
            for name, (observed, alive) in stale.items()
        }

    fresh = core.with_lock(op)
    return [m for meta in metas if (m := fresh.get(meta["name"], meta)) is not None]


def cmd_reindex(args) -> int:
    """Rebuild the live index and the per-session lists from every record."""
    jobs = core.with_lock(rebuild_index)
    print(f"reindexed: {len(jobs)} live job(s)")
    return 0


def _exited_folders(first: str) -> Iterator[Path]:
    yield core.BASE
    for day in reversed(history_day_folders()):
        if day >= first:
            yield history_root() / day


def _exited_since(hours: float) -> list[dict]:
    running = {n: e for n, e in live_index().items() if e.get("status") == RUNNING}
    _settle([_entry_meta(n, e) for n, e in running.items()], running)
    cutoff = core.now() - hours * 3600
    first = utc_day(cutoff)
    metas = []
    seen: set[str] = set()
    for folder in _exited_folders(first):
        try:
            entries = os.scandir(folder)
        except FileNotFoundError:
            continue
        with entries as it:
            for e in it:
                if not e.name.endswith(".json") or e.name.startswith(".") or e.name in seen:
                    continue
                try:
                    if e.stat().st_mtime < cutoff:
                        seen.add(e.name)
                        continue
                except FileNotFoundError:
                    continue
                m = read_record(Path(e.path))
                if m:
                    seen.add(e.name)
                    if m.get("status") in TERMINAL:
                        metas.append(m)
    settled = _settle(metas)
    now = core.now()
    return [
        m
        for m in settled
        if m.get("status") in TERMINAL
        and not session_unsettled(m)
        and m.get("end_ts") is not None
        and now - hours * 3600 <= m["end_ts"] <= now
    ]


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


def _peak_kb(meta: dict) -> int | None:
    if meta.get("status") == RUNNING:
        return session_peak_kb(meta)
    return (meta.get("cost") or {}).get("maxrss_kb")


def cmd_list(args) -> int:
    as_json = getattr(args, "json", False)
    full = getattr(args, "full", False)
    exited = getattr(args, "exited", False)
    session = getattr(args, "session", None)
    if exited or getattr(args, "since", None) is not None:
        metas = _list_exited(args)
        if metas is None:
            return EXIT_USAGE
        want: set[str] = set()
    else:
        metas, want, entries = _list_source(args, full or not as_json, session)
        if session and entries is None:
            metas = [m for m in metas if _matches_session(m, session)]
        metas = _settle(metas, entries)
    if want or session:
        metas = [
            m
            for m in metas
            if (not want or m.get("status") in want) and _matches_session(m, session)
        ]

    def sort_key(m):
        status = m.get("status")
        if status == RUNNING:
            return (0, -(m.get("start_ts") or 0))
        if status == SCHEDULED:
            return (1, m["scheduled_ts"])
        return (2, -(m.get("start_ts") or 0))

    metas.sort(key=sort_key)
    names = [str(m.get("name") or "") for m in metas]
    peaks = {name: _peak_kb(m) for name, m in zip(names, metas, strict=True)}
    views: dict[str, dict] = {}
    for name, m in zip(names, metas, strict=True):
        view = _worker_view(m)
        if view is None and as_json and not full and m.get("wk"):
            worker_meta = load_record(name)
            if worker_meta is not None and _matches_session(worker_meta, session):
                view = _worker_view(worker_meta)
        if view is not None:
            views[name] = view
    if as_json:
        rows_json = [
            status_json(m, views.get(name)) if full else list_json(m, peaks[name], views.get(name))
            for name, m in zip(names, metas, strict=True)
        ]
        print(json.dumps(rows_json, indent=2 if full else None))
        return 0
    if not metas:
        print("no jobs")
        return 0

    rows = []
    for name, m in zip(names, metas, strict=True):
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
                peak_text(peaks[name]),
                ("-" if to is None else f"{to}s"),
                iso_short(m["scheduled_ts"]) if m.get("status") == SCHEDULED else "-",
                worker_cell(views.get(name)),
                cmd,
            ]
        )
    headers = [
        "NAME",
        "PID",
        "STATUS",
        "ELAPSED",
        "PEAK",
        "TIMEOUT",
        "START",
        "WORKER",
        "CMD",
    ]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    fmt = "  ".join("{:<" + str(w) + "}" for w in widths)
    print(fmt.format(*headers))
    for r in rows:
        print(fmt.format(*r))
    return 0


def _worker_view(meta: dict):
    if not isinstance(meta.get("worker"), dict):
        return None
    if session_unsettled(meta) and job_alive(meta) is not True:
        return None
    from proc_lib import worker as worker_mod

    return worker_mod.snapshot(meta)


def cmd_status(args) -> int:
    if getattr(args, "confirm_legacy_end", False):
        try:
            m = core.with_lock(lambda: confirm_legacy_end(args.name))
        except (ValueError, OSError) as error:
            error_line(f"cannot confirm legacy end for {args.name!r}: {error}")
            return EXIT_USAGE
    else:
        m = current_record(args.name)
    if m is None:
        error_line(f"no such job: {args.name}")
        return EXIT_NOTFOUND
    view = _worker_view(m)
    if getattr(args, "json", False):
        print(json.dumps(status_json(m, view), indent=2))
    else:
        print("\n".join(status_lines(m, view)))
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
            if status in TERMINAL and not session_unsettled(cur):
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
        if status in TERMINAL and not session_unsettled(cur):
            print(verdict_line(cur))
            return 0 if job_succeeded(cur) else EXIT_JOB_FAILED
        if core.now() >= deadline:
            print(f"{verdict_line(cur)} (wait timed out)")
            return EXIT_WAIT_TIMEOUT
        time.sleep(0.5)


def _launch_identity(meta: dict) -> tuple | None:
    name, launch_id, boot_id, pid_ns = (
        meta.get(field) for field in ("name", "launch_id", "boot_id", "pid_ns")
    )
    pid, starttime = meta.get("pid"), meta.get("pid_starttime")
    guard = meta.get("launch_guard")
    if (
        not all(isinstance(value, str) and value for value in (name, launch_id, boot_id, pid_ns))
        or type(pid) is not int
        or pid <= 0
        or type(starttime) is not int
        or starttime <= 0
        or not isinstance(guard, list)
        or len(guard) != 3
        or any(type(value) is not int for value in guard)
    ):
        return None
    fd, device, inode = guard
    if fd < 3 or device < 0 or inode <= 0:
        return None
    return (name, launch_id, boot_id, pid_ns, pid, starttime, fd, device, inode)


def cmd_kill(args) -> int:
    sig = signal.SIGKILL if args.force else signal.SIGTERM
    warm_boot_evidence(args.name)

    def op():
        meta = load_record(args.name)
        if meta is None:
            return ("notfound", None)
        before = meta.copy()
        expected = getattr(args, "launch_id", None)
        if expected is not None and meta.get("launch_id") != expected:
            return ("changed", meta)
        if meta.get("status") == SCHEDULED:
            meta.update(status=KILLED, end_ts=core.now())
            save_record(meta)
            drop_schedenv(args.name)
            return ("cancelled", meta)
        reconcile(meta)
        if meta != before:
            save_record(meta)
        if meta.get("status") != RUNNING:
            return ("unverified" if session_unsettled(meta) else "already", meta)
        count = core.signal_session(meta, sig)
        if count is None:
            return ("unverified", meta)
        return ("drain", meta, count)

    res = core.with_lock(op)
    tag, meta = res[:2]
    _diag(f"kill {args.name}: " + ("signaled" if tag == "drain" and res[2] else tag))
    if tag == "notfound":
        error_line(f"no such job: {args.name}")
        return EXIT_NOTFOUND
    if tag == "changed":
        return _rm_changed(args.name)
    if tag == "unverified":
        return _kill_unverified(meta)
    if tag == "already":
        print(f"{args.name}: already {meta.get('status')} (exit_code={meta.get('exit_code')})")
        return 0
    if tag == "cancelled":
        print(f"{args.name}: scheduled start cancelled")
        return 0

    count, confirmed_empty = _drain_session(meta, sig, res[2])

    def finalize():
        cur = load_record(args.name)
        if cur is None or cur.get("launch_id") != meta.get("launch_id"):
            return ("changed", None)
        status = cur.get("status")
        if status != RUNNING:
            identity = _launch_identity(meta)
            if (
                isinstance(status, str)
                and status in TERMINAL
                and cur.get("session_ended") is True
                and cur.get("name") == args.name
                and identity is not None
                and _launch_identity(cur) == identity
            ):
                try:
                    if job_members(meta, require_original_leader=True) == []:
                        return ("already", status)
                except (OSError, ValueError) as error:
                    return ("unverified", error)
            return ("changed", None)
        members = [] if confirmed_empty and cur == meta else job_members(cur)
        if members is None:
            return ("unverified", None)
        if members:
            survivors = [pid for pid, _ in members]
            cur["kill_survivors"] = survivors
            save_record(cur)
            return ("survived", survivors)
        if count == 0:
            settled, applied = settle_record(args.name, cur, False)
            if applied and settled is not None:
                return ("already", settled["status"])
            return ("changed", None)

        cur.pop("kill_survivors", None)
        cancelled = cur.pop("next_run", None)
        cur.update(status=KILLED, end_ts=core.now(), session_ended=True)
        ec, job_cost = read_rc_file(cur)
        if ec is not None:
            cur["exit_code"] = ec
        if job_cost:
            cur["cost"] = job_cost
        save_record(cur)
        if cancelled is not None:
            drop_schedenv(args.name)
        return ("killed", None)

    outcome, detail = core.with_lock(finalize)
    if outcome == "changed":
        error_line(f"{args.name}: record changed during kill; the current record was not modified")
        return EXIT_KILL_SURVIVORS
    if outcome == "unverified":
        return _kill_unverified(meta, detail)
    if outcome == "survived":
        error_line(
            f"{args.name}: NOT killed - session {meta['pid']} still has live members "
            f"after SIGKILL: pids {', '.join(map(str, detail))}"
        )
        return EXIT_KILL_SURVIVORS
    if outcome == "already":
        print(f"{args.name}: already {detail}")
    else:
        print(f"{args.name}: killed (sid {meta['pid']})")
    return 0


def _kill_unverified(meta: dict, cause: Exception | None = None) -> int:
    observation = f"; {type(cause).__name__}: {cause}" if cause is not None else ""
    error_line(
        f"kill {meta['name']}: cannot verify session ownership or safely signal "
        f"(pid={meta.get('pid')}, pid_ns={meta.get('pid_ns')}){observation}; "
        "pending starts preserved"
    )
    return EXIT_KILL_SURVIVORS


def _drain_session(meta: dict, sig: int, count: int) -> tuple[int, bool]:
    if sig == signal.SIGTERM:
        deadline = time.monotonic() + core.KILL_GRACE_SECONDS
        while time.monotonic() < deadline:
            if job_members(meta) == []:
                return count, True
            signaled = core.signal_session(meta, signal.SIGTERM)
            if signaled is not None:
                count += signaled
            time.sleep(0.2)
    for _ in range(core.KILL_DRAIN_POLLS):
        if job_members(meta) == []:
            return count, True
        signaled = core.signal_session(meta, signal.SIGKILL)
        if signaled is not None:
            count += signaled
        time.sleep(0.1)
    return count, False


def _job_files(name: str, m: dict | None) -> list[Path]:
    hp = history_record(name)
    homes = [core.BASE] + ([hp.parent] if hp else [])
    files = [meta_path(name)] + ([hp] if hp else [])
    files += [Path(m[k]) for k in ("log_path", "rc_path") if m and m.get(k)]
    for h in homes:
        files += [
            h / f"{name}.log",
            h / f"{name}.rc",
            h / f"{name}.rss",
            h / f"{name}.worker",
        ]
    return list(dict.fromkeys(files))


def _rm_one(name: str, force: bool) -> int:
    warm_boot_evidence(name)

    def remove(meta):
        hlock = core.BASE / "heavy_job" / f"{name}.lock"
        for f in (*_job_files(name, meta), hlock, schedenv_path(name)):
            try:
                f.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                error_line(f"could not remove {f}: {e}")
        core.index_set(name, None)

    def op():
        meta = load_record(name)
        if meta is None:
            if meta_path(name).exists() or history_record(name) or schedenv_path(name).exists():
                remove(None)
                return ("unreadable", None)
            return ("notfound", None)
        before = meta.copy()
        reconcile(meta)
        status = meta.get("status")
        if meta != before:
            save_record(meta)
            if status == SCHEDULED:
                return ("changed", None)
        if status == RUNNING:
            return ("running", meta)
        if session_unsettled(meta):
            return ("unverified", meta)
        if meta.get("next_run"):
            return ("changed", None)
        remove(meta)
        return ("removed", None)

    tag, meta = core.with_lock(op)
    if tag == "notfound":
        error_line(f"no such job: {name}")
        return EXIT_NOTFOUND
    if tag == "changed":
        return _rm_changed(name)
    if tag == "unverified":
        return _kill_unverified(meta)
    if tag == "running":
        if not force:
            error_line(
                f"job '{name}' is still running; use `proc kill {name}` "
                f"first or `proc rm --force {name}`"
            )
            return EXIT_USAGE
        if not meta.get("launch_id"):
            return _kill_unverified(meta)
        krc = cmd_kill(types.SimpleNamespace(name=name, force=True, launch_id=meta["launch_id"]))
        if krc != 0:
            return krc

        def remove_killed():
            cur = load_record(name)
            if (
                cur is None
                or cur.get("launch_id") != meta.get("launch_id")
                or cur.get("status") not in TERMINAL
                or session_unsettled(cur)
                or cur.get("next_run")
            ):
                return False
            remove(cur)
            return True

        if not core.with_lock(remove_killed):
            return _rm_changed(name)

    if tag == "unreadable":
        print(f"removed '{name}' (its record was unreadable)")
    else:
        print(f"removed '{name}'")
    return 0


def _rm_changed(name: str) -> int:
    error_line(f"{name}: record changed during removal; the current record was not removed")
    return EXIT_KILL_SURVIVORS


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
        before = m.copy()
        reconcile(m)
        if m != before:
            save_record(m)
        if not expired(m) or session_unsettled(m) or m.get("next_run"):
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
        return archive_record(m)

    with os.scandir(core.BASE) as it:
        names = sorted(e.name[:-5] for e in it if e.name.endswith(".json") and e.is_file())
    for name in names:
        if core.with_lock(lambda name=name: one(name)):
            moved.append(name)

    kept = len(names) - len(moved)
    print(f"archived {len(moved)} finished job(s); live folder keeps {kept} record(s)")
    return 0
