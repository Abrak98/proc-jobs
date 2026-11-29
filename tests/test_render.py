"""The text and JSON views of a job record, with a fixed clock."""

from __future__ import annotations

import pytest

from proc_lib import core, registry, render

T0 = 1_700_000_000.0


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(core, "now", lambda: T0)


def running(**extra) -> dict:
    return {
        "name": "j",
        "status": registry.RUNNING,
        "pid": 42,
        "start_ts": T0 - 65,
        "cmd": ["echo", "hi"],
        **extra,
    }


def test_cmd_str_joins_the_argv_and_is_empty_without_one():
    assert render.cmd_str({"cmd": ["echo", "hi"]}) == "echo hi"
    assert render.cmd_str({}) == ""


def test_elapsed_is_clock_style_and_a_dash_before_the_start():
    assert render.elapsed(running(start_ts=T0 - 3725)) == "1:02:05"
    assert render.elapsed({"status": registry.SCHEDULED}) == "-"


def test_iso_short_is_utc_to_the_second():
    assert render.iso_short(0) == "1970-01-01T00:00:00Z"


def test_verdict_line_names_each_state():
    assert render.verdict_line(running()) == "j: running pid=42 for 1m5s"
    done = {
        "name": "j",
        "status": registry.EXITED,
        "exit_code": 0,
        "start_ts": T0 - 10,
        "end_ts": T0 - 4,
    }
    assert render.verdict_line(done) == "j: exited rc=0 after 6s"
    scheduled = {"name": "s", "status": registry.SCHEDULED, "scheduled_ts": T0 + 90}
    assert render.verdict_line(scheduled) == (
        f"s: scheduled for {render.iso_short(T0 + 90)} (in 1m30s)"
    )
    assert render.verdict_line({"name": "c", "status": registry.KILLED}) == (
        "c: cancelled before start"
    )


def test_job_succeeded_wants_a_clean_exit():
    assert render.job_succeeded({"status": registry.EXITED, "exit_code": 0})
    assert not render.job_succeeded({"status": registry.EXITED, "exit_code": 1})
    assert not render.job_succeeded({"status": registry.KILLED, "exit_code": 0})


def test_list_json_carries_what_a_live_listing_shows():
    meta = running(pid_starttime=7, owner={"session": "s"})
    assert render.list_json(meta) == {
        "name": "j",
        "status": "running",
        "alive": True,
        "exit_code": None,
        "pid": 42,
        "pid_starttime": 7,
        "owner": {"session": "s"},
        "start_ts": T0 - 65,
        "elapsed_s": 65,
    }
    scheduled = {"name": "s", "status": registry.SCHEDULED, "scheduled_ts": T0 + 5}
    assert render.list_json(scheduled)["scheduled_ts"] == T0 + 5


def test_error_line_goes_to_stderr_with_the_tool_name(capsys):
    render.error_line("boom")
    captured = capsys.readouterr()
    assert captured.err == "proc: boom\n"
    assert captured.out == ""
