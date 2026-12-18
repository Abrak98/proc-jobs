"""The memory check before a start: what the job is expected to need against MemAvailable,
the peaks kept per job name, and the peak column of `proc list`."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from proc_lib import commands, core, memory_check, procfs, registry, render

from .conftest import ns, wait_terminal

MB = 1024
T0 = 1_800_000_000.0


@pytest.fixture
def available(monkeypatch):
    kb = [500 * MB]
    monkeypatch.setattr(memory_check, "available_kb", lambda: kb[0])
    return kb


def start_job(name, *cmd, need_mb=None, start_anyway=False, at=None) -> int:
    return commands.cmd_start(
        ns(
            name=name,
            timeout=None,
            cwd="/tmp",
            env=[],
            at=at,
            need_mb=need_mb,
            start_anyway=start_anyway,
            cmd=["--", *cmd],
        )
    )


def kill_quietly(name):
    commands.cmd_kill(ns(name=name, force=True))


def test_a_job_with_no_history_and_no_amount_starts_unchecked(available, capsys):
    available[0] = 1
    assert start_job("fresh", "true") == 0
    wait_terminal("fresh")
    assert registry.load_record("fresh")["status"] == registry.EXITED


def test_a_given_amount_that_fits_starts(available):
    assert start_job("fits", "true", need_mb=400) == 0
    wait_terminal("fits")
    assert registry.load_record("fits") is not None


def test_a_given_amount_that_does_not_fit_is_refused_in_one_line_naming_both_numbers(
    available, capsys
):
    assert start_job("big", "true", need_mb=600) == registry.EXIT_NO_MEMORY
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert "600 MB" in err and "500 MB" in err and "--start-anyway" in err
    assert registry.load_record("big") is None


def test_a_recorded_peak_is_the_expected_need(available, capsys):
    registry.record_peak_kb("hist", 700 * MB)
    assert start_job("hist", "true") == registry.EXIT_NO_MEMORY
    err = capsys.readouterr().err
    assert "700 MB" in err and "500 MB" in err and "last 1 run" in err
    assert registry.load_record("hist") is None


def test_the_largest_of_the_last_runs_counts_and_older_ones_are_forgotten(available):
    registry.record_peak_kb("old", 9000 * MB)
    for _ in range(registry.PEAKS_KEPT):
        registry.record_peak_kb("old", 100 * MB)
    assert registry.recent_peaks_kb("old") == [100 * MB] * registry.PEAKS_KEPT
    registry.record_peak_kb("old", 450 * MB)
    registry.record_peak_kb("old", 100 * MB)
    assert memory_check.expected_need("old", None).kb == 450 * MB


def test_a_given_amount_overrides_the_recorded_peak(available):
    registry.record_peak_kb("both", 700 * MB)
    assert start_job("both", "true", need_mb=100) == 0
    wait_terminal("both")


def test_start_anyway_starts_although_it_does_not_fit(available):
    assert start_job("forced", "true", need_mb=600, start_anyway=True) == 0
    wait_terminal("forced")
    assert registry.load_record("forced")["status"] == registry.EXITED


def test_an_unreadable_memory_figure_stops_the_start_with_the_cause(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(memory_check, "MEMINFO", str(tmp_path / "missing"))
    assert start_job("blind", "true", need_mb=1) == registry.EXIT_USAGE
    assert "cannot read MemAvailable" in capsys.readouterr().err
    assert registry.load_record("blind") is None


def test_a_non_positive_amount_is_a_usage_error(available, capsys):
    assert start_job("zero", "true", need_mb=0) == registry.EXIT_USAGE
    assert "--need-mb" in capsys.readouterr().err


def test_a_finished_job_leaves_its_peak_for_the_next_start(available):
    rc = core.BASE / "ended.rc"
    rc.write_text("0\nmaxrss_kb 3000\n")
    meta = {
        "name": "ended",
        "status": registry.RUNNING,
        "pid": 2_000_000_000,
        "pid_starttime": 1,
        "pid_ns": procfs.pid_namespace(),
        "boot_id": procfs.boot_id(),
        "rc_path": str(rc),
    }
    registry.reconcile(meta)
    assert registry.recent_peaks_kb("ended") == [3000]
    registry.reconcile(meta)
    assert registry.recent_peaks_kb("ended") == [3000]


def test_a_job_with_no_peak_figure_records_nothing(available):
    rc = core.BASE / "nofig.rc"
    rc.write_text("0\nmaxrss_note GNU time left no figure, killed before it could report\n")
    registry.reconcile(
        {
            "name": "nofig",
            "status": registry.RUNNING,
            "pid": 2_000_000_000,
            "pid_starttime": 1,
            "pid_ns": procfs.pid_namespace(),
            "boot_id": procfs.boot_id(),
            "rc_path": str(rc),
        }
    )
    assert registry.recent_peaks_kb("nofig") == []


def test_a_scheduled_job_that_does_not_fit_stays_scheduled_until_it_does(available, monkeypatch):
    now = [T0]
    monkeypatch.setattr(core, "now", lambda: now[0])
    at = datetime.fromtimestamp(T0 + 60, tz=UTC).isoformat()
    assert start_job("later", "true", need_mb=600, at=at) == 0
    now[0] = T0 + 60
    commands.cmd_launch_due(ns())
    assert registry.load_record("later")["status"] == registry.SCHEDULED
    available[0] = 700 * MB
    commands.cmd_launch_due(ns())
    assert wait_terminal("later")["status"] == registry.EXITED


def test_a_scheduled_job_with_start_anyway_launches_although_it_does_not_fit(
    available, monkeypatch
):
    now = [T0]
    monkeypatch.setattr(core, "now", lambda: now[0])
    at = datetime.fromtimestamp(T0 + 60, tz=UTC).isoformat()
    assert start_job("pushed", "true", need_mb=600, start_anyway=True, at=at) == 0
    now[0] = T0 + 60
    commands.cmd_launch_due(ns())
    assert wait_terminal("pushed")["status"] == registry.EXITED


def test_list_shows_the_peak_of_a_running_job(available, capsys):
    assert start_job("holder", "sleep", "30") == 0
    capsys.readouterr()
    try:
        commands.cmd_list(ns(running=True))
        out = capsys.readouterr().out.splitlines()
        assert "PEAK" in out[0]
        row = next(line for line in out if line.startswith("holder"))
        assert " MB " in row
        commands.cmd_list(ns(running=True, json=True))
        rows = json.loads(capsys.readouterr().out)
        assert rows[0]["peak_rss_kb"] > 0
    finally:
        kill_quietly("holder")


def test_list_shows_the_recorded_peak_of_a_finished_job(available, capsys):
    assert start_job("done", "true") == 0
    wait_terminal("done")
    meta = registry.load_record("done")
    meta["cost"] = {"maxrss_kb": 2048 * MB}
    registry.save_record(meta)
    commands.cmd_list(ns(all=True))
    row = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("done"))
    assert "2048 MB" in row


def test_shortfall_is_none_when_the_need_is_unknown_or_fits(available):
    assert memory_check.shortfall("nobody", None) is None
    assert memory_check.shortfall("nobody", 500) is None
    assert "501 MB" in memory_check.shortfall("nobody", 501)


def test_expected_need_names_its_source(available):
    need = memory_check.expected_need("n", 8)
    assert isinstance(need, memory_check.ExpectedNeed)
    assert need.kb == 8 * MB and "--need-mb" in need.source
    assert memory_check.expected_need("n", None) is None


def test_available_kb_reads_memavailable_from_meminfo(tmp_path, monkeypatch):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 9 kB\nMemAvailable:    1234 kB\n")
    monkeypatch.setattr(memory_check, "MEMINFO", str(meminfo))
    assert memory_check.available_kb() == 1234
    meminfo.write_text("MemTotal: 9 kB\n")
    with pytest.raises(memory_check.MemoryCheckError, match="no MemAvailable"):
        memory_check.available_kb()


def test_session_peak_measures_a_verified_job_and_not_an_unverified_view():
    start_job("peak", "sleep", "30")
    meta = registry.load_record("peak")
    try:
        assert procfs.session_peak_kb(meta) > 0
        assert procfs.session_peak_kb({**meta, "pid_ns": "pid:[1]"}) is None
    finally:
        commands.cmd_kill(ns(name="peak", force=True))


def test_peak_text_is_megabytes_or_a_dash():
    assert render.peak_text(None) == "-"
    assert render.peak_text(2048 * MB) == "2048 MB"


def test_the_figure_is_read_from_the_kernel_meminfo():
    assert memory_check.MEMINFO == "/proc/meminfo"
    assert memory_check.available_kb() > 0
