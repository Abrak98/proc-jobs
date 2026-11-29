"""Starting a job: env parsing and masking, the owner, the schedule sidecars, the spawn."""

from __future__ import annotations

import contextlib
import os

import pytest

from proc_lib import registry, spawn

T0 = 1_700_000_000.0


def test_parse_env_takes_key_value_pairs():
    assert spawn.parse_env(["A=1", "B=", "C=x=y"]) == {"A": "1", "B": "", "C": "x=y"}


@pytest.mark.parametrize("bad", ["NOEQ", "=x", "1A=x", "A-B=x"])
def test_parse_env_refuses_a_malformed_pair(bad):
    with pytest.raises(ValueError, match="--env"):
        spawn.parse_env([bad])


def test_masked_env_hides_the_value_of_a_secret_looking_key():
    masked = spawn.masked_env({"API_TOKEN": "s3", "db_password": "p", "PLAIN": "v"})
    assert masked == {"API_TOKEN": "***", "db_password": "***", "PLAIN": "v"}


def test_owner_comes_from_the_session_and_project_variables(monkeypatch):
    assert spawn.owner_from_env() == {}
    monkeypatch.setenv(registry.ENV_OWNER_SESSION, "s1")
    assert spawn.owner_from_env() == {"session": "s1"}
    monkeypatch.setenv(registry.ENV_OWNER_PROJECT, "p1")
    assert spawn.owner_from_env() == {"session": "s1", "project": "p1"}


def test_run_spec_records_what_a_scheduled_start_needs():
    spec = spawn.run_spec(["a", "b"], "/x", 5, {"K": "V"}, True, False, T0)
    assert spec == {
        "cmd": ["a", "b"],
        "cwd": "/x",
        "timeout": 5,
        "env": {"K": "V"},
        "heavy": True,
        "force_concurrent": False,
        "scheduled_ts": T0,
        "scheduled_iso": registry.iso_utc(T0),
    }


def test_the_schedule_sidecar_keeps_the_full_environment_privately():
    spawn.write_schedenv("n", {"A": "b"})
    path = registry.schedenv_path("n")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert spawn.read_schedenv("n") == {"A": "b"}
    spawn.drop_schedenv("n")
    spawn.drop_schedenv("n")
    assert not path.exists()
    with pytest.raises(spawn.LaunchError, match="unreadable"):
        spawn.read_schedenv("n")


def test_set_next_run_records_the_run_and_its_environment():
    meta = {"name": "n"}
    spec = spawn.run_spec(["a"], "/x", None, {}, False, False, T0)
    spawn.set_next_run(meta, spec, {"A": "1"})
    assert meta["next_run"] == {"at_ts": T0, "spec": spec}
    assert spawn.read_schedenv("n") == {"A": "1"}


def test_spawn_job_starts_a_detached_wrapper_that_records_the_exit_code():
    meta = spawn.spawn_job(
        "sj", ["bash", "-c", "exit 3"], "/tmp", None, False, dict(os.environ), {}
    )
    with contextlib.suppress(ChildProcessError):
        os.waitpid(meta["pid"], 0)
    assert meta["status"] == registry.RUNNING
    assert meta["cmd"] == ["bash", "-c", "exit 3"]
    assert meta["log_path"] == str(registry.log_path("sj"))
    assert registry.read_rc(meta) == 3


def test_spawn_job_refuses_a_missing_working_directory():
    with pytest.raises(spawn.LaunchError, match="cwd missing"):
        spawn.spawn_job("nocwd", ["true"], "/no/such/dir", None, False, dict(os.environ), {})
