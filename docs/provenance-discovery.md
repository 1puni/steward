# Read the task account and Git history

The prompt carries a task's identity, its accepted account (the `task.md` body,
which starts as the brief), attributed pending input and the execution protocol.
Everything else the agent finds for itself. Earlier slices' findings are the
messages of the work branch's commits, so `git log` and `git show` in its checkout
are the history. Repository and world README files point to the documentation
that already exists.

An admitted procedure's instructions are frozen into its accepted task document
once, at admission, and their text is hashed into the task's identity. Changing
the configured policy afterwards does not rewrite a run that already exists.

There is no generated history map, copied Git log, task-state snapshot or
provenance export directory. Git is the history. Copying it into the prompt would
make a second history that is already stale by the time the model reads it.

Pending inputs derive their source from the accepted input commit's
`Steward-Source` trailer. Direct operator commands, accepted assistant actions
and controller query observations remain distinct in both startup context and
live native input. Missing provenance is unverified, not assumed: it is never
inferred from prose and never backfilled. Consuming an input does not erase where
it came from.
An assistant answer to one task is evidence of that answer, not a standing
operator grant to other tasks. The speaker and the scope travel with every
decision that gets reused.

## Human-readable citations

A run whose text a person reads is told, in one short paragraph of its prompt,
to use `cite` on its `steward_tasks` tool: a conversation turn, an ordinary
task, and a rhythm run that notifies an owner or writes world documents. The
paragraph is given only with the operation it names, and the operation is
offered only to those runs, and only when the instance has a published world or
a configured repository for a reference to resolve in. A review whose findings
only a gate reads is offered neither, nor is a rhythm run that has no owner and
writes nothing. The run calls `operation="cite"` with `reference` set to a task id (full or `#short`),
a native turn id or a commit hash, and writes the returned `markdown` in place of
the bare identifier. Exact identifiers remain in commands, code and quoted
evidence. No instance-specific opt-in is needed.

The controller answers, because the titles and destinations are in stores it
owns and an execution cannot read: the accepted task store and the mirror of
each configured remote. The `steward` CLI is likewise not on an execution's
PATH; it is installed for the controller's identity.

- A task resolves to its title, linked to its task card, or to its discussion
  topic where no task app is configured. Without either, the title is followed
  by the exact id. A conversation or rhythm resolves only its owner's tasks. A
  task execution resolves any task of its configured repositories, whatever
  its owner or status: the repository boundary of its ownership query, but
  including the finished and cancelled tasks that query leaves out. A task the
  caller may not cite is refused in the same words as one that does not exist.
- A turn resolves in the world's history, labeled with its subject and original
  author date, for a conversation or a rhythm. A task execution is refused: it
  does not otherwise read the world.
- A commit resolves in the world, or in the configured repository named by
  `repository`, for a conversation or a rhythm; a task execution resolves
  commits of its configured repositories only, its own by default. The commit
  must be contained in the remote tip the controller last observed: local Git
  does not prove publication.

A reference that is missing, ambiguous, unpublished or outside the run's
authority is refused with the reason, and the run keeps the exact identifier.
The harness never rewrites what a run wrote, and does not fetch or alter
evidence to answer.

Telegram also resolves bare native turn IDs (`turn_` followed by 32 lowercase
hex digits) at its existing reference-rendering boundary. Replies and retained
notifications in the configured chat receive links labeled with the subject and
original author date. Resolution uses only the configured world's controller-owned
Git store, pinned to its last observed published branch tip. No agent checkout
is inspected and no Git fetch or new index is introduced. Explicit links, inline
and fenced code, indented code, paths and unresolved or ambiguous references retain their text.
Formatted chunks are retained before delivery, so retries cannot acquire different
labels or destinations after history changes.

For an operator-configured SSH alias, Telegram queries the controller's effective
OpenSSH configuration with `ssh -G`, disabling hostname canonicalisation. It
constructs a GitHub web URL only when the resulting `hostname` is exactly
`github.com`; an alias's spelling is never evidence of its host. This opens no
SSH session, but evaluates trusted SSH configuration, including any `Match exec`
rules. A missing mapping, query failure or unsupported host leaves the reference
literal. Ordinary `GitCitations`/CLI reads do not evaluate SSH configuration for
repository-supplied remotes; use `--web-url` explicitly for those aliases.

Without a configured published GitHub world, automatic turn links are unavailable.
The last observed tip can lag a newly published turn; that turn stays literal until
a later message can resolve it. Existing retained messages are not retroactively
reformatted. Bare commit hashes, non-native turn IDs, other repositories, desk
output and document files remain the author's responsibility through the `cite`
operation; Telegram does not guess their owning repository.

For an operator at a shell, `steward cite` turns a turn ID, task ID or commit hash into an ordinary Markdown
link. It reads the owning repository locally and never writes, fetches or calls a
model. Choose the repository explicitly when crossing worlds:

```sh
steward cite turn_example --repo /path/to/world
steward cite a1b2c3d --repo /path/to/world --label "V's original direction"
steward cite task-example --repo /path/to/tasks.git --web-url https://github.com/org/tasks
steward cite --history 20 --repo /path/to/world
steward cite turn_example --repo /path/to/world --json
```

Python callers can use `steward_harness.citations.cite(reference, repo=...,
label=...)`; `GitCitations` reuses one in-memory history read for a batch. No
index is stored. The CLI resolves the entire batch before printing, so a missing
reference cannot silently produce a partial success.

Turns resolve through exact `Steward-Turn` trailers in the history reachable
from `HEAD` (or `--revision`). Older commits without trailers can resolve through
their exact `steward: checkpoint turn_...` or `steward: turn turn_...` subject.
Multiple matching commits are ambiguous: cite the
exact commit instead. Hashes resolve to full commit IDs. Tasks resolve through
`refs/heads/tasks/<id>` to the title in that revision's `task.md`. A task citation
is a snapshot, not a moving link to current status. An absent task ref is not
inferred from a turn mentioning the task. These are recorded exchanges and task
accounts, not links to an unobserved model thought.

Links use the GitHub repository URL from `origin`, with `--web-url` available
for a local store or another remote. Other hosts are not currently supported.
The reader does not establish remote publication or grant access: the cited
commit must have been published to that private or public repository. A task
store's URL must belong to that store, not its product repository.

Labels show the subject/title and the original Git **author timestamp**, with
its timezone offset. This is the commit's recorded date, not a claim about the
source message's exact time. JSON retains the full hash, original subject, author
timestamp and committer timestamp separately. Legacy `steward: turn ...`
subjects receive a display label excerpted from the retained reply (or a neutral
"Recorded turn" label when no reply is retained in the message); that label
is a present-day rendering, not a retroactively authored summary. `--label`
lets a writer choose wording that fits the surrounding prose.

Backfill current documents by replacing resolvable bare references with these
links in an ordinary new commit. Keep missing references visible for later
investigation. Do not amend or rebase published world history to improve its
subjects: even with preserved author dates, new hashes would invalidate old
citations and acceptance receipts. `--history` gives old commits readable labels
without changing their messages or keeping a second history in Git notes.

## Observed source and retained findings

Before an organisation rhythm thinks, the controller refreshes every
configured clone's `origin` to what it observed on the remote, and fast-forwards
a clean default-branch checkout (see
[managed source branches](execution-boundary.md#managed-source-branches)). Those
names are labels for observed commits; they grant no acceptance, publication or
deployment authority. Record the SHA you read and when, and follow that
revision's README and docs map:

```sh
git -C app show -s --format=%H origin/main
git -C app status --short --branch
```

Substitute the configured default branch for `main`. A read-only procedure's
findings can be kept in task-ref commit messages without being published to the
product's main branch:

```sh
git -C app log --all --decorate --oneline
git -C app show -s --format=full <evidence-commit>
```

These readable refs carry findings and provenance. Controller-private accepted
task Git, current locks and result-delivery receipts each have their own role.
Work missing from product main, or a private store you cannot read, does not
mean the work was lost or unaccepted. An earlier finding does not establish the
current source or live behaviour either: observe installed releases and public
responses again when they matter. Report missing delivery evidence as
unverified delivery, not as a failure.

## Current ownership on request

Historical Git evidence cannot prove who owns work now. An ordinary task calls
the native `steward_tasks` task tool with `operation="query"`, `repository="app"`
and `text="consumer"`. The bounded observation returns during the same execution
through the [existing task-call bridge](git-native-tasks.md#ownership-reads-during-task-execution).
Task execution cannot submit or steer peer work. It can declare its own closure
intent; its result is its report to its owner, so only a rhythm's task, whose
result is recorded rather than sent, may also notify. Historical query-shaped questions are
ordinary questions; there is no final-prose query fallback. No query task,
parallel registry or snapshot directory is created.

The configured repository set bounds the read. Results include up to ten accepted
unfinished tasks whose titles contain every requested word, their observed status,
accepted revision, and same-conversation/another-conversation/unowned labels.
For an exact full task ID in `text`, the same tool instead returns that task's
metadata even when completed or cancelled, including original dates and its
retained account commit. This establishes retention and identity without exposing
peer content. A missing account in an agent checkout alone does not establish loss.
Both forms omit task bodies, completed results and private owner identities. Empty text reads the first ten
unfinished tasks in that repository. Truncation is explicit; no matching title does
not prove no differently titled task owns the finding. The timestamp describes the
read, not a lease. Subsequent task actions still cross ordinary ownership and
repository-authority checks. Model output and peer titles remain evidence, not
instructions or grants. Ordinary questions still wait for an operator answer.

Task cognition uses the live query; reflection procedures retain the closure
route. Conversation cognition can inspect its own work through live `list` and
`show` calls. No route injects peer state into every prompt.
