"""The registry's files, history folders, live index, session lists and lock."""

from __future__ import annotations

import json
import os
import stat
import time

import pytest

from proc_lib import commands, core, procfs, registry, spawn

from .conftest import ns


def write_record(name: str, **fields) -> dict:
    record = {"name": name, **fields}
    (core.BASE / f"{name}.json").write_text(json.dumps(record))
    return record


def assert_durable_write(monkeypatch, write, target) -> None:
    """Drive `write` and prove it fsyncs the temp file before the replace and the folder after it.

    A valid live index is written first, so `save_record`'s `index_set` does not replace a file
    inside the measured window; only the record's own replace and directory fsync remain.
    """
    registry.write_index({})
    real_fsync = os.fsync
    real_replace = os.replace
    events: list[tuple[str, str]] = []

    def is_record_temp(source: str) -> bool:
        return os.path.dirname(source) == str(target.parent) and os.path.basename(
            source
        ).startswith(f"{target.name}.")

    def fsync(fd):
        events.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
        return real_fsync(fd)

    def replace(src, dst, *args, **kwargs):
        source = os.fspath(src)
        events.append(("replace", source))
        if is_record_temp(source):
            assert ("fsync", source) in events, f"{source} was replaced before it was fsynced"
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    write()
    replaces = [
        i for i, (kind, source) in enumerate(events) if kind == "replace" and is_record_temp(source)
    ]
    assert len(replaces) == 1, events
    assert ("fsync", str(target.parent)) in events[replaces[0] + 1 :], events


def test_exit_codes_statuses_and_limits_are_the_documented_values():
    codes = (
        registry.EXIT_USAGE,
        registry.EXIT_WAIT_TIMEOUT,
        registry.EXIT_NOTFOUND,
        registry.EXIT_JOB_FAILED,
        registry.EXIT_LAUNCHER,
        registry.EXIT_HOOK_MISSING,
        registry.EXIT_KILL_SURVIVORS,
    )
    assert codes == (2, 3, 4, 5, 6, 7, 8)
    assert {"exited", "killed", "timeout", "lost"} == registry.TERMINAL
    assert set(registry.LIVE) == {registry.RUNNING, registry.SCHEDULED}
    assert registry.OVERDUE_WARN_SECONDS == 180.0
    assert registry.FOLLOW_HARD_CAP_SECONDS == 600.0


def test_with_lock_returns_the_result_and_counts_the_time_it_waited_and_held():
    before = dict(registry.LOCK_SECONDS)
    assert registry.with_lock(lambda: 7) == 7
    assert set(registry.LOCK_SECONDS) == {"wait", "hold"}
    assert registry.LOCK_SECONDS["wait"] >= before["wait"]
    assert registry.LOCK_SECONDS["hold"] >= before["hold"]


def test_ensure_base_creates_the_registry_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "BASE", tmp_path / "new" / "registry")
    registry.ensure_base()
    assert core.BASE.is_dir()


def test_a_jobs_return_code_file_sits_in_the_registry():
    assert registry.rc_path("j") == core.BASE / "j.rc"


def test_iso_utc_is_a_utc_timestamp():
    assert registry.iso_utc(0) == "1970-01-01T00:00:00+00:00"


def test_read_json_gives_none_for_a_missing_or_broken_file(tmp_path):
    good = tmp_path / "good.json"
    good.write_text('{"a": 1}')
    bad = tmp_path / "bad.json"
    bad.write_text("{broken")
    assert registry.read_json(good) == {"a": 1}
    assert registry.read_json(bad) is None
    assert registry.read_json(tmp_path / "missing.json") is None


def test_history_day_folders_are_the_dated_directories_oldest_first():
    root = registry.history_root()
    assert root == core.BASE / registry.HISTORY_DIR
    assert registry.history_day_folders() == []
    for day in ("2026-01-02", "2026-01-01", "not-a-day"):
        (root / day).mkdir(parents=True)
    (root / "2026-01-03").write_text("a file, not a folder")
    assert registry.history_day_folders() == ["2026-01-01", "2026-01-02"]


def test_history_record_finds_a_job_in_the_newest_day_folder_that_holds_it():
    root = registry.history_root()
    for day in ("2026-01-01", "2026-01-02"):
        (root / day).mkdir(parents=True)
        (root / day / "old.json").write_text(json.dumps({"name": "old", "day": day}))
    found = registry.history_record("old")
    assert found == root / "2026-01-02" / "old.json"
    assert registry.history_record("never") is None


def test_live_entry_keeps_the_few_fields_a_listing_needs():
    running = {
        "status": registry.RUNNING,
        "pid": 1,
        "pid_starttime": 2,
        "start_ts": 3.0,
        "next_run": {"at_ts": 9},
        "owner": {"session": "s"},
        "log_path": "dropped",
    }
    assert registry.live_entry(running) == {
        "status": "running",
        "pid": 1,
        "st": 2,
        "start": 3.0,
        "nxt": True,
        "owner": {"session": "s"},
        "record_digest": registry.record_digest(running),
    }
    assert registry.record_digest(running) != registry.record_digest({**running, "log_path": "new"})
    scheduled = {"status": registry.SCHEDULED, "scheduled_ts": 9.0}
    assert registry.live_entry(scheduled) == {"status": "scheduled", "scheduled_ts": 9.0}
    assert registry.live_entry({"status": registry.EXITED}) is None


def test_settle_record_does_not_count_a_replacement_as_a_transition():
    observed = {"name": "job", "status": registry.RUNNING, "pid": 401}
    current = {"name": "job", "status": registry.SCHEDULED, "scheduled_ts": 200}
    registry.save_record(current)
    assert registry.with_lock(lambda: registry.settle_record("job", observed, False)) == (
        current,
        False,
    )
    assert registry.live_index()["job"] == registry.live_entry(current)


def test_the_index_is_rebuilt_from_the_records_and_read_back():
    write_record(
        "a",
        status=registry.RUNNING,
        pid=1,
        pid_starttime=2,
        start_ts=3.0,
        owner={"session": "S"},
    )
    write_record("b", status=registry.EXITED)
    jobs = registry.rebuild_index()
    assert jobs == {"a": registry.live_entry(registry.load_record("a"))}
    assert registry.session_names("S") == ["a"]
    assert registry.index_locked() == jobs
    registry.write_index({"z": {"status": registry.RUNNING}})
    assert registry.index_locked() == {"z": {"status": registry.RUNNING}}


def test_session_add_appends_and_the_list_has_each_name_once():
    registry.session_add("S2", "x")
    registry.session_add("S2", "x")
    registry.session_add("S2", "y")
    assert registry.session_names("S2") == ["x", "y"]
    assert registry.session_names("unknown") == []


def test_current_record_finalises_a_running_job_whose_process_is_gone():
    assert registry.current_record("ghost") is None
    write_record(
        "gone",
        status=registry.RUNNING,
        pid=2_000_000_000,
        pid_starttime=1,
        start_ts=1.0,
        pid_ns=procfs.pid_namespace(),
        boot_id=procfs.boot_id(),
    )
    assert registry.current_record("gone")["status"] == registry.EXITED
    assert registry.load_record("gone")["status"] == registry.EXITED


@pytest.mark.parametrize("status", [registry.EXITED, registry.KILLED])
def test_current_record_leaves_a_finished_record_as_it_is(status):
    write_record("done", status=status)
    assert registry.current_record("done")["status"] == status


def test_save_record_fsyncs_the_temp_file_before_replace_and_the_directory_after(monkeypatch):
    meta = {"name": "saved", "status": registry.EXITED, "end_ts": time.time()}
    assert_durable_write(
        monkeypatch, lambda: registry.save_record(meta), registry.meta_path("saved")
    )


def test_archive_record_fsyncs_the_temp_file_before_replace_and_the_directory_after(monkeypatch):
    now = time.time()
    meta = {"name": "archived", "status": registry.EXITED, "end_ts": now}
    target = registry.history_root() / registry.utc_day(now) / "archived.json"
    assert_durable_write(monkeypatch, lambda: registry.archive_record(meta, now), target)


def test_write_schedenv_fsyncs_the_temp_file_before_replace_and_the_directory_after(monkeypatch):
    assert_durable_write(
        monkeypatch,
        lambda: spawn.write_schedenv("sched", {"A": "1"}),
        registry.schedenv_path("sched"),
    )


def test_the_three_writers_leave_a_record_that_reads_back_whole():
    now = time.time()
    saved = {"name": "saved", "status": registry.EXITED, "end_ts": now}
    registry.save_record(saved)
    assert registry.load_record("saved") == saved
    archived = {"name": "archived", "status": registry.EXITED, "end_ts": now}
    registry.archive_record(archived, now)
    assert (registry.history_root() / registry.utc_day(now) / "archived.json").is_file()
    assert registry.load_record("archived") == archived
    env = {"A": "1", "B": "two"}
    spawn.write_schedenv("sched", env)
    assert spawn.read_schedenv("sched") == env
    assert stat.S_IMODE(registry.schedenv_path("sched").stat().st_mode) == 0o600
    direct = core.BASE / "direct.json"
    registry.write_durably(direct, json.dumps({"name": "direct"}))
    assert registry.read_record(direct) == {"name": "direct"}
    assert list(core.BASE.rglob("*.tmp")) == []


def _unreadable_lines(err: str, path) -> list[str]:
    return [ln for ln in err.splitlines() if str(path) in ln and "unreadable" in ln]


def test_a_zero_byte_record_is_reported_once_with_its_path_by_status(capsys):
    broken = core.BASE / "x.json"
    broken.write_bytes(b"")
    args = ns(name="x")
    assert commands.cmd_status(args) == registry.EXIT_NOTFOUND
    first = capsys.readouterr().err
    assert len(_unreadable_lines(first, broken)) == 1
    assert commands.cmd_status(args) == registry.EXIT_NOTFOUND
    second = capsys.readouterr().err
    assert _unreadable_lines(second, broken) == []


def test_a_zero_byte_record_is_reported_by_list_and_list_all(capsys):
    healthy = {"name": "healthy", "status": registry.SCHEDULED, "scheduled_ts": time.time() + 3600}
    (core.BASE / "healthy.json").write_text(json.dumps(healthy))
    table_broken = core.BASE / "table-broken.json"
    table_broken.write_bytes(b"")
    assert commands.cmd_list(ns()) == 0
    table = capsys.readouterr()
    assert "healthy" in table.out
    assert len(_unreadable_lines(table.err, table_broken)) == 1
    all_broken = core.BASE / "all-broken.json"
    all_broken.write_bytes(b"")
    assert commands.cmd_list(ns(all=True)) == 0
    every = capsys.readouterr()
    assert "healthy" in every.out
    assert len(_unreadable_lines(every.err, all_broken)) == 1
