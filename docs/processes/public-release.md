# Process: a change reaches the public repository

**Starts when:** a change is merged into the private main branch and the weekly transfer (see
[weekly-transfer.md](weekly-transfer.md)) or the maintainer by hand runs the export.

**Input:** a checkout of the private main branch with a clean tree, and a clone of the public
repository `Abrak98/proc-jobs`. The public repository holds the same tree as a separate history
that starts from one clean commit; the private history is never pushed to it.

**Steps:**

1. The change is made, tested and merged into the private main branch as usual.
2. `scripts/export_public.sh <public clone>` puts the whole current tree, minus the paths of
   `.transfer-private` (the transfer's own tooling and the frozen origin drafts), into one commit on a new `sync-<sha>` branch of
   the public clone, authored with the maintainer's GitHub no-reply address, pushes the branch and
   opens a pull request. The weekly transfer does this only after the maintainer reviewed the same
   commit in a private pull request and said yes.
3. The push passes the maintainer's pre-push hook first: `gitleaks` and the deny-list scan
   (`scripts/denylist_check.py`) over the pushed commits. A finding refuses the push; the fix is
   made in the private repository and the export is run again.
4. The pull request must pass the required checks `secrets` (gitleaks over the full history),
   `denylist` (the deny-list scan over the full history, from the encrypted `DENYLIST` secret),
   `gates` and `floor (3.12)` / `floor (3.13)` (lint, tests on both interpreters).
5. The maintainer squash-merges the pull request. The public main branch stays linear and takes
   no direct push, no force-push and no deletion.

**Leaves behind:** one squash commit on the public main branch holding the private tree, and a
merged pull request. Settings and rules that keep the guards meaningful are in
[../public-release.md](../public-release.md).
