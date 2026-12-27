# Process: a change reaches the public repository

**Starts when:** a change is merged into the main branch of the private repository.

**Input:** the tree of that branch. The private repository, where the project is maintained, and
the public repository `Abrak98/proc-jobs` hold one tree with two separate histories; the public one
starts from one clean commit. Nothing is cut out on the way, so every tracked file is public text.

**Steps:**

1. The change is made, tested and merged into the private main branch.
2. The whole tree passes the deny-list scan, run from the repository root against the maintainer's
   list, which is a file outside the repository:

   ```bash
   python3 -I scripts/denylist_check.py --denylist-file <file> --mask --tree
   ```

   It reads every tracked file of `HEAD`, not only the recent commits. Exit status 0 is clean, 1
   means findings (each printed as a file and a line, the word masked), 2 means the list is missing
   or empty. A finding is corrected in the text, never by narrowing the list to let it pass.
3. The maintainer's own transfer tool, which is not part of this repository, prepares a candidate
   as a draft pull request in the private repository.
4. The maintainer reviews the candidate. Nothing reaches the public repository (no branch, pull
   request or tag) before their yes; after it the tool publishes the candidate as a pull request
   there. The private history is never pushed.
5. The public checks decide. The pull request must pass `secrets` (gitleaks over the full
   history), `denylist` (the deny-list scan over the full history, from the encrypted `DENYLIST`
   secret), `gates` and `floor (3.12)` / `floor (3.13)` (lint, tests on both interpreters). It is
   then squash-merged: the public main branch stays linear and takes no direct push, no
   force-push and no deletion.

**Origin records:** the drafts written before the two trees became one are in the git history of the
private repository, so `specs/SPEC_INDEX.md` lists their specs as having none, which no enabled gate
refuses; a new draft goes into `specs/drafts/` as public text.

**Leaves behind:** one squash commit on the public main branch. The settings and rules that keep
the guards meaningful are in [../public-release.md](../public-release.md).
