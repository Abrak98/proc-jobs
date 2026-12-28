# Contributing to proc-jobs

## Setup

```bash
git clone git@github.com:Abrak98/proc-jobs.git
cd proc-jobs
uv sync
```

No runtime dependencies to install — `proc` is stdlib-only by design; `uv sync` creates
`.venv` with the `dev` dependency group (`pytest` and `ruff`) at the versions `uv.lock` pins.

## Running the tests

```bash
uv run pytest -q
```

The suite isolates the registry to a fresh tmp directory per test (`PROC_HOME` /
monkeypatched `core.BASE`) and drives real short-lived processes — no personal or external
infra is needed, and it never touches a live `~/.local/state/proc/`. It requires Linux (or another
`/proc`-filesystem OS): the PID-reuse guard reads `/proc/<pid>/stat` directly.

Lint before sending a change:

```bash
uv run ruff check src/ tests/
uv run ruff format src/ tests/
```

## Making a change and sending a pull request

The steps, from the issue to the merge, are in [docs/processes/contribution.md](docs/processes/contribution.md).

## Reporting a security issue

Don't open a public issue for a vulnerability — see [SECURITY.md](SECURITY.md).

## Code style

- No `#` comments in source files — names carry the *what*, and the non-obvious *why* (a
  workaround, an invariant, a constraint from outside the code, a measurement) goes into the
  owning spec's `Rationale / Key decisions`. A module has a docstring that describes it; only
  the names a module lists in `__all__` carry docstrings.
- A module's interface is its `__all__`: tests and other modules use a module only through
  it.
- Match the existing test-naming convention: `test_<behavior>_<condition>` describing the
  observable outcome, not the implementation.

## Keeping the repository clean

Every push and pull request runs the `public-guard` workflow: `gitleaks` over the full history
and `scripts/denylist_check.py`, which scans commit messages, author emails, file names and added
lines for words the maintainer keeps in an encrypted secret. The workflow fails when the secret is
unavailable, so a pull request from a fork is merged by the maintainer only. A maintainer can run
the same scan before pushing with a local deny-list file:
`python3 scripts/denylist_check.py --denylist-file <file> -- <git revision arguments>`, and the
whole current tree with `--tree` in place of the revision arguments.
