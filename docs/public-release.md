# Public release: guards and settings of the public repository

The maintained tree lives in a private repository. The public repository,
`Abrak98/proc-jobs`, holds the same tree as a separate history that starts from one clean
commit; the private history is never pushed to it. Every later change travels the path in the processes below.

## Processes

The steps of a change reaching the public repository are written in `docs/processes/`:
[public-release.md](processes/public-release.md) (the path of a change),
[weekly-transfer.md](processes/weekly-transfer.md) (the weekly run) and
[merge-transfer.md](processes/merge-transfer.md) (merging the transfer pull request). Each step is
a guard that refuses a bad change before it is public.

## What stays private, and where the review happens

The transfer's own tooling (`scripts/public_transfer.py`, `scripts/export_public.sh`, its test)
and the list that names it, `.transfer-private`, are deleted from the staged tree, and so is
`specs/drafts/`: the frozen origin drafts quote the private request that began each spec and are
never edited, so they exist only in the private repository. The rule is that file, and
nothing else; the audit has no exception list.

The maintainer reviews a transfer as a draft pull request inside the private repository, from
`transfer-<tree>` into the branch `public-mirror`, which holds exactly the public main tip. The
public repository receives a branch and a pull request only after his yes
([weekly-transfer.md](processes/weekly-transfer.md), [merge-transfer.md](processes/merge-transfer.md)).

## Where the `public-guard` workflow runs

`.github/workflows/public-guard.yml` runs only in the public repository: both jobs (`secrets` and
`denylist`) carry the condition `github.repository == 'Abrak98/proc-jobs'`, so a push to the
private repository starts no run of it. Both jobs belong to the public copy because they exist
to keep the public history clean, and the private history is not meant to pass them (it holds
deny-listed words by design). In the public repository nothing is conditional: both jobs run on
every push and pull request and fail closed.

## Settings in force on the public repository

| Setting | Value |
| --- | --- |
| Main branch | ruleset: pull request required (no approval count, a sole maintainer cannot approve his own), required checks, no force-push, no deletion, linear history |
| Bypass of the ruleset | repository administrator role only (the maintainer), in pull-request mode: he may merge a pull request whose `denylist` check cannot run (a fork's), but never push to `main` directly |
| Collaborators | none besides the maintainer; outside contributors use a fork and a pull request |
| Actions | default `GITHUB_TOKEN` read-only, workflows cannot approve pull requests, workflows from outside contributors need the maintainer's approval, only actions owned by GitHub plus `astral-sh/setup-uv` are allowed |
| Secret scanning and push protection | enabled |
| Dependabot alerts and security updates | enabled |
| Private vulnerability reporting | enabled (see `SECURITY.md`) |
| Code owners | `.github/CODEOWNERS`, the maintainer; code-owner review is not required, since it would block his own pull requests |
| Signed commits | not required, since the maintainer's automated tooling does not sign |

## Rules that keep the guards meaningful

- The deny list is a file outside every repository (the encrypted `DENYLIST` secret on GitHub is a
  copy of it). A word is added to the file and to the secret together; the secret is replaced with
  `gh secret set DENYLIST --repo Abrak98/proc-jobs < <file>`.
- No guard has a skip flag. A false match is fixed by narrowing the entry in the deny list.
- The hook guards only pushes to the public remote; pushes to the private repository are not scanned.
