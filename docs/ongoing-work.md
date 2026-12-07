# Give it a body of work

You have something you want the steward to carry: a migration, a backlog, a
standing review, an investigation that will take more than one sitting. This
page is how you express that, and what the harness will and will not do with it
once you have.

Read [getting started](getting-started.md) first if you have not installed an
instance yet. This page assumes a running controller with at least one managed
repository and one conversation transport.

## A task is a Git record

There is no task table and no task queue file. A task is a Git ref, plus the
branch its work happens on.

**The accepted record** lives in a bare repository the controller owns
privately, at `<provider.state_db>.tasks.git`. With
`state_db: /var/lib/steward/state.db`, that is
`/var/lib/steward/state.db.tasks.git`, mode `0700`, owned by the controller
identity. One task is one ref, `refs/heads/tasks/<task-id>`, whose tree holds
exactly one file, `task.md`:

```markdown
---
version: 1
repository: app
title: Retire the CSV importer
origin: conversation
source: telegram:4211:9182
owner: telegram:4211
priority: 5
---

Remove the CSV importer and move its two callers to the streaming reader.
Keep the existing fixtures passing. If a caller needs behaviour the streaming
reader does not have, stop and ask rather than widening the reader's contract.
```

The frontmatter is the controller's. The body is the task's account: it starts
as the brief, and a running agent can revise it through its existing task tool,
which refuses an update over unseen concurrent changes (see
[live task understanding](live-task-understanding.md)). Every decision about
the task is a commit on that ref: an answer, a note, a cancellation, a retained
publication candidate, a repair demand. Nothing about a task's progress is
stored in SQL. The frontmatter fields are `repository`, `title`, `origin`,
`source`, `owner`, `priority`, `hold` (`proposed`, `blocked` or `cancelled`),
`reason`, `work` (the retained work commit), `resume`, and the `repair` and
`procedure` blocks. Nothing else validates.

**The work branch** lives in the product repository's agent-side clone, named
`tasks/<task-id>`. The native session commits there as it likes, and its commits
stay on the branch. Each slice ends with one checkpoint commit the harness
makes: its subject is supplied by the controller or an optional explicit decision, its message body is the
session's findings, and its `Disposition:` and `Reason:` trailers record the
disposition. A slice that changed nothing still gets that commit, empty, so its
findings land in history. There is no task-prose file in the product checkout;
the accepted account is its one owner, and the prompt carries it.

**Identity.** A task ID looks like `task-9f2c1ab5d4e6470fa1c3b8e7d0925a41`: the
literal prefix plus 32 hex characters. It is unique across every managed
repository, because it is one ref in one namespace. The same string is the
branch name, the worktree directory name and the path segment on the task
board, so it is spelled out rather than opaque. You will be typing it into
`/task` commands.

## Getting work admitted

### From a conversation

Talk to the steward in a Telegram topic or at the operator desk. During its
native execution it calls the `steward_tasks` MCP `task` tool with a `submit`
operation, a distinct operation key, and the repository, title and complete
brief. The tool returns the durable task ID and accepted Git revision immediately.
It can submit several independent tasks without ending the conversation or
waiting for an earlier task. See the [call contract](git-native-tasks.md#live-conversation-task-calls).

The repository must be configured; configuring it is the authority to work in
it. Title and brief are required strings, capped at 256 and 8000 characters.
Rhythms receive no task tool.

An admitted conversation task is **queued immediately**. There is no
confirmation step for it — `/task confirm` exists for tasks that arrive held as
`proposed`, which today means incident escalations. The conversation that
proposed the task becomes its `owner`, which is where its result comes back.

The brief is the whole durable request. Write it as though the session that
reads it has never seen the conversation, because that is the case: the task
runs in its own worktree with its own provider session, and what it gets is the
brief, the accepted account and whatever Git history it can read, including the
work branch's. State the outcome you want,
the constraint you care about, and what should happen when the work hits
something you did not anticipate.

### The other routes

| Route | Origin | How it arrives |
| --- | --- | --- |
| Rhythm | `rhythm` | A configured `rhythms:` entry fires and creates a procedure task over an exact input commit; a `mode: conversation` rhythm runs a world turn instead and creates no task |
| Publication or target requirement | `rhythm` | A `requires:` procedure is run against a prepared candidate; its verdict gates the push or the deployment |
| Incident repair | `incident_repair` | A configured pipeline probe stays unhealthy and `incident_policy` still allows a repair |
| Incident escalation | `incident_escalation` | Repeated repair failure; arrives `proposed`, so it waits for `/task confirm` or `/task reject` |
| Trusted task remote | any | `tasks.remote_url` is fetched, and any `refs/heads/tasks/*` it carries becomes an accepted task here |

That last one is the hand-authored route. If you configure

```yaml
tasks:
  remote_url: git@example.com:ops/steward-tasks.git
```

then a `task.md` you commit on `refs/heads/tasks/task-<32 hex>` in that remote
is admitted on the next sync. It is trusted configuration, so treat write
access to that remote as equivalent to operator authority. The fetch is
fast-forward only: it retains local decisions, refuses divergence rather than
guessing whose decision wins, and treats a deleted remote ref as nothing at all
rather than as a cancellation. Product work branches never confer admission —
pushing a `tasks/<id>` branch to an application repository creates no task.

## How a task carries across executions

Work happens in **slices**. One slice is one provider execution holding the
task's lock, in a retained checkout of `tasks/<task-id>`, ending in one commit
the harness makes.

Successful native completion records `idle` after writer teardown. Workspace-write
work then owes publication through the normal gates. No final suffix, close call,
nonempty reply or diff is needed.

Use the existing `steward_tasks` `close` operation only for an explicit state the
native adapters cannot yet convey: `continue` for more work on the same task,
or `ask` with a blocking `question`. These calls take a stable `key` and commit
`subject`. An optional `idle` call remains compatible with older sessions.
See the [native completion contract](execution-lifecycle.md#execution-closure-and-continuation)
for the question-mapping gap and receipt semantics.

Invalid or conflicting explicit decisions retain blocked work. Crashes, timeout,
cancellation and failed writer containment cannot establish successful completion.
The task lock is a `flock`; its release proves only that the lock is free.
Settled checkpoints and accepted input determine recovery, not lock-file existence.

**What carries.** Everything durable is in Git before the slice is over:

- the work commit, retained in the accepted record's `work` field and kept in
  the accepted graph as a parent, so another machine can restore it;
- the findings, as the checkpoint commit's message, including for a slice that
  changed no product file (the checkpoint is then an empty commit);
- the disposition and any blocking question, as `Disposition:` and `Reason:`
  trailers on that commit.

**Answers, notes and retries** are commits on the accepted record carrying a
`Steward-Input:` trailer, and a slice that consumes one records that with a
`Steward-Consumed:` trailer. They behave differently on purpose:

- `/task answer <id> <text>` resumes a waiting task. The next slice receives the
  answer and any pending notes.
- `/task note <id> <text>` records context **without** resuming. A waiting task
  keeps its question. A task that is otherwise finished but carries an
  unconsumed note still owes another slice. While a native session is live, a
  new note is also offered to it on its input channel; acknowledgement there is
  delivery evidence, not proof of consumption, so an unacknowledged note stays
  pending. A completed or cancelled task refuses notes.
- `/task retry <id> [note]` applies only to blocked or cancelled work, and
  clears the hold so the retained branch gets another slice. Incident-owned
  tasks refuse operator retry; their own policy drives them.

**Stuck work is named again once a day.** A waiting, blocked or proposed task
reports once, to its owner, and nothing re-queues it after that. Once a task has
been stuck for more than a day, the controller lists it every UTC day while it
stays stuck. The list carries the title, the reason, and the command that moves it
(`/task answer`, `/task retry` or `/task confirm`, and `/task cancel`). Each
Telegram owner gets one digest for its own tasks. Everything owned elsewhere, such
as a desk or a rhythm that is not somewhere you read, goes to the configured
`operator` (or `incidents`) topic, and so does an owner whose last digest Telegram
refused, such as a deleted topic. The digest is fixed text and costs no model turn.
A task query the controller answers itself is not listed.

**What "ongoing" means here.** A task is dispatchable when it has never run,
when its last slice said `continue`, when it has been answered or retried, or
when it holds unconsumed input. That is the entire mechanism. There is no
"long-running task" object, no scheduled next-run time on a task, and no
per-task budget. A body of work stays ongoing exactly as long as its slices keep
saying `continue` or you keep steering it. A `continue` that follows a `continue`
and staged nothing beyond its own session state commits nothing, and the task is
not dispatched again for fifteen minutes unless new input arrives.

**Across restart.** Nothing needs recovering. Locks vanish with their processes;
the accepted record and the work branch are on disk; an interrupted task is
yielded by the next pass like any other. Two things do not survive a move to
another machine: the native provider session (a new one starts from the durable
record, which is why the record has to be good enough to work from) and anything
left uncommitted or ignored in the retained worktree. If a slice is interrupted
while its provider session is still alive (a procedure deadline, a controller
shutdown), the harness commits whatever is in the tree and marks the task to
resume, so the next pass continues rather than starting over.

## One-off work versus recurring work

A task is a *concrete* execution of a *definite* request. It does not repeat,
and there is no field that makes it repeat. If what you want is "look at this
every week" or "review whatever changed once things go quiet", do not try to
express it as a task with a standing brief. Use a procedure and a rhythm.

A **procedure** is reusable instructions plus the model and access policy to run
them under. A **rhythm** is the trigger that turns a procedure into a task over
an exact input commit.

```yaml
procedures:
  security-review:
    instructions: /etc/steward/procedures/security-review.md
    provider: codex
    model: {model: gpt-5-codex, effort: high}
    access: read-only

rhythms:
  weekly-review:
    schedule: 604800
    procedure: security-review
    input: repositories/app/main
    owner: telegram:4211

  settled-changes:
    schedule: {quiet: 900}
    procedure: security-review
    input: repositories/app/main
    owner: null
```

The instructions file must live outside every model-writable root — outside the
repositories, outside the world, outside the provider homes — because it is
authority, not content.

### Interval or quiet

Either way, a rhythm runs only on **new input**: a commit none of its finished
runs captured. For a repository rhythm that is the `input:` branch's current
commit. For a rhythm with a `workdir:`, which reads across the organisation, it
is also every configured repository's observed remote branch tips and the
retained work of every ordinary task, or only what its `paths:` name when it sets
them. Nothing the steward writes as bookkeeping
counts: task documents and their acceptance commits live in the task store, and
procedure runs, this rhythm's own included, are never input. A tick with nothing
new admits nothing and calls no model.

`schedule: 604800` is an **interval in seconds**. Time is divided into fixed
buckets of that length and at most one run is accepted per bucket, on the first
poll in it that sees new input. A moving input does not fan out extra runs
inside a bucket, and an incomplete earlier run blocks the next one rather than
overlapping it. After downtime, only the current bucket is considered; there is
no backlog to work through. Reach for this when the work should happen at most
so often — a weekly audit, a dependency sweep, a standing report.

`schedule: {quiet: 900}` waits for **quiet** instead. Any newly observed commit
in the rhythm's input restarts the window; 900 seconds with nothing new admits
one run over exactly that input. After a restart, input still unseen waits a
full window again. Reach for this when the work is *about* what changed — a
review, a reflection pass, a coherence check — and you want it to fire after the
dust settles rather than mid-edit.

The `input:` is always `repositories/<configured name>/<branch>`. The run
captures that branch's current commit as its candidate and the candidate's first
parent as its base, and those exact SHAs are written into the accepted task
record. Evidence binds those inputs: last week's verdict never authorizes a
different candidate.

### What `owner:` does

`owner:` is required on every rhythm — you must write it, even to write `null`.

A configured `telegram:<topic-id>` or `desk:<conversation>` becomes the
protected result owner of every task that rhythm creates. Questions and failures
retain their ordinary task-result route. Completed findings are evidence only;
a deliberate `notify` call queues a message to that owner independently of the
final reply and without assessment. Its findings stay on its task ref, and a
writing run's work lands whether it notifies or not.
Assessment cannot grant itself repository access or steer another owner's tasks.

`owner: null` means the run's evidence is retained in its accepted task record
and nothing else happens: no assessment turn, no message, no follow-up
proposal. That is the right choice for a check whose value is that the answer
exists when you go looking, and the wrong choice for anything you expect to be
told about. Requirement-only review tasks — the ones created by `requires:` —
also retain evidence without an owner.

Changing a rhythm's owner affects future runs. A run already accepted keeps the
owner it was created with.

### Read-only versus workspace-write

`access: read-only` means the procedure examines a candidate and produces a
verdict. Its workspace must stay byte-identical to the candidate it was given —
any changed tracked file or new untracked file rejects the evidence. The
harness writes and commits the findings itself. A repository review records its
verdict with the native task tool (`operation="verdict"`, `verdict` `pass` or `fail`),
which the harness writes as a `Verdict:` trailer on that evidence commit. The findings
are never read as a verdict: a review that recorded no verdict, or two different ones,
fails. It **never publishes product work**.

`access: workspace-write` means the procedure changes the repository, and its
task follows the ordinary publication path below.

Only read-only procedures can be named in `requires:`:

```yaml
repositories:
  app:
    requires: [security-review]     # checked on the integrated candidate, before push
targets:
  app-prod:
    requires: [security-review]     # checked on the full candidate tree, before apply
```

## What publication does

When a workspace-write task closes `idle`, it owes a publication. The publisher
holds the repository's lock and:

1. collapses the task's whole tree into one outcome commit, leaving native
   merges and exploration intact on the task branch;
2. rebases that onto the currently observed default branch, so the final
   candidate has exactly one parent;
3. runs the repository's `gates` against that exact candidate — gates must leave
   it unchanged;
4. runs any `requires:` procedures against that exact candidate and base;
5. retains work, base and candidate in the accepted record, rechecks
   cancellation, and pushes the exact checked SHA with an exact-base lease.

The task is `done` when that candidate is observed in the remote's ancestry, not
when the push returns. A conflict or an actionable gate failure comes back to
the same task as a repair input with the exact SHAs and diagnostics; the
publisher never edits code to make a check pass. If a repair leaves the product
tree unchanged on the same base and still red, the task blocks and waits for a
decision rather than burning attempts.

**A findings-only task still lands a commit.** Every valid slice ends in a
checkpoint commit, empty when nothing changed, so a workspace-write task that
changed no product file is still a commit ahead of the base. When it closes
`idle`, that work goes through the gates and lands on your default branch as a
`steward: accept <task title> [tasks/<id>]` commit with no file changes, carrying
`Steward-Branch`, `Steward-Work` and `Steward-Base` trailers; `Steward-Work` names
the checkpoint whose message holds the findings. This is deliberate: the findings are the
product of an investigation, and a record kept only in controller-private
storage is one nobody on the team can read. If every push to
your default branch starts an expensive deployment, an investigation will start
one too. Know that before you onboard such a repository.

Read-only procedure runs are the exception — they retain their evidence and
verdict in the accepted record and never become a publication candidate.

Publication and deployment are separate. Landing a commit does not converge a
target; a configured target follows a ref on its own schedule and reports what
the external system actually serves.

## The controls you have

| Command | What it does |
| --- | --- |
| `/tasks` | List up to 20 tasks with their current status |
| `/task show <id>` | Status, reason, recent checkpoints, pending input, brief |
| `/task answer <id> <text>` | Answer a waiting task; queues its next slice |
| `/task note <id> <text>` | Retain context without resuming; offered live to an active session |
| `/task retry <id> [note]` | Re-queue blocked or cancelled work on its retained branch |
| `/task cancel <id> [more ids] :: [reason]` | Withdraw work; the reason applies to every ID before `::` |
| `/task priority <id> <n>` | Change priority (`-100`–`100`) on inactive, unfinished work |
| `/task confirm <id>` / `/task reject <id> [reason]` | Admit or refuse a task that arrived `proposed` |
| `/task model <id> [fast\|balanced\|deep]` | Inspect or change that task's profile |
| `/task model_family <id> [provider]` | Inspect or switch that task's provider |
| `/rhythm list` | Configured rhythms: schedule, procedure, input, owner, accepted-run count, pause state |
| `/rhythm run <name>` | Request one extra run of that rhythm's procedure over the current input |
| `/rhythm pause <name>` / `/rhythm resume <name>` | Stop or resume admitting runs of one rhythm; a run in flight finishes |
| `/git retarget <id> <repo>` | Move never-started work to another managed repository |
| `/git reconcile <repo>` | Exchange conversation checkpoints and attempt to publish at most one task |
| `/git target <name>` | Converge a configured target and report the external observation |
| `/pause`, `/resume` | Stop or resume taking on new work |
| `/topics` | Identify this conversation and open a configured Telegram topic ([navigation limits](kernel-contract.md#telegram-ingress)) |
| `/status` | Show daemon state, including what is held and why |
| `/retry <owner>` | Attempt a held owner again without waiting for its input to change |
| `/model [fast\|balanced\|deep]` | Inspect or change the steward conversation's profile |
| `/model_family [provider]` | Inspect or switch the steward conversation's provider |
| `/clear` | Start a fresh ordinary conversation generation |
| `/cancel` | Request native interruption of the active conversation turn, followed by bounded containment |

`/git reconcile <repo>` exchanges conversation checkpoints first, then checks
for eligible tasks where the repository accepts them. The command makes at
most one task publication attempt and reports the remaining candidates from
its initial selection and any task locks it skipped. A partial reply can
report a published SHA alongside a busy or failed operation. If a
conversation push loses its response, the reply reports the outcome as
unknown unless a remote observation confirms the SHA. The task publication
check can confirm it when the branch it observes contains that commit.

If the local and remote histories have diverged, the exchange joins them in a
merge. The accepted conversation SHA stays in the merge's ancestry, and the
reply reports the merge SHA once publication is confirmed.

From the host, `steward task add --config C --repository R --title T --owner
telegram:N --brief-file F [--priority P]` files an operator task; see [operator
CLI admission](git-native-tasks.md#operator-cli-admission).

One conversation can own several tasks. Its model controls and each task's model
controls address separate sessions, so `/model` never silently retargets work
you forgot was running.

`/rhythm` accepts `list`, `run <name>`, `pause <name>` and `resume <name>`. A pause
is one durable marker per rhythm; it stops admission, not a run in flight, and
`/rhythm run` refuses a paused rhythm. Schedules are edited in controller
configuration; there is no second persisted override to drift from the YAML.

Cancellation is durable and a live turn is signalled, but the two are different
actions: stopping a running provider is a signal to a process, while withdrawing
a task is a commit. The withdrawal is checked under the decision lease
immediately before the push, so a cancellation committed first prevents the
push, and a push already underway may land. Work that reached the remote is
reported as landed, not relabelled cancelled.

`/pause` is a filter on what the steward takes on — new task slices, probes,
rhythm admission. Repository convergence and result assessment keep
running, because a repository that owes a publication does not stop owing it. It
is not a quiescence barrier; do not use it as one before an upgrade.

## What this will not do for you

Be clear about these before you design a body of work around the harness.

- **No schedules beyond interval and quiet.** No calendar, no cron expression,
  no "first Monday", no time-of-day. Those are not implemented.
- **No dependencies between tasks.** No subtasks, no ordering, no "when this
  lands, start that". A task is admitted, runs and ends. If work has stages,
  either write the stages into one brief and let the slices carry it, or let the
  owning conversation propose the next task when it assesses the last result.
- **No time or money budget.** Ordinary task turns have no routine deadline at
  all, and `provider.timeout_seconds` bounds only procedure runs and conversation
  turns. A task that keeps closing `continue` keeps costing. Nothing here will
  stop a provider from being expensive.
- **No fairness scheduler.** `controller.workers` (default 8) is one shared
  budget for everything the steward schedules for itself. `priority` orders the
  queue; it reserves nothing and preempts nothing.
- **The publisher pushes to `default_branch`.** It does not open pull requests,
  cut tags or call a deployment API. If your release path requires a PR, that
  integration is still yours to own — and relaxing branch protection to make
  onboarding go green is not the fix.
- **Publication is not deployment.** Target convergence is independent, and a
  driver reporting success is not the same fact as the external system serving
  the revision.
- **Cancelling does not interrupt a running gate.** A withdrawn task can wait for
  a gate to finish before the publisher observes the withdrawal.
- **The product remote gets outcomes, not diaries.** The pushed commit carries
  the collapsed tree and `Steward-Work`/`Steward-Base` trailers. Brief, account
  and findings stay in the accepted task store (and in `tasks.remote_url`, if you
  configured one) and on the agent-side work branch. Anything a model can read,
  every other task in that clone can read too, so do not put secrets in a brief.
- **One controller.** The accepted store is single-writer. A second live
  controller against a replicated store is not supported; moving hosts means
  fencing the old one first.
- **Notes cannot reach a finished task.** Once a task is done or cancelled, record
  the observation in the world and propose a fresh task if there is new work.

## Where to go next

- [Execution lifecycle](execution-lifecycle.md) — closure operations, status
  precedence, continuation and cancellation in detail.
- [Rhythms invoke procedures](rhythms.md) — the procedure/rhythm/target
  roles and their evidence boundaries.
- [Kernel contract](kernel-contract.md) — who owns what authority, and what is
  deliberately absent.
- [Automatic deployment](automatic-deployment.md) — targets, drivers and the
  quiet-period and interval semantics in full.
- [Task board](task-mini-app.md) — the read-only browsing surface over the same
  facts.
