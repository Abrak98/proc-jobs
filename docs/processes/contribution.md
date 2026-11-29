# Process: an outside change to proc-lib

**Starts when:** a contributor wants to change `proc` in the public repository.

**Input:** a fork of `Abrak98/proc-jobs` set up as described in [CONTRIBUTING.md](../../CONTRIBUTING.md).

**Steps:**

1. Open an issue first for anything beyond a trivial fix: `proc` is a small, deliberately "dumb"
   supervisor (see `VISION.md` Non-goals), and a short discussion avoids a pull request built on
   scope the maintainer would not take.
2. Add or update a test for the behavior being changed.
3. When the change touches the engine (the modules under `src/proc_lib/`), `cli.py` or
   `heavy_job_lock.py`, update the matching spec under `specs/proc_lib/` in the same pull
   request: every source file under `src/` declares a `# spec: <path>` header.
4. `uv run pytest -q` and `uv run ruff check src/ tests/` must both be clean.
5. Open a pull request from a branch in the fork. `main` is protected and takes no direct push. The
   pull request merges by squash once `secrets`, `denylist`, `gates`, `floor (3.12)` and
   `floor (3.13)` pass. The `denylist` check needs a secret GitHub withholds from forks, so it
   shows red there; the maintainer re-runs the scan locally and merges it himself.

**Leaves behind:** one squash commit on the public main branch, with the tests and spec updated
alongside the code.
