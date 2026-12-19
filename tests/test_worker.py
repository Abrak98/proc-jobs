"""Model workers: start checks, stream counters, the live view, and the surfaces it reaches.

The fixtures are the two harness dialects read on this host; the git and process parts run
against a tmp registry and a tmp repository with a linked worktree, with real short processes.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from proc_lib import cli, commands, core, procfs, registry, render, spawn, worker

from .conftest import ns, terminate_job_tree

FIXTURES = Path(__file__).parent / "fixtures" / "worker"
_GIT_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )


def make_repo(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    (main / "a.txt").write_text("one\n")
    (main / "b.txt").write_text("one\n")
    _git(main, "add", ".")
    _git(main, "commit", "-qm", "base")
    worktree = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "worker", str(worktree))
    return main, worktree


def base_sha(worktree: Path) -> str:
    return _git(worktree, "rev-parse", "HEAD").stdout.strip()


def harness_cmd(fixture: Path, harness: str, tail: str = "sleep 30") -> list[str]:
    flags = (
        ["--output-format", "stream-json", "--verbose", "--model", "opus", "--effort", "high"]
        if harness == "claude"
        else ["--json"]
    )
    return ["bash", "-c", f'cat "$1"; {tail}', "fake", str(fixture), *flags]


def start_worker(
    name: str,
    fixture: Path,
    harness: str,
    worktree: Path,
    *,
    tail: str = "sleep 30",
    env: list[str] | None = None,
) -> int:
    return commands.cmd_start(
        ns(
            name=name,
            timeout=None,
            cwd=str(worktree),
            env=env or [],
            at=None,
            cmd=["--", *harness_cmd(fixture, harness, tail)],
            worker=harness,
            model="opus",
            effort="high",
        )
    )


def start_plain(name: str, cwd: str, *cmd: str) -> int:
    return commands.cmd_start(
        ns(name=name, timeout=None, cwd=cwd, env=[], at=None, cmd=["--", *cmd])
    )


@contextlib.contextmanager
def running(name: str):
    try:
        yield
    finally:
        m = registry.load_record(name)
        if m is not None and procfs.job_alive(m):
            terminate_job_tree(name, deadline_s=5)


def wait_for_log(log: Path, needle: str, deadline_s: float = 5.0) -> None:
    import time

    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            if needle in log.read_text():
                return
        except OSError:
            pass
        time.sleep(0.02)
    raise AssertionError(f"log {log} never carried {needle!r}")


@pytest.fixture
def manual_meta(monkeypatch):
    monkeypatch.setattr(procfs, "session_cpu_ticks", lambda _meta: 0)
    return _manual_meta


def _manual_meta(log: Path, worktree: Path, base: str, harness: str = "claude") -> dict:
    return {
        "name": "w",
        "status": registry.RUNNING,
        "pid": None,
        "pid_starttime": None,
        "log_path": str(log),
        "start_ts": core.now(),
        "worker": {
            "harness": harness,
            "binary": "fake",
            "model": "opus",
            "effort": "high",
            "worktree": str(worktree),
            "base": base,
        },
    }


def test_exported_limits_and_the_secret_rule():
    assert worker.HARNESSES == ("claude", "codex")
    assert worker.QUIET_SECONDS == 120
    assert worker.STALL_SECONDS == 600
    assert worker.DIFF_TTL_SECONDS == 30
    assert worker.GIT_TIMEOUT_SECONDS == 10
    assert worker.READ_CAP_BYTES == 16 * 1024 * 1024
    assert spawn.is_secret_key("API_TOKEN")
    assert spawn.is_secret_key("db_password")
    assert not spawn.is_secret_key("PORT")


def test_claude_stream_counters():
    lines = (FIXTURES / "claude_stream.jsonl").read_text().splitlines()
    counters = worker.feed_lines("claude", lines, {})
    assert counters["session_id"] == "sess-abc"
    assert counters["tool_calls"] == {"Bash": 1, "Edit": 1, "Read": 1}
    assert counters["tool_calls_total"] == 3
    assert counters["context_tokens"] == 300 + 30 + 3000
    assert counters["tokens_in"] == 600 + 60 + 6000
    assert counters["tokens_out"] == 180
    assert counters["turns"] == 3
    assert counters["cost_usd"] == pytest.approx(0.42)
    assert counters["result"] == "success"
    assert counters["unparsed_lines"] == 1
    assert counters["last_action"] == "Read: README.md"
    assert counters["actions_seen"] == 3


def test_codex_stream_counters():
    lines = (FIXTURES / "codex_stream.jsonl").read_text().splitlines()
    counters = worker.feed_lines("codex", lines, {})
    assert counters["session_id"] == "th-1"
    assert counters["tool_calls"] == {"shell": 2, "file_change": 1, "collab:wait": 1}
    assert counters["tool_calls_total"] == 4
    assert counters["context_tokens"] is None
    assert counters["tokens_in"] == 1234
    assert counters["tokens_out"] == 56
    assert counters["turns"] == 1
    assert counters["result"] == "success"
    assert counters["cost_usd"] is None
    assert counters["last_action"] == "collab: wait"
    assert counters["actions_seen"] == 4


@pytest.mark.parametrize(
    "harness,fixture_name", [("claude", "claude_stream.jsonl"), ("codex", "codex_stream.jsonl")]
)
def test_feed_lines_incremental_matches_one_call(harness, fixture_name):
    lines = (FIXTURES / fixture_name).read_text().splitlines()
    whole = worker.feed_lines(harness, lines, {})
    for cut in range(1, len(lines)):
        first = worker.feed_lines(harness, lines[:cut], {})
        assert worker.feed_lines(harness, lines[cut:], first) == whole


def test_snapshot_never_consumes_a_partial_line(manual_meta, tmp_path):
    _main, worktree = make_repo(tmp_path)
    log = tmp_path / "w.log"
    line = (
        '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash",'
        '"input":{"command":"ls"}}],"usage":{"input_tokens":1}}}'
    )
    log.write_text(line[:20])
    meta = manual_meta(log, worktree, base_sha(worktree))
    first = worker.snapshot(meta)
    assert first["tool_calls_total"] == 0
    assert first["behind_bytes"] > 0
    with open(log, "a") as fh:
        fh.write(line[20:] + "\n")
    second = worker.snapshot(meta)
    assert second["tool_calls_total"] == 1
    assert second["tool_calls"] == {"Bash": 1}
    assert second["behind_bytes"] == 0


def test_check_start_refuses_missing_stream_flags(tmp_path):
    _main, worktree = make_repo(tmp_path)
    with pytest.raises(worker.WorkerError, match="output-format"):
        worker.check_start("claude", "opus", None, ["claude", "--verbose"], str(worktree), {})
    with pytest.raises(worker.WorkerError, match="verbose"):
        worker.check_start(
            "claude", "opus", None, ["claude", "--output-format", "stream-json"], str(worktree), {}
        )
    with pytest.raises(worker.WorkerError, match="--json"):
        worker.check_start("codex", "opus", None, ["codex", "exec"], str(worktree), {})


def test_check_start_refuses_a_model_mismatch(tmp_path):
    _main, worktree = make_repo(tmp_path)
    cmd = ["claude", "--output-format", "stream-json", "--verbose", "--model", "sonnet"]
    with pytest.raises(worker.WorkerError, match="argv runs model sonnet but --model says opus"):
        worker.check_start("claude", "opus", None, cmd, str(worktree), {})


def test_check_start_refuses_a_plain_directory(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(worker.WorkerError, match="linked git worktree"):
        worker.check_start(
            "claude",
            "opus",
            None,
            ["claude", "--output-format", "stream-json", "--verbose"],
            str(plain),
            {},
        )


def test_check_start_refuses_a_main_checkout(tmp_path):
    main, _worktree = make_repo(tmp_path)
    with pytest.raises(worker.WorkerError, match="main checkout"):
        worker.check_start(
            "claude",
            "opus",
            None,
            ["claude", "--output-format", "stream-json", "--verbose"],
            str(main),
            {},
        )


def test_check_start_refuses_secret_values_without_printing_them(tmp_path):
    _main, worktree = make_repo(tmp_path)
    env = {"FOO_TOKEN": "supersecretvalue"}
    with pytest.raises(worker.WorkerError) as caught:
        worker.check_start(
            "claude",
            "opus",
            None,
            ["claude", "--output-format", "stream-json", "--verbose", "--key", "supersecretvalue"],
            str(worktree),
            env,
        )
    assert "FOO_TOKEN" in str(caught.value)
    assert "supersecretvalue" not in str(caught.value)
    token = "ghp_" + "a" * 24
    with pytest.raises(worker.WorkerError, match="token-shaped string") as caught:
        worker.check_start(
            "claude",
            "opus",
            None,
            ["claude", "--output-format", "stream-json", "--verbose", token],
            str(worktree),
            {},
        )
    assert token not in str(caught.value)


def test_check_start_accepts_a_linked_worktree(tmp_path):
    _main, worktree = make_repo(tmp_path)
    block = worker.check_start(
        "claude",
        "opus",
        "high",
        ["claude", "--output-format", "stream-json", "--verbose", "--model", "opus"],
        str(worktree),
        {},
    )
    assert block["harness"] == "claude"
    assert block["binary"] == "claude"
    assert block["model"] == "opus"
    assert block["effort"] == "high"
    assert block["worktree"] == str(worktree)
    assert block["base"] == base_sha(worktree)


def test_cmd_start_refuses_model_without_worker(tmp_path, capsys):
    rc = commands.cmd_start(
        ns(
            name="nw",
            timeout=None,
            cwd=str(tmp_path),
            env=[],
            at=None,
            cmd=["--", "true"],
            model="opus",
        )
    )
    assert rc == registry.EXIT_USAGE
    assert "--model/--effort belong to --worker" in capsys.readouterr().err
    assert registry.load_record("nw") is None


def test_cmd_start_refuses_worker_with_at(tmp_path, capsys):
    rc = commands.cmd_start(
        ns(
            name="atw",
            timeout=None,
            cwd=str(tmp_path),
            env=[],
            at="2026-10-23T13:19:00Z",
            cmd=["--", "true"],
            worker="claude",
            model="opus",
            effort="high",
        )
    )
    assert rc == registry.EXIT_USAGE
    assert "cannot be scheduled with --at" in capsys.readouterr().err
    assert registry.load_record("atw") is None


def test_cmd_start_refusal_leaves_no_record_or_log(tmp_path, capsys, monkeypatch):
    _main, worktree = make_repo(tmp_path)
    monkeypatch.setenv("FOO_TOKEN", "supersecretvalue")
    cmd = [
        "bash",
        "-c",
        'cat "$1"; exec sleep 30',
        "fake",
        str(FIXTURES / "claude_stream.jsonl"),
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        "opus",
        "--api-key",
        "supersecretvalue",
    ]
    rc = commands.cmd_start(
        ns(
            name="refused",
            timeout=None,
            cwd=str(worktree),
            env=["FOO_TOKEN=supersecretvalue"],
            at=None,
            cmd=["--", *cmd],
            worker="claude",
            model="opus",
            effort="high",
        )
    )
    assert rc == registry.EXIT_USAGE
    err = capsys.readouterr().err
    assert "FOO_TOKEN" in err
    assert "supersecretvalue" not in err
    assert registry.load_record("refused") is None
    assert not registry.log_path("refused").exists()


def test_redact_removes_env_values_and_tokens():
    env = {"FOO_TOKEN": "supersecretvalue"}
    text = "Bash: curl -H supersecretvalue -d ghp_" + "a" * 24
    out = worker.redact(text, env)
    assert "supersecretvalue" not in out
    assert "ghp_" not in out
    assert out.count("***") == 2
    assert worker.redact("nothing secret", env) == "nothing secret"


def test_the_sidecar_and_view_never_hold_a_secret_value(tmp_path):
    _main, worktree = make_repo(tmp_path)
    secret = "secretvalue99"
    fixture = tmp_path / "secret_stream.jsonl"
    fixture.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": f"curl -H {secret} x"},
                        }
                    ],
                    "usage": {"input_tokens": 1},
                },
            }
        )
        + "\n"
    )
    with running("secret-w"):
        assert (
            start_worker("secret-w", fixture, "claude", worktree, env=[f"FOO_TOKEN={secret}"]) == 0
        )
        m = registry.load_record("secret-w")
        wait_for_log(Path(m["log_path"]), secret)
        sidecar = worker.sidecar_path(m)
        reader_env = {"FOO_TOKEN": secret}
        view = worker.snapshot(m, env=reader_env)
        assert "***" in view["last_action"]
        assert secret not in json.dumps(view)
        assert secret not in sidecar.read_text()
        assert secret not in json.dumps(m)
        assert commands.cmd_kill(ns(name="secret-w", force=True)) == 0
        m = registry.with_lock(lambda: registry.reconcile_and_save("secret-w"))
    view = worker.snapshot(m, env=reader_env)
    assert secret not in json.dumps(view)
    assert secret not in sidecar.read_text()


def test_a_secret_straddling_the_action_cut_is_redacted(manual_meta, tmp_path):
    _main, worktree = make_repo(tmp_path)
    secret = "supersecretvalue"
    log = tmp_path / "w.log"
    log.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": "x" * 70 + secret},
                        }
                    ]
                },
            }
        )
        + "\n"
    )
    block = worker.check_start(
        "claude",
        "opus",
        None,
        ["claude", "--output-format", "stream-json", "--verbose"],
        str(worktree),
        {"FOO_TOKEN": secret},
    )
    meta = manual_meta(log, worktree, base_sha(worktree))
    meta["worker"] = block
    view = worker.snapshot(meta, env={"FOO_TOKEN": secret})
    assert "***" in view["last_action"]
    assert secret[:4] not in view["last_action"]
    assert secret not in worker.sidecar_path(meta).read_text()


def test_the_final_view_waits_for_the_unread_end_of_the_log(manual_meta, tmp_path, monkeypatch):
    _main, worktree = make_repo(tmp_path)
    monkeypatch.setattr(worker, "READ_CAP_BYTES", 180)
    line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "echo " + "y" * 40}}
                ]
            },
        }
    )
    result = json.dumps(
        {
            "type": "result",
            "is_error": False,
            "num_turns": 3,
            "total_cost_usd": 0.5,
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }
    )
    log = tmp_path / "w.log"
    log.write_text("\n".join([line] * 12) + "\n" + result + "\n")
    meta = manual_meta(log, worktree, base_sha(worktree))
    meta["status"] = registry.EXITED
    sidecar = worker.sidecar_path(meta)
    first = worker.snapshot(meta)
    assert first["state"] == "ended"
    assert first["behind_bytes"] > 0
    assert first["cost_usd"] is None
    assert json.loads(sidecar.read_text())["final"] is False
    view = first
    for _ in range(30):
        view = worker.snapshot(meta)
        if json.loads(sidecar.read_text())["final"]:
            break
    assert view["result"] == "success"
    assert view["cost_usd"] == 0.5
    assert view["behind_bytes"] == 0
    assert json.loads(sidecar.read_text())["final"] is True


def test_snapshot_redacts_last_action(manual_meta, tmp_path):
    _main, worktree = make_repo(tmp_path)
    log = tmp_path / "w.log"
    log.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": "echo supersecretvalue"},
                        }
                    ]
                },
            }
        )
        + "\n"
    )
    meta = manual_meta(log, worktree, base_sha(worktree))
    view = worker.snapshot(meta, env={"FOO_TOKEN": "supersecretvalue"})
    assert "supersecretvalue" not in view["last_action"]
    assert "***" in view["last_action"]


def test_snapshot_counts_committed_uncommitted_and_untracked_changes(manual_meta, tmp_path):
    _main, worktree = make_repo(tmp_path)
    base = base_sha(worktree)
    (worktree / "a.txt").write_text("one\ntwo\n")
    _git(worktree, "add", "a.txt")
    _git(worktree, "commit", "-qm", "committed change")
    (worktree / "b.txt").write_text("one\nthree\n")
    (worktree / "c.txt").write_text("x\ny\n")
    log = tmp_path / "w.log"
    log.write_text("")
    view = worker.snapshot(manual_meta(log, worktree, base))
    assert view["files_changed"] == 3
    assert view["lines_added"] == 4
    assert view["lines_removed"] == 0
    assert view["diff_error"] is None


def test_snapshot_caches_the_diff_within_the_ttl(manual_meta, tmp_path, monkeypatch):
    _main, worktree = make_repo(tmp_path)
    base = base_sha(worktree)
    (worktree / "c.txt").write_text("x\ny\n")
    log = tmp_path / "w.log"
    log.write_text("")
    clock = [1_700_000_000.0]
    monkeypatch.setattr(core, "now", lambda: clock[0])
    meta = manual_meta(log, worktree, base)
    first = worker.snapshot(meta)
    assert (first["files_changed"], first["lines_added"]) == (1, 2)
    (worktree / "d.txt").write_text("z\n")
    clock[0] += 10
    cached = worker.snapshot(meta)
    assert (cached["files_changed"], cached["lines_added"]) == (1, 2)
    clock[0] += 25
    fresh = worker.snapshot(meta)
    assert (fresh["files_changed"], fresh["lines_added"]) == (2, 3)


def test_state_active_for_fresh_output(tmp_path):
    _main, worktree = make_repo(tmp_path)
    with running("active-w"):
        assert start_worker("active-w", FIXTURES / "claude_stream.jsonl", "claude", worktree) == 0
        m = registry.load_record("active-w")
        assert worker.snapshot(m)["state"] == "active"


def test_state_quiet_and_stalled_for_a_sleeping_job(tmp_path, monkeypatch):
    _main, worktree = make_repo(tmp_path)
    with running("quiet-w"):
        assert start_worker("quiet-w", FIXTURES / "claude_stream.jsonl", "claude", worktree) == 0
        m = registry.load_record("quiet-w")
        t0 = m["start_ts"]
        monkeypatch.setattr(core, "now", lambda: t0 + 200)
        worker.snapshot(m)
        assert worker.snapshot(m)["state"] == "quiet"
    with running("stalled-w"):
        assert start_worker("stalled-w", FIXTURES / "claude_stream.jsonl", "claude", worktree) == 0
        m = registry.load_record("stalled-w")
        t0 = m["start_ts"]
        monkeypatch.setattr(core, "now", lambda: t0 + 700)
        worker.snapshot(m)
        assert worker.snapshot(m)["state"] == "stalled"


def test_state_busy_for_a_cpu_looping_job(tmp_path, monkeypatch):
    import time

    _main, worktree = make_repo(tmp_path)
    with running("busy-w"):
        assert (
            start_worker(
                "busy-w",
                FIXTURES / "claude_stream.jsonl",
                "claude",
                worktree,
                tail="while :; do :; done",
            )
            == 0
        )
        m = registry.load_record("busy-w")
        t0 = m["start_ts"]
        monkeypatch.setattr(core, "now", lambda: t0 + 200)
        worker.snapshot(m)
        time.sleep(0.3)
        assert worker.snapshot(m)["state"] == "busy"


def test_state_ended_is_final_and_a_later_snapshot_returns_it(tmp_path):
    _main, worktree = make_repo(tmp_path)
    assert start_worker("ended-w", FIXTURES / "claude_stream.jsonl", "claude", worktree) == 0
    commands.cmd_kill(ns(name="ended-w", force=True))
    m = registry.with_lock(lambda: registry.reconcile_and_save("ended-w"))
    assert m["status"] in registry.TERMINAL
    view = worker.snapshot(m)
    assert view["state"] == "ended"
    sidecar = worker.sidecar_path(m)
    state = json.loads(sidecar.read_text())
    assert state["final"] is True
    Path(m["log_path"]).unlink()
    assert worker.snapshot(m) == view


def test_status_and_list_surfaces(tmp_path, capsys):
    _main, worktree = make_repo(tmp_path)
    with running("wk-surf"), running("plain-surf"):
        assert start_plain("plain-surf", str(tmp_path), "bash", "-c", "exec sleep 30") == 0
        assert start_worker("wk-surf", FIXTURES / "claude_stream.jsonl", "claude", worktree) == 0
        capsys.readouterr()
        assert commands.cmd_status(ns(name="wk-surf", json=True)) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["worker"]["harness"] == "claude"
        assert data["worker"]["model"] == "opus"
        assert data["worker"]["worktree"] == str(worktree)
        assert data["worker"]["state"] in {"active", "busy", "quiet", "stalled"}

        assert commands.cmd_status(ns(name="wk-surf")) == 0
        text = capsys.readouterr().out
        for line in (
            "worker:",
            "worktree:",
            "state:",
            "last action:",
            "context:",
            "diff:",
            "cost:",
        ):
            assert line in text

        assert commands.cmd_list(ns(json=True)) == 0
        rows = {row["name"]: row for row in json.loads(capsys.readouterr().out)}
        assert "worker" in rows["wk-surf"]
        assert "worker" not in rows["plain-surf"]

        assert commands.cmd_list(ns()) == 0
        header = capsys.readouterr().out.splitlines()[0]
        assert "WORKER" in header


def test_worker_cell_for_none_and_a_full_view():
    assert render.worker_cell(None) == "-"
    view = {
        "harness": "claude",
        "model": "opus",
        "state": "active",
        "context_tokens": 4000,
        "tool_calls_total": 3,
        "lines_added": 2,
        "lines_removed": 1,
        "files_changed": 1,
        "cost_usd": 0.42,
    }
    assert render.worker_cell(view) == "claude/opus active ctx 4k tools 3 +2/-1 1f $0.42"
    empty = dict(
        view, context_tokens=None, lines_added=None, lines_removed=None, files_changed=None
    )
    empty.pop("cost_usd")
    assert render.worker_cell(empty) == "claude/opus active ctx - tools 3 +-/-- -f -"


def test_kill_ends_the_worker_and_its_children(tmp_path):
    _main, worktree = make_repo(tmp_path)
    cmd = harness_cmd(FIXTURES / "claude_stream.jsonl", "claude", "sleep 60 & exec sleep 60")
    assert (
        commands.cmd_start(
            ns(
                name="tree-w",
                timeout=None,
                cwd=str(worktree),
                env=[],
                at=None,
                cmd=["--", *cmd],
                worker="claude",
                model="opus",
                effort="high",
            )
        )
        == 0
    )
    m = registry.load_record("tree-w")
    assert commands.cmd_kill(ns(name="tree-w", force=False)) == 0
    assert not procfs.job_alive(m)
    assert procfs.job_members(m) == []


def test_rm_deletes_the_worker_sidecar(tmp_path):
    _main, worktree = make_repo(tmp_path)
    assert start_worker("rm-w", FIXTURES / "claude_stream.jsonl", "claude", worktree) == 0
    m = registry.load_record("rm-w")
    worker.snapshot(m)
    sidecar = worker.sidecar_path(m)
    assert sidecar.exists()
    assert commands.cmd_kill(ns(name="rm-w", force=True)) == 0
    assert commands.cmd_rm(ns(name=["rm-w"], force=False)) == 0
    assert not registry.worker_path("rm-w").exists()
    assert not sidecar.exists()


def test_archive_moves_the_worker_sidecar_into_the_day_folder():
    name = "arch-w"
    end = core.now() - 2 * 86400
    log = registry.log_path(name)
    log.write_text("")
    registry.worker_path(name).write_text("{}")
    meta = {
        "name": name,
        "status": registry.EXITED,
        "start_ts": end - 60,
        "end_ts": end,
        "exit_code": 0,
        "log_path": str(log),
        "rc_path": str(registry.rc_path(name)),
        "worker": {"harness": "claude", "model": "opus"},
    }
    registry.archive_record(meta, now=core.now())
    moved = registry.history_root() / registry.utc_day(end) / f"{name}.worker"
    assert moved.exists()
    assert not registry.worker_path(name).exists()


def test_session_cpu_ticks_reads_live_members(tmp_path):
    with running("cpu-w"):
        assert start_plain("cpu-w", str(tmp_path), "bash", "-c", "exec sleep 30") == 0
        m = registry.load_record("cpu-w")
        ticks = procfs.session_cpu_ticks(m)
        assert isinstance(ticks, int)
        assert procfs.session_cpu_ticks({**m, "pid": 2**31 - 1}) is None
        assert procfs.session_cpu_ticks({}) is None


def test_cli_parses_worker_options():
    args = cli.build_parser().parse_args(
        [
            "start",
            "--name",
            "w",
            "--cwd",
            "/tmp",
            "--worker",
            "codex",
            "--model",
            "gpt",
            "--effort",
            "high",
            "--",
            "codex",
            "exec",
            "--json",
        ]
    )
    assert (args.worker, args.model, args.effort) == ("codex", "gpt", "high")


def test_the_record_block_holds_no_secret_derivative(tmp_path):
    _main, worktree = make_repo(tmp_path)
    block = worker.check_start(
        "claude",
        "opus",
        None,
        ["claude", "--output-format", "stream-json", "--verbose"],
        str(worktree),
        {"FOO_TOKEN": "secretvalue99", "OTHER_PASSWORD": "another-secret-1"},
    )
    assert set(block) == {"harness", "binary", "model", "effort", "worktree", "base"}


def test_an_ended_job_with_an_unterminated_last_line_freezes(manual_meta, tmp_path):
    _main, worktree = make_repo(tmp_path)
    log = tmp_path / "w.log"
    log.write_text('{"type":"thread.started","thread_id":"t1"}\n{"type":"turn.sta')
    meta = manual_meta(log, worktree, base_sha(worktree), harness="codex")
    meta["status"] = registry.EXITED
    sidecar = worker.sidecar_path(meta)
    view = worker.snapshot(meta)
    assert view["behind_bytes"] == 0
    assert view["unparsed_lines"] == 1
    assert view["session_id"] == "t1"
    state = json.loads(sidecar.read_text())
    assert state["final"] is True
    diff_ts = state["diff"]["ts"]
    assert worker.snapshot(meta) == view
    assert json.loads(sidecar.read_text())["diff"]["ts"] == diff_ts


def test_a_missing_log_reports_no_heartbeat(manual_meta, tmp_path):
    _main, worktree = make_repo(tmp_path)
    meta = manual_meta(tmp_path / "absent.log", worktree, base_sha(worktree))
    meta["status"] = registry.RUNNING
    view = worker.snapshot(meta)
    assert view["heartbeat_ts"] is None
    assert view["heartbeat_age_s"] is None
    assert view["tool_calls"] == {}
    assert view["tool_calls_total"] == 0


def test_missing_cpu_sample_does_not_mark_stalled_or_write_sidecar(
    manual_meta, tmp_path, monkeypatch
):
    _main, worktree = make_repo(tmp_path)
    log = tmp_path / "w.log"
    log.write_text("")
    meta = manual_meta(log, worktree, base_sha(worktree))
    worker.snapshot(meta)
    sidecar = worker.sidecar_path(meta)
    before = sidecar.read_text()
    monkeypatch.setattr(core, "now", lambda: meta["start_ts"] + 1000)
    monkeypatch.setattr(procfs, "session_cpu_ticks", lambda _meta: None)
    assert worker.snapshot(meta)["state"] != "stalled"
    assert sidecar.read_text() == before


def test_decreasing_cpu_total_is_not_evidence_of_a_stall(manual_meta, tmp_path, monkeypatch):
    _main, worktree = make_repo(tmp_path)
    log = tmp_path / "w.log"
    log.write_text("")
    meta = manual_meta(log, worktree, base_sha(worktree))
    samples = iter((100, 50, 50))
    monkeypatch.setattr(procfs, "session_cpu_ticks", lambda _meta: next(samples))
    worker.snapshot(meta)
    monkeypatch.setattr(core, "now", lambda: meta["start_ts"] + 1000)
    assert worker.snapshot(meta)["state"] == "quiet"
    assert worker.snapshot(meta)["state"] == "stalled"
