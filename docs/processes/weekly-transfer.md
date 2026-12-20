# Process: weekly transfer to the public repository

**Starts when:** a weekly crontab line on the maintainer's machine fires (every Monday at 05:00
by the host clock). It runs `scripts/public_transfer.py run` through `proc` from the private main
checkout.

**Input:** the private main checkout and the environment the crontab line sets:
`PUBLIC_TRANSFER_DENYLIST` (the deny-list file), `PUBLIC_TRANSFER_TICKET_CMD` (files the ticket
from a JSON file), `PUBLIC_TRANSFER_LINT_CMD` (checks the ticket text; required with the ticket
command) and `PUBLIC_TRANSFER_INBOX_CMD` (reports a stop or review remarks). The script's header
lists every variable.

**Steps:** the command prepares the whole transfer inside the private repository and never
touches the public one: a branch or pull request there is readable by anyone from the moment of
the push, so nothing goes there before the maintainer's yes. The review happens in a pull request
of the private repository, against a branch that mirrors the public main branch.

1. It does nothing when a transfer pull request is already open in the public repository, when a
   candidate still waits for its answer, or when the staged tree equals the public main tree
   (step 2 finds that out).
2. It stages the candidate in a clone of the public repository that it keeps itself
   (`scripts/export_public.sh --stage`): one commit on top of the public tip, on a local branch,
   without pushing. The commit holds the private tree minus the paths listed in
   `.transfer-private` (the transfer's own tooling, that list and the frozen origin drafts, which never go public).
3. It audits the staged diff against the public tip: `gitleaks`, the deny-list scan and a model
   reading of the diff for personal traces the list does not know (names, employer terms, private
   paths, ticket numbers). Every finding has a file and a line.
4. A finding stops the run before any push and is reported to the maintainer's inbox.
5. A clean audit does four things, all in the private repository:
   - It records an audit receipt in the candidate's pending record: the tree, commit and parent
     the three checks covered and the clean verdict of each. `merge` publishes nothing without it.
   - It makes the branch `public-mirror` hold exactly the public main tip (created on the first
     run, afterwards moved forward by fast-forward only; a push that is not a fast-forward is
     refused and the run stops).
   - It pushes the candidate commit to the branch `transfer-<tree>` (the first 12 characters of
     the tree hash).
   - It opens a draft pull request from `transfer-<tree>` into `public-mirror`. The candidate
     sits directly on the mirror tip, so the pull request shows exactly the diff the public
     repository would receive, and the maintainer can leave remarks on single lines.
   - It files one ticket that names the candidate by its tree hash, links the private pull
     request, lists the changes in plain words and asks whether to merge. The model writes the
     list of changes, so the ticket text first goes through the ticket text check
     (`PUBLIC_TRANSFER_LINT_CMD`) and is rewritten, up to three times, until the check accepts it;
     only then the ticket command is called, so it is never handed a text it would refuse.

**The pull request never reaches the private main branch.** Its base is `public-mirror`, whose
history shares no commit with the private main branch, so no pull request between them can be
opened and no merge can combine them; the pull request is a draft, which GitHub refuses to merge;
the script never merges a private pull request, only closes it. A push to `public-mirror` or
`transfer-<tree>` starts no workflow (`gates` runs on pushes to `main` only), and neither branch
is a task branch of the project's delivery queue, which acts on the branches its own runs pushed.
A draft is still only a flag a person can clear, and a pull request merged into `public-mirror`
would leave the mirror on a commit that the squash commit of the public repository does not
follow, so every later push of the mirror would be refused: `merge` therefore requires the pull
request to be open, a draft, against `public-mirror` and at the audited commit.
On the pull request `gates` runs on the candidate tree (lint, types, tests on both interpreters:
the checks the public repository will run on the same tree) and `public-guard` is skipped by its
repository condition.

**Leaves behind:** nothing when the trees already match; a stop report in the inbox when the audit
found something; otherwise the branches `public-mirror` and `transfer-<tree>`, a draft pull
request in the private repository, a pending record of the candidate and one ticket. The public
repository gets no ref, no pull request and no tag. The follow-up is
[merge-transfer.md](merge-transfer.md).
