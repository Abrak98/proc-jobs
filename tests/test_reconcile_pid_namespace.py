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
