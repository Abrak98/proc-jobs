"""A job runs while any process of its session lives, not only while its top pid does."""

from __future__ import annotations

import contextlib
import os
import signal
import time

from proc_lib import commands, core, procfs, registry

from .conftest import ns, start


def _wait_for(predicate, deadline_s=5.0):
    end = time.time() + deadline_s
    while time.time() < end:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"condition not met within {deadline_s}s")


def _pid_gone(pid):
    return procfs.read_member(pid) is None or procfs.read_member(pid)[2] in {"Z", "X"}


def _start_wrapper_that_exits_leaving_a_child(name, tmp_path):
    pidfile = tmp_path / "child.pid"
    start(name, "bash", "-c", f"sleep 30 & echo $! > {pidfile}; exit 0")
    _wait_for(lambda: pidfile.exists() and pidfile.read_text().strip())
    child = int(pidfile.read_text())
    meta = registry.load_record(name)
    rc_file = core.BASE / f"{name}.rc"
    _wait_for(lambda: rc_file.exists() and rc_file.read_text().strip())
    _wait_for(lambda: not procfs.is_alive(meta["pid"], meta["pid_starttime"]))
    return child


def _terminate(pid):
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def test_wrapper_exit_with_a_live_child_does_not_record_an_exit(tmp_path, capsys):
    child = _start_wrapper_that_exits_leaving_a_child("orphaned", tmp_path)
    try:
        assert commands.cmd_status(ns(name="orphaned")) == 0
        assert "running" in capsys.readouterr().out
        assert registry.load_record("orphaned")["status"] == "running"
        assert commands.cmd_wait(ns(name="orphaned", timeout=0.2)) == registry.EXIT_WAIT_TIMEOUT
        assert registry.load_record("orphaned")["status"] == "running"
    finally:
        _terminate(child)


def test_exit_is_recorded_once_the_last_child_is_gone(tmp_path):
    child = _start_wrapper_that_exits_leaving_a_child("settles", tmp_path)
    _terminate(child)
    _wait_for(lambda: _pid_gone(child))
    _wait_for(lambda: procfs.job_alive(registry.load_record("settles")) is False)
    meta = registry.with_lock(lambda: registry.reconcile_and_save("settles"))
    assert meta["status"] == "exited"
    assert meta["exit_code"] == 0


def test_kill_ends_a_grandchild_of_a_job_whose_wrapper_already_exited(tmp_path):
    child = _start_wrapper_that_exits_leaving_a_child("reap", tmp_path)
    try:
        assert commands.cmd_kill(ns(name="reap", force=True)) == 0
        _wait_for(lambda: _pid_gone(child))
        assert registry.load_record("reap")["status"] == "killed"
    finally:
        _terminate(child)


def test_kill_ends_a_grandchild_of_a_job_whose_top_process_lives(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    start("tree", "bash", "-c", f"bash -c 'sleep 30 & echo $! > {pidfile}; wait' & wait")
    _wait_for(lambda: pidfile.exists() and pidfile.read_text().strip())
    grandchild = int(pidfile.read_text())
    try:
        assert commands.cmd_kill(ns(name="tree", force=True)) == 0
        _wait_for(lambda: _pid_gone(grandchild))
    finally:
        _terminate(grandchild)


def test_job_stays_alive_while_its_reparented_top_process_is_gone(tmp_path):
    child = _start_wrapper_that_exits_leaving_a_child("reparented", tmp_path)
    meta = registry.load_record("reparented")
    try:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(meta["pid"], 0)
        assert procfs.read_member(meta["pid"]) is None
        assert procfs.job_alive(meta) is True
    finally:
        _terminate(child)
    _wait_for(lambda: _pid_gone(child))
    _wait_for(lambda: procfs.job_alive(meta) is False)
