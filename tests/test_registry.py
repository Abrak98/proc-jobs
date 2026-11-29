"""The registry's files, history folders, live index, session lists and lock."""

from __future__ import annotations

import json

import pytest

from proc_lib import core, registry


def write_record(name: str, **fields) -> dict:
    record = {"name": name, **fields}
    (core.BASE / f"{name}.json").write_text(json.dumps(record))
    return record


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
    }
    scheduled = {"status": registry.SCHEDULED, "scheduled_ts": 9.0}
    assert registry.live_entry(scheduled) == {"status": "scheduled", "scheduled_ts": 9.0}
    assert registry.live_entry({"status": registry.EXITED}) is None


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
    write_record("gone", status=registry.RUNNING, pid=2_000_000_000, pid_starttime=1, start_ts=1.0)
    assert registry.current_record("gone")["status"] == registry.EXITED
    assert registry.load_record("gone")["status"] == registry.EXITED


@pytest.mark.parametrize("status", [registry.EXITED, registry.KILLED])
def test_current_record_leaves_a_finished_record_as_it_is(status):
    write_record("done", status=status)
    assert registry.current_record("done")["status"] == status
