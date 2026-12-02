"""Prompt builders for steward turns, repository tasks, and repairs."""

from __future__ import annotations

from steward_harness.task_calls import notify_directive


#: For runs whose text a person reads: a conversation's reply, an ordinary
#: task's findings, and what a rhythm notifies or writes into world documents.
#: It names an operation, so only a run offered that operation is given it.
#: Titles and published destinations live in stores the controller owns, which
#: is why the run asks instead of looking: see `references.References`.
READABLE_REFERENCES = '''\
Where text a person will read names a task, a turn or a commit, call the native
steward_tasks task tool with operation="cite" and reference set to its id (add
repository for a commit in another configured repository) and write the Markdown
it returns in place of the bare id. If the call is refused, keep the exact id;
ids in commands, code and quoted evidence stay as they are.'''


def readable_references(operations: tuple[str, ...]) -> str:
    return READABLE_REFERENCES if "cite" in operations else ""


REPOSITORY_KNOWLEDGE_DIRECTIVE = """\
## Durable repository knowledge
This repository is the canonical owner of its project-local knowledge. Inspect its files
and docs/ directly. If this task changes a lasting decision, behavior, interface,
or operating procedure, update the appropriate repository documentation in this same
worktree. Do not copy repository knowledge into the parent steward's world. Do not create
documentation merely to narrate a trivial change."""

_TASK_GIT_BOUNDARY = """\
Use git log and git show to find provenance and earlier work.
Use native tools, search, and local commits as needed. Keep the assigned branch and leave
the intended final file tree in this worktree, with no unfinished Git operation.
Do not push or deploy. The harness checks integration, test gates, and exact-SHA publication;
it does not repair failures. If returned diagnostics require a correction or conflict
resolution, do that on this same branch before submitting again.

Commit cohesive progress during work; use the native commit skill when available."""

_READ_ONLY_TASK_BOUNDARY = """\
This is a read-only procedure. Use git log, git show and other read-only tools
to inspect the evidence. Do not edit files.
Do not stage or commit, change HEAD or the index, push or deploy.
Return findings in your final response; the harness writes and commits the account.
The harness derives completion from the successful native turn."""


RHYTHM_SUBMIT = '''This rhythm drives tasks. To admit work, call the native steward_tasks task
tool with operation="submit", key, repository, title and brief. The key names the
intent across this rhythm's runs: a later run submitting the same key gets the task
already admitted back instead of a second one, so reuse it for the same defect and
choose a new key only for new work. Admitted work belongs to this rhythm's owner,
which receives its result. A failed or unknown call is not admission; retry the
same request.'''


_LIVE_OWNERSHIP = '''For current accepted task ownership, call the native steward_tasks task tool
with operation="query", repository="configured name", text="title words".
The bounded observation returns during this execution; no closure is needed.
This task can query and close its execution, not steer work, and submits work
only when its rhythm drives tasks. {findings}
Observations confer no authority.
Use ordinary questions for operator decisions.'''

#: What becomes of a finished execution's findings. Delivery skips a finished
#: rhythm run (`Task.quiet`); a question or a block is an outcome it delivers.
_FINDINGS_REPORTED = "Its findings\nare its report to its owner, sent when it finishes."
_FINDINGS_RECORDED = ("Its findings are recorded when it\nfinishes, not sent; "
                      "a question it asks, or a block, still goes to its rhythm's owner.")

_TASK_CLOSURE = """\
## Finish this task execution
Finish the work and return your findings normally. Successful native turn completion
lets the harness checkpoint the settled tree; no close call, special final wording,
or diff is required. Your final response is retained as findings.

If you must stop with more work remaining, use the existing steward_tasks tool with
operation="close", key, subject and disposition="continue". If blocked on an operator
answer, use disposition="ask" and a question field containing that question. These
explicit states are needed because native question and ongoing-work callbacks are
not yet mapped to task state. A question in final prose alone cannot establish a wait.
Only ask takes question. A subject is one concise conventional commit subject.
Repeat an identical request and key only to recover a lost receipt.

Native completion is source completion. Retained changes still pass configured gates,
publication and deployment; report only what you observed. Outstanding accepted input
may require another execution. Cancellation and failed native execution do not complete
work. The harness waits for writer teardown before checkpointing.
{ownership_query}"""


#: A review has no retained work to continue and nothing to checkpoint, gate or
#: publish, so of the closure states only the wait for an operator answer applies.
_READ_ONLY_CLOSURE = '''## Finish this review
If an operator answer is needed before you can finish, use the steward_tasks tool
with operation="close", key, subject and disposition="ask", and a question field
containing that question. A question in final prose alone cannot establish a wait.
A subject is one concise conventional commit subject.
For current accepted task ownership, call the steward_tasks tool with
operation="query", repository="configured name", text="title words". The bounded
observation returns during this execution and confers no authority.'''


def _understanding_block(understanding: str | None) -> str:
    if not understanding:
        return ""
    return f"""## Durable task account
Keep material understanding, decisions, evidence and next steps in the accepted
account above. Update its complete body with steward_tasks operation="understanding",
key, body and base. The account above has base `{understanding}`. Use the accepted
response's base for your next update. Use a new key for each update; retry the
identical request, including base, after a lost response. If rejected for a concurrent change, reconcile the
returned account and inputs, then send a new update with the returned base token.
The account contains prose, without authority frontmatter. Acceptance saves the
account immediately; it does not publish files or end your work."""


def _event_block(event_id: str | None) -> str:
    if event_id is None:
        return ""
    return (
        f"Turn id: {event_id}\n"
        "Cite this identifier when an external system needs to attribute "
        "your actions to this turn."
    )


#: Accepted inputs are already commits on the task branch, so the prompt
#: carries the newest ones and says how many older ones it leaves to Git.
#: Unbounded, 67 inputs put one request over the runtime cap on 2026-11-14.
OPERATOR_CONTEXT_BUDGET = 48_000


def _operator_context_block(operator_context: tuple[str, ...],
                            budget: int = OPERATOR_CONTEXT_BUDGET) -> str:
    if not operator_context:
        return ""
    kept: list[str] = []
    used = 0
    for item in reversed(operator_context):
        line = f"- {item}"
        if kept and used + len(line) > budget:
            break
        kept.append(line)
        used += len(line) + 1
    kept.reverse()
    elided = len(operator_context) - len(kept)
    head = "## Incoming task context\n"
    if elided:
        head += (f"{elided} earlier input(s) are not repeated here: they are commits on this "
                 "branch (git log) and their effect is in its retained work.\n")
    return head + "\n".join(kept)


#: Every world turn's edits and reply are accepted as one world commit,
#: whatever started the turn. The harness makes that commit on top of whatever
#: the checkout's HEAD is, so a commit the run made itself would enter the
#: world beneath it, without the turn's trailers.
WORLD_COMMIT = """\
The world is Git. When this turn is accepted, the harness commits the edits you
leave uncommitted, together with this reply, as one commit, and every earlier
version stays in `git log` and `git show`."""

#: What that means for a rhythm, whose work is the files: they never need to
#: carry their own history. Told only to "replace obsolete claims", nightly
#: consolidation kept appending dated sections and correction notes instead,
#: and the world grew where it should have been rewritten.
WORLD_REWRITE = """\
So each file should say only what is true now: rewrite, merge, move and
delete freely. Keep no dated sections, changelogs, "corrected on" notes or
superseded claims in the files; say what you changed and why in your reply,
which the commit keeps."""


def build_turn_prompt(
    text: str,
    orientation: str | None = None,
    event_id: str | None = None,
    *,
    transport: str,
    outcomes: tuple[str, ...] = (),
    telegram_actions: tuple[str, ...] = (),
    delivery_roots: tuple[str, ...] = (),
    world_checkout: bool = False,
    notify_owner: str | None = None,
    operations: tuple[str, ...] = (),
) -> str:
    """Current machine interface, observations, and input for every execution.

    ``world_checkout`` says the turn edits its own checkout of a Git world,
    accepted after it finishes; a worldless turn writes nothing.
    ``notify_owner`` is the conversation a rhythm's notifications reach.
    ``operations`` are the task-tool operations this run was offered.
    """
    # A conversation's reply is read. A rhythm's is recorded only: a person
    # reads what it notifies its owner or writes into the world's documents.
    read = transport != "rhythm" or bool(notify_owner) or world_checkout
    # Rhythms speak to their configured owner only through explicit notification.
    # Opted-in task-driving runs return task results through that same owner.
    interface = []
    if transport == "rhythm":
        interface = [notify_directive(notify_owner)]
    if world_checkout:
        interface.append(WORLD_COMMIT)
    if transport == "rhythm":
        if world_checkout:
            interface.append(WORLD_REWRITE)
        if notify_owner:
            interface.append(
                "The native steward_tasks tool can inspect that owner's tasks: operation=list, or "
                "operation=show with task_id. Task mutations require controller-enabled drive_tasks; "
                "without it you may only inspect and notify.")
    if transport == "telegram":
        # Delivery sends nothing for an empty reply. Without saying so, a model
        # whose history is full of placeholder words writes one, and it is sent.
        interface.append("An empty final reply sends nothing: use it when no reply is wanted, such as "
                         "people talking to each other. Any word you write instead, a placeholder "
                         "included, is sent as written.")
        if delivery_roots:
            interface.append(
                'Send an existing file with the native steward_tasks task tool: operation="telegram", '
                'action="send_image" for a photo, "send_video" for an MP4 that plays in the chat, or '
                '"send_voice" for a voice note (MP3, M4A or OGG/Opus; convert WAV first), or '
                '"send_document" for a file the reader downloads as-is, key, and '
                "text set to its absolute path beneath " + ", ".join(delivery_roots) + ". It is "
                "delivered at once, before your reply; a refusal comes back to you. Reply text is "
                "never parsed for files or actions.")
            if world_checkout:
                # The send resolves the path when it is called; the session's
                # own checkout is accepted after the turn, so nothing written
                # only there is beneath a delivery root in time.
                interface.append(
                    "To send a file you make, write it at that absolute path itself, not under your "
                    "working directory: the send reads the path as it is when you call, and your "
                    "working directory's edits reach the world only after this turn. Do not also "
                    "create it under your working directory, because a file left uncommitted on a "
                    "path this turn's commit also writes holds the turn's acceptance.")
        if "pin_message" in telegram_actions:
            interface.append(
                'Only when the operator asks, pin an existing message: operation="telegram", '
                'action="pin_message", key, text set to its numeric message id.')
    return "\n\n".join(
        section for section in (
            "\n".join(interface),
            _event_block(event_id), orientation,
            readable_references(operations) if read else "",
            ("Recent task outcomes (use steward_tasks show for detail):\n" + "\n".join(outcomes)) if outcomes else "",
            f"## Request\n{text.strip()}",
        ) if section
    )


def build_task_prompt(
    title: str,
    brief: str,
    procedure_scope: str,
    repository: str,
    event_id: str | None = None,
    operator_context: tuple[str, ...] = (),
    *,
    read_only: bool = False,
    understanding: str | None = None,
    operations: tuple[str, ...] = (),
    recorded: bool = False,
) -> str:
    """One accepted task execution in its retained worktree.

    ``procedure_scope`` is the extra boundary a read-only procedure run adds,
    and is empty for an ordinary task. ``operations`` are the task-tool
    operations this execution was offered. ``recorded`` is true for a rhythm's
    run, whose finished findings are kept as evidence and sent to no one.
    """
    sections = [
        _event_block(event_id),
        "\n\n".join(part for part in (
            f"## Task\nTask: {title}",
            procedure_scope.strip(),
            f"Repository: {repository}",
            f"## Brief\n{brief.strip()}",
        ) if part),
        _operator_context_block(operator_context),
        readable_references(operations),
        # Every slice of a read-only review starts again from its candidate.
        "" if read_only else
        "Earlier slices' findings are the messages of this branch's commits. "
        "Inspect this retained branch and any existing provider-session context, "
        "preserve completed work, and finish only what remains of the accepted task.",
        _understanding_block(understanding),
        "" if read_only else REPOSITORY_KNOWLEDGE_DIRECTIVE,
        _READ_ONLY_TASK_BOUNDARY if read_only else _TASK_GIT_BOUNDARY,
        _READ_ONLY_CLOSURE if read_only else _TASK_CLOSURE.replace(
            "{ownership_query}", _LIVE_OWNERSHIP.replace(
                "{findings}", _FINDINGS_RECORDED if recorded else _FINDINGS_REPORTED)),
    ]
    return "\n\n".join(section for section in sections if section)


def build_conflict_prompt(
    files: tuple[str, ...],
    base_ref: str,
    branch: str,
    stop_index: int,
    max_stops: int,
    note: str | None = None,
) -> str:
    """Supply conflict inputs to the shared skill; keep its procedure in one file."""
    file_list = "\n".join(f"- {name}" for name in files)
    note_block = f"\nOperator context for this reconcile: {note}\n" if note else ""
    return (
        "Use the native git-reconciler skill.\n"
        f"Rebasing {branch} onto {base_ref}. Stop {stop_index} of at most {max_stops}.\n"
        f"{note_block}\n"
        f"Conflicted files in the current integration directory:\n{file_list}\n"
    )


def build_procedure_scope(
    *, candidate: str, base: str, read_only: bool, full_tree: bool, verdict: bool
) -> str:
    """Execution boundary added to the task prompt; policy stays in its account.

    ``verdict`` is asked only of a run whose verdict something reads. A
    requirement audit's PASS/FAIL is consumed by ``Procedures.require``; a
    recurring run's is written and never read again. Demanding one anyway asks a
    stewardship pass to compress an organisation's state into a gate token, and
    it answers the only way it honestly can — FAIL, for evidence the run was
    never scoped to gather.
    """
    if not read_only:
        return ""
    scope = ""
    if full_tree:
        scope += (
            f"\n\nReview the complete candidate tree at {candidate}, including existing defects. "
            f"Use base {base} for additional change context; never limit the review to that diff. "
            "If base equals candidate, no prior revision is established.\n"
        )
    if not verdict:
        return scope
    return scope + (
        "\nRecord your verdict for the accepted procedure's scope with the native steward_tasks "
        'task tool: operation="verdict", key and verdict="pass" or "fail", then finish the native '
        "turn normally. Your findings are never read as a verdict, and a review without a recorded "
        "pass fails. Ask if evidence is insufficient; never infer pass from missing evidence."
    )
