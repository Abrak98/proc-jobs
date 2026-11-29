"""The probe and the per-pass cost line of `launch-due`."""

from __future__ import annotations

import json
from pathlib import Path

from proc_lib import cost


def test_the_default_home_is_the_default_state_folder_only(tmp_path):
    assert cost.is_default_home(Path("~/.local/state/proc").expanduser())
    assert not cost.is_default_home(tmp_path)


def test_the_bounds_of_a_pass_that_started_nothing_are_the_documented_ones():
    assert cost.LAUNCH_DUE_BOUNDS == {
        "wall_s": 0.5,
        "cpu_s": 0.3,
        "rchar_mb": 1.0,
        "rss_mb": 40.0,
        "lock_hold_s": 0.2,
    }


def test_a_probe_reads_the_figures_the_bounds_are_set_against():
    assert set(cost.Probe().stats()) == {
        "wall_s",
        "cpu_s",
        "rss_mb",
        "rchar_mb",
        "read_mb",
        "write_mb",
    }


def test_finish_launch_due_writes_the_pass_line_and_returns_it(tmp_path):
    record = cost.finish_launch_due(
        tmp_path,
        cost.Probe(),
        entries=3,
        launched=0,
        failed=0,
        finalised=1,
        lock_wait_s=0.0,
        lock_hold_s=0.0,
    )
    assert record["path"] == "proc launch-due"
    assert (record["n"], record["finalised"]) == (3, 1)
    files = list((tmp_path / "cost").glob("*.jsonl"))
    assert [json.loads(line) for f in files for line in f.read_text().splitlines()] == [record]
