"""The repository-config guard: a git hook exports the repository variables it runs with, so every
test subprocess runs git without them, and the repository the suite runs in must come out with the
same `core.bare`, `core.worktree` and `core.hooksPath` it went in with. A test or hook that runs
`git init` or `git config` against the outer repository changes those keys; the guard restores them
and fails the session, naming each one."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

__all__ = [
    "CONFIG_KEYS",
    "GIT_REPO_VARS",
    "assert_config_unchanged",
    "changed_keys",
    "clean_env",
    "config_snapshot",
]

GIT_REPO_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
)
CONFIG_KEYS = (
    "core.bare",
    "core.worktree",
    "core.hooksPath",
)


def clean_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """A copy of `env` (default: this process's) without the git repository variables."""
    return {k: v for k, v in (os.environ if env is None else env).items() if k not in GIT_REPO_VARS}


def config_snapshot(repo: Path) -> dict[str, str | None]:
    """Each key of `CONFIG_KEYS` as the repository's local value, or None when it is unset."""
    snapshot: dict[str, str | None] = {}
    for key in CONFIG_KEYS:
        done = subprocess.run(
            ["git", "-C", str(repo), "config", "--local", "--get", key],
            capture_output=True,
            text=True,
            check=False,
            env=clean_env(),
        )
        if done.returncode == 0:
            snapshot[key] = done.stdout.strip()
        elif done.returncode == 1:
            snapshot[key] = None
        else:
            raise RuntimeError(
                f"git -C {repo} config --local --get {key} failed "
                f"(exit {done.returncode}): {done.stderr.strip()}"
            )
    return snapshot


def changed_keys(before: dict[str, str | None], after: dict[str, str | None]) -> list[str]:
    """One line per changed key, naming the key, the old and the new value."""
    return [
        f"{key}: {before[key]!r} -> {after[key]!r}"
        for key in CONFIG_KEYS
        if before[key] != after[key]
    ]


def assert_config_unchanged(repo: Path, before: dict[str, str | None]) -> None:
    """Restore every key that changed since `before`, then raise AssertionError naming it."""
    after = config_snapshot(repo)
    changed = [(key, before[key], after[key]) for key in CONFIG_KEYS if before[key] != after[key]]
    if not changed:
        return
    for key, old, _new in changed:
        args = ["--unset", key] if old is None else [key, old]
        done = subprocess.run(
            ["git", "-C", str(repo), "config", "--local", *args],
            capture_output=True,
            text=True,
            check=False,
            env=clean_env(),
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"restoring {key} in {repo} failed (exit {done.returncode}): {done.stderr.strip()}"
            )
    raise AssertionError(
        f"the repository {repo} had its configuration changed by a test or hook that ran "
        "`git init` or `git config` against the outer repository: "
        + "; ".join(f"{key}: {old!r} -> {new!r}" for key, old, new in changed)
        + " (every changed key was restored)"
    )
