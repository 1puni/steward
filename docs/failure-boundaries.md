# Execution failures and invariant faults

A failed external operation and a defect in the harness are different events.
Operational failures retain the work needed for their next authorized step.
Unexpected exceptions must not become fictitious red gates, accepted receipts
or permission to repeat side effects. A harness that files its own bug as your red
gate is lying twice: once about your code, once about itself.

Idempotency belongs to the action being repeated. Replaying a source must not admit a
task twice, recovery must not publish an untested SHA, and Telegram stays
at-least-once; giving every layer the same identifier removes none of these limits.
Mark a received item handled only after its processing and delivery succeed.

A deferral that repeats forever at INFO is an outage with a heartbeat. Health stays ok,
the task stays waiting, and nothing escalates; count repeated identical deferrals the
way you count errors.

## Trying again

One rule, in [`attempts.py`](../src/steward_harness/attempts.py): an owner is attempted
again only on an input it has not been attempted on. The input is whatever the attempt
reads and did not write (a branch SHA, a world head, the paths in the way).

| How the attempt ended | What follows |
| --- | --- |
| The other side answered no (`refused`), or nothing moved (`unmoved`) | Held. Not attempted again until the input changes or the operator sends `/retry <owner>`. Work that starts no model is also probed once a day, because the environment can change behind an identical input |
| Nobody answered (`unreachable`: a held lease, a deadline, the network) | Attempted again after a wait that doubles from two seconds to an hour. The operator is told once, when the wait first reaches an hour |
| It worked | The record is deleted |

Only an error whose type declares itself `unreachable` counts as nobody answering.
Every other failure is a refusal, so an unknown fault becomes a hold, not a loop.
A failure observed while the controller is stopping records nothing: the drain took
the child with it, and nothing was established.

A hold and its pending notice are recorded in one SQLite transaction. The notice
becomes a result receipt with a stable key. The first pass after a restart finishes
any interrupted receipt writes. `/status` lists what is held and why.
A condition with no input of its own (a stalled rhythm, the storage reserve, default
branch drift) is reported once per UTC day through the same receipt.

## Boundaries

| Boundary | Operational handling | What must not be inferred |
| --- | --- | --- |
| Provider selection | Skip unavailable or incapable adapters before execution | A post-start authentication error proves no tools ran |
| Native execution | Preserve known session provenance; stop the owned process on cancellation, shutdown or a non-task deadline | All detached descendants stopped, or a second provider can safely replay the work |
| Task slice | Autosave where possible; shutdown or a bound-session procedure deadline can continue; declared failures block; a request the runtime would refuse blocks the task with its reason before any model runs; live account offers are accepted or refused visibly | A reply without validated closure grants publication, or one task's defect ends the pass |
| Task store publication | The intake worker publishes missing refs. A refused ref is held at its SHA while other branches publish. Ambiguous timeouts back off and an explicit refusal is reported once. | A refused branch means the controller must stop, or that local decisions were lost |
| Native record capture | Records over the retention cap stay in the home and are logged | A record too large for the remote is evidence the branch may carry |
| Gate | Launch errors, deadline, nonzero exit and changed input fail validation | A programming fault is an ordinary red command |
| Repository publication | Validation failures block the task; declared transport/runtime failures are logged at the repository boundary | A lost push response proves nothing landed |
| Incident probe | Declared probe failure becomes an unhealthy sample under incident policy | A controller defect authorizes a repair task |
| World acceptance | Retain prepared candidates through contention, conflict and failed application | Provider completion or an episode proves accepted edits |
| Rhythm | Log declared Git transport failures while observing a rhythm's input and skip that rhythm until the next poll without changing its quiet state; other rhythms remain eligible. Retain incomplete unprepared work for retry and prepared work for acceptance | Failure creates a new successful due boundary |
| Deployment | Report staging/activation failure; failed restart or health attempts rollback | A pointer flip or HTTP success alone proves artifact integrity |
| Inbound message | Requeue at the front of its conversation on a busy owner, storage refusal, world contention, pending application, content conflict or transient transport error; park other failures as `.failed` and tell a Telegram sender | One conflicted session requires stopping the controller or replaying accepted cognition |
| Telegram update reply | Persist confirmed delivery pieces in the message file and retry unfinished pieces; park a reply Telegram refuses on its content | Exactly-once network delivery |
| Task-result delivery | Freeze the selected outcome and retry transport until acknowledgement or permanent content refusal | Exactly-once network delivery |

Invalid routes retain a diagnostic and do not enter the worker queue until the
configured route is usable. Target results report each transition to live or failed once per revision; unowned outcomes use a configured operator
route and plain text without invoking task cognition.

## Cancellation and shutdown

Live conversation/task cancellation reaches the active native execution through
`Cognition.cancel`. The invocation is registered before workspace preparation, so
cancelling during a slow setup prevents the provider from ever launching. Durable task withdrawal is a marker checked by the task and
publisher. The publisher checks it before push; already-landed work remains a
remote fact. Gates use their own process deadline and currently receive no task
cancellation callback. Immediate gate termination is therefore not promised.

Shutdown discards queued work, interrupts running task turns through the cancellation
path (native interrupt, bounded grace, containment) and retains them as continuations,
then drains running writers while retaining the daemon lease. Task turns have no routine
deadline, so this interruption is what keeps the drain finite. Worker faults propagate
through `Dispatch.reap` after settlement. The supervisor restarts the process and the
ledger holds the faulting input. When SQLite itself cannot record a fault, the
supervisor’s start limit bounds repeated failures. This is not a bounded shutdown deadline or
proof under forced host death. Linux host-UID invocation ownership
is distinct from native cooperation; see [execution ownership](execution-boundary.md#execution-ownership).

Expected shutdown effects are not errors. A drain takes in-flight Git children with it,
and that is logged at info; an ERROR count that rises on every healthy deploy trains
its readers to ignore it. An external guard treats `deactivating` as a transition and
polls to a deadline instead of sampling once.

Checkpoints remain in Git and local logs. The next external turn reads recent task
outcomes from retained result receipts; no checkpoint broadcast runs inside
task execution. Delivery failure cannot turn a saved commit into a failed execution.

## Verification

[Failure tests](../tests/test_failure_boundaries.py),
[runtime lifecycle](../tests/test_runtime_lifecycle.py),
[task cancellation](../tests/test_task_cancellation.py),
[shutdown](../tests/test_shutdown.py) and
[rollback truth](../tests/test_rollback_truth.py) exercise distinct boundaries.
A test must reach the operation it claims to prove. A fixture failure before
that operation, or an old test total from a different revision, establishes no
current guarantee.
