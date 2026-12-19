"""The live index (running and scheduled jobs, jobs per session), the routine paths that
read only it, the lock-free single-record reads, and the job cost the wrapper records."""

from __future__ import annotations

import builtins
import contextlib
import io
import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from proc_lib import cli, commands, core, cost, procfs, registry, spawn

from .conftest import ns, start, terminate_job_tree, wait_terminal

T0 = 1_800_000_000.0


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


@pytest.fixture
def clock(monkeypatch):
    now = [T0]
    monkeypatch.setattr(core, "now", lambda: now[0])
    return now


@pytest.fixture
def opened(monkeypatch):
    """Paths under the registry that open() is called on, in order."""
    seen: list[str] = []
    real = builtins.open

    def spy(file, *a, **k):
        if isinstance(file, str | Path) and str(file).startswith(str(core.BASE)):
            seen.append(Path(file).name)
        return real(file, *a, **k)

    monkeypatch.setattr(builtins, "open", spy)
    return seen


def index_jobs() -> dict:
    return json.loads((core.BASE / ".live-index").read_text())["jobs"]


def finished_job(name: str) -> None:
    start(name, "true")
    wait_terminal(name)


def test_start_puts_a_running_job_in_the_index_and_finishing_takes_it_out(monkeypatch):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-a")
    start("run1", "bash", "-c", "sleep 30")
    entry = index_jobs()["run1"]
    meta = registry.load_record("run1")
    assert entry["status"] == registry.RUNNING
    assert entry["pid"] == meta["pid"] and entry["st"] == meta["pid_starttime"]
    assert entry["owner"] == {"session": "sess-a"}
    commands.cmd_kill(ns(name="run1", force=True))
    assert "run1" not in index_jobs()
    start("run2", "bash", "-c", "exit 0")
    wait_terminal("run2")
    assert "run2" not in index_jobs()


def test_scheduled_job_is_indexed_with_its_time_and_leaves_when_cancelled(clock):
    start("sch", "true", at=iso(T0 + 600))
    assert index_jobs()["sch"] == {"status": registry.SCHEDULED, "scheduled_ts": T0 + 600}
    commands.cmd_reschedule(ns(name="sch", at=iso(T0 + 900)))
    assert index_jobs()["sch"]["scheduled_ts"] == T0 + 900
    commands.cmd_kill(ns(name="sch", force=False))
    assert "sch" not in index_jobs()


def test_rm_drops_the_index_entry():
    start("gone", "bash", "-c", "sleep 30")
    commands.cmd_rm(ns(name=["gone"], force=True))
    assert "gone" not in index_jobs()


def test_a_job_going_live_is_indexed_before_its_record_and_leaving_live_after(monkeypatch):
    """Crash safety of the pair of writes: a crash between them may leave a finished job
    listed as live, never a live job the index does not know."""
    order: list[str] = []
    real_set, real_replace = registry.index_set, os.replace

    def set_spy(name, entry):
        order.append(f"index:{'live' if entry else 'out'}")
        real_set(name, entry)

    def replace_spy(src, dst):
        if str(dst).endswith(".json"):
            order.append("record")
        real_replace(src, dst)

    monkeypatch.setattr(core, "index_set", set_spy)
    monkeypatch.setattr(os, "replace", replace_spy)
    live = {"name": "o", "status": registry.RUNNING, "pid": 1, "pid_starttime": 1}
    registry.save_record(live)
    registry.save_record(dict(live, status=registry.EXITED))
    assert order == ["index:live", "record", "record", "index:out"]


def test_a_missing_or_corrupt_index_is_rebuilt_from_the_records(monkeypatch):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-b")
    start("keep", "bash", "-c", "sleep 30")
    finished_job("done")
    idx = core.BASE / ".live-index"
    idx.unlink()
    assert registry.live_index().keys() == {"keep"}
    idx.write_text("{not json")
    assert registry.live_index().keys() == {"keep"}
    idx.write_text(json.dumps({"version": 999, "jobs": {"x": {}}}))
    assert registry.live_index().keys() == {"keep"}
    commands.cmd_kill(ns(name="keep", force=True))


def test_reindex_rebuilds_index_and_session_lists(capsys, monkeypatch):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-c")
    start("r1", "true")
    wait_terminal("r1")
    (core.BASE / "sessions" / "sess-c").unlink()
    assert cli.main(["reindex"]) == 0
    assert "reindexed" in capsys.readouterr().out
    assert registry.session_names("sess-c") == ["r1"]
    assert commands.cmd_reindex(ns()) == 0
    assert "reindexed: 0 live job(s)" in capsys.readouterr().out


def test_index_file_is_never_taken_for_a_record():
    start("a", "bash", "-c", "sleep 30")
    assert [p.name for p in core.BASE.glob("*.json")] == ["a.json"]
    commands.cmd_kill(ns(name="a", force=True))


def test_session_list_has_every_job_the_session_started(monkeypatch):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "s/../1")
    start("one", "true")
    start("two", "bash", "-c", "sleep 30")
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "other")
    start("three", "true")
    assert registry.session_names("s/../1") == ["one", "two"]
    assert all("/" not in p.name for p in (core.BASE / "sessions").iterdir())
    commands.cmd_kill(ns(name="two", force=True))


def test_launch_due_with_nothing_due_opens_no_job_record(clock, opened):
    finished_job("ended")
    start("later", "true", at=iso(T0 + 3600))
    start("alive", "bash", "-c", "sleep 30")
    opened.clear()
    assert commands.cmd_launch_due(ns()) == 0
    assert not [n for n in opened if n.endswith(".json")]
    assert ".live-index" in opened
    commands.cmd_kill(ns(name="alive", force=True))


def test_launch_due_opens_only_the_due_record(clock, opened):
    finished_job("ended")
    start("later", "true", at=iso(T0 + 3600))
    start("now", "true", at=iso(T0 + 10))
    clock[0] = T0 + 11
    opened.clear()
    commands.cmd_launch_due(ns())
    assert {n for n in opened if n.endswith(".json")} == {"now.json"}
    wait_terminal("now")


def test_launch_due_takes_the_lock_only_around_flips(clock, monkeypatch):
    start("l1", "true", at=iso(T0 + 3600))
    locks: list[int] = []
    real = registry.with_lock
    monkeypatch.setattr(core, "with_lock", lambda fn: (locks.append(1), real(fn))[1])
    commands.cmd_launch_due(ns())
    assert locks == []
    start("l2", "true", at=iso(T0 + 5))
    locks.clear()
    clock[0] = T0 + 6
    commands.cmd_launch_due(ns())
    assert len(locks) == 1
    wait_terminal("l2")


def test_launch_due_finalises_a_job_that_died_and_removes_it_from_the_index(clock):
    start("died", "bash", "-c", "exit 0")
    m = registry.load_record("died")
    end = time.time() + 5
    while procfs.job_alive(m) is not False and time.time() < end:
        time.sleep(0.02)
    assert registry.load_record("died")["status"] == registry.RUNNING
    assert "died" in index_jobs()
    commands.cmd_launch_due(ns())
    assert registry.load_record("died")["status"] == registry.EXITED
    assert "died" not in index_jobs()


def test_launch_due_rearms_a_job_that_asked_for_a_next_run_and_ended(clock, monkeypatch):
    start("loop", "bash", "-c", "sleep 30")
    monkeypatch.setenv(registry.ENV_JOB_NAME, "loop")
    monkeypatch.setattr(os, "getsid", lambda _pid: registry.load_record("loop")["pid"])
    assert start("loop", "echo", "again", at=iso(T0 + 600)) == 0
    assert index_jobs()["loop"]["nxt"] is True
    terminate_job_tree("loop")
    commands.cmd_launch_due(ns())
    assert registry.load_record("loop")["status"] == registry.SCHEDULED
    assert index_jobs()["loop"] == {"status": registry.SCHEDULED, "scheduled_ts": T0 + 600}


def test_launch_due_does_not_signal_a_reused_pid(clock, monkeypatch):
    """A running entry whose pid now belongs to another process (starttime differs) is
    finalised as ended; nothing is signalled."""
    registry.save_record(
        {
            "name": "reused",
            "status": registry.RUNNING,
            "pid": os.getpid(),
            "pid_starttime": 1,
            "pid_ns": procfs.pid_namespace(),
            "boot_id": procfs.boot_id(),
            "log_path": str(core.BASE / "reused.log"),
        }
    )
    signals: list[tuple[int, int]] = []
    real_kill = os.kill
    monkeypatch.setattr(os, "kill", lambda p, s: (signals.append((p, s)), real_kill(p, s))[1])
    commands.cmd_launch_due(ns())
    assert registry.load_record("reused")["status"] == registry.EXITED
    assert all(sig == 0 for _pid, sig in signals)


def test_launch_due_main_fast_path_skips_the_argument_parser(clock, monkeypatch):
    monkeypatch.setattr(cli, "build_parser", lambda: pytest.fail("parser built"))
    assert cli.main(["launch-due"]) == 0


def names(capsys) -> list[str]:
    return [r["name"] for r in json.loads(capsys.readouterr().out)]


def test_list_defaults_to_live_jobs_and_never_opens_a_finished_record(clock, opened, capsys):
    finished_job("ended")
    start("alive", "bash", "-c", "sleep 30")
    start("sched", "true", at=iso(T0 + 3600))
    capsys.readouterr()
    opened.clear()
    assert commands.cmd_list(ns(json=True)) == 0
    assert names(capsys) == ["alive", "sched"]
    assert "ended.json" not in opened
    commands.cmd_kill(ns(name="alive", force=True))


def test_list_filters(clock, capsys, monkeypatch):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-l")
    finished_job("ended")
    start("alive", "bash", "-c", "sleep 30")
    start("sched", "true", at=iso(T0 + 3600))
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-m")
    start("other", "true", at=iso(T0 + 7200))
    capsys.readouterr()
    commands.cmd_list(ns(json=True, running=True))
    assert names(capsys) == ["alive"]
    commands.cmd_list(ns(json=True, scheduled=True))
    assert names(capsys) == ["sched", "other"]
    commands.cmd_list(ns(json=True, running=True, scheduled=True))
    assert names(capsys) == ["alive", "sched", "other"]
    commands.cmd_list(ns(json=True, session="sess-l"))
    assert sorted(names(capsys)) == ["alive", "ended", "sched"]
    commands.cmd_list(ns(json=True, session="sess-l", running=True))
    assert names(capsys) == ["alive"]
    commands.cmd_list(ns(json=True, all=True))
    assert sorted(names(capsys)) == ["alive", "ended", "other", "sched"]
    commands.cmd_list(ns(json=True, session="nobody"))
    assert names(capsys) == []
    commands.cmd_kill(ns(name="alive", force=True))


def test_list_finalises_a_dead_running_job_and_hides_it(capsys, monkeypatch):
    meta = {
        "name": "quick",
        "status": registry.RUNNING,
        "pid": 401,
        "pid_starttime": 100,
        "pid_ns": procfs.pid_namespace(),
        "boot_id": procfs.boot_id(),
        "launch_id": "quick-run",
    }
    registry.save_record(meta)
    registry.rc_path("quick").write_text("0\n")
    read = builtins.open
    scans = []

    def scan(sid):
        scans.append(sid)
        return [] if len(scans) == 1 else [(402, 200)]

    monkeypatch.setattr(
        builtins,
        "open",
        lambda path, *args, **kwargs: (
            io.StringIO("processes 100\n") if path == "/proc/stat" else read(path, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(procfs, "read_member", lambda _pid: None)
    monkeypatch.setattr(core, "session_scan", scan)
    assert commands.cmd_list(ns(json=True)) == 0
    assert names(capsys) == []
    assert scans == [401]
    assert registry.load_record("quick") == {
        **meta,
        "status": registry.EXITED,
        "session_ended": True,
        "end_ts": pytest.approx(core.now(), abs=1),
        "exit_code": 0,
    }
    assert "quick" not in registry.live_index()


def records_opened(opened) -> list[str]:
    return [n for n in opened if n.endswith(".json")]


def test_list_running_with_a_session_reads_only_the_index(clock, monkeypatch, opened, capsys):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-a")
    finished_job("ended")
    start("alive", "bash", "-c", "sleep 30")
    start("sched", "true", at=iso(T0 + 3600))
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-b")
    start("other", "bash", "-c", "sleep 30")
    capsys.readouterr()
    for kw in (
        {"running": True},
        {"running": True, "session": "sess-a"},
        {"scheduled": True, "session": "sess-a"},
        {"running": True, "scheduled": True, "session": "sess-b"},
        {},
    ):
        opened.clear()
        assert commands.cmd_list(ns(json=True, **kw)) == 0
        rows = json.loads(capsys.readouterr().out)
        assert rows
        assert records_opened(opened) == [], kw
    opened.clear()
    commands.cmd_list(ns(json=True, running=True, session="sess-a"))
    assert names(capsys) == ["alive"]
    commands.cmd_kill(ns(name="alive", force=True))
    commands.cmd_kill(ns(name="other", force=True))


def test_list_json_carries_only_what_a_caller_filters_and_shows(clock, monkeypatch, capsys):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-a")
    start("alive", "bash", "-c", "sleep 30", env=["SECRET_KEY=hunter2"])
    start("sched", "true", at=iso(T0 + 3600))
    capsys.readouterr()
    commands.cmd_list(ns(json=True))
    rows = {r["name"]: r for r in json.loads(capsys.readouterr().out)}
    keys = {"name", "status", "alive", "exit_code", "pid", "pid_starttime", "owner"}
    assert set(rows["alive"]) == keys | {"start_ts", "elapsed_s", "peak_rss_kb"}
    assert set(rows["sched"]) == keys | {"start_ts", "elapsed_s", "scheduled_ts"}
    assert rows["alive"]["owner"] == {"session": "sess-a"}
    assert rows["alive"]["pid"] == registry.load_record("alive")["pid"]
    assert rows["alive"]["start_ts"] == registry.load_record("alive")["start_ts"]
    assert rows["sched"]["scheduled_ts"] == T0 + 3600
    commands.cmd_list(ns(json=True, full=True))
    full = {r["name"]: r for r in json.loads(capsys.readouterr().out)}
    assert full["alive"]["cmd"] and "env" in full["alive"] and "log_path" in full["alive"]
    commands.cmd_kill(ns(name="alive", force=True))


def test_list_full_and_table_open_only_the_live_records(clock, opened, capsys):
    finished_job("ended")
    start("alive", "bash", "-c", "sleep 30")
    capsys.readouterr()
    for kw in ({"json": True, "full": True}, {"json": False}):
        opened.clear()
        commands.cmd_list(ns(running=True, **kw))
        assert records_opened(opened) == ["alive.json"]
        assert "alive" in capsys.readouterr().out
    commands.cmd_kill(ns(name="alive", force=True))


def test_list_main_fast_path_skips_the_argument_parser(clock, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_parser", lambda: pytest.fail("parser built"))
    assert cli.main(["list", "--running", "--session", "s", "--json"]) == 0
    assert cli.main(["ls", "--session=s", "--scheduled"]) == 0
    assert cli.main(["list", "--json", "--full"]) == 0


def test_list_fast_path_leaves_anything_unusual_to_the_parser(monkeypatch, capsys):
    built = []
    real = cli.build_parser
    monkeypatch.setattr(cli, "build_parser", lambda: (built.append(1), real())[1])
    for rest in (
        ["--help"],
        ["--run"],
        ["--session"],
        ["--session", "--json"],
        ["x"],
        ["--session="],
    ):
        built.clear()
        with contextlib.suppress(SystemExit):
            cli.main(["list", *rest])
        assert built == [1], rest
    capsys.readouterr()


def test_the_index_entry_carries_the_owner_and_start(monkeypatch):
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "sess-a")
    start("alive", "bash", "-c", "sleep 30")
    m = registry.load_record("alive")
    e = index_jobs()["alive"]
    assert e["owner"] == m["owner"] and e["start"] == m["start_ts"]
    commands.cmd_kill(ns(name="alive", force=True))


def test_list_cli_flags_parse():
    a = cli.build_parser().parse_args(
        ["list", "--running", "--scheduled", "--session", "x", "--all"]
    )
    assert (a.running, a.scheduled, a.session, a.all) == (True, True, "x", True)


def test_wait_and_status_take_no_lock_while_the_job_is_simply_running(monkeypatch, capsys):
    start("w", "bash", "-c", "sleep 30")
    real_lock = registry.with_lock
    monkeypatch.setattr(core, "with_lock", lambda fn: pytest.fail("registry lock taken"))
    assert commands.cmd_wait(ns(name="w", timeout=0)) == registry.EXIT_WAIT_TIMEOUT
    capsys.readouterr()
    assert commands.cmd_status(ns(name="w", json=True)) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "running"
    monkeypatch.setattr(core, "with_lock", real_lock)
    commands.cmd_kill(ns(name="w", force=True))


def test_wait_and_status_on_a_finished_job_take_no_lock(monkeypatch):
    finished_job("fin")
    monkeypatch.setattr(core, "with_lock", lambda fn: pytest.fail("registry lock taken"))
    assert commands.cmd_wait(ns(name="fin", timeout=5)) == 0
    assert commands.cmd_status(ns(name="fin")) == 0
    assert commands.cmd_status(ns(name="ghost")) == registry.EXIT_NOTFOUND


def test_wait_finalises_a_job_that_ended_while_recorded_running():
    start("end", "bash", "-c", "exit 3")
    assert commands.cmd_wait(ns(name="end", timeout=10)) == registry.EXIT_JOB_FAILED
    assert registry.load_record("end")["exit_code"] == 3


def test_parse_rc_reads_code_times_and_io():
    text = (
        "7\n0m0.003s 0m0.001s\n1m2.500s 0m0.250s\nio rchar: 100\nio wchar: 20\n"
        "io syscr: 3\nio read_bytes: 4096\nio write_bytes: 0\nio \nio cancelled_write_bytes: 0\n"
    )
    rc, c = registry.parse_rc(text)
    assert rc == 7
    assert c == {
        "cpu_user_s": 62.5,
        "cpu_sys_s": 0.25,
        "rchar": 100,
        "wchar": 20,
        "syscr": 3,
        "read_bytes": 4096,
        "write_bytes": 0,
    }


def test_parse_rc_of_an_old_sidecar_is_the_code_alone():
    assert registry.parse_rc("5\n") == (5, None)
    assert registry.parse_rc("") == (None, None)
    assert registry.parse_rc("x\n") == (None, None)


def test_a_finished_job_record_carries_its_cost(capsys):
    start("cst", "bash", "-c", "python3 -c 'sum(range(2000000))'; echo done")
    m = wait_terminal("cst")
    assert m["exit_code"] == 0
    c = m["cost"]
    assert c["cpu_user_s"] > 0 and c["rchar"] > 0 and "write_bytes" in c
    capsys.readouterr()
    commands.cmd_status(ns(name="cst"))
    assert any(ln.startswith("  cost: cpu user ") for ln in capsys.readouterr().out.splitlines())
    assert registry.read_rc({"name": "cst"}) == 0


def test_cost_of_a_job_that_reads_a_file_includes_the_file(tmp_path):
    big = tmp_path / "big"
    big.write_bytes(b"x" * 3_000_000)
    start("rd", "bash", "-c", f"dd if={big} of=/dev/null bs=65536 status=none")
    assert wait_terminal("rd")["cost"]["rchar"] >= 3_000_000


def test_scope_prefix_only_inside_a_systemd_unit(monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    assert spawn.scope_prefix("j") == []
    monkeypatch.setenv("INVOCATION_ID", "abc")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
    monkeypatch.setattr(core, "SCOPE_OK", True)
    prefix = spawn.scope_prefix("we ird/name")
    assert prefix[:4] == ["/usr/bin/systemd-run", "--user", "--scope", "--quiet"]
    assert prefix[-1] == "--" and "--collect" in prefix
    unit = next(p for p in prefix if p.startswith("--unit="))
    assert unit.startswith("--unit=proc-job-we_ird_name-") and "/" not in unit
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert spawn.scope_prefix("j") == []


def test_no_scope_when_systemd_run_cannot_start_one(monkeypatch):
    """A launcher where the user manager is unreachable starts jobs unscoped."""
    monkeypatch.setenv("INVOCATION_ID", "abc")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
    monkeypatch.setattr(core, "SCOPE_OK", None)
    calls = []

    def failing_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"", b"Failed to connect to bus")

    monkeypatch.setattr("subprocess.run", failing_run)
    assert spawn.scope_prefix("j") == []
    assert spawn.scope_prefix("k") == []
    assert len(calls) == 1
    assert calls[0][:3] == ["/usr/bin/systemd-run", "--user", "--scope"]


def test_stale_index_entries_are_dropped_by_reconcile_and_by_a_launch_pass(clock):
    """A crash between the record write and the index removal leaves a finished job listed
    as live; the next reconcile removes it. A scheduled entry the record no longer
    matches is dropped by the pass that finds it due."""
    finished_job("ghost")
    registry.with_lock(
        lambda: registry.index_set("ghost", {"status": registry.RUNNING, "pid": 1, "st": 1})
    )
    assert "ghost" in index_jobs()
    registry.with_lock(lambda: registry.reconcile_and_save("ghost"))
    assert "ghost" not in index_jobs()
    registry.with_lock(
        lambda: registry.index_set("nothere", {"status": registry.SCHEDULED, "scheduled_ts": T0})
    )
    commands.cmd_launch_due(ns())
    assert "nothere" not in index_jobs()


def test_alert_stamp_is_freed_when_the_command_cannot_start(tmp_path):
    (tmp_path / cost.ALERT_CONFIG).write_text("/nonexistent/alert-command\n")
    assert cost.raise_alert(tmp_path, "launch-due", {}, {}) is False
    assert not list((tmp_path / "cost-alert").glob("*/proc.launch-due"))
    marker = tmp_path / "ok"
    (tmp_path / cost.ALERT_CONFIG).write_text(f"touch {marker}\n")
    assert cost.raise_alert(tmp_path, "launch-due", {}, {}) is True


def cost_lines() -> list[dict]:
    files = sorted((core.BASE / "cost").glob("*.jsonl"))
    return [json.loads(ln) for f in files for ln in f.read_text().splitlines()]


def test_launch_due_appends_one_cost_line_per_pass(clock):
    commands.cmd_launch_due(ns())
    commands.cmd_launch_due(ns())
    lines = cost_lines()
    assert len(lines) == 2
    rec = lines[0]
    assert rec["tool"] == "proc" and rec["path"] == "proc launch-due"
    for key in ("ts", "wall_s", "cpu_s", "rss_mb", "rchar_mb", "read_mb", "write_mb", "n"):
        assert key in rec
    assert rec["launched"] == 0
    assert len(json.dumps(rec)) < 512


def test_a_pass_over_its_bound_is_marked_and_alerts_once_a_day(clock, monkeypatch, tmp_path):
    marker = tmp_path / "posted"
    (core.BASE / cost.ALERT_CONFIG).write_text(f"sh -c 'echo \"$COST_ALERT_KEY\" >> {marker}'\n")
    monkeypatch.setattr(cost, "LAUNCH_DUE_BOUNDS", {"cpu_s": -1.0})
    commands.cmd_launch_due(ns())
    commands.cmd_launch_due(ns())
    lines = cost_lines()
    assert [ln["over"] for ln in lines] == [["cpu_s"], ["cpu_s"]]
    end = time.time() + 5
    while not marker.exists() and time.time() < end:
        time.sleep(0.05)
    time.sleep(0.2)
    assert marker.read_text().splitlines() == ["cost:proc:launch-due"]
    stamps = list((core.BASE / "cost-alert").glob("*/proc.launch-due"))
    assert len(stamps) == 1


def test_no_alert_command_means_no_stamp_and_no_post(clock, monkeypatch, tmp_path):
    monkeypatch.delenv(cost.ALERT_ENV, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(cost, "LAUNCH_DUE_BOUNDS", {"cpu_s": -1.0})
    commands.cmd_launch_due(ns())
    assert cost_lines()[0]["over"] == ["cpu_s"]
    assert not (core.BASE / "cost-alert").exists()


def test_a_scratch_home_posts_nothing_whatever_the_user_configures(clock, monkeypatch, tmp_path):
    """The user's alert configuration (environment variable and ~/.config/proc) belongs to
    the default registry; a pass on any other home records its line and posts nothing."""
    marker = tmp_path / "posted"
    cmd = f"sh -c 'echo x >> {marker}'"
    monkeypatch.setenv(cost.ALERT_ENV, cmd)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    (tmp_path / "cfg" / "proc").mkdir(parents=True)
    (tmp_path / "cfg" / "proc" / cost.ALERT_CONFIG).write_text(cmd + "\n")
    monkeypatch.setattr(cost, "LAUNCH_DUE_BOUNDS", {"cpu_s": -1.0})
    commands.cmd_launch_due(ns())
    assert cost_lines()[0]["over"] == ["cpu_s"]
    assert cost.alert_command(core.BASE) is None
    assert not (core.BASE / "cost-alert").exists()
    time.sleep(0.3)
    assert not marker.exists()


def test_the_default_registry_reads_the_user_configuration(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(cost.ALERT_ENV, "my-alert")
    assert cost.alert_command(tmp_path / "home" / ".local" / "state" / "proc") == ["my-alert"]
    assert cost.alert_command() == ["my-alert"]


def test_alert_command_may_come_from_the_config_file(monkeypatch, tmp_path):
    monkeypatch.delenv(cost.ALERT_ENV, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    cfg = tmp_path / "cfg" / "proc"
    cfg.mkdir(parents=True)
    (cfg / cost.ALERT_CONFIG).write_text("# comment\n\nmy-alert --flag 'a b'\n")
    assert cost.alert_command() == ["my-alert", "--flag", "a b"]


def test_a_pass_that_started_a_job_is_recorded_without_a_bound(clock, monkeypatch):
    monkeypatch.setattr(cost, "LAUNCH_DUE_BOUNDS", {"cpu_s": -1.0})
    start("go", "true", at=iso(T0 + 1))
    clock[0] = T0 + 2
    commands.cmd_launch_due(ns())
    rec = cost_lines()[-1]
    assert rec["launched"] == 1 and "over" not in rec
    wait_terminal("go")


def test_cost_files_and_stamps_older_than_two_weeks_go_when_a_new_day_starts(tmp_path):
    base = tmp_path / "b"
    (base / "cost").mkdir(parents=True)
    (base / "cost" / "2020-01-01.jsonl").write_text("{}\n")
    (base / "cost-alert" / "2020-01-01").mkdir(parents=True)
    today = datetime(2026, 11, 12, tzinfo=UTC)
    (base / "cost" / "2026-11-10.jsonl").write_text("{}\n")
    cost.append_line(base, {"a": 1}, today)
    assert not (base / "cost" / "2020-01-01.jsonl").exists()
    assert not (base / "cost-alert" / "2020-01-01").exists()
    assert (base / "cost" / "2026-11-10.jsonl").exists()
    assert (base / "cost" / "2026-11-12.jsonl").read_text() == '{"a":1}\n'


def test_clean_seven_days_keeps_recent_and_removes_old_without_the_whole_scan_lock(
    monkeypatch,
):
    finished_job("six")
    finished_job("eight")
    finished_job("fresh")
    for name, days in (("six", 6), ("eight", 8)):
        m = registry.load_record(name)
        m["end_ts"] = time.time() - days * 86400
        registry.save_record(m)
    held: list[int] = []
    real = registry.with_lock
    monkeypatch.setattr(core, "with_lock", lambda fn: (held.append(1), real(fn))[1])
    assert commands.cmd_clean(ns(older_than=168)) == 0
    assert registry.load_record("eight") is None
    assert registry.load_record("six") is not None and registry.load_record("fresh") is not None
    assert len(held) == 1


def test_clean_leaves_a_job_still_marked_running(monkeypatch):
    start("busy", "bash", "-c", "sleep 30")
    m = registry.load_record("busy")
    m["start_ts"] = time.time() - 30 * 86400
    registry.save_record(m)
    commands.cmd_clean(ns(older_than=1))
    assert registry.load_record("busy") is not None
    commands.cmd_kill(ns(name="busy", force=True))


def test_launch_due_repairs_index_left_running_over_a_scheduled_record(clock, monkeypatch):
    start("interrupted", "true", at=iso(T0 + 3600))
    meta = registry.load_record("interrupted")
    premature = {
        **meta,
        "status": registry.RUNNING,
        "pid": 2_000_000_000,
        "pid_ns": procfs.pid_namespace(),
        "boot_id": procfs.boot_id(),
    }
    monkeypatch.setattr(core, "session_scan", lambda _sid: [])
    registry.with_lock(lambda: registry.index_set("interrupted", registry.live_entry(premature)))
    assert commands.cmd_launch_due(ns()) == 0
    assert registry.load_record("interrupted") == meta
    assert registry.live_index()["interrupted"]["status"] == registry.SCHEDULED
    assert registry.schedenv_path("interrupted").exists()
