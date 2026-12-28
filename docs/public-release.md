# Public release: guards and settings of the public repository

The project is maintained in a private repository. The public repository, `Abrak98/proc-jobs`,
holds the same tree as a separate history that starts from one clean commit; the private history
is never pushed to it. Every file of the tree is public text. The path of a later change, and the
command that scans the whole tree against the deny list, are in
[processes/public-release.md](processes/public-release.md).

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
