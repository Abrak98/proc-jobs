"""A guarded job whose launch boot the local journal proves ended is settled; anything less is
left running and unsignaled."""

from __future__ import annotations

import builtins
import io
import json
import os
import subprocess

import pytest

from proc_lib import boot_history, cli, commands, core, procfs, registry

from .conftest import ns, start, terminate_job_tree

EARLIER = "11111111-2222-4333-8444-555555555555"
EARLIER_COMPACT = EARLIER.replace("-", "")
CURRENT_COMPACT = "f" * 32


class FakeJournal:
    """Fake host evidence: the last journal entry time of each boot the test declares ended.

    Like the real reader it answers a lock-held ``probe=False`` ask only for boots already read."""

    def __init__(self):
        self.known: dict[str, float] = {}
        self.seen: list[tuple[str, bool]] = []
        self.read: set[str] = set()

    def __call__(self, boot, probe=True):
        self.seen.append((boot, probe))
        if probe:
            self.read.add(boot)
        return self.known.get(boot) if boot in self.read else None


@pytest.fixture
def journal(monkeypatch):
    fake = FakeJournal()
    monkeypatch.setattr(core, "earlier_boot_last_entry", fake)
    return fake


@pytest.fixture(autouse=True)
def quiet_host_forks(monkeypatch):
    """Report a host that forks nothing while a session is scanned.

    The empty-session proof refuses to settle when the host-wide fork counter moves during the
    scan, so on a busy machine a single command would see "unverified" instead of "ended"."""
    real_open = builtins.open
    monkeypatch.setattr(
        builtins,
        "open",
        lambda path, *args, **kwargs: (
            io.StringIO("processes 1000\n")
            if path == "/proc/stat"
            else real_open(path, *args, **kwargs)
        ),
    )


@pytest.fixture
def signals(monkeypatch):
    sent = []
    monkeypatch.setattr(core, "signal_session", lambda meta, sig: sent.append(sig))
    return sent


def _midway(record: dict) -> float:
    return (record["start_ts"] + core.now()) / 2


def _ended_launch(name: str, boot: str = EARLIER, **changes) -> dict:
    """A real guarded launch whose whole session has ended, recorded as running on `boot`."""
    start(name, "sleep", "30")
    terminate_job_tree(name)
    record = registry.load_record(name)
    record.update(status="running", end_ts=None, exit_code=None, boot_id=boot, **changes)
    record.pop("session_ended", None)
    rc = registry.rc_path(name)
    if rc.exists():
        rc.unlink()
    registry.save_record(record)
    return record


def test_proven_earlier_boot_settles_status_wait_list_and_index_without_signal(journal, signals):
    record = _ended_launch("daily")
    journal.known[EARLIER] = _midway(record)
    assert "daily" in registry.live_index()
    assert cli.main(["status", "daily", "--json"]) == 0
    settled = registry.load_record("daily")
    assert settled["status"] == "lost" and settled["session_ended"] is True
    assert "earlier boot" in settled["end_reason"]
    assert settled["end_ts"] is None and settled["exit_code"] is None
    assert "daily" not in registry.live_index()
    assert cli.main(["wait", "daily", "--timeout", "0"]) == registry.EXIT_JOB_FAILED
    assert signals == []
    assert commands.cmd_rm(ns(name=["daily"], force=False)) == 0


def test_list_settles_from_the_live_index(journal, signals):
    record = _ended_launch("indexed")
    journal.known[EARLIER] = _midway(record)
    assert cli.main(["list", "--json"]) == 0
    assert registry.load_record("indexed")["status"] == "lost"
    assert "indexed" not in registry.live_index()
    assert signals == []


def test_start_of_the_same_name_sees_the_settled_record_not_a_running_job(journal, capsys):
    record = _ended_launch("again")
    journal.known[EARLIER] = _midway(record)
    assert start("again", "true") == registry.EXIT_USAGE
    assert registry.load_record("again")["status"] == "lost"
    assert "already exists with status 'lost'" in capsys.readouterr().err
    assert commands.cmd_rm(ns(name=["again"], force=False)) == 0
    assert start("again", "true") == 0


def test_valid_sidecar_gives_the_exit_code_and_a_sidecar_alone_proves_nothing(journal):
    record = _ended_launch("sidecar")
    registry.rc_path("sidecar").write_text("0\n")
    assert cli.main(["status", "sidecar"]) == 0
    assert registry.load_record("sidecar")["status"] == "running"
    journal.known[EARLIER] = _midway(record)
    assert cli.main(["status", "sidecar"]) == 0
    settled = registry.load_record("sidecar")
    assert settled["status"] == "exited" and settled["exit_code"] == 0
    assert settled["session_ended"] is True and "earlier boot" in settled["end_reason"]


def test_random_boot_without_journal_evidence_is_refused_by_both_commands(journal, signals):
    _ended_launch("control", boot="0b9f6e4c-0000-4000-8000-123456789abc")
    for args in (["status", "control"], ["status", "control", "--confirm-legacy-end"]):
        cli.main(args)
        assert registry.load_record("control")["status"] == "running"
    assert signals == []


def test_repeated_recovery_changes_nothing(journal):
    record = _ended_launch("twice")
    journal.known[EARLIER] = _midway(record)
    assert cli.main(["status", "twice"]) == 0
    first = registry.load_record("twice")
    assert cli.main(["status", "twice"]) == 0
    assert registry.load_record("twice") == first


@pytest.mark.parametrize("ends_before_launch", [True, False])
def test_journal_that_ends_before_the_launch_or_is_unreadable_proves_nothing(
    journal, ends_before_launch
):
    record = _ended_launch("unreadable")
    if ends_before_launch:
        journal.known[EARLIER] = record["start_ts"] - 1
    assert cli.main(["status", "unreadable"]) == 0
    assert registry.load_record("unreadable")["status"] == "running"


def test_journal_entry_in_the_future_proves_nothing(journal):
    record = _ended_launch("future")
    journal.known[EARLIER] = core.now() + 3600
    assert procfs.ended_in_earlier_boot(record) is False


@pytest.mark.parametrize("missing", ["launch_guard", "launch_id", "pid_starttime", "start_ts"])
def test_partial_identity_proves_nothing(journal, missing):
    record = _ended_launch("partial")
    journal.known[EARLIER] = _midway(record)
    del record[missing]
    assert procfs.ended_in_earlier_boot(record) is False
    assert procfs.job_alive(record) is None


@pytest.mark.parametrize("view", ["nested_pid_namespace", "hidepid", "two_proc_mounts"])
def test_restricted_or_nested_procfs_proves_nothing(journal, monkeypatch, view):
    record = _ended_launch("restricted")
    journal.known[EARLIER] = _midway(record)
    assert procfs.ended_in_earlier_boot(record) is True
    real_open = builtins.open
    proc_mount = "25 20 0:23 / /proc rw,nosuid - proc proc rw"

    def fake_open(path, *args, **kwargs):
        if path == "/proc/self/status" and view == "nested_pid_namespace":
            return io.StringIO(f"NSpid:\t{os.getpid()}\t1\n")
        if path == "/proc/self/mountinfo" and view == "hidepid":
            return io.StringIO(proc_mount + " hidepid=2\n")
        if path == "/proc/self/mountinfo" and view == "two_proc_mounts":
            return io.StringIO(proc_mount + "\n" + proc_mount + "\n")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    assert procfs.ended_in_earlier_boot(record) is False


def test_record_of_the_current_boot_never_uses_the_journal(journal):
    record = _ended_launch("sameboot", boot=procfs.boot_id())
    journal.known[procfs.boot_id()] = _midway(record)
    assert procfs.ended_in_earlier_boot(record) is False
    assert journal.seen == []


def test_concurrent_replacement_is_not_settled_from_the_old_observation(journal):
    record = _ended_launch("swap")
    journal.known[EARLIER] = _midway(record)
    observed = registry.load_record("swap")
    assert procfs.job_alive(observed) is False
    replaced = {**observed, "launch_id": "other-launch"}
    registry.save_record(replaced)
    _, applied = registry.with_lock(lambda: registry.settle_record("swap", observed, False))
    assert applied is False
    assert registry.load_record("swap")["status"] == "running"


def test_live_session_of_another_start_time_is_left_alone(journal, signals):
    start("holder", "sleep", "30")
    try:
        live = registry.load_record("holder")
        journal.known[EARLIER] = _midway(live)
        stale = {**live, "boot_id": EARLIER, "pid_starttime": live["pid_starttime"] - 1}
        assert procfs.job_alive(stale) is None
        registry.save_record({**stale, "name": "ghost"})
        assert cli.main(["status", "ghost"]) == 0
        assert registry.load_record("ghost")["status"] == "running"
        assert procfs.job_alive(live) is True
        assert signals == []
    finally:
        terminate_job_tree("holder")


def test_remaining_session_member_is_left_running(journal, signals):
    start("survivor", "sleep", "30")
    try:
        live = registry.load_record("survivor")
        journal.known[EARLIER] = _midway(live)
        assert procfs.ended_in_earlier_boot({**live, "boot_id": EARLIER}) is False
    finally:
        terminate_job_tree("survivor")


def test_pending_next_run_is_promoted_as_after_any_ended_session(journal, signals):
    record = _ended_launch("recurring")
    journal.known[EARLIER] = _midway(record)
    record["next_run"] = {
        "at_ts": core.now() + 600,
        "spec": {"cmd": ["true"], "scheduled_ts": core.now() + 600},
    }
    registry.save_record(record)
    assert cli.main(["status", "recurring"]) == 0
    assert registry.load_record("recurring")["status"] == "scheduled"
    assert signals == []


def test_scheduled_record_is_not_touched(journal):
    registry.save_record(
        {
            "name": "later",
            "status": "scheduled",
            "scheduled_ts": core.now() + 600,
            "cmd": ["true"],
            "cwd": "/tmp",
        }
    )
    before = registry.load_record("later")
    assert cli.main(["status", "later"]) == 0
    assert registry.load_record("later") == before
    assert journal.seen == []


def test_warm_boot_evidence_reads_the_journal_before_any_lock(journal):
    record = _ended_launch("warm")
    journal.known[EARLIER] = _midway(record)
    registry.warm_boot_evidence("warm")
    assert journal.seen == [(EARLIER, True)]
    registry.warm_boot_evidence("absent-job")


def test_lock_held_reconcile_never_starts_the_journal_program(journal):
    record = _ended_launch("locked")
    journal.known[EARLIER] = _midway(record)
    registry.with_lock(lambda: registry.reconcile(registry.load_record("locked")))
    assert journal.seen and all(probe is False for _, probe in journal.seen)


def _fake_journal(monkeypatch, tmp_path, entries, machine="m" * 32):
    machine_file = tmp_path / boot_history.MACHINE_ID_PATH.name
    machine_file.write_text(machine + "\n")
    monkeypatch.setattr(boot_history, "MACHINE_ID_PATH", machine_file)
    monkeypatch.setattr(procfs, "boot_id", lambda: CURRENT_COMPACT)
    monkeypatch.setattr(boot_history, "boot_id", lambda: CURRENT_COMPACT)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        boot = argv[1].removeprefix("--boot=")
        entry = entries.get(boot)
        if entry is None:
            return subprocess.CompletedProcess(argv, 1, "", "no entries")
        return subprocess.CompletedProcess(argv, 0, json.dumps(entry) + "\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    boot_history.forget_boot_evidence()
    return calls


def _entry(boot, micros, machine="m" * 32):
    return {"_BOOT_ID": boot, "_MACHINE_ID": machine, "__REALTIME_TIMESTAMP": str(micros)}


def test_journal_proof_reads_each_boot_once_and_returns_the_last_entry(monkeypatch, tmp_path):
    entries = {
        EARLIER_COMPACT: _entry(EARLIER_COMPACT, 1_000_000_000),
        CURRENT_COMPACT: _entry(CURRENT_COMPACT, 2_000_000_000),
    }
    calls = _fake_journal(monkeypatch, tmp_path, entries)
    assert boot_history.earlier_boot_last_entry(EARLIER) == 1000.0
    assert boot_history.earlier_boot_last_entry(EARLIER_COMPACT) == 1000.0
    assert len(calls) == 2
    assert not any("--list-boots" in arg for call in calls for arg in call)


@pytest.mark.parametrize(
    "case", ["other_machine", "wrong_boot", "no_current", "ends_after_current", "malformed"]
)
def test_journal_that_does_not_prove_an_earlier_boot_gives_none(monkeypatch, tmp_path, case):
    entries = {
        EARLIER_COMPACT: _entry(EARLIER_COMPACT, 1_000_000_000),
        CURRENT_COMPACT: _entry(CURRENT_COMPACT, 2_000_000_000),
    }
    boot = EARLIER
    if case == "other_machine":
        entries[EARLIER_COMPACT] = _entry(EARLIER_COMPACT, 1_000_000_000, machine="x" * 32)
    elif case == "wrong_boot":
        entries[EARLIER_COMPACT] = _entry(CURRENT_COMPACT, 1_000_000_000)
    elif case == "no_current":
        del entries[CURRENT_COMPACT]
    elif case == "ends_after_current":
        entries[EARLIER_COMPACT] = _entry(EARLIER_COMPACT, 3_000_000_000)
    else:
        boot = "0"
    _fake_journal(monkeypatch, tmp_path, entries)
    assert boot_history.earlier_boot_last_entry(boot) is None


def test_current_and_non_string_boot_never_reach_the_journal(monkeypatch, tmp_path):
    calls = _fake_journal(monkeypatch, tmp_path, {})
    assert boot_history.earlier_boot_last_entry(CURRENT_COMPACT) is None
    assert boot_history.earlier_boot_last_entry(None) is None
    assert boot_history.earlier_boot_last_entry(7) is None
    assert calls == []


def test_probe_false_reads_only_what_was_already_read(monkeypatch, tmp_path):
    entries = {
        EARLIER_COMPACT: _entry(EARLIER_COMPACT, 1_000_000_000),
        CURRENT_COMPACT: _entry(CURRENT_COMPACT, 2_000_000_000),
    }
    calls = _fake_journal(monkeypatch, tmp_path, entries)
    assert boot_history.earlier_boot_last_entry(EARLIER, probe=False) is None
    assert calls == []
    assert boot_history.earlier_boot_last_entry(EARLIER) == 1000.0
    assert boot_history.earlier_boot_last_entry(EARLIER, probe=False) == 1000.0


def test_timeout_and_missing_program_are_not_proof_and_retry_only_after_the_window(
    monkeypatch, tmp_path
):
    calls = _fake_journal(monkeypatch, tmp_path, {})

    def broken(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == boot_history.JOURNAL_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", broken)
    assert boot_history.earlier_boot_last_entry(EARLIER) is None
    count = len(calls)
    assert boot_history.earlier_boot_last_entry(EARLIER) is None
    assert len(calls) == count
    assert boot_history.FAILURE_RETRY_SECONDS > 0
    monkeypatch.setattr(boot_history, "FAILURE_RETRY_SECONDS", 0.0)
    assert boot_history.earlier_boot_last_entry(EARLIER) is None
    assert len(calls) > count
