"""The repository-config guard: the environment a test's git runs with, and the core keys the suite
must not change."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from .repo_config_guard import (
    CONFIG_KEYS,
    GIT_REPO_VARS,
    assert_config_unchanged,
    changed_keys,
    clean_env,
    config_snapshot,
)


def _repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], env=clean_env(), check=True)
    return path


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=clean_env(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_clean_env_removes_every_git_repository_variable_and_keeps_path(monkeypatch):
    for name in GIT_REPO_VARS:
        monkeypatch.setenv(name, "/tmp/leaked")
    env = clean_env()
    assert not set(GIT_REPO_VARS) & set(env)
    assert env["PATH"] == os.environ["PATH"]


def test_config_snapshot_of_a_fresh_repo(tmp_path):
    repo = _repo(tmp_path / "repo")
    assert config_snapshot(repo) == {
        "core.bare": "false",
        "core.worktree": None,
        "core.hooksPath": None,
    }


def test_config_snapshot_reads_a_set_key(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git(repo, "config", "core.hooksPath", "/x")
    assert config_snapshot(repo)["core.hooksPath"] == "/x"


def test_config_snapshot_of_a_path_that_is_not_a_repository_raises(tmp_path):
    missing = tmp_path / "not-a-repository"
    with pytest.raises(RuntimeError) as raised:
        config_snapshot(missing)
    assert str(missing) in str(raised.value)


def test_changed_keys_is_empty_for_equal_snapshots_and_names_each_change():
    before = {"core.bare": "false", "core.worktree": None, "core.hooksPath": None}
    assert changed_keys(before, dict(before)) == []
    after = {"core.bare": "true", "core.worktree": None, "core.hooksPath": "/x"}
    assert changed_keys(before, after) == [
        "core.bare: 'false' -> 'true'",
        "core.hooksPath: None -> '/x'",
    ]


def test_an_unchanged_repository_passes_the_guard(tmp_path):
    repo = _repo(tmp_path / "repo")
    assert_config_unchanged(repo, config_snapshot(repo))


def test_a_changed_bare_key_fails_the_guard_and_is_restored(tmp_path):
    repo = _repo(tmp_path / "repo")
    before = config_snapshot(repo)
    _git(repo, "config", "core.bare", "true")
    with pytest.raises(AssertionError) as raised:
        assert_config_unchanged(repo, before)
    assert "core.bare" in str(raised.value)
    assert _git(repo, "config", "--local", "--get", "core.bare") == "false"


def test_a_changed_worktree_key_fails_the_guard_and_is_unset(tmp_path):
    repo = _repo(tmp_path / "repo")
    before = config_snapshot(repo)
    _git(repo, "config", "core.worktree", "/x")
    with pytest.raises(AssertionError) as raised:
        assert_config_unchanged(repo, before)
    assert "core.worktree" in str(raised.value)
    assert config_snapshot(repo)["core.worktree"] is None


def test_a_changed_hookspath_key_fails_the_guard_and_is_unset(tmp_path):
    repo = _repo(tmp_path / "repo")
    before = config_snapshot(repo)
    _git(repo, "config", "core.hooksPath", "/x")
    with pytest.raises(AssertionError) as raised:
        assert_config_unchanged(repo, before)
    assert "core.hooksPath" in str(raised.value)
    assert config_snapshot(repo)["core.hooksPath"] is None


def test_a_leaked_git_dir_does_not_reach_another_repository(tmp_path, monkeypatch):
    repo_a = _repo(tmp_path / "a")
    repo_b = _repo(tmp_path / "b")
    monkeypatch.setenv("GIT_DIR", str(repo_a / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo_a))
    subprocess.run(
        ["git", "-C", str(repo_b), "config", "core.bare", "true"],
        env=clean_env(),
        check=True,
        capture_output=True,
    )
    assert config_snapshot(repo_b)["core.bare"] == "true"
    assert config_snapshot(repo_a)["core.bare"] == "false"


def test_the_guard_keys_are_the_three_core_keys():
    assert CONFIG_KEYS == ("core.bare", "core.worktree", "core.hooksPath")
