# spec: specs/proc_lib/spawn.spec.md
"""proc engine — starting a detached job: wrapper script, spawn, schedule sidecars, env masking.

Shared by `start` (now) and the launcher (at the scheduled time), so a job behaves
identically however it was started.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shlex
import sys
import uuid
from pathlib import Path

from proc_lib.corelink import core
from proc_lib.procfs import boot_id, capture_starttime, launch_guard_name, pid_namespace
from proc_lib.registry import (
    ENV_JOB_NAME,
    ENV_OWNER_PROJECT,
    ENV_OWNER_SESSION,
    RSS_NOTE_NO_FIGURE,
    RSS_NOTE_NO_TIME,
    RUNNING,
    iso_utc,
    log_path,
    rc_path,
    rss_path,
    schedenv_path,
    write_durably,
)

__all__ = [
    "LaunchError",
    "drop_schedenv",
    "gnu_time",
    "is_secret_key",
    "masked_env",
    "owner_from_env",
    "parse_env",
    "read_schedenv",
    "run_spec",
    "scope_prefix",
    "set_next_run",
    "spawn_job",
    "wrapper_script",
    "write_schedenv",
]


TIMEOUT_BIN = "/usr/bin/timeout"
SCOPE_BUS_KEYS = ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
SCOPE_BOOTSTRAP = """\
import json
import os
import sys

argv, env = json.load(sys.stdin)
with open(os.devnull, "rb") as null:
    os.dup2(null.fileno(), 0)
os.execvpe(argv[0], argv, env)
"""


SECRET_KEY_MARKERS = ("TOKEN", "PASSWORD", "SECRET", "KEY")
MASKED_VALUE = "***"


@functools.lru_cache(maxsize=1)
def gnu_time() -> str | None:
    import shutil
    import subprocess

    path = "/usr/bin/time" if os.access("/usr/bin/time", os.X_OK) else shutil.which("time")
    if not path:
        return None
    try:
        out = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return path if "GNU" in (out.stdout + out.stderr) else None


def is_secret_key(key: str) -> bool:
    upper = key.upper()
    return any(marker in upper for marker in SECRET_KEY_MARKERS)


def parse_env(pairs: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for pair in pairs:
        key, sep, val = pair.partition("=")
        if not sep or not key:
            raise ValueError(f"--env expects KEY=VAL, got {pair!r}")
        if not (key[0].isalpha() or key[0] == "_") or not all(c.isalnum() or c == "_" for c in key):
            raise ValueError(f"--env key must match [A-Za-z_][A-Za-z0-9_]*, got {key!r}")
        parsed[key] = val
    return parsed


def masked_env(job_env: dict[str, str]) -> dict[str, str]:
    return {k: (MASKED_VALUE if is_secret_key(k) else v) for k, v in job_env.items()}


def owner_from_env() -> dict[str, str]:
    owner = {}
    for key, var in (("session", ENV_OWNER_SESSION), ("project", ENV_OWNER_PROJECT)):
        if os.environ.get(var):
            owner[key] = os.environ[var]
    return owner


class LaunchError(Exception): ...


def write_schedenv(name: str, env: dict[str, str]) -> None:
    write_durably(schedenv_path(name), json.dumps(env), mode=0o600)


def read_schedenv(name: str) -> dict[str, str]:
    try:
        with open(schedenv_path(name)) as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise LaunchError(
            f"scheduled environment of '{name}' ({schedenv_path(name)}) is unreadable: {e}"
        ) from e


def drop_schedenv(name: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        schedenv_path(name).unlink()


def run_spec(
    cmd, cwd, timeout, env, heavy, force_concurrent, at_ts, need_mb=None, start_anyway=False
) -> dict:
    spec = {
        "cmd": list(cmd),
        "cwd": cwd,
        "timeout": timeout,
        "env": env,
        "heavy": heavy,
        "force_concurrent": force_concurrent,
        "scheduled_ts": at_ts,
        "scheduled_iso": iso_utc(at_ts),
    }
    if need_mb is not None:
        spec["need_mb"] = need_mb
    if start_anyway:
        spec["start_anyway"] = True
    return spec


def set_next_run(meta: dict, spec: dict, full_env: dict[str, str]) -> None:
    meta["next_run"] = {"at_ts": spec["scheduled_ts"], "spec": spec}
    write_schedenv(meta["name"], full_env)


def _scope_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in SCOPE_BUS_KEYS if key in os.environ}


def _scope_works(executable: str, env: dict[str, str]) -> bool:
    if core.SCOPE_OK is None:
        import subprocess

        try:
            r = subprocess.run(
                [executable, "--user", "--scope", "--quiet", "--collect", "--", "/bin/true"],
                capture_output=True,
                timeout=10,
                check=False,
                env=env,
            )
            core.SCOPE_OK = r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            core.SCOPE_OK = False
    return core.SCOPE_OK


def scope_prefix(name: str, *, env: dict[str, str] | None = None) -> list[str]:
    import shutil

    if not os.environ.get("INVOCATION_ID"):
        return []
    executable = shutil.which("systemd-run")
    if not executable:
        return []
    executable = str(Path(executable).absolute())
    if not _scope_works(executable, _scope_environment() if env is None else env):
        return []
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:80]
    unit = f"proc-job-{safe}-{int(core.now() * 1000)}"
    return [executable, "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", "--"]


def wrapper_script(
    quoted: str, rcp: Path, time_bin: str | None = None, rssp: Path | None = None
) -> str:
    rc_file = shlex.quote(str(rcp))
    run = quoted
    fold = f"  echo {shlex.quote('maxrss_note ' + RSS_NOTE_NO_TIME)}\n"
    if time_bin and rssp is not None:
        rss_file = shlex.quote(str(rssp))
        run = f"{shlex.quote(time_bin)} -f 'maxrss %M' -o {rss_file} {quoted}"
        fold = (
            "  mr=\n"
            f"  if [ -r {rss_file} ]; then\n"
            "    while IFS=' ' read -r k v; do\n"
            '      [ "$k" = maxrss ] && mr=$v\n'
            f"    done < {rss_file}\n"
            f"    rm -f {rss_file}\n"
            "  fi\n"
            '  case "$mr" in\n'
            '    ""|*[!0-9]*) echo ' + shlex.quote("maxrss_note " + RSS_NOTE_NO_FIGURE) + " ;;\n"
            '    *) echo "maxrss_kb $mr" ;;\n'
            "  esac\n"
        )
    return (
        f"{run}\n"
        "rc=$?\n"
        '{ echo "$rc"; times\n'
        "  if [ -r /proc/$$/io ]; then\n"
        '    while IFS= read -r l; do echo "io $l"; done < /proc/$$/io\n'
        "  fi\n"
        f"{fold}"
        f"}} > {rc_file}\n"
        'exit "$rc"'
    )


def spawn_job(name, cmd, cwd, timeout, heavy, full_env, recorded_env, scope=False) -> dict:
    import shutil
    import subprocess
    import tempfile

    from proc_lib import heavy_job_lock

    inner = list(cmd)
    if timeout is not None:
        if not shutil.which(TIMEOUT_BIN) and not shutil.which("timeout"):
            raise LaunchError("coreutils `timeout` not found; cannot honor --timeout")
        to_bin = TIMEOUT_BIN if os.path.exists(TIMEOUT_BIN) else "timeout"
        inner = [to_bin, "--signal=TERM", "--kill-after=10", str(timeout)] + inner

    rcp = rc_path(name)
    with contextlib.suppress(FileNotFoundError):
        rcp.unlink()
    quoted = " ".join(shlex.quote(a) for a in inner)
    rssp = rss_path(name)
    with contextlib.suppress(FileNotFoundError):
        rssp.unlink()
    script = wrapper_script(quoted, rcp, core.gnu_time(), rssp)
    argv = ["bash", "-c", script]
    env = full_env | {ENV_JOB_NAME: name}
    transport_env = _scope_environment() if scope else {}
    prefix = scope_prefix(name, env=transport_env) if scope else []

    launch_id = uuid.uuid4().hex
    started_in = pid_namespace()
    started_boot = boot_id()
    logp = log_path(name)
    logf = open(logp, "ab")  # noqa: SIM115
    try:
        with contextlib.ExitStack() as handoff:
            guard = os.memfd_create(launch_guard_name(launch_id))
            handoff.callback(os.close, guard)
            guard_stat = os.fstat(guard)
            stdin = subprocess.DEVNULL
            if prefix:
                payload = handoff.enter_context(
                    tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=core.BASE)
                )
                json.dump((argv, env), payload)
                payload.seek(0)
                stdin = payload.fileno()
                argv = [*prefix, sys.executable, "-I", "-S", "-c", SCOPE_BOOTSTRAP]
                env = transport_env
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdout=logf,
                stderr=subprocess.STDOUT,
                stdin=stdin,
                start_new_session=True,
                pass_fds=(guard,),
                env=env,
            )
    except FileNotFoundError:
        raise LaunchError(f"command not found: {argv[0]} (or cwd missing: {cwd})") from None
    except OSError as e:
        raise LaunchError(f"failed to launch: {e}") from e
    finally:
        with contextlib.suppress(OSError):
            logf.close()

    pid = proc.pid
    if heavy:
        heavy_job_lock.claim(name, pid, " ".join(cmd))
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        pgid = pid
    starttime = capture_starttime(pid)
    ts = core.now()
    meta = {
        "name": name,
        "cmd": list(cmd),
        "cwd": cwd,
        "pid": pid,
        "pgid": pgid,
        "start_ts": ts,
        "start_iso": iso_utc(ts),
        "pid_starttime": starttime,
        "pid_ns": started_in,
        "boot_id": started_boot,
        "launch_id": launch_id,
        "launch_guard": [guard, guard_stat.st_dev, guard_stat.st_ino],
        "timeout": timeout,
        "env": recorded_env,
        "status": RUNNING,
        "exit_code": None,
        "end_ts": None,
        "log_path": str(logp),
        "rc_path": str(rcp),
    }
    if heavy:
        meta["heavy"] = True
    return meta
