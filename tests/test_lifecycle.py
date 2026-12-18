"""Lifecycle: start, list, status, logs, wait, and their exit codes."""

from __future__ import annotations

from proc_lib import commands, core, registry

from .conftest import ns, start, wait_terminal


def test_start_creates_registry_entry(isolated_base):
    rc = start("job1", "bash", "-c", "exit 0")
    assert rc == 0
    m = registry.load_record("job1")
    assert m is not None
    assert m["name"] == "job1"
    assert m["cmd"] == ["bash", "-c", "exit 0"]
    assert (isolated_base / "job1.json").exists()
    assert (isolated_base / "job1.log").exists()


def test_start_missing_command_is_usage_error():
    rc = commands.cmd_start(ns(name="x", timeout=None, cwd="/tmp", cmd=[]))
    assert rc == registry.EXIT_USAGE


def test_start_bad_cwd_is_usage_error():
    rc = commands.cmd_start(ns(name="x", timeout=None, cwd="/no/such/dir", cmd=["--", "true"]))
    assert rc == registry.EXIT_USAGE


def test_start_strips_leading_double_dash():
    start("j", "echo", "hi")
    assert registry.load_record("j")["cmd"] == ["echo", "hi"]


def test_duplicate_running_name_rejected():
    start("dup", "bash", "-c", "sleep 2")
    rc = start("dup", "bash", "-c", "sleep 2")
    assert rc == registry.EXIT_USAGE
    commands.cmd_kill(ns(name="dup", force=True))


def test_terminal_name_requires_rm_before_reuse():
    start("re", "bash", "-c", "exit 0")
    wait_terminal("re")
    rc = start("re", "bash", "-c", "exit 0")
    assert rc == registry.EXIT_USAGE


def test_status_unknown_job_is_notfound():
    assert commands.cmd_status(ns(name="ghost")) == registry.EXIT_NOTFOUND


def test_status_reports_exited(capsys):
    start("s", "bash", "-c", "exit 3")
    wait_terminal("s")
    capsys.readouterr()
    rc = commands.cmd_status(ns(name="s"))
    assert rc == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("s: exited rc=3 after ")
    assert "exit_code: 3" in out


def test_logs_capture_stdout(capsys):
    start("lg", "bash", "-c", "echo hello-proc")
    wait_terminal("lg")
    rc = commands.cmd_logs(ns(name="lg", tail=None, follow=False))
    assert rc == 0
    assert "hello-proc" in capsys.readouterr().out


def test_logs_tail(capsys):
    start("lt", "bash", "-c", "printf 'a\\nb\\nc\\nd\\n'")
    wait_terminal("lt")
    capsys.readouterr()
    commands.cmd_logs(ns(name="lt", tail=2, follow=False))
    out = capsys.readouterr().out
    assert "c" in out and "d" in out and "a" not in out


def test_logs_unknown_job_is_notfound():
    assert commands.cmd_logs(ns(name="nope", tail=None, follow=False)) == registry.EXIT_NOTFOUND


def test_wait_returns_zero_on_terminal(capsys):
    start("w", "bash", "-c", "exit 0")
    rc = commands.cmd_wait(ns(name="w", timeout=10))
    assert rc == 0
    assert "exited" in capsys.readouterr().out


def test_wait_timeout_returns_three(capsys):
    start("wt", "bash", "-c", "sleep 5")
    rc = commands.cmd_wait(ns(name="wt", timeout=0))
    assert rc == registry.EXIT_WAIT_TIMEOUT
    commands.cmd_kill(ns(name="wt", force=True))


def test_list_empty(capsys):
    rc = commands.cmd_list(ns())
    assert rc == 0
    assert "no jobs" in capsys.readouterr().out


def test_list_shows_jobs(capsys):
    start("a", "bash", "-c", "exit 0")
    start("b", "bash", "-c", "sleep 2")
    wait_terminal("a")
    capsys.readouterr()
    commands.cmd_list(ns(all=True))
    out = capsys.readouterr().out
    assert "NAME" in out
    assert [ln.split()[0] for ln in out.splitlines()[1:]] == ["b", "a"]
    commands.cmd_kill(ns(name="b", force=True))


def test_rm_single_name_still_works(capsys):
    start("solo", "true")
    wait_terminal("solo")
    rc = commands.cmd_rm(ns(name=["solo"], force=False))
    assert rc == 0
    assert "removed 'solo'" in capsys.readouterr().out
    assert commands.cmd_status(ns(name="solo")) == registry.EXIT_NOTFOUND


def test_rm_multiple_names(capsys):
    for n in ("r1", "r2", "r3"):
        start(n, "true")
        wait_terminal(n)
    rc = commands.cmd_rm(ns(name=["r1", "r2", "r3"], force=False))
    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("removed '") == 3
    for n in ("r1", "r2", "r3"):
        assert commands.cmd_status(ns(name=n)) == registry.EXIT_NOTFOUND


def test_rm_multiple_continues_past_missing(capsys):
    start("present", "true")
    wait_terminal("present")
    rc = commands.cmd_rm(ns(name=["present", "ghost"], force=False))
    assert rc == registry.EXIT_NOTFOUND
    assert commands.cmd_status(ns(name="present")) == registry.EXIT_NOTFOUND


def test_rm_clears_heavy_lock():
    from proc_lib import heavy_job_lock

    start("hv", "true")
    wait_terminal("hv")
    heavy_job_lock.claim("hv", 999999, "true")
    lock = core.BASE / "heavy_job" / "hv.lock"
    assert lock.exists()
    commands.cmd_rm(ns(name=["hv"], force=False))
    assert not lock.exists()


def test_rm_removes_a_job_whose_record_and_schedenv_are_zero_bytes(capsys):
    record = core.BASE / "broken.json"
    sched = core.BASE / "broken.schedenv"
    record.write_bytes(b"")
    sched.write_bytes(b"")
    capsys.readouterr()
    rc = commands.cmd_rm(ns(name=["broken"], force=False))
    assert rc == 0
    out = capsys.readouterr().out
    assert "removed 'broken'" in out
    assert "no such job" not in out
    assert not record.exists()
    assert not sched.exists()


def test_rm_of_an_unreadable_record_reports_its_path_once(capsys):
    record = core.BASE / "unread-rm.json"
    record.write_bytes(b"")
    capsys.readouterr()
    assert commands.cmd_rm(ns(name=["unread-rm"], force=False)) == 0
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if "unreadable" in ln and str(record) in ln]
    assert len(lines) == 1


def test_rm_of_an_unknown_name_is_still_not_found(capsys):
    rc = commands.cmd_rm(ns(name=["ghost-rm"], force=False))
    assert rc == registry.EXIT_NOTFOUND
    err = capsys.readouterr().err
    assert "no such job: ghost-rm" in err
