"""Shared fixtures. Every test runs against an isolated registry under a tmp
dir so no real ~/.local/state/proc/ job is ever touched."""

from __future__ import annotations

import argparse
import builtins
import io
from pathlib import Path

import pytest

from proc_lib import commands, core, hook_judge, launcher, procfs, registry

from .repo_config_guard import GIT_REPO_VARS, assert_config_unchanged, config_snapshot


@pytest.fixture(autouse=True)
def isolated_base(tmp_path, monkeypatch):
    """Point the engine's BASE at a fresh tmp dir for the duration of a test.

    All path helpers read core.BASE at call time, so this fully isolates the
    registry, logs, .rc sidecars and lockfile."""
    base = tmp_path / "proc"
    base.mkdir()
    monkeypatch.setattr(core, "BASE", base)
    return base


@pytest.fixture(autouse=True)
def stub_launcher(monkeypatch):
    """`start --at` installs the real launcher (systemd/cron of the machine running
    the tests); no test may touch that."""
    monkeypatch.setattr(launcher, "ensure", lambda base: launcher.Status("systemd", True, "stub"))


@pytest.fixture(autouse=True)
def stub_claude_hook(monkeypatch):
    """`start` registers the Claude Code hook in the user's settings; no test may touch
    the real ones."""
    monkeypatch.setattr(hook_judge, "ensure", lambda base, env=None: None)


@pytest.fixture(autouse=True)
def no_owner_env(monkeypatch):
    """The suite may itself run inside an agent session; a job's `owner` must come
    only from what a test sets."""
    monkeypatch.delenv(registry.ENV_OWNER_SESSION, raising=False)
    monkeypatch.delenv(registry.ENV_OWNER_PROJECT, raising=False)


@pytest.fixture(autouse=True, scope="session")
def git_repo_variables_removed():
    """Remove the repository variables a git hook exports for the whole session, so every git a
    test runs reaches the repository it names and never the one the suite runs in."""
    with pytest.MonkeyPatch.context() as patch:
        for name in GIT_REPO_VARS:
            patch.delenv(name, raising=False)
        yield


@pytest.fixture(autouse=True, scope="session")
def repository_config_unchanged(git_repo_variables_removed):
    """Fail the session, after restoring them, when a test changed the outer repository's core
    keys."""
    repo = Path(__file__).resolve().parent.parent
    before = config_snapshot(repo)
    yield
    assert_config_unchanged(repo, before)


@pytest.fixture(autouse=True)
def quiet_host_forks(monkeypatch):
    """Report a host that forks nothing while a session is scanned.

    The empty-session proof refuses to settle when the host-wide fork counter moves during the
    scan, so on a busy machine a single command would see "unverified" instead of "ended". A test
    of that refusal reports its own counter over this one."""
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


def ns(**kw) -> argparse.Namespace:
    """Build an argparse.Namespace with the given attributes (engine inputs)."""
    return argparse.Namespace(**kw)


def start(name, *cmd, timeout=None, cwd="/tmp", env=(), at=None) -> int:
    """Convenience: launch (or, with `at`, schedule) a job via the real cmd_start."""
    return commands.cmd_start(
        ns(name=name, timeout=timeout, cwd=cwd, env=list(env), at=at, cmd=["--", *cmd])
    )


def wait_terminal(name, deadline_s=10.0) -> dict:
    """Poll reconciliation for a terminal record; fail explicitly if it never arrives."""
    import time

    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        m = registry.with_lock(lambda: registry.reconcile_and_save(name))
        assert m is not None, f"job {name!r} lost its registry record"
        if m.get("status") in registry.TERMINAL and not registry.session_unsettled(m):
            return m
        time.sleep(0.05)
    raise AssertionError(f"job {name!r} did not reach a confirmed terminal state in {deadline_s}s")


def reap_terminal(name) -> dict:
    """Wait for a job the test itself started by reaping its wrapper (the test process is
    its parent), then reconcile once. Unlike `wait_terminal` this has no deadline to miss
    under load: waitpid returns exactly when the wrapper has exited, and the `.rc` it wrote
    before exiting is then in place. Only for a job that is certain to end by itself."""
    import contextlib
    import os

    pid = registry.load_record(name)["pid"]
    with contextlib.suppress(ChildProcessError):  # already reaped by subprocess' own cleanup
        os.waitpid(pid, 0)
    return registry.with_lock(lambda: registry.reconcile_and_save(name))


def terminate_job_tree(name, deadline_s=10.0) -> None:
    """Send SIGTERM to a running job's session until no process of it is left (`job_alive`).

    One signal is not enough: `start` returns before the wrapper has forked the command, so a
    process forked after the session scan misses the signal and keeps the job running."""
    import time

    m = registry.load_record(name)
    end = time.time() + deadline_s
    while procfs.job_alive(m) is not False:
        if time.time() >= end:
            raise AssertionError(f"{name} still has live processes after {deadline_s}s: {m}")
        procfs.signal_session(m, 15)
        time.sleep(0.02)


@pytest.fixture(autouse=True)
def no_host_journal(monkeypatch):
    """No test reads the real system journal: a record of another boot is unproven unless a test
    supplies its own host evidence."""
    monkeypatch.setattr(core, "earlier_boot_last_entry", lambda boot, probe=True: None)
