"""kill / rm — termination, the SIGTERM->SIGKILL escalation, and the
tech-debt regression: a cleanly-exited stale job must reconcile to 'exited'
with its real exit code, never be mislabeled 'lost' (which discarded .rc)."""

from __future__ import annotations

import signal
import time

from proc_lib import commands, core, procfs, registry

from .conftest import ns, start, wait_terminal


def _wait_process_gone_without_reconcile(name, deadline_s=5.0):
    """Wait until the launched process has actually exited AND written its .rc,
    WITHOUT calling reconcile — so the registry keeps saying 'running'. This
    reproduces the stale-registry condition the lost-bug needed."""
    m = registry.load_record(name)
    rc_path = core.BASE / f"{name}.rc"
    end = time.time() + deadline_s
    while time.time() < end:
        gone = not procfs.job_alive(m)
        if gone and rc_path.exists() and rc_path.read_text().strip():
            return
        time.sleep(0.03)
    raise AssertionError(f"{name} did not exit+write rc within {deadline_s}s")


def test_kill_of_cleanly_exited_stale_job_reconciles_not_lost(capsys):
    """THE regression. Job exits 7; registry still says 'running' (nothing
    reconciled). `proc kill` must finalize it as exited/7 from .rc, not 'lost'."""
    start("stale", "bash", "-c", "exit 7")
    _wait_process_gone_without_reconcile("stale")
    assert registry.load_record("stale")["status"] == "running"

    rc = commands.cmd_kill(ns(name="stale", force=False))
    assert rc == 0
    m = registry.load_record("stale")
    assert m["status"] == "exited", f"expected exited, got {m['status']}"
    assert m["status"] != "lost"
    assert m["exit_code"] == 7
    assert "already exited" in capsys.readouterr().out


def test_kill_already_terminal_is_noop(capsys):
    start("done", "bash", "-c", "exit 0")
    wait_terminal("done")
    rc = commands.cmd_kill(ns(name="done", force=False))
    assert rc == 0
    assert "already" in capsys.readouterr().out


def test_kill_unknown_job_is_notfound():
    assert commands.cmd_kill(ns(name="ghost", force=False)) == registry.EXIT_NOTFOUND


def test_force_kill_running_job():
    start("fk", "bash", "-c", "sleep 30")
    rc = commands.cmd_kill(ns(name="fk", force=True))
    assert rc == 0
    m = registry.load_record("fk")
    assert m["status"] == "killed"
    assert not procfs.job_alive(m)


def test_sigterm_escalates_to_sigkill_on_term_ignoring_process(monkeypatch):
    """A process that traps & ignores SIGTERM must still die: SIGTERM, short
    grace, then SIGKILL of the whole session."""
    monkeypatch.setattr(core, "KILL_GRACE_SECONDS", 1.0)
    signals = []

    def record_signal(meta, sig):
        count = procfs.signal_session(meta, sig)
        if count:
            signals.append(sig)
        return count

    monkeypatch.setattr(core, "signal_session", record_signal)
    start("stubborn", "bash", "-c", "trap '' TERM; exec sleep 30")
    time.sleep(0.3)
    m = registry.load_record("stubborn")
    assert procfs.job_alive(m)
    rc = commands.cmd_kill(ns(name="stubborn", force=False))
    assert rc == 0
    assert not procfs.job_alive(m)
    assert signals[0] == signal.SIGTERM and signals[-1] == signal.SIGKILL
    assert registry.load_record("stubborn")["status"] == "killed"


def test_kill_with_surviving_member_is_not_recorded_killed(monkeypatch, capsys):
    """A member that outlives SIGTERM and SIGKILL (here: signals are swallowed)
    must not be recorded as killed; the pids are named and the exit is non-zero."""
    monkeypatch.setattr(core, "KILL_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(core, "KILL_DRAIN_POLLS", 2)
    start("immortal", "bash", "-c", "sleep 30")
    m = registry.load_record("immortal")
    real = procfs.signal_session
    monkeypatch.setattr(core, "signal_session", lambda sid, sig: 1)
    rc = commands.cmd_kill(ns(name="immortal", force=False))
    assert rc == registry.EXIT_KILL_SURVIVORS
    cur = registry.load_record("immortal")
    assert cur["status"] == "running"
    assert cur["kill_survivors"]
    assert str(cur["kill_survivors"][0]) in capsys.readouterr().err
    assert commands.cmd_rm(ns(name="immortal", force=True)) == registry.EXIT_KILL_SURVIVORS
    assert registry.load_record("immortal") is not None
    monkeypatch.setattr(core, "signal_session", real)
    assert commands.cmd_kill(ns(name="immortal", force=True)) == 0
    cur = registry.load_record("immortal")
    assert cur["status"] == "killed" and "kill_survivors" not in cur
    assert not procfs.job_alive(m)


def test_rm_running_job_refused():
    start("keep", "bash", "-c", "sleep 30")
    rc = commands.cmd_rm(ns(name="keep", force=False))
    assert rc == registry.EXIT_USAGE
    assert registry.load_record("keep") is not None
    commands.cmd_kill(ns(name="keep", force=True))


def test_rm_removes_all_sidecars():
    start("gone", "bash", "-c", "exit 0")
    wait_terminal("gone")
    assert (core.BASE / "gone.json").exists()
    rc = commands.cmd_rm(ns(name="gone", force=False))
    assert rc == 0
    assert not (core.BASE / "gone.json").exists()
    assert not (core.BASE / "gone.log").exists()
    assert not (core.BASE / "gone.rc").exists()


def test_rm_force_kills_then_removes():
    start("fr", "bash", "-c", "sleep 30")
    m = registry.load_record("fr")
    rc = commands.cmd_rm(ns(name="fr", force=True))
    assert rc == 0
    assert registry.load_record("fr") is None
    assert not procfs.job_alive(m)


def test_rm_unknown_job_is_notfound():
    assert commands.cmd_rm(ns(name="ghost", force=False)) == registry.EXIT_NOTFOUND
