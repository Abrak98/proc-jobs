# Process: merging a transfer candidate

**Starts when:** the maintainer answers in the ticket the weekly transfer filed (see
[weekly-transfer.md](weekly-transfer.md)). He read the diff in the private pull request the
ticket links and may have left remarks there.

**Input:** the tree hash the ticket names.

**Steps for "yes":**

1. `scripts/public_transfer.py merge <tree hash>` checks that the candidate is one the weekly run
   audited, that the private branch `transfer-<tree>` still holds the audited commit with that
   tree, that the branch `public-mirror` and the public main branch both still hold the tip the
   candidate was built on, that the audit receipt of the candidate shows all three checks clean
   for exactly that tree, commit and parent, that the private pull request is still open, a
   draft, against `public-mirror` and at the audited commit, and that it carries no remark (a
   remark is a "no": see below). It then runs `gitleaks` and the deny-list scan again on the
   fetched commit. Any failed check or finding refuses the merge and touches nothing.
2. It pushes the same commit to the public repository as a branch and opens the pull request
   there: the public main ruleset takes changes only through a pull request, so a direct push to
   `main` is not possible. The public pull request exists only for as long as the required checks
   take, and the public repository has received nothing before this step.
3. It waits for the required checks, checks the private pull request and `public-mirror` once more
   (a pull request marked ready meanwhile stops the merge), squash-merges the pull request, checks that the public main
   tree is the audited tree and deletes the public branch. A failed check or a mismatch refuses
   the merge and leaves that pull request open.
4. It closes the private pull request with a comment naming the public commit, moves
   `public-mirror` to the new public main tip (a fast-forward) and deletes the private branch
   `transfer-<tree>`.

**Steps for "no", or remarks in the private pull request:**
`scripts/public_transfer.py drop <tree hash>` reads every remark left in the private pull request
(comments, reviews and line comments, through `gh`), sends them to the project's inbox in one
item with their file and line (the command refuses to drop while remarks exist and no inbox
command is configured, so no remark is lost), closes the pull request, deletes `transfer-<tree>`
and removes the pending record. `public-mirror` stays as it is, and the public repository is not
touched. The next weekly run prepares a new candidate; the remarks, now units of the project, are
fixed in the private repository first.

**Leaves behind:** after "yes", the transfer squash-merged into the public main branch, the
private pull request closed and `public-mirror` equal to the public main tip; after "no", a closed
private pull request and the remarks in the inbox. A refusal names the failed condition.
