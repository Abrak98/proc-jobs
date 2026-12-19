"""Safety invariants: PID-reuse guard, registry integrity under concurrency,
and clean's age filter."""

from __future__ import annotations

import builtins
import errno
import io
import itertools
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from proc_lib import commands, core, procfs, registry, worker

from .conftest import ns, reap_terminal, start, wait_terminal


def test_alive_true_for_self_with_matching_starttime():
    pid = os.getpid()
    st = procfs.read_starttime(pid)
    assert st is not None
    assert procfs.is_alive(pid, st) is True


def test_alive_false_on_starttime_mismatch():
    """PID-reuse guard: same live PID, wrong starttime -> not our process."""
    pid = os.getpid()
    assert procfs.is_alive(pid, 999_999_999) is False


def test_alive_false_when_starttime_unknown():
    """If we never captured a starttime we cannot confirm identity -> False.
    Closes the gap where a reused PID with stored None would read as alive."""
    pid = os.getpid()
    assert procfs.is_alive(pid, None) is False


def test_alive_false_for_dead_pid():
    assert procfs.is_alive(2_000_000_000, 123) is False
    assert procfs.is_alive(None, None) is False


def _stat_unreadable(monkeypatch, pid):
    real_open = builtins.open

    def refusing_open(path, *args, **kwargs):
        if str(path) == f"/proc/{pid}/stat":
            raise OSError(errno.EMFILE, "Too many open files")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", refusing_open)


def test_unreadable_stat_is_not_a_dead_process(monkeypatch):
    """A /proc read that fails for a reason other than the process being gone (no free file
    descriptor) says nothing about liveness: it raises instead of reading as dead."""
    pid = os.getpid()
    st = procfs.read_starttime(pid)
    _stat_unreadable(monkeypatch, pid)
    with pytest.raises(OSError, match="Too many open files"):
        procfs.is_alive(pid, st)


def test_reconcile_keeps_a_running_job_whose_stat_cannot_be_read(monkeypatch):
    start("unreadable", "bash", "-c", "sleep 3")
    m = registry.load_record("unreadable")
    with monkeypatch.context() as unreadable:
        _stat_unreadable(unreadable, m["pid"])
        with pytest.raises(OSError):
            registry.with_lock(lambda: registry.reconcile_and_save("unreadable"))
    assert registry.load_record("unreadable")["status"] == "running"
    commands.cmd_kill(ns(name="unreadable", force=True))


def test_kill_does_not_signal_reused_pid():
    """If the recorded process is gone (starttime won't match), kill must NOT
    signal — it reconciles to terminal instead."""
    start("ph", "bash", "-c", "exit 0")
    _ = reap_terminal("ph")
    m = registry.load_record("ph")
    m["status"] = registry.RUNNING
    m["pid_starttime"] = 1
    m["end_ts"] = None
    registry.save_record(m)
    rc = commands.cmd_kill(ns(name="ph", force=False))
    assert rc == 0
    assert registry.load_record("ph")["status"] in registry.TERMINAL
    assert registry.load_record("ph")["status"] != "killed"


def test_concurrent_starts_do_not_corrupt_registry():
    """20 parallel launches must each persist a readable JSON (flock works)."""
    names = [f"c{i}" for i in range(20)]

    def launch(n):
        start(n, "bash", "-c", "exit 0")

    threads = [threading.Thread(target=launch, args=(n,)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    metas = registry.all_metas()
    got = {m["name"] for m in metas}
    assert got == set(names)
    for n in names:
        wait_terminal(n)


def test_clean_age_filter():
    start("old", "bash", "-c", "exit 0")
    start("recent", "bash", "-c", "exit 0")
    wait_terminal("old")
    wait_terminal("recent")
    m = registry.load_record("old")
    m["end_ts"] = time.time() - 2 * 86400
    registry.save_record(m)
    rc = commands.cmd_clean(ns(older_than=24))
    assert rc == 0
    assert registry.load_record("old") is None
    assert registry.load_record("recent") is not None


def test_clean_keeps_running_jobs():
    start("alive", "bash", "-c", "sleep 30")
    commands.cmd_clean(ns(older_than=0))
    assert registry.load_record("alive") is not None
    commands.cmd_kill(ns(name="alive", force=True))


def _own_session_sleeper():
    """A real process that leads its own session (sid == pid), the shape of a job."""
    import subprocess

    p = subprocess.Popen(["sleep", "30"], start_new_session=True)
    for _ in range(200):
        if procfs.read_member(p.pid) is not None:
            break
        time.sleep(0.005)
    return p


def test_capture_starttime_reads_the_kernel_starttime_of_a_live_pid_and_gives_up_on_a_gone_one():
    assert procfs.capture_starttime(os.getpid()) == procfs.read_starttime(os.getpid())
    assert procfs.capture_starttime(2_000_000_000, attempts=1, delay=0) is None


def test_session_scan_lists_processes_of_a_session():
    p = _own_session_sleeper()
    try:
        st, sid, _ = procfs.read_member(p.pid)
        assert procfs.session_scan(sid) == [(p.pid, st)]
        assert procfs.session_scan(None) == [] and procfs.session_scan(0) == []
    finally:
        p.kill()
        p.wait()


def _scan_fake_members(members, session):
    return [
        (pid, born)
        for pid, (born, group, state) in members.items()
        if group == session and state != "Z"
    ]


@pytest.fixture
def fake_session(monkeypatch):
    sid, child = 401, 402
    members = {sid: (100, sid, "S"), child: (101, sid, "S")}
    holders = {sid, child}
    signals = []
    launch_id = "fake-run"
    guard = os.memfd_create(procfs.launch_guard_name(launch_id))
    stat = os.fstat(guard)
    meta = {
        "name": "guarded",
        "status": registry.RUNNING,
        "pid": sid,
        "pid_starttime": 100,
        "pid_ns": procfs.pid_namespace(),
        "boot_id": procfs.boot_id(),
        "launch_id": launch_id,
        "launch_guard": [guard, stat.st_dev, stat.st_ino],
        "next_run": {"at_ts": 400, "spec": {"cmd": ["echo", "next"], "scheduled_ts": 400}},
    }
    real_open = os.open

    def open_guard(path, flags, *args, **kwargs):
        for pid in (sid, child, 403):
            if path == f"/proc/{pid}/fd/{guard}":
                if pid in holders:
                    return os.dup(guard)
                raise FileNotFoundError(path)
        return real_open(path, flags, *args, **kwargs)

    def scan(session):
        return _scan_fake_members(members, session)

    pidfds = {}

    def pin(pid):
        fd = os.dup(guard)
        pidfds[fd] = (pid, members[pid][0])
        return fd

    def send(fd, sig):
        signals.append((*pidfds[fd], sig))

    read = builtins.open
    monkeypatch.setattr(
        builtins,
        "open",
        lambda path, *args, **kwargs: (
            io.StringIO("processes 1000\n") if path == "/proc/stat" else read(path, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(procfs, "read_member", members.get)
    monkeypatch.setattr(core, "session_scan", scan)
    monkeypatch.setattr(os, "open", open_guard)
    monkeypatch.setattr(os, "pidfd_open", pin)
    monkeypatch.setattr(signal, "pidfd_send_signal", send)
    monkeypatch.setattr(os, "kill", lambda *_args: pytest.fail("numeric signal"))
    registry.schedenv_path(meta["name"]).write_text("{}")
    registry.save_record(meta)
    try:
        yield meta, members, holders, signals, pin
    finally:
        os.close(guard)


@pytest.mark.parametrize(
    "identity", ["reused", "foreign", "legacy", "other_boot", "orphan_unknown"]
)
def test_unknown_session_is_not_attributed_signaled_or_reconciled(fake_session, identity, capsys):
    meta, members, holders, signals, _pin = fake_session
    sid = meta["pid"]
    if identity == "reused":
        members.update({sid: (400, sid, "S"), 402: (401, sid, "S")})
        holders.clear()
    elif identity == "foreign":
        meta["pid_ns"] = "pid:[1]"
    elif identity == "legacy":
        del meta["pid_ns"]
    elif identity == "other_boot":
        meta["boot_id"] = "other-boot"
    else:
        del members[sid]
        holders.clear()

    registry.save_record(meta)
    index = registry.live_index()
    assert procfs.job_alive(meta) is None
    assert procfs.signal_session(meta, signal.SIGTERM) is None
    assert commands.cmd_kill(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert commands.cmd_rm(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert commands.cmd_wait(ns(name=meta["name"], timeout=0)) == registry.EXIT_WAIT_TIMEOUT
    capsys.readouterr()
    assert commands.cmd_status(ns(name=meta["name"], json=True)) == 0
    assert json.loads(capsys.readouterr().out)["alive"] is None
    assert commands.cmd_list(ns(json=True)) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert row["alive"] is None and "peak_rss_kb" not in row
    capsys.readouterr()
    assert commands.cmd_launch_due(ns()) == 0
    assert signals == []
    assert registry.load_record(meta["name"]) == meta
    assert registry.live_index() == index
    assert registry.schedenv_path(meta["name"]).read_text() == "{}"

    closed = {**meta, "status": registry.EXITED, "end_ts": 123}
    registry.save_record(closed)
    assert registry.current_record(meta["name"]) == closed
    assert registry.load_record(meta["name"]) == closed


@pytest.mark.parametrize("recorded_exit", [None, 0])
def test_verified_descendant_outlives_wrapper_and_can_restore_closed_record(
    fake_session, capsys, recorded_exit
):
    meta, members, holders, signals, _pin = fake_session
    members.pop(meta["pid"])
    holders.remove(meta["pid"])
    if recorded_exit is not None:
        registry.rc_path(meta["name"]).write_text(f"{recorded_exit}\n")
    registry.save_record(
        {
            **meta,
            "status": registry.EXITED,
            "end_ts": 123,
            "exit_code": recorded_exit,
        }
    )
    assert commands.cmd_status(ns(name=meta["name"])) == 0
    assert "guarded: running" in capsys.readouterr().out
    restored = registry.load_record(meta["name"])
    assert restored["end_ts"] is None and restored["exit_code"] is None
    assert restored["next_run"] == meta["next_run"]
    assert procfs.signal_session(restored, signal.SIGTERM) == 1
    assert signals == [(402, 101, signal.SIGTERM)]

    members.clear()
    assert commands.cmd_kill(ns(name=meta["name"], force=True)) == 0
    assert registry.load_record(meta["name"])["status"] == registry.SCHEDULED
    assert registry.schedenv_path(meta["name"]).read_text() == "{}"


def test_kill_revalidates_after_pidfd_open_and_preserves_pending_run(fake_session, monkeypatch):
    meta, members, holders, signals, pin = fake_session
    sid = meta["pid"]

    def replace_before_pin(pid):
        members.update({sid: (400, sid, "S"), 402: (401, sid, "S")})
        holders.clear()
        return pin(pid)

    monkeypatch.setattr(os, "pidfd_open", replace_before_pin)
    monkeypatch.setattr(core, "KILL_DRAIN_POLLS", 0)
    assert commands.cmd_kill(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert signals == []
    assert registry.load_record(meta["name"]) == meta
    assert registry.schedenv_path(meta["name"]).read_text() == "{}"


@pytest.mark.parametrize("replacement", [(700, 401, "S"), (101, 700, "S"), (101, 401, "Z")])
def test_signal_skips_reused_moved_or_zombie_member(fake_session, monkeypatch, replacement):
    meta, members, _holders, signals, pin = fake_session

    def change_before_pin(pid):
        if pid == 402:
            members[pid] = replacement
        return pin(pid)

    monkeypatch.setattr(os, "pidfd_open", change_before_pin)
    assert procfs.signal_session(meta, signal.SIGTERM) == 1
    assert signals == [(401, 100, signal.SIGTERM)]


def test_kernel_without_pidfd_support_does_not_use_numeric_signals(fake_session, monkeypatch):
    meta, _members, _holders, signals, _pin = fake_session

    def unsupported(_pid):
        raise OSError(errno.ENOSYS, "no pidfd")

    monkeypatch.setattr(os, "pidfd_open", unsupported)
    assert commands.cmd_kill(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert registry.load_record(meta["name"]) == meta
    assert registry.schedenv_path(meta["name"]).read_text() == "{}"
    assert signals == []


def test_same_ticks_and_sid_do_not_replace_the_launch_guard(fake_session):
    meta, _members, holders, signals, _pin = fake_session
    holders.clear()
    assert procfs.job_alive(meta) is None
    assert procfs.signal_session(meta, signal.SIGTERM) is None
    assert not signals


def test_kill_finalize_does_not_overwrite_a_replacement_record(fake_session, monkeypatch):
    meta, _members, _holders, _signals, _pin = fake_session
    replacement = {**meta, "launch_id": "replacement", "pid_starttime": 500}

    def replace_record(_meta, _sig):
        registry.save_record(replacement)
        return 1

    monkeypatch.setattr(core, "signal_session", replace_record)
    monkeypatch.setattr(core, "KILL_DRAIN_POLLS", 0)
    assert commands.cmd_kill(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert registry.load_record(meta["name"]) == replacement
    assert registry.schedenv_path(meta["name"]).read_text() == "{}"


@pytest.fixture
def draining_session(fake_session, monkeypatch):
    meta, members, _holders, signals, _pin = fake_session
    writes = []
    write_durably = registry.write_durably

    def record_write(path, *args, **kwargs):
        writes.append(path)
        write_durably(path, *args, **kwargs)

    def during_drain(observe):
        def scan(sid):
            return _scan_fake_members(members, sid)

        def scan_after_signal(sid):
            if signals:
                monkeypatch.setattr(core, "session_scan", scan)
                members.clear()
                observe()
            return scan(sid)

        monkeypatch.setattr(core, "session_scan", scan_after_signal)

    monkeypatch.setattr(registry, "write_durably", record_write)
    return meta, members, signals, writes, during_drain


@pytest.mark.parametrize("reconciliation", ["before", "during", "none"])
def test_stop_continues_on_confirmed_end(draining_session, reconciliation, capsys):
    meta, members, signals, writes, during_drain = draining_session
    name = meta["name"]
    if reconciliation != "none":
        del meta["next_run"]
    registry.save_record(meta)
    registry.rc_path(name).write_text("7\nmaxrss_kb 123\n")
    winner = None

    def reconcile_exit():
        nonlocal winner
        winner = registry.current_record(name)
        assert winner["status"] == registry.EXITED and winner["session_ended"] is True
        writes.clear()

    if reconciliation == "before":
        members.clear()
        reconcile_exit()
    else:
        during_drain(reconcile_exit if reconciliation == "during" else writes.clear)

    continued = []
    if commands.cmd_kill(ns(name=name, force=True)) == 0:
        continued.append(name)

    assert continued == [name]
    result = registry.load_record(name)
    assert result["exit_code"] == 7 and result["cost"] == {"maxrss_kb": 123}
    assert result["session_ended"] is True and result["end_ts"] is not None
    assert signals == (
        []
        if reconciliation == "before"
        else [(402, 101, signal.SIGKILL), (401, 100, signal.SIGKILL)]
    )
    if winner is not None:
        assert result == winner
        assert registry.recent_peaks_kb(name) == [123]
        assert writes == []
        assert "already exited" in capsys.readouterr().out
    else:
        assert result["status"] == registry.KILLED and "next_run" not in result
        assert writes.count(registry.meta_path(name)) == 1
        assert not registry.schedenv_path(name).exists()


@pytest.mark.parametrize(
    "change",
    [
        "missing_original_starttime",
        "missing_launch",
        "missing_guard",
        "missing_starttime",
        "missing_namespace",
        "changed_boot",
        "changed_starttime",
        "changed_guard",
        "ambiguous_starttime",
        "replacement",
        "unconfirmed",
        "malformed_status",
        "promoted",
        "gone",
        "survivor",
        "reused_pid",
        "reused_pid_in_other_session",
    ],
)
def test_stop_does_not_continue_on_unproven_concurrent_end(draining_session, monkeypatch, change):
    meta, members, signals, writes, during_drain = draining_session
    name = meta["name"]
    if change == "missing_original_starttime":
        del meta["pid_starttime"]
        del members[meta["pid"]]
        registry.save_record(meta)

    during_drain(lambda: None)
    with_lock = registry.with_lock
    winner = None

    def finalize_after_change(op):
        nonlocal winner
        if signals:
            monkeypatch.setattr(core, "with_lock", with_lock)
            with_lock(settle_or_replace)
            writes.clear()
            winner = registry.load_record(name)
        return with_lock(op)

    def settle_or_replace():
        if change == "gone":
            registry.meta_path(name).unlink()
            return
        if change == "promoted":
            registry.reconcile_and_save(name)
            assert registry.load_record(name)["status"] == registry.SCHEDULED
            return
        closed = {**meta, "status": registry.EXITED, "session_ended": True, "end_ts": 200}
        match change:
            case "missing_launch":
                del closed["launch_id"]
            case "missing_guard":
                del closed["launch_guard"]
            case "missing_starttime":
                del closed["pid_starttime"]
            case "missing_namespace":
                del closed["pid_ns"]
            case "changed_boot":
                closed["boot_id"] = "other-boot"
            case "changed_starttime":
                closed["pid_starttime"] = 400
            case "changed_guard":
                fd, device, inode = meta["launch_guard"]
                closed["launch_guard"] = [fd, device, inode + 1]
            case "ambiguous_starttime":
                closed["pid_starttime"] = float(meta["pid_starttime"])
            case "replacement":
                closed["launch_id"] = "replacement"
            case "unconfirmed":
                closed["session_ended"] = False
            case "malformed_status":
                closed["status"] = []
            case "survivor":
                members[402] = (101, meta["pid"], "S")
            case "reused_pid":
                members[meta["pid"]] = (400, meta["pid"], "S")
            case "reused_pid_in_other_session":
                members[meta["pid"]] = (400, 300, "S")
        registry.save_record(closed)

    monkeypatch.setattr(core, "with_lock", finalize_after_change)
    assert commands.cmd_kill(ns(name=name, force=True)) == registry.EXIT_KILL_SURVIVORS
    assert registry.load_record(name) == winner
    assert writes == []
    assert registry.schedenv_path(name).read_text() == "{}"
    assert signals == (
        [(402, 101, signal.SIGKILL)]
        if change == "missing_original_starttime"
        else [(402, 101, signal.SIGKILL), (401, 100, signal.SIGKILL)]
    )


@pytest.mark.parametrize(
    ("observation", "expected"),
    [
        ("absent", 0),
        ("dead", 0),
        ("live", registry.EXIT_KILL_SURVIVORS),
        ("threads", registry.EXIT_KILL_SURVIVORS),
        ("malformed_threads", registry.EXIT_KILL_SURVIVORS),
        ("other_session", registry.EXIT_KILL_SURVIVORS),
        ("unreadable", registry.EXIT_KILL_SURVIVORS),
        ("malformed", registry.EXIT_KILL_SURVIVORS),
        ("malformed_counter", registry.EXIT_KILL_SURVIVORS),
    ],
)
def test_concurrent_end_checks_leader_after_enumeration(
    draining_session, monkeypatch, observation, expected
):
    meta, _members, signals, writes, during_drain = draining_session
    name, sid = meta["name"], meta["pid"]
    winner = {
        **meta,
        "status": registry.EXITED,
        "session_ended": True,
        "end_ts": 200,
        "exit_code": 7,
        "cost": {"maxrss_kb": 123},
    }
    trace = []
    open_file = builtins.open

    def observe_scan(session):
        assert session == sid
        trace.append("enumeration")
        return []

    def observe_leader(pid):
        assert pid == sid
        assert trace == ["counter", "enumeration"]
        trace.append("leader")
        if observation == "unreadable":
            raise PermissionError(f"/proc/{pid}/stat")
        if observation == "malformed":
            raise ValueError(f"invalid /proc/{pid}/stat")
        if observation in {"absent", "malformed_counter"}:
            return None
        if observation == "other_session":
            return (meta["pid_starttime"], sid + 1, "S")
        return (meta["pid_starttime"], sid, "S" if observation == "live" else "Z")

    def proc_files(path, *args, **kwargs):
        if path == "/proc/stat":
            trace.append("counter")
            if observation == "malformed_counter" and trace[-2:] == ["leader", "counter"]:
                return io.StringIO("processes \n")
        if path == f"/proc/{sid}/status":
            count = {"dead": "1", "threads": "2", "malformed_threads": ""}[observation]
            return io.StringIO(f"Threads:\t{count}\n")
        return open_file(path, *args, **kwargs)

    def publish_winner():
        registry.save_record(winner)
        writes.clear()

        def final_lock(op):
            monkeypatch.setattr(core, "session_scan", observe_scan)
            monkeypatch.setattr(procfs, "read_member", observe_leader)
            monkeypatch.setattr(builtins, "open", proc_files)
            return registry.with_lock(op)

        monkeypatch.setattr(core, "with_lock", final_lock)

    during_drain(publish_winner)
    assert commands.cmd_kill(ns(name=name, force=True)) == expected
    assert trace == (
        ["counter", "enumeration", "leader", "counter"]
        if expected == 0 or observation == "malformed_counter"
        else ["counter", "enumeration", "leader"]
    )
    assert registry.load_record(name) == winner
    assert registry.schedenv_path(name).read_text() == "{}"
    assert writes == []
    assert signals == [(402, 101, signal.SIGKILL), (sid, meta["pid_starttime"], signal.SIGKILL)]


@pytest.mark.parametrize("pending", [False, True])
def test_force_remove_rechecks_pending_start_after_concurrent_end(
    draining_session, pending, capsys
):
    meta, _members, signals, writes, during_drain = draining_session
    name = meta["name"]
    next_run = meta.pop("next_run")
    registry.save_record(meta)
    winner = None

    def reconcile_exit():
        nonlocal winner
        winner = registry.current_record(name)
        if pending:
            winner["next_run"] = next_run
            registry.save_record(winner)
        writes.clear()

    during_drain(reconcile_exit)
    rc = commands.cmd_rm(ns(name=name, force=True))

    assert signals == [(402, 101, signal.SIGKILL), (401, 100, signal.SIGKILL)]
    if pending:
        assert rc == registry.EXIT_KILL_SURVIVORS
        assert "record changed during removal" in capsys.readouterr().err
        assert registry.load_record(name) == winner
        assert registry.schedenv_path(name).read_text() == "{}"
    else:
        assert rc == 0
        assert registry.load_record(name) is None
        assert not registry.schedenv_path(name).exists()
    assert registry.meta_path(name) not in writes


def _concurrent_forks(monkeypatch):
    read = builtins.open
    forks = itertools.count(1000)
    monkeypatch.setattr(
        builtins,
        "open",
        lambda path, *args, **kwargs: (
            io.StringIO(f"processes {next(forks)}\n")
            if path == "/proc/stat"
            else read(path, *args, **kwargs)
        ),
    )


def test_empty_scan_followed_by_replacement_does_not_finalize_the_job(fake_session, monkeypatch):
    meta, members, holders, signals, _pin = fake_session
    sid = meta["pid"]
    members.clear()
    holders.clear()
    scans = iter(([], [(sid, 400), (402, 401)]))
    _concurrent_forks(monkeypatch)

    def scan(_sid):
        result = next(scans)
        if result:
            members.update({sid: (400, sid, "S"), 402: (401, sid, "S")})
        return result

    monkeypatch.setattr(core, "session_scan", scan)
    registry.reconcile(meta)
    assert meta["status"] == registry.RUNNING
    assert meta["next_run"]["at_ts"] == 400
    assert signals == []


def test_forks_during_every_empty_scan_do_not_prove_exit(fake_session, monkeypatch):
    meta, members, _holders, signals, _pin = fake_session
    members.clear()
    _concurrent_forks(monkeypatch)
    assert procfs.job_alive(meta) is None
    assert commands.cmd_kill(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert registry.load_record(meta["name"]) == meta
    assert registry.schedenv_path(meta["name"]).exists()
    assert not signals


def test_zombie_thread_group_leader_with_live_threads_is_not_an_empty_session(
    fake_session, monkeypatch
):
    meta, members, _holders, signals, _pin = fake_session
    sid = meta["pid"]
    members.clear()
    members[sid] = (100, sid, "Z")
    read = builtins.open
    monkeypatch.setattr(
        builtins,
        "open",
        lambda path, *args, **kwargs: (
            io.StringIO("Threads:\t2\n")
            if path == f"/proc/{sid}/status"
            else read(path, *args, **kwargs)
        ),
    )
    listdir = os.listdir
    monkeypatch.setattr(
        os, "listdir", lambda path: [str(sid)] if path == "/proc" else listdir(path)
    )
    monkeypatch.setattr(core, "session_scan", procfs.session_scan)
    assert procfs.job_alive(meta) is None
    assert procfs.signal_session(meta, signal.SIGKILL) is None
    assert registry.reconcile(meta)["status"] == registry.RUNNING
    assert registry.schedenv_path(meta["name"]).exists()
    assert not signals


def test_foreign_closed_record_cannot_be_removed_archived_or_waited_to_exit(fake_session, capsys):
    meta, _members, _holders, signals, _pin = fake_session
    meta.pop("next_run")
    meta.update(status=registry.EXITED, pid_ns="pid:[1]", end_ts=123)
    registry.save_record(meta)
    assert commands.cmd_kill(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert commands.cmd_rm(ns(name=meta["name"], force=True)) == registry.EXIT_KILL_SURVIVORS
    assert commands.cmd_clean(ns(older_than=0)) == 0
    assert commands.cmd_archive(ns()) == 0
    assert commands.cmd_wait(ns(name=meta["name"], timeout=0)) == registry.EXIT_WAIT_TIMEOUT
    assert "recorded exited; session unverified" in capsys.readouterr().out
    assert not signals
    assert registry.load_record(meta["name"]) == meta


def test_archive_restores_a_closure_without_forgetting_the_live_index(fake_session, capsys):
    meta, _members, _holders, _signals, _pin = fake_session
    registry.save_record({**meta, "status": registry.EXITED, "end_ts": 123})
    assert commands.cmd_archive(ns()) == 0
    assert "archived 0 finished job(s)" in capsys.readouterr().out
    assert registry.load_record(meta["name"])["status"] == registry.RUNNING
    assert registry.live_index()[meta["name"]]["status"] == registry.RUNNING


@pytest.mark.parametrize("status", sorted(registry.TERMINAL))
def test_legacy_terminal_record_with_exit_code_is_not_proof(fake_session, status):
    meta, _members, _holders, signals, _pin = fake_session
    for field in ("pid_ns", "boot_id", "launch_id", "launch_guard"):
        meta.pop(field)
    meta.update(status=status, exit_code=0, end_ts=123)
    name = meta["name"]
    registry.save_record(meta)
    assert commands.cmd_wait(ns(name=name, timeout=0)) == registry.EXIT_WAIT_TIMEOUT
    assert commands.cmd_rm(ns(name=name, force=True)) == registry.EXIT_KILL_SURVIVORS
    assert commands.cmd_clean(ns(older_than=0)) == 0
    assert commands.cmd_archive(ns()) == 0
    assert registry.load_record(name) == meta
    assert registry.schedenv_path(name).exists()
    assert signals == []


def test_cpu_sample_requires_every_verified_member(fake_session, monkeypatch):
    meta, members, holders, signals, _pin = fake_session
    read = builtins.open
    unreadable = set()
    reused = set()

    def read_stat(path, *args, **kwargs):
        for pid, (born, sid, state) in members.items():
            if path == f"/proc/{pid}/stat":
                if pid in unreadable:
                    raise FileNotFoundError(path)
                if pid in reused:
                    born += 1
                fields = [state, "0", "0", str(sid), *(["0"] * 15), str(born)]
                fields[11] = "11"
                return io.StringIO(f"{pid} (fake) " + " ".join(fields))
        return read(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", read_stat)
    members.pop(meta["pid"])
    members[403] = (102, meta["pid"], "S")
    holders.add(403)
    assert procfs.session_cpu_ticks(meta) == 22
    reused.add(403)
    assert procfs.session_cpu_ticks(meta) is None
    reused.clear()
    unreadable.add(403)
    assert procfs.session_cpu_ticks(meta) is None
    unreadable.add(402)
    assert procfs.session_cpu_ticks(meta) is None
    assert signals == []


@pytest.mark.parametrize("replace_launch", [False, True])
def test_list_does_not_apply_empty_proof_to_a_changed_record(
    fake_session, monkeypatch, capsys, replace_launch
):
    meta, members, _holders, signals, _pin = fake_session
    members.clear()
    replacement = {
        **meta,
        "launch_id": "replacement" if replace_launch else meta["launch_id"],
        "next_run": {"at_ts": 500, "spec": {"scheduled_ts": 500}},
    }

    def replace_then_lock(fn):
        def replace():
            registry.save_record(replacement)
            registry.index_set(meta["name"], registry.live_entry(meta))
            return fn()

        return registry.with_lock(replace)

    monkeypatch.setattr(core, "with_lock", replace_then_lock)
    assert commands.cmd_list(ns(json=True)) == 0
    assert [row["name"] for row in json.loads(capsys.readouterr().out)] == [meta["name"]]
    assert registry.load_record(meta["name"]) == replacement
    assert registry.live_index()[meta["name"]] == registry.live_entry(replacement)
    assert registry.schedenv_path(meta["name"]).exists()
    assert signals == []


def test_exited_list_excludes_a_record_promoted_to_scheduled(fake_session, capsys):
    meta, members, _holders, signals, _pin = fake_session
    members.clear()
    meta.update(status=registry.EXITED, end_ts=core.now(), exit_code=0)
    registry.save_record(meta)
    assert commands.cmd_list(ns(json=True, exited=True, since=1)) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert registry.load_record(meta["name"])["status"] == registry.SCHEDULED
    assert registry.live_index()[meta["name"]]["status"] == registry.SCHEDULED
    assert registry.schedenv_path(meta["name"]).exists()
    assert signals == []


def test_exited_list_rechecks_end_time_of_the_locked_record(fake_session, monkeypatch, capsys):
    meta, members, _holders, signals, _pin = fake_session
    members.clear()
    now = core.now()
    meta.update(status=registry.EXITED, end_ts=now, exit_code=0)
    registry.save_record(meta)
    expired = {**meta, "end_ts": now - 7200, "session_ended": True}
    expired.pop("next_run")

    def expire_then_lock(fn):
        def expire():
            registry.save_record(expired)
            return fn()

        return registry.with_lock(expire)

    monkeypatch.setattr(core, "with_lock", expire_then_lock)
    assert commands.cmd_list(ns(json=True, exited=True, since=1)) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert registry.load_record(meta["name"]) == expired
    assert signals == []


@pytest.mark.parametrize("command", ["list", "launch-due"])
def test_index_digest_cannot_authorize_an_observation_of_another_session(fake_session, command):
    meta, _members, _holders, signals, _pin = fake_session
    name = meta["name"]
    future = core.now() + 3600
    meta["next_run"] = {"at_ts": future, "spec": {"scheduled_ts": future}}
    registry.save_record(meta)
    entry = registry.live_entry(meta)
    registry.with_lock(lambda: registry.index_set(name, {**entry, "pid": 900, "st": 110}))

    if command == "list":
        assert commands.cmd_list(ns(json=True)) == 0
    else:
        assert commands.cmd_launch_due(ns()) == 0
        (cost_log,) = (core.BASE / "cost").glob("*.jsonl")
        assert json.loads(cost_log.read_text())["finalised"] == 0

    assert registry.load_record(name) == meta
    assert registry.live_index()[name] == entry
    assert registry.schedenv_path(name).exists()
    assert not signals


@pytest.mark.parametrize("command", ["list", "launch-due"])
@pytest.mark.parametrize("difference", ["pid_float", "owner_bool", "none"])
def test_index_observation_requires_exact_snapshot_to_promote_schedule(
    fake_session, command, difference
):
    meta, members, _holders, signals, _pin = fake_session
    members.clear()
    name = meta["name"]
    future = core.now() + 3600
    meta["next_run"] = {"at_ts": future, "spec": {"scheduled_ts": future}}
    meta["owner"] = {"session": "A", "project": 1}
    if difference == "pid_float":
        meta["pid"] = float(meta["pid"])
    registry.save_record(meta)
    entry = registry.live_entry(meta)
    observed = {**entry, "pid": int(meta["pid"]), "owner": {"project": 1, "session": "A"}}
    if difference == "owner_bool":
        observed["owner"]["project"] = True
    registry.with_lock(lambda: registry.write_index({name: observed}))

    if command == "list":
        assert commands.cmd_list(ns(json=True)) == 0
    else:
        assert commands.cmd_launch_due(ns()) == 0
        (cost_log,) = (core.BASE / "cost").glob("*.jsonl")
        assert json.loads(cost_log.read_text())["finalised"] == (difference == "none")

    current = registry.load_record(name)
    saved_entry = registry.live_index()[name]
    if difference == "none":
        assert current["status"] == saved_entry["status"] == registry.SCHEDULED
        assert current["scheduled_ts"] == saved_entry["scheduled_ts"] == future
        assert "next_run" not in current
    else:
        assert current == meta
        assert json.dumps(saved_entry, sort_keys=True) == json.dumps(entry, sort_keys=True)
    assert registry.schedenv_path(name).read_text() == "{}"
    assert not signals


@pytest.mark.parametrize(
    "options",
    [
        {"json": True, "running": True},
        {"json": True, "full": True, "running": True},
        {"running": True},
        {"json": True},
    ],
)
@pytest.mark.parametrize("before_probe", [False, True])
def test_session_list_excludes_replacement_owned_by_another_session(
    fake_session, monkeypatch, capsys, options, before_probe
):
    meta, members, _holders, signals, _pin = fake_session
    members.clear()
    name = meta["name"]
    meta["owner"] = {"session": "A"}
    registry.save_record(meta)
    registry.session_add("A", name)
    replacement = {**meta, "owner": {"session": "B"}, "cmd": ["replacement-command"]}

    def replace():
        registry.save_record(replacement)
        registry.write_index({name: registry.live_entry(meta)})

    if before_probe:
        registry.with_lock(replace)
    else:

        def replace_then_lock(fn):
            def op():
                replace()
                return fn()

            return registry.with_lock(op)

        monkeypatch.setattr(core, "with_lock", replace_then_lock)

    assert commands.cmd_list(ns(session="A", **options)) == 0
    expected = "[]" if options.get("json") else "no jobs"
    assert capsys.readouterr().out.strip() == expected
    assert registry.load_record(name) == replacement
    assert not signals


def test_session_list_does_not_render_worker_details_from_another_session(
    fake_session, monkeypatch, capsys
):
    meta, _members, _holders, signals, _pin = fake_session
    name = meta["name"]
    meta.update(owner={"session": "A"}, worker={"harness": "codex"})
    registry.save_record(meta)
    monkeypatch.setattr(procfs, "job_members", lambda _record: [])
    monkeypatch.setattr(
        worker, "snapshot", lambda record: {"last_action": record["owner"]["session"]}
    )
    args = ns(session="A", running=True, json=True)
    assert commands.cmd_list(args) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["worker"] == {"last_action": "A"}

    registry.save_record({**meta, "owner": {"session": "B"}})
    registry.with_lock(lambda: registry.write_index({name: registry.live_entry(meta)}))
    assert commands.cmd_list(args) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["owner"] == {"session": "A"}
    assert "worker" not in row
    assert not signals


@pytest.fixture
def legacy_service():
    name = "service"
    sidecar = registry.rc_path(name)
    meta = {
        "name": name,
        "status": "running",
        "pid": 2000000000,
        "pgid": 2000000000,
        "pid_starttime": 1,
        "start_ts": time.time() - 2,
        "pid_ns": procfs.pid_namespace(),
        "rc_path": str(sidecar),
    }
    registry.save_record(meta)
    sidecar.write_text("0\n")
    return meta


@pytest.mark.parametrize("status", ["running", "exited"])
def test_confirm_legacy_end_releases_service_name(legacy_service, status):
    from proc_lib import cli

    name = legacy_service["name"]
    if status == "exited":
        legacy_service.update(status=status, exit_code=0, end_ts=time.time())
        registry.save_record(legacy_service)
    assert cli.main(["status", name]) == 0
    assert registry.load_record(name) == legacy_service
    assert cli.main(["status", name, "--confirm-legacy-end"]) == 0
    assert registry.load_record(name)["session_ended"] is True
    assert name not in registry.live_index()
    assert cli.main(["wait", name, "--timeout", "0"]) == 0
    assert cli.main(["rm", name]) == 0
    assert start(name, "true") == 0
    assert wait_terminal(name)["exit_code"] == 0


@pytest.mark.parametrize(
    "case",
    [
        "member",
        "pid",
        "namespace",
        "modern",
        "pending",
        "missing",
        "stale",
        "fork",
        "hidden",
        "conflict",
    ],
)
def test_confirm_legacy_end_refuses_ambiguous_record(legacy_service, case, monkeypatch):
    meta = legacy_service
    sidecar = registry.rc_path(meta["name"])
    if case == "member":
        monkeypatch.setattr(core, "session_scan", lambda sid: [(os.getpid(), 1)])
    if case == "pid":
        meta.update(pid=os.getpid(), pgid=os.getpid())
    if case == "namespace":
        meta["pid_ns"] = "pid:[1]"
    if case == "modern":
        meta["boot_id"] = procfs.boot_id()
    if case == "pending":
        meta["next_run"] = {"spec": {}}
    if case == "missing":
        sidecar.unlink()
    if case == "stale":
        os.utime(sidecar, (1, 1))
    if case == "conflict":
        meta.update(status="exited", exit_code=1)
    if case == "hidden":
        original = builtins.open

        def hidden_mounts(path, *args, **kwargs):
            if path == "/proc/self/mountinfo":
                return io.StringIO("1 2 0:3 / /proc rw - proc proc rw,hidepid=2\n")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", hidden_mounts)
    if case == "fork":
        _concurrent_forks(monkeypatch)
    registry.save_record(meta)
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: pytest.fail("unexpected signal"))
    assert (
        commands.cmd_status(ns(name=meta["name"], confirm_legacy_end=True)) == registry.EXIT_USAGE
    )
    assert registry.load_record(meta["name"]) == meta


def test_legacy_end_requires_absent_pid_even_when_it_leads_another_session(legacy_service):
    pid = os.getpid()
    assert not procfs.legacy_session_empty({**legacy_service, "pid": pid, "pgid": pid})


@pytest.mark.parametrize("replacement", ["receipt_link", "stale_receipt", "record_link"])
def test_legacy_confirmation_refuses_replacement_at_open(legacy_service, monkeypatch, replacement):
    name = legacy_service["name"]
    path = registry.meta_path(name) if replacement == "record_link" else registry.rc_path(name)
    original_open = builtins.open

    def replace_before_open(file, *args, **kwargs):
        if file == "/proc/stat":
            return io.StringIO("processes 1000\n")
        if str(file) == str(path):
            if replacement == "stale_receipt":
                other = path.with_suffix(".stale")
                other.write_text("0\n")
                os.utime(other, (1, 1))
                other.replace(path)
            else:
                other = path.with_suffix(".other")
                path.rename(other)
                path.symlink_to(other)
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", replace_before_open)
    monkeypatch.setattr(core, "session_scan", lambda sid: [])
    with pytest.raises(ValueError, match="wrapper evidence|no matching unsettled flat record"):
        registry.with_lock(lambda: registry.confirm_legacy_end(name))
    monkeypatch.setattr(builtins, "open", original_open)
    assert registry.load_record(name) == legacy_service


def test_legacy_confirmation_refuses_fifo_receipt_without_waiting(legacy_service, monkeypatch):
    name = legacy_service["name"]
    receipt = registry.rc_path(name)
    receipt.unlink()
    os.mkfifo(receipt)
    monkeypatch.setenv("PROC_HOME", str(receipt.parent))

    confirm_without_parsing = """
import sys
from unittest.mock import patch

from proc_lib import cli, registry

with patch.object(registry, "parse_rc", side_effect=AssertionError("FIFO reached receipt parser")):
    sys.exit(cli.main(sys.argv[1:]))
"""
    result = subprocess.run(
        [sys.executable, "-c", confirm_without_parsing, "status", name, "--confirm-legacy-end"],
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert result.returncode == registry.EXIT_USAGE
    assert "not regular or stale wrapper evidence" in result.stderr
    assert registry.load_record(name) == legacy_service


@pytest.mark.parametrize("broken", [False, True])
def test_legacy_confirmation_cannot_miss_unreadable_member(
    legacy_service, monkeypatch, tmp_path, broken
):
    name, sid = legacy_service["name"], legacy_service["pid"]
    stat = tmp_path / "stat"
    fields = ["S", "1", "42", str(sid), *(["0"] * 15), "2"]
    stat.write_bytes(b"42 (live\xff) " + (b"?" if broken else " ".join(fields).encode()))
    read, entries = builtins.open, os.listdir

    def proc_files(path, *args, **kwargs):
        if path == "/proc/stat":
            return io.StringIO("processes 1000\n")
        return read(stat if path == "/proc/42/stat" else path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", proc_files)
    monkeypatch.setattr(os, "listdir", lambda p: ["42"] if p == "/proc" else entries(p))
    assert commands.cmd_status(ns(name=name, confirm_legacy_end=True)) == registry.EXIT_USAGE
    assert registry.load_record(name) == legacy_service


def test_legacy_confirmation_uses_one_receipt_and_one_peak(legacy_service, monkeypatch):
    name = legacy_service["name"]
    sidecar = registry.rc_path(name)
    sidecar.write_text("0\nmaxrss_kb 42\n")
    registry.record_peak_kb(name, 42)
    registry.save_record(
        {**legacy_service, "status": "exited", "exit_code": 0, "cost": {"maxrss_kb": 42}}
    )

    def replace_receipt(sid):
        sidecar.write_text("1\nmaxrss_kb 100\n")
        return []

    monkeypatch.setattr(core, "session_scan", replace_receipt)
    settled = registry.with_lock(lambda: registry.confirm_legacy_end(name))
    assert settled["exit_code"] == 0
    assert settled["cost"]["maxrss_kb"] == 42
    assert registry.recent_peaks_kb(name) == [42]
