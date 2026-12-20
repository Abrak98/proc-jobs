"""A reconcile from a PID namespace that cannot see the job closes nothing; a record closed that
way while its process lives is restored (the 2026-12-05 case)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

from proc_lib import commands, core, procfs, registry

from .conftest import ns, start, terminate_job_tree, wait_terminal

UNSHARE = ["unshare", "--user", "--map-root-user", "--pid", "--fork", "--mount-proc"]

pytestmark = pytest.mark.skipif(
    shutil.which("unshare") is None
    or subprocess.run([*UNSHARE, "true"], capture_output=True).returncode != 0,
    reason="no unprivileged PID namespaces on this machine",
)


def _call_from_own_pid_namespace(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PROC_HOME": str(core.BASE)}
    return subprocess.run(
        [*UNSHARE, sys.executable, "-m", "proc_lib.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_status_from_own_pid_namespace_leaves_live_job_running():
    start("blind", "sleep", "30")
    try:
        before = registry.load_record("blind")
        out = _call_from_own_pid_namespace("status", "blind")
        assert registry.load_record("blind") == before
        assert before["status"] == "running"
        assert "blind: running" in out.stdout
        assert "cannot see it" in out.stderr
        assert out.stderr.count("\n") == 1
    finally:
        terminate_job_tree("blind")


def test_kill_from_own_pid_namespace_signals_nothing():
    start("blindkill", "sleep", "30")
    try:
        out = _call_from_own_pid_namespace("kill", "blindkill")
        assert out.returncode == registry.EXIT_KILL_SURVIVORS
        assert registry.load_record("blindkill")["status"] == "running"
        m = registry.load_record("blindkill")
        assert procfs.job_alive(m)
    finally:
        terminate_job_tree("blindkill")


def test_record_closed_blind_while_alive_is_restored_from_host_view():
    start("closed", "sleep", "30")
    try:
        m = registry.load_record("closed")
        m.update(status="exited", end_ts=core.now())
        registry.save_record(m)
        assert "closed" not in registry.live_index()
        assert commands.cmd_status(ns(name="closed", json=False)) == 0
        again = registry.load_record("closed")
        assert again["status"] == "running"
        assert again["end_ts"] is None
        assert "closed" in registry.live_index()
    finally:
        terminate_job_tree("closed")


def test_really_exited_job_with_code_is_not_restored():
    start("done", "bash", "-c", "exit 3")
    m = wait_terminal("done")
    registry.reconcile(m)
    assert m["status"] == "exited"
    assert m["exit_code"] == 3


def test_started_job_records_the_namespace_it_was_started_in():
    start("rec", "bash", "-c", "exit 0")
    m = registry.load_record("rec")
    assert m["pid_ns"] == procfs.pid_namespace()
    assert m["boot_id"] == procfs.boot_id()
    assert m["launch_id"] and len(m["launch_guard"]) == 3


def test_closed_record_needs_observation_until_exit_is_confirmed():
    start("cwa", "sleep", "30")
    try:
        m = registry.load_record("cwa")
        closed = {**m, "status": "exited"}
        assert registry.session_unsettled(closed)
        assert registry.session_unsettled({**closed, "exit_code": 0})
        assert not registry.session_unsettled({**closed, "session_ended": True})
    finally:
        terminate_job_tree("cwa")


def _legacy_terminal_record(name: str, pid: int, starttime: int | None) -> dict:
    return {
        "name": name,
        "cmd": ["true"],
        "cwd": "/tmp",
        "pid": pid,
        "pgid": pid,
        "start_ts": core.now() - 100,
        "pid_starttime": starttime,
        "pid_ns": "pid:[4026532221]",
        "status": "exited",
        "exit_code": 0,
        "end_ts": core.now() - 50,
    }


def _dead_pid() -> int:
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


def test_legacy_terminal_record_without_identity_is_settled_and_does_not_block_its_name():
    record = _legacy_terminal_record("legacy", _dead_pid(), 1)
    registry.save_record(record)
    assert not registry.session_unsettled(record)
    assert commands.cmd_rm(ns(name=["legacy"], force=False)) == 0
    assert start("legacy", "bash", "-c", "exit 0") == 0
    assert registry.load_record("legacy")["launch_id"]
    wait_terminal("legacy")
    registry.save_record(_legacy_terminal_record("legacy2", _dead_pid(), 1))
    assert commands.cmd_rm(ns(name=["legacy2"], force=False)) == 0
    assert registry.load_record("legacy2") is None


def test_legacy_terminal_record_without_recorded_starttime_and_dead_pid_is_settled():
    assert not registry.session_unsettled(_legacy_terminal_record("nost", _dead_pid(), None))


def test_legacy_terminal_record_whose_leader_is_visible_stays_unsettled():
    start("seen", "sleep", "30")
    try:
        live = registry.load_record("seen")
        record = _legacy_terminal_record("seen", live["pid"], live["pid_starttime"])
        assert registry.session_unsettled(record)
    finally:
        terminate_job_tree("seen")


def test_legacy_terminal_record_whose_pid_was_reused_is_settled():
    start("reused", "sleep", "30")
    try:
        live = registry.load_record("reused")
        record = _legacy_terminal_record("reused", live["pid"], live["pid_starttime"] - 1)
        assert not registry.session_unsettled(record)
    finally:
        terminate_job_tree("reused")


def test_terminal_record_with_identity_or_pending_run_stays_unsettled_when_unverified():
    base = _legacy_terminal_record("ident", _dead_pid(), 1)
    assert registry.session_unsettled({**base, "boot_id": "b"})
    assert registry.session_unsettled({**base, "launch_id": "l"})
    assert registry.session_unsettled({**base, "next_run": {"spec": {}}})


def test_leader_visible_reports_live_matching_leader_only():
    start("vis", "sleep", "30")
    try:
        live = registry.load_record("vis")
        assert procfs.leader_visible(live)
        assert procfs.leader_visible({**live, "pid_starttime": None})
        assert not procfs.leader_visible({**live, "pid_starttime": live["pid_starttime"] - 1})
    finally:
        terminate_job_tree("vis")
    assert not procfs.leader_visible({"pid": _dead_pid(), "pid_starttime": 1})
    assert not procfs.leader_visible({"pid": None})
