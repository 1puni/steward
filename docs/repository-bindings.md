# Repository bindings

A world is a repository of knowledge, not a privileged storage type. A
repository owns its path, remote, branch, gates and review requirements;
conversations select one by name.

```yaml
repositories:
  notes:
    path: /srv/notes
    remote_url: git@github.com:owner/notes.git
  app:
    path: /srv/app
    remote_url: git@github.com:owner/app.git
conversations:
  repository: notes
  bindings:
    desk:app: app
rhythms:
  sleep:
    schedule: 86400
    procedure: sleep
    mode: conversation
    input: repositories/notes/main
    owner: null
  app-reflection:
    schedule: 3600
    procedure: reflect
    mode: conversation
    input: repositories/app/main
    owner: null
```

The binding is trusted configuration. A model call cannot choose another
destination, and topic words do not switch it. Operator turns and task-result
assessments write `conversations.repository`, unless `bindings` names their
conversation (`telegram:<topic>` or `desk:<key>`); a `mode: conversation`
rhythm writes its input repository, which may be any configured repository,
at its default branch. Each of these conversation repositories has its own
checkpoint, lease and retained sessions, as described in
[durable world turns](world-turn-durability.md), and different owners'
histories stay separate. `mode: task`, the default, admits ordinary task work
over a rhythm's input. Omitting `conversations` leaves operator turns
read-only in `provider.workdir`; bound rhythms still write.

Retained output is accepted in the repository it was written in, whatever the
binding says by then, and is refused if that repository is no longer a
conversation repository. A conversation with a retained native session cannot
move to another repository until it is cleared, so one owner's session never
carries knowledge into another's repository.

## One owner per exchange

A repository with a remote has one controller Git transport. Its task outcomes
are published by the `repository:<name>` owner, as for any repository. The
exchange of each conversation repository with its remote is its own owner,
`<name>:remote`: it fetches, takes in what other writers pushed under the
conversation lease, and publishes accepted turns by a compare-and-swap push.
A local change or a scoped notice makes it due, with a 30-second fallback until
a notice confirms the subscription. If its local HEAD cannot be read during
discovery, the exchange stays due while the pass continues. The existing
operator result route reports the condition once per repository per UTC day.
If receipt storage is unavailable during discovery or exchange, a later poll
retries the notice even if the cursor has recovered. The worker compares the
incoming revision with the pinned local commit and applies it with Git's
fast-forward under the lease. Unmerged index entries and overlapping local
edits hold application. If the worker loses the checkout, the exchange stays
due and retries after backoff, including when the same commit becomes readable
again. Polls on the same commit wait for the integration retry deadline.
Integration and publication use the [attempt rule](failure-boundaries.md#trying-again) as
`<name>:integrate` and `<name>:publish`. It takes the repository's lease, so it
never runs beside that repository's task publication.

Other repositories are followed on [scoped notices](repository-notifications.md)
by `repository-reader:<name>`, which refreshes the agent's view of the remote
and fast-forwards a clean default-branch checkout. A conversation repository has no reader: its checkout moves only by
acceptance under its own lease, and accepted turns waiting to be published are
not drift.

## Gates and reviews

A conversation repository's `gates` and `requires` hold its turns to the same
publication policy as its tasks, through the same gate runner and review
procedures. They run on a turn's exact revision before it is applied, keeping
the turn's own commit rather than collapsing it as a task outcome is. A failed
gate or a review still owed keeps the candidate, retained and unapplied, and
acceptance is asked again after a wait; the model's work is never repeated.
The exchange checks what it publishes again before the push, because writers
that share the checkout's lock commit without passing acceptance. Without gates
or reviews, nothing runs and publication is a plain compare-and-swap push.

## Local repositories

A repository may set `remote_url: null` to keep conversation storage local. It
then has no transport, takes no tasks or targets, and cannot carry gates,
reviews or an upstream. Repositories that admit tasks require a separate execution identity.

A conversation repository may also set `reconcile`, the workspace-write
procedure that resolves its merge conflicts; `lock_dir`, a pre-created
directory whose `world.lock` the controller shares with external writers; and
`session_workdir`, where turns keep their retained checkouts (by default
`provider.workdir/sessions/<name>`).

## Existing installations

A `world:` block still loads. It becomes `repositories.world` and
`conversations.repository: world`, keeping the controller transport name
`world`, the checkout, the branch, the lock (`lock_dir/world.lock`, or the
state directory's `.<state db>.world.lock`) and the retained session location
`provider.workdir/world-turns`, so an unfinished turn recovers over exactly the
same Git objects and held attempts keep their names. A rhythm with
`input: world` becomes `mode: conversation` over `repositories/world/<branch>`.
The normalized repository carries `conversation_only: true`: its remote still
exchanges turns, while its changes do not wake organisation rhythms, admit tasks
or change the instance’s execution identity requirements.
Serialized configuration has no world block, and no Git history or SQL is
rewritten. A legacy world whose root is also a managed repository is refused:
name that repository in `conversations` instead. Two checkouts publishing to
the same remote branch must also be represented by one bound repository.
