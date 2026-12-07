"""Executable construction and lifetime for the state-native steward kernel."""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from typing import cast
from itertools import chain
from pathlib import Path

from steward_harness.attempts import Attempt, Held, Outcome, unreachable
from steward_harness.retention import (
    cap_uv_cache, maintain_git, prune_tasks, prune_world_sessions, retire_native_homes,
)
from steward_harness.repository_reconciler import TASK_PUBLICATION_ERRORS, RepositoryReconciler
from steward_harness.cognition import Cognition, CognitionRequest
from steward_harness.config.schema import (
    StewardConfig,
    TelegramAdapterCommandConfig,
)
from steward_harness.conversations import ConversationService
from steward_harness.inbox import EventLog, InboundMessage, Inbox, InboxDrain, Source
from steward_harness.git import controller_git_dir, redact_command_output
from steward_harness.git_transport import (
    ControllerGitTransport,
    GitPushUnconfirmed,
    GitTransportError,
    controller_transport,
)
from steward_harness.incidents.kernel import IncidentProbeLoop
from steward_harness.kernel import Dispatch, Owner, StewardKernel, repository_lease
from steward_harness.git_reconcile import ResolveTurn, ResolverTurn
from steward_harness.prompts import build_conflict_prompt
from steward_harness.provider_types import ProviderFamily, ProviderProfile
from steward_harness.runtime.contracts import CognitionAdapter
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.runtime.providers import build_runtimes
from steward_harness.procedures import Procedures, interval
from steward_harness.targets import Targets
from steward_harness.state import (
    ConversationBusy,
    ConversationId,
    StateDatabase,
    TaskId,
)
from steward_harness.task_runner import TaskRunner
from steward_harness.task_lock import locked_tasks
from steward_harness.telegram.service import (
    TelegramContentRejected,
    TelegramReceiptsUnadopted,
    TelegramService,
)
from steward_harness.references import References
from steward_harness.telegram.tasks import app_link, discussion_link, markdown_text, task_card
from steward_harness.web.health import HealthServer, release_sha
from steward_harness.web.tasks import TaskBoard, TaskWeb
from steward_harness.world_events import ExchangeDue, Subscription, github_repository
from steward_harness.world.git_world import GitWorld
from steward_harness.lease import Busy, Lease
from steward_harness.world.turn_checkpoint import (
    WorldTurnCheckpoint, WorldContentConflict, WorldPathsUncommitted, WorldUpdatePending,
)

log = logging.getLogger(__name__)


def report_withheld_equipment(adapters, declared: frozenset[str],
                              misconfigured: Callable[[str, str, str], None] = lambda *_: None) -> None:
    """Say once, by name, what provider homes and accounts hold that no execution is offered.

    An execution's tool servers are the declared ones only, so an upgrade or a
    new registration in a provider home changes nothing a run sees. This line
    is where an operator learns what that left out. What would make a provider
    decline its runs outright, and is knowable before any run, goes to
    `misconfigured` as (provider, cause, reason).
    """
    for family, adapter in adapters.items():
        inspect = getattr(adapter, "inventory", None)
        if inspect is None:
            continue
        try:
            withheld, blocking = inspect(declared)
            names = "; ".join(withheld)
            blocking = [(str(cause), str(reason)) for cause, reason in blocking]
        except Exception as error:  # Inspection informs; it never decides startup.
            log.warning("could not inspect what %s executions are not offered: %s", family, error)
            continue
        if names:
            log.warning("%s executions are not offered: %s. Declare a tool server under "
                        "tool_servers to offer it.", family, names)
        for cause, reason in blocking:
            misconfigured(family, cause, reason)

#: How often the world exchanges with its remote, when it has one.
WORLD_EXCHANGE_SECONDS = 30


def exit_on_thread_fault(args: threading.ExceptHookArgs) -> None:
    """A thread that dies unexpectedly takes the process with it.

    There is no chain carrying a fault from one lane to the others any more,
    because there is one pass and it raises. This covers the threads that are
    genuinely concurrent with it — Telegram's long poll and the inbox drain —
    and it covers threads nobody registered, which the chain could not. The
    service manager restarts what exits non-zero.

    Installed by `steward run`, not by `run_forever`, because deciding to end
    the process belongs to whatever owns it. A library that calls `os._exit`
    takes the choice away from every other caller, starting with the suite.
    """
    if args.exc_type is SystemExit:
        return
    log.critical(
        "thread %s died; exiting",
        getattr(args.thread, "name", "?"),
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )
    os._exit(1)


def deferral_cause(error: BaseException) -> str:
    """Render a deferral reason that can actually name a subprocess failure.

    `str(CalledProcessError)` is only "Command '[...]' returned non-zero exit
    status N". The stderr saying *why* hangs off the exception and was being
    dropped, so 227 world-checkpoint deferrals logged a sentence that
    structurally could not contain their own cause.

    Redacted rather than raw: Git talks to authenticated HTTPS remotes, so its
    stderr can carry an installation token inside a URL, and this text goes to
    the journal.
    """
    detail = str(error)
    captured = getattr(error, "stderr", None) or getattr(error, "output", None)
    if not captured:
        return detail
    if isinstance(captured, bytes | bytearray):
        captured = bytes(captured).decode("utf-8", "replace")
    captured = redact_command_output(str(captured), tail=True).strip()
    return f"{detail}: {captured}" if captured else detail


#: Failures of an external operation. They end an attempt, never the process.
OPERATIONAL = (RuntimeError, OSError, subprocess.SubprocessError)


def attempted(work: Callable[[], object], declared: tuple[type[BaseException], ...] = OPERATIONAL,
              ) -> Callable[[], tuple[Outcome, str] | None]:
    """Lane work whose operational failure is how the attempt ended, for `Dispatch.reap` to record."""
    def run() -> tuple[Outcome, str] | None:
        try:
            work()
        except declared as error:
            return ("unreachable" if unreachable(error) else "refused"), deferral_cause(error)
        return None
    return run


def _controller_executable_refusal(executable: Path) -> str | None:
    """Why the controller must not run this operator command, if it must not.

    The startup boundary audit already proves the agent cannot write it. This
    re-checks at the moment of use, because running it is the whole point.
    """
    for path in (executable, executable.parent):
        try:
            stat = path.lstat()
        except OSError:
            return f"{path} is missing"
        if path.is_symlink():
            return f"{path} is a symlink"
        if stat.st_uid != os.geteuid():
            return f"{path} is not owned by the controller"
        if stat.st_mode & 0o022:
            return f"{path} is writable by others"
    return None


class KernelCommands:
    """Small operator surface over current state and the two repository paths."""

    def __init__(
        self,
        config: StewardConfig,
        state: StateDatabase,
        conversations: ConversationService,
        reconciler: RepositoryReconciler,
        transports: Mapping[str, ControllerGitTransport],
        broker: UntrustedExecutionBroker,
        *,
        checkpoints: Mapping[str, WorldTurnCheckpoint] | None = None,
        procedures: Procedures | None = None,
        targets: Targets | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.conversations = conversations
        self.reconciler = reconciler
        self.transports = dict(transports)
        self.broker = broker
        self.checkpoints = {name: checkpoint for name, checkpoint in (checkpoints or {}).items()
                            if checkpoint.transport is not None}
        self.procedures = procedures or Procedures(config, state, transports)
        self.targets = targets or Targets(config, state, transports, self.procedures)

    def __call__(
        self,
        name: str,
        arg: str | None,
        chat_id: int,
        topic_id: int,
        user_id: int,
    ) -> str:
        if name == "status":
            owners = tuple(sorted(locked_tasks(
                self.state.tasks.locks_root)))
            # Rhythms are silent unless they ask, so their silence is counted.
            delivery = ""
            refused = self.state.refused_results(time.time() - 86_400)
            if refused:
                delivery += "\nRefused by Telegram (24h): " + "; ".join(
                    f"{r['owner']}: {r['rejected']}" for r in refused[:10])
            silent = self.state.recorded_not_sent(time.time() - 86_400)
            recorded = "" if not silent else (
                f"\nRecorded, not sent (24h): {len(silent)}: "
                + ", ".join(sorted({key.rsplit(":", 1)[0] for key in silent})))
            held = self.state.attempts.held()
            if held:
                delivery += f"\nHeld ({len(held)}; `/retry <owner>` attempts one again): " + "; ".join(
                    f"{hold.owner}: {hold.detail[:160]}" for hold in held[:10])
            waiting = self.state.attempts.waiting_rhythms()
            if waiting:
                delivery += "\nRhythms waiting to retry: " + "; ".join(
                    f"{last.owner} after {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(until))}: "
                    f"{last.detail[:160]}" for last, until in waiting[:10])
            return (
                f"Steward {self.config.identity.slug}"
                f"{' [PAUSED]' if self.state.paused() else ''}: "
                f"{len(self.config.repositories)} repositories; "
                f"{len(owners)} active owners: {', '.join(map(str, owners[:10])) or 'idle'}"
                f"{' …' if len(owners) > 10 else ''}.{delivery}{recorded}"
            )
        if name == "tasks":
            tasks = self.state.tasks.all()[:20]
            url = self.config.telegram.task_app_url if self.config.telegram else None
            launch = app_link(url)
            heading = f"[Open task board]({launch})" if launch else "**Tasks**"
            chat = self.config.telegram.chat_id if self.config.telegram else None
            cards = "\n\n".join(task_card(task, url, chat) for task in tasks)
            return heading + "\n\n" + (cards or "No tasks yet.")
        if name == "topics":
            return self._topics(chat_id, topic_id)
        if name == "pause":
            self.state.set_paused(True)
            return "⏸️ Scheduler paused; accepted publication and target convergence remain active."
        if name == "resume":
            self.state.set_paused(False)
            return "▶️ Scheduler resumed."
        if name == "retry":
            if arg and self.state.attempts.release(arg):
                return f"🔁 {arg} will be attempted again."
            return f"Nothing is held as {arg!r}; /status lists what is." if arg else "Usage: /retry <owner>."
        if name in {"model", "model_family", "clear", "cancel"}:
            return self._conversation(name, arg, topic_id)
        if name == "task":
            return self._task(arg)
        if name == "rhythm":
            return self._rhythm(arg)
        if name == "git":
            return self._git(arg)
        adapter = (
            self.config.telegram.adapter_commands.get(name)
            if self.config.telegram is not None
            else None
        )
        if adapter is not None:
            return self._adapter(adapter, name, arg, chat_id, topic_id, user_id)
        raise ValueError(f"command {name!r} is not admitted")

    def _topics(self, chat_id: int, topic_id: int) -> str:
        """Navigate configured topics without reading or changing conversations."""
        telegram = self.config.telegram
        if telegram is None or chat_id != telegram.chat_id:
            return "Topic navigation is available in the configured Telegram chat."
        if not telegram.topics:
            return "No named Telegram topics are configured. Select the intended conversation in Telegram."
        names = {0: "General", **{topic: name for name, topic in telegram.topics.items()}}
        current = names.get(topic_id, f"Topic {topic_id} (not named in configuration)")
        lines = [f"You are in: {markdown_text(current)}.",
                 "Each topic keeps its own conversation. Open the intended topic before composing.",
                 "Configured topics (names from configuration):"]
        for topic, name in names.items():
            label = markdown_text(name)
            link = discussion_link(f"telegram:{topic}", chat_id)
            entry = f"[{label}]({link})" if link else label
            if name in telegram.passive_topics:
                entry += " — feed only; bot does not answer here"
            if topic == topic_id:
                entry += " — current"
            lines.append(entry)
        lines.append("For topics absent here, use Telegram's topic list. Opening a link leaves existing messages and context in place.")
        return "\n\n".join(lines)

    def _conversation(self, name: str, arg: str | None, topic_id: int) -> str:
        """Commands scoped to this topic's ordinary conversation."""
        existing = self.state.find_conversation("telegram", str(topic_id))
        if name == "cancel":
            # Cancellation acts on a live turn. Creating a conversation in order
            # to find nothing to cancel would be a mutation wearing a read's face.
            if existing is None:
                return "No active conversation is bound to this topic."
            turn = self.state.active_turn(existing.conversation_id)
            if turn is None or not self.conversations.cancel(turn.turn_id):
                return "No active conversation is bound to this topic."
            return f"🛑 Cancellation requested for {turn.turn_id}."

        conversation = existing or self.conversations.conversation_for(
            "telegram", str(topic_id)
        )
        if name == "clear":
            self.state.clear_conversation(conversation.conversation_id)
            return "🧹 This topic's ordinary provider conversation was cleared."
        if name == "model":
            if arg is None:
                return f"This topic runs {conversation.provider}/{conversation.profile}."
            if arg not in {"fast", "balanced", "deep"}:
                return "Usage: /model [fast|balanced|deep]."
            selected = self.conversations.set_profile(conversation.conversation_id, arg)
            return f"Quality for this topic set to {selected.profile}."
        if arg is None:
            return (
                f"This topic uses {conversation.provider}. Configured providers: "
                + ", ".join(self.config.provider.family_order)
                + "."
            )
        if arg not in self.config.provider.family_order:
            return f"Provider {arg!r} is not configured."
        selected = self.conversations.switch_provider(conversation.conversation_id, arg)
        return (
            f"Provider for this topic set to {selected.provider}; generation "
            f"{selected.generation}. The new provider receives no foreign session."
        )

    def _task(self, arg: str | None) -> str:
        parts = (arg or "").split(maxsplit=2)
        usage = (
            "Usage: /task show|confirm|reject|answer|retry|note|cancel|priority|model|model_family "
            "<task_id> [value]"
        )
        if len(parts) < 2:
            return usage
        verb, raw_id = parts[:2]
        if verb == "cancel" and "::" in (arg or ""):
            return self._cancel(arg or "")
        detail = parts[2].removeprefix("::").strip() if len(parts) == 3 else ""
        try:
            task_id = self.state.tasks.resolve(raw_id)
            if verb in {"model", "model_family"}:
                session = self.state.tasks.get(task_id).session_id
                lineage = self.state.get_conversation(session)
                if verb == "model" and detail:
                    self.state.set_conversation_profile(session, detail)
                elif verb == "model_family" and detail:
                    if detail not in self.config.provider.family_order:
                        raise ValueError(f"provider {detail!r} is not configured")
                    if detail != lineage.provider:
                        self.state.bind_conversation_provider(session, detail, None)
                lineage = self.state.get_conversation(session)
                return (
                    f"Task {task_id} uses {lineage.provider}/{lineage.profile}; "
                    f"generation {lineage.generation}."
                )
            if verb == "show":
                task = self.state.tasks.get(task_id)
                reason = f"\nReason: {task.reason}" if task.reason else ""
                history = self.state.tasks.checkpoints(task, 5)
                progress = (
                    "\nRecent checkpoints:\n"
                    + "\n".join(
                        f"  {item.disposition.value}"
                        + (f" — {item.question}" if item.question else "")
                        for item in history
                    )
                    if history
                    else "\nNo checkpoint recorded yet."
                )
                progress += f"\nPending inputs: {len(task.pending)}"
                return (
                    task_card(
                        task, self.config.telegram.task_app_url if self.config.telegram else None,
                        self.config.telegram.chat_id if self.config.telegram else None,
                    )
                    + (
                        " (cancellation requested)"
                        if task.definition.hold == "cancelled" else ""
                    )
                    + f"\nRepository: {task.repository}\n"
                    f"Priority: {task.priority}\nBrief: {task.brief}{reason}{progress}\n\n"
                    f"`/task note {task.task_id.short} <text>`"
                )
            if verb == "confirm" and not detail:
                self.state.tasks.confirm(task_id)
                return f"✅ Confirmed {task_id}; it is queued."
            if verb == "reject":
                self.state.tasks.reject(task_id, detail or "operator rejected proposal")
                return f"🚫 Rejected {task_id}."
            if verb == "answer" and detail:
                self.state.tasks.answer(task_id, detail)
                return f"✅ Answer recorded; {task_id} is queued."
            if verb == "note" and detail:
                self.state.tasks.note(task_id, detail)
                return (
                    f"Note recorded for {task_id}; pending input for its next execution. "
                    "It does not interrupt active work. /task show reports consumption."
                )
            if verb == "retry":
                self.state.tasks.retry(task_id, detail or None)
                return f"🔁 {task_id} is queued on its retained branch."
            if verb == "cancel":
                cancelled = self.state.tasks.cancel(task_id, detail or None)
                # The marker says it was abandoned; the signal stops the
                # slice that is running right now.
                self.conversations.cancel(cancelled.session_id)
                return f"🛑 Cancellation recorded for {task_id}."
            if verb == "priority" and detail:
                self.state.tasks.set_priority(task_id, int(detail))
                return f"Priority for {task_id} is now {int(detail)}."
        except (LookupError, PermissionError, RuntimeError, ValueError) as error:
            return f"⚠️ {error}"
        return usage

    def _cancel(self, arg: str) -> str:
        """Withdraw one task or several, with one reason for all of them.

        Bulk-cleaning superseded work is the second thing the operator asked a
        task board for, and the board reads only, so it belongs to the command
        that already cancels rather than to a second way of cancelling. `::`
        already separated a reason from what precedes it here; everything
        before it is now ids. Without it the argument still means one id and a
        free-text reason, exactly as before.

        Each id is attempted on its own: one unknown slug or one task the
        remote already took must not withdraw nothing else.
        """
        ids, _, reason = arg.partition("::")
        normalized = reason.strip() or None
        lines = []
        for raw_id in ids.split()[1:]:
            try:
                cancelled = self.state.tasks.cancel(self.state.tasks.resolve(raw_id), normalized)
                # The marker says it was abandoned; the signal stops the
                # slice that is running right now.
                self.conversations.cancel(cancelled.session_id)
                lines.append(f"🛑 Cancellation recorded for {raw_id}.")
            except (LookupError, PermissionError, RuntimeError, ValueError) as error:
                lines.append(f"⚠️ {raw_id}: {error}")
        return "\n".join(lines) or "Usage: /task cancel <task_id> [more ids] :: <reason>"

    def _rhythm(self, arg: str | None) -> str:
        parts = (arg or "list").split()
        if parts == ["list"]:
            lines = []
            runs = [task.procedure for task in self.state.tasks.all()]
            observations = self.procedures.world_rhythm_observations()
            for name, rhythm in self.config.rhythms.items():
                schedule = (f"after {rhythm.after}" if rhythm.after is not None
                            else f"every {rhythm.schedule}s" if isinstance(rhythm.schedule, int)
                            else f"after {rhythm.schedule.quiet}s of quiet Git activity")
                count = sum(bool(run and run.event.startswith(f"rhythm:{name}:")) for run in runs)
                history = f"{count} accepted runs" if count else "no accepted run recorded"
                if rhythm.mode == "conversation":
                    key = f"rhythm:{name}:{interval(self.config.rhythms, name, time.time())}"
                    turn = self.state.turn_for_source(ConversationId(f"rhythm:{name}"), key)
                    history = f"this interval: {turn.state if turn else 'not run yet'}"
                    observed = observations[name]
                    history += (f"; obligation={observed['event']}, {observed['progress']}, observed_at={observed['observed_at']:.0f}, "
                                f"due_at={observed['due_at']:.0f}, "
                                f"overdue_seconds={observed['overdue_seconds']:.0f}")
                elif rhythm.guard:
                    checked = self.procedures._guard_cursor(name).get("checked_at")
                    history += (f"; guard checked_at={checked:.0f}" if checked is not None
                                else "; guard not yet evaluated")
                pause = ("; automatic admission paused" if self.state.paused()
                         else "; paused" if self.state.rhythm_paused(name) else "")
                lines.append(f"{name}: {schedule}, {rhythm.procedure}, {rhythm.input}, "
                             f"owner={rhythm.owner or 'retained only'}; {history}{pause}")
            return "\n".join(lines) or "No rhythms configured."
        if len(parts) == 2 and parts[0] in {"pause", "resume"} and parts[1] in self.config.rhythms:
            self.state.set_rhythm_paused(parts[1], parts[0] == "pause")
            return (f"Rhythm {parts[1]} paused; an in-flight run finishes, and nothing new is "
                    f"admitted until /rhythm resume {parts[1]}." if parts[0] == "pause"
                    else f"Rhythm {parts[1]} resumed.")
        if len(parts) == 2 and parts[0] == "run" and parts[1] in self.config.rhythms:
            if self.state.rhythm_paused(parts[1]):
                return f"Rhythm {parts[1]} is paused; /rhythm resume {parts[1]} first."
            rhythm = self.config.rhythms[parts[1]]
            if rhythm.mode == "conversation":
                return self.procedures.continue_world_rhythm(parts[1])
            repository, candidate, base, activity = self.procedures.observe(rhythm, name=parts[1])
            task = self.procedures.request(rhythm.procedure, repository, candidate, base,
                                          event=f"rhythm:{parts[1]}:manual:{uuid.uuid4().hex}",
                                          owner=rhythm.owner, activity=activity,
                                          workdir=rhythm.workdir)
            return f"Queued {task}"
        return ("Usage: /rhythm list | run <name> | pause <name> | resume <name>. "
                "Edit schedules in controller configuration.")

    def _git(self, arg: str | None) -> str:
        parts = (arg or "").split()
        usage = "Usage: /git reconcile <repo> | target <name> | retarget <task_id> <repo>"
        if len(parts) < 2:
            return usage
        verb, name, *rest = parts
        if verb == "target" and not rest:
            # An operator asking for a target owes them a fresh observation, not
            # whatever the loop last saw.
            return self.targets.advance(name, force=True) if name in self.config.targets else f"Unknown target {name!r}."
        if verb == "retarget" and len(rest) == 1:
            if rest[0] not in self.config.task_repositories:
                return f"Unknown repository {rest[0]!r}."
            try:
                task = self.state.tasks.retarget(self.state.tasks.resolve(name), rest[0])
            except (LookupError, RuntimeError, ValueError) as error:
                return f"⚠️ {error}"
            return f"🔀 Retargeted {task.task_id} to {task.repository}."
        if name not in self.config.repositories:
            return f"Unknown repository {name!r}."
        if verb == "reconcile" and not rest:
            return self._reconcile_repository(name)
        return usage

    def _reconcile_repository(self, name: str) -> str:
        checkpoint = self.checkpoints.get(name)
        takes_tasks = name in self.config.task_repositories
        if checkpoint is None and not takes_tasks:
            return f"{name}: nothing owed."
        results = []
        published = None
        unconfirmed = None
        task_results = []
        # Manual publication runs beside the pass and shares its repository lease.
        try:
            with repository_lease(self.state, name):
                if checkpoint is not None:
                    try:
                        published = checkpoint.converge(confirm_push=True)
                    except Busy:
                        results.append(f"⏳ {name}: conversation exchange is busy.")
                    except GitPushUnconfirmed as error:
                        unconfirmed = error
                    except (Held, *OPERATIONAL) as error:
                        results.append(f"{name}: conversation exchange deferred. {deferral_cause(error)}")
                if takes_tasks:
                    try:
                        self.reconciler.publish_repository(name)
                    except Busy:
                        task_results.append("Task store lease is busy.")
                    except TASK_PUBLICATION_ERRORS as error:
                        task_results.append(f"Publication check failed. {deferral_cause(error)}")
                    outcome = self.reconciler.last_outcome.get(name, "nothing owed")
                    if outcome != "nothing owed":
                        task_results.append(outcome)
                    if unconfirmed is not None:
                        # The task path may already have observed the conversation commit.
                        try:
                            if self.transports[name].published_contains(unconfirmed.candidate):
                                published = unconfirmed.candidate
                        except GitTransportError:
                            pass  # An unreadable mirror leaves the outcome unknown.
                if published:
                    results.append(f"🧾 {name} conversations: published {published}.")
                elif unconfirmed is not None:
                    results.append(f"{name} conversations: {unconfirmed}.")
                if task_results:
                    results.append(f"{name} tasks: {' '.join(task_results)}")
        except Busy:
            operations = []
            if checkpoint is not None:
                operations.append("conversation exchange")
            if takes_tasks:
                operations.append("task publication")
            return (f"⏳ {name}: {' and '.join(operations)} blocked because the repository lease is busy. "
                    f"Retry /git reconcile {name}.")
        return "\n".join(results) or f"{name}: nothing owed."

    def _adapter(
        self,
        adapter: TelegramAdapterCommandConfig,
        name: str,
        arg: str | None,
        chat_id: int,
        topic_id: int,
        user_id: int,
    ) -> str:
        telegram = self.config.telegram
        assert telegram is not None
        topic_name = next(
            (key for key, value in telegram.topics.items() if value == topic_id),
            "steward" if topic_id <= 1 else f"topic_{topic_id}",
        )
        if adapter.allowed_topics and topic_name not in adapter.allowed_topics:
            return f"/{name} is not allowed in this topic."
        argv = [*adapter.command.argv, *((arg,) if arg is not None else ())]
        context = {
            "STEWARD_TELEGRAM_COMMAND": name,
            "STEWARD_TELEGRAM_CHAT_ID": str(chat_id),
            "STEWARD_TELEGRAM_TOPIC_ID": str(topic_id),
            "STEWARD_TELEGRAM_USER_ID": str(user_id),
        }
        try:
            if adapter.authority == "controller":
                refusal = _controller_executable_refusal(Path(argv[0]))
                if refusal:
                    return f"⚠️ /{name} refused: {refusal}"
                # Only the operator's authenticated command reaches here, so
                # this is the one path that acts with the controller's own
                # identity. It inherits nothing the controller holds.
                result = subprocess.run(
                    argv,
                    cwd=adapter.command.cwd,
                    timeout=adapter.command.timeout_seconds,
                    env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", **context},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            else:
                result = self.broker.run(
                    argv,
                    cwd=adapter.command.cwd,
                    timeout=adapter.command.timeout_seconds,
                    extra_env=context,
                )
        except (OSError, subprocess.TimeoutExpired) as error:
            return f"⚠️ /{name} did not start cleanly: {error}"
        output = result.stdout.strip()
        if result.returncode:
            return f"⚠️ /{name}: " + (result.stderr.strip() or output or "adapter failed")[-1000:]
        return output[-4000:] if output else f"✅ /{name} accepted."


class StewardDaemon:
    """Own one kernel lease and all runtime services beneath it."""

    def __init__(
        self,
        config: StewardConfig,
        config_path: str | Path,
        *,
        broker: UntrustedExecutionBroker | None = None,
        adapters: Mapping[ProviderFamily, CognitionAdapter] | None = None,
    ) -> None:
        self.config = config
        self.config_path = Path(config_path).resolve()
        self.broker = broker or UntrustedExecutionBroker.for_steward(
            config, self.config_path
        )
        self.adapters = adapters
        # Set when a turn waited on the storage reserve: checkouts are reclaimed now.
        self._storage_short = threading.Event()
        self._stop = threading.Event()
        self._world_events = None
        self._inbox: InboxDrain | None = None
        self._telegram: TelegramService | None = None
        self._result_dispatch: Dispatch | None = None
        # What an owner with no input of its own is attempted on.
        self._boot = hashlib.sha256(
            (release_sha() + config.model_dump_json()).encode()).hexdigest()[:16]
        self._kernel: StewardKernel | None = None
        self._health: HealthServer | None = None
        self._rhythm_health: dict = {}

    def request_stop(self) -> None:
        """Ask the owned loop to finish its pass and drain, without waiting.

        Safe from a signal handler, which is the caller that matters: the
        drain itself happens in `_run_owned`'s `finally`, on the thread that
        owns the lease, rather than underneath whatever the handler
        interrupted.
        """
        self._stop.set()

    def run_forever(self, poll_seconds: float | None = None) -> None:
        """Validate authority, initialize state under the lease, then serve."""
        self._require_boundary()
        with self._daemon_lease():
            self._run_owned(poll_seconds or self.config.controller.poll_seconds)

    def _daemon_lease(self) -> Lease:
        """Create the process lock only after startup authority was validated."""
        state_path = Path(self.config.provider.state_db).resolve()
        return Lease(
            state_path.parent,
            timeout_seconds=0,
            lock_name=f".{state_path.name}.kernel.lock",
        )

    def _run_owned(self, poll: float) -> None:
        """§6's `main()`: one loop, one pass, and no supervisor beneath it."""
        try:
            step = self._start_owned()
            while not self._stop.is_set():
                step()
                self._stop.wait(poll)
        finally:
            self.stop()

    def _start_owned(self) -> Callable[[], None]:
        state = StateDatabase(Path(self.config.provider.state_db).resolve())
        # A drain takes in-flight children with it: once stopping, a failure records nothing.
        state.attempts.stopping = self._stop
        state.tasks.remote = self.config.tasks.remote_url
        state.tasks.default_provider = self.config.provider.default_family
        state.tasks.default_profile = self.config.provider.default_profile
        alert = state.attempts.report
        # A repository without a remote has nothing to publish to: it takes
        # no tasks and has no transport, but conversations may still write it.
        transports = {
            name: controller_transport(self.config, name)
            for name, repository in self.config.repositories.items()
            if repository.remote_url is not None
        }
        state.tasks.repositories = self.config.task_repositories
        conversation = self.config.conversations.repository if self.config.conversations else None
        for name, transport in transports.items():
            if name in self.config.conversation_repositories:
                # Accepted turns move this checkout under its conversation
                # lease, and wait there to be published: a reader must not
                # move it too, nor call that wait drift.
                transport.moves_checkout = False
            else:
                transport.on_unpublished = lambda text, name=name: alert(
                    f"default-branch-drift:{name}", text)
        adapters = self.adapters if self.adapters is not None else build_runtimes(self.config.provider, self.broker)

        def misconfigured(provider: str, cause: str, reason: str) -> None:
            # Once a day per cause: a fallback provider keeps the work going,
            # so nothing else would tell the operator this one never runs.
            alert(f"provider-configuration:{provider}:{cause}",
                  f"⚠️ {provider} is declining runs until its configuration changes; "
                  f"another configured provider takes them meanwhile. {reason}")

        cognition = Cognition(
            adapters,
            self.config.provider.models,
            writable_roots=self.broker.writable_roots,
            on_misconfigured=misconfigured,
            on_storage_deferred=lambda reason: (self._storage_short.set(), alert(
                "storage", "⚠️ Disk below the native storage reserve: new turns are waiting, "
                f"none are lost. {reason}")),
        )
        def resolve(repository: str, turn: ResolverTurn) -> None:
            name = self.config.repositories[repository].reconcile
            procedure = self.config.procedures.get(name) if name else None
            prompt = build_conflict_prompt(turn.conflicted_files, turn.base_ref,
                turn.branch, turn.stop_index, max_stops=20)
            if procedure:
                prompt += "\n\n" + Path(procedure.instructions).read_text()
            cognition.run(CognitionRequest(
                execution_id=f"world-reconcile:{turn.branch}:{uuid.uuid4().hex}",
                profile=self.config.provider.default_profile,
                prompt=prompt, cwd=turn.worktree,
                **(procedure.limits(self.config.provider.timeout_seconds) if procedure
                   else dict(timeout_seconds=self.config.provider.timeout_seconds)),
                **(procedure.routing(self.config.provider.family_order) if procedure
                   else dict(provider_order=self.config.provider.family_order)),
                sandbox_mode="workspace-write", native_memory=False))

        checkpoints = {
            name: self._repository_checkpoint(state, name, lambda turn, name=name: resolve(name, turn),
                                              transports.get(name))
            for name in sorted(self.config.conversation_repositories)}
        checkpoint = checkpoints.get(conversation)
        # Every origin admits through the accepted task Git store.
        worktrees_root = Path(self.config.provider.workdir) / "worktrees"
        transports = {name: transport for name, transport in transports.items()
                      if name in state.tasks.repositories}
        state.tasks.transports = transports

        def telegram_admin(scope, request):
            if self._telegram is None:
                raise ValueError("Telegram is not available")
            return self._telegram.admin(scope, request)

        def task_link(task) -> str | None:
            telegram = self.config.telegram
            if telegram is None:
                return None
            return (app_link(telegram.task_app_url, task.task_id.short)
                    or discussion_link(task.definition.owner, telegram.chat_id))

        # One reader for every run: the stores are the controller's, so a run
        # reaches titles and published destinations only by asking.
        references = References(world=checkpoint.transport if checkpoint else None,
                                repositories=transports, task_link=task_link)
        conversations = ConversationService(
            state,
            cognition,
            provider_order=self.config.provider.family_order,
            profile=self.config.provider.default_profile,
            workspace=checkpoint or Path(self.config.provider.workdir).resolve(),
            workspaces={owner: checkpoints[self.config.conversation_repository(owner)] for owner in (
                *(self.config.conversations.bindings if self.config.conversations else ()),
                *(f"rhythm:{name}" for name, rhythm in self.config.rhythms.items()
                  if rhythm.mode == "conversation"))},
            telegram_admin=telegram_admin,
            references=references,
            timeout_seconds=self.config.provider.timeout_seconds,
            tool_servers=self.config.tool_servers_for(kind="conversations"),

            desk_provider=self.config.desk.provider if self.config.desk else None,
            desk_profile=self.config.desk.profile if self.config.desk else None,
            telegram_actions=(
                self.config.telegram.agent_actions
                if self.config.telegram is not None
                else ()
            ),
            delivery_roots=(
                self.config.telegram.delivery_roots
                if self.config.telegram is not None
                else ()
            ),
        )

        procedures = Procedures(self.config, state, transports,
                                world=checkpoint.world if checkpoint else None,
                                worlds={name: item.world for name, item in checkpoints.items()})
        targets = Targets(self.config, state, transports, procedures)
        self._procedures, self._targets = procedures, targets
        reconciler = RepositoryReconciler(
            state=state,
            repositories={name: self.config.repositories[name] for name in transports},
            transports=transports,
            worktrees_root=worktrees_root,
            broker=self.broker,
            procedures=procedures,
        )
        for name, item in checkpoints.items():
            policy = self.config.repositories[name]
            if name in transports and (policy.gates or policy.requires):
                # Turns meet the same gates and reviews as the repository's tasks.
                item.validate_revision = lambda candidate, base, name=name: reconciler.validate_revision(
                    name, candidate, base)
                item.publish_revision = partial(reconciler.publish_revision, name)
        tasks = TaskRunner(
            state=state,
            repositories={name: self.config.repositories[name] for name in transports},
            transports=transports,
            worktrees_root=worktrees_root,
            broker=self.broker,
            cognition=cognition,
            # A mid-task switch makes the selected provider primary but keeps
            # every other configured adapter eligible in declared order.
            provider_fallbacks=self.config.provider.family_order,
            timeout_seconds=self.config.provider.timeout_seconds,
            actor_name=self.config.identity.name,
            telegram_admin=telegram_admin,
            references=references,
            tool_servers=lambda procedure: self.config.tool_servers_for(
                procedure=procedure, kind="tasks"),
            driving_rhythms=frozenset(name for name, rhythm in self.config.rhythms.items() if rhythm.drive_tasks),
        )
        incidents = IncidentProbeLoop(
            state,
            self.config,
            self.broker,

            notify=self._notify,
        )

        commands = KernelCommands(
            self.config,
            state,
            conversations,
            reconciler,
            transports,
            self.broker,
            checkpoints=checkpoints, procedures=procedures, targets=targets,
        )
        desk = self._desk(conversations)

        kernel = StewardKernel(
            state,
            reconciler,
            tasks,
            dispatch=Dispatch(self.config.controller.workers, state.attempts, self._boot),
        )
        self._kernel = kernel

        # The boundary was validated in `run_forever`, before the lease and
        # before any of this was constructed. Nothing between there and here
        # touches OS identity, and `broker.status()` reads only that, so asking
        # twice asks the same question of the same object.
        state.interrupt_abandoned_turns()
        if frozen := state.freeze_result_replies():
            log.info("froze the reply of %d result receipts retained by an earlier release", frozen)
        desk_events = EventLog(self.config.desk.events_file) if self.config.desk else None
        if desk is not None and desk_events is not None:
            recovered = desk.inbox.recover()
            if recovered:
                desk_events.append(
                    "status", f"desk online; {recovered} claim(s) requeued"
                )
        if self.config.controller.health_bind:
            self._health = HealthServer(
                self.config.controller.health_bind, self._board(state),
                rhythms=lambda: self._rhythm_health,
                observation_max_age=max(60, self.config.controller.poll_seconds * 3),
            )
            self._health.start()
        # Each provider is given up to half a minute to list what it holds.
        # Health is bound first and nothing waits for the answer.
        threading.Thread(
            target=report_withheld_equipment, name="withheld-equipment", daemon=True,
            args=(adapters, frozenset(self.config.tool_servers), misconfigured),
        ).start()
        # Capture existing scratch before ingress can create an integration.
        # Removal and Git maintenance run with ordinary workers after health binds.
        abandoned = {name: item.integration_scratch() for name, item in checkpoints.items()}
        step = self._pass(state, conversations, kernel, incidents, desk_events, checkpoint,
                          checkpoints=checkpoints,
                          abandoned=abandoned)
        self._start_telegram(state, conversations, commands, checkpoint.transport if checkpoint else None)
        sources = [source for source in (
            self._telegram.source if self._telegram is not None else None, desk,
        ) if source is not None]
        if sources:
            self._inbox = InboxDrain(sources, state.attempts)
            self._inbox.start()
        return step

    def _board(self, state: StateDatabase) -> TaskWeb | None:
        """The read-only task board, when there is a bot to sign its readers in.

        No configuration of its own. The listener is the health bind, and the
        token and allowlist are the Telegram ones — a board nobody can be
        authenticated against would be a surface with no operator.
        """
        telegram = self.config.telegram
        if telegram is None:
            return None
        return TaskWeb(
            TaskBoard(state, telegram.chat_id),
            token_path=telegram.token_path,
            allowed_users=telegram.allowed_users,
        )

    def _start_telegram(
        self,
        state: StateDatabase,
        conversations: ConversationService,
        commands: KernelCommands,
        world: ControllerGitTransport | None = None,
    ) -> None:
        """Attach the Telegram ingress, if one is configured, to the shared kernel."""
        telegram = self.config.telegram
        if telegram is None:
            return

        def telegram_turn(
            event: str,
            _chat: int,
            topic: int,
            user: int,
            text: str,
            images: tuple[Path, ...],
            *,
            ongoing_only: bool = False,
        ) -> str:
            return conversations.run_turn(
                transport="telegram",
                transport_key=str(topic),
                source_event_key=event,
                operator_id=str(user),
                text=text,
                images=images,
                ongoing_only=ongoing_only,
            ).transport_reply

        service = TelegramService(
            telegram,
            telegram_turn,
            state_db=state,
            execution_broker=self.broker,
            command_handler=commands,
            ongoing_topics=conversations.native_telegram_topics,
            native_turn_handler=lambda *args: telegram_turn(*args, ongoing_only=True),
            world_transport=world,
        )
        self._telegram = service
        try:
            service.start()
        except TelegramReceiptsUnadopted as error:
            # Everything else keeps running; results for Telegram stay pending.
            log.critical("Telegram ingress NOT started: %s", error, exc_info=True)
            self._telegram = None
            service.api.close()

    def _pass(
        self,
        state: StateDatabase,
        conversations: ConversationService,
        kernel: StewardKernel,
        incidents: IncidentProbeLoop,
        desk_events: EventLog | None,
        checkpoint: WorldTurnCheckpoint | None = None,
        *, abandoned: Mapping[str, tuple[Path, ...]] | None = None,
        checkpoints: Mapping[str, WorldTurnCheckpoint] | None = None,
    ) -> Callable[[], None]:
        """Build the one pass over every owner this daemon is responsible for.

        The pass enumerates and hands each owner to the shared `Dispatch`; it
        never waits for one. `controller.workers` bounds background cognition;
        a separate single transport worker delivers retained results. The shared
        executor's queue is who goes next for cognition, and a
        live conversation is not here at all — the inbox drain answers it, so
        a full budget never keeps the operator waiting.

        Each lane below is a derivation of who is owed work right now, and an
        absent subsystem derives nothing rather than being asked about. The
        pass never tests for one: it concatenates the lanes and submits what
        comes out. Pause is likewise a filter inside the lanes it applies to —
        `/pause` stops the steward taking on work, and says so, so delivering
        an answer the operator is already waiting for is not filtered.

        Publication and target convergence have independent owners. Work is derived when asked,
        so a pass that skips something picks it up on the next one.

        `checkpoints` are every conversation repository's, by name; a lone
        `checkpoint` stands for itself.
        """
        if checkpoints is None:
            checkpoints = {checkpoint.name: checkpoint} if checkpoint is not None else {}
        abandoned = dict(abandoned or {})
        dispatch = kernel.dispatch
        paused = state.paused
        if self._result_dispatch is None:
            self._result_dispatch = Dispatch(1, state.attempts, self._boot)

        def deliver_result(owner: ConversationId) -> None:
            """Report one finished task back to the transport that admitted it."""
            sending: list[str] = []

            def send(text: str, source_key: str) -> None:
                sending.append(source_key)
                if owner.kind == "desk" and desk_events is not None:
                    desk_events.append("reply", text, source_key)
                else:
                    assert self._telegram is not None  # `route_error` named anything else
                    self._telegram.send_result(
                        self._telegram.config.chat_id, int(owner.reference), text, source_key,
                    )
            try:
                conversations.deliver_task_result(owner, send=send)
            except TelegramContentRejected as error:
                # Telegram answers this reply the same way every time (a deleted
                # topic, say). Settle the receipt that was refused: left pending,
                # it would keep every later result for this owner behind it.
                receipt = state.result_receipt(sending[-1]) if sending else {}
                if receipt:
                    receipt.update(done=True, rejected=str(error), rejected_at=time.time())
                    state.save_result_receipt(receipt)
                state.attempts.report(f"deliver:{owner}", f"⚠️ Telegram refused a result for {owner}, "
                                      f"so it is settled and not sent again: {error}")

        def undeliverable(owner: ConversationId, error: str) -> tuple[Outcome, str]:
            # Freeze the selected outcome before its route's diagnostic.
            state.retain_pending_result(owner)
            return "refused", error

        def probes() -> Iterator[Owner]:
            if paused():
                return
            for name in self.config.pipelines:
                yield Attempt(f"probe:{name}"), lambda name=name: incidents.observe(name)

        def rhythm() -> Iterator[Owner]:
            now = time.time()
            observations = (self._procedures.world_rhythm_observations(now=now)
                            if self.config.rhythms else {})
            stalled = self._procedures.stalled_world_rhythms(observations) if observations else []
            self._rhythm_health = dict(
                observed_at=now, paused=paused(), rhythms=observations, stalled=stalled,
                workers=self.config.controller.workers,
                dispatch=dispatch.observation() if hasattr(dispatch, "observation") else None)
            if paused() or not self.config.rhythms:
                return
            # A pause explains a quiet rhythm; an unpaused stall means admission broke.
            for name in stalled:
                state.attempts.report(
                    f"rhythm-stalled:{name}",
                    f"⚠️ World rhythm `{name}` has produced no turn in "
                    f"{int(observations[name]['evidence_age_seconds'] // 60)} minutes despite an "
                    f"unconditional {self.config.rhythms[name].schedule}s schedule. Admission may be "
                    f"silently broken; check `/rhythm list` and the controller log.")
            yield Attempt("rhythms"), self._procedures.advance_rhythms
            # One world writer; choose fresh due work when its queued slot runs.
            if (any(value['eligible'] or (value.get('superseding') and not state.rhythm_paused(name))
                    for name, value in observations.items())
                    or self._procedures.held_continuation_due(observations, now=now)):
                yield (Attempt("rhythm:world", model=True),
                       lambda: self._procedures.advance_world_rhythm(conversations))

        def targets() -> Iterator[Owner]:
            for name in self.config.targets:
                if self._targets.due(name):
                    yield Attempt(f"target:{name}"), lambda name=name: log.info(self._targets.advance(name))

        def route_error(owner: ConversationId) -> str | None:
            if owner.kind == "telegram":
                telegram = self.config.telegram
                if telegram is None:
                    return "Telegram transport unavailable"
                # Named topics select controller destinations; they are not an
                # ingress allowlist. Retain the route of an admitted conversation.
                if owner.reference not in {str(topic) for topic in telegram.topics.values()}:
                    try:
                        state.get_conversation(owner)
                    except LookupError:
                        return "route is not a configured Telegram topic"
                if self._telegram is None:
                    return "Telegram transport unavailable"
            elif owner.kind != "desk" or desk_events is None:
                return f"result transport unavailable for {owner}"
            return None

        reminded = [None]

        def result_owners() -> Iterator[Owner]:
            # A stuck task is named again at most daily; reading every task
            # to decide that is worth doing once an hour, not every pass.
            hour = int(time.time() // 3600)
            if reminded[0] != hour:
                reminded[0] = hour
                try:
                    state.remind_open_tasks()
                except (GitTransportError, OSError, ValueError) as error:
                    log.warning("open task reminder deferred: %s", error)
            # External target transitions have no task owner. Assign a real
            # configured operator route; never invent a topic or a task.
            for receipt in state.pending_result_receipts():
                if receipt.get("owner"):
                    continue
                telegram = self.config.telegram
                topic = (telegram.topics.get("incidents", telegram.topics.get("operator"))
                         if telegram else None)
                route = (("telegram", str(topic)) if topic is not None else
                         ("desk", "operator") if desk_events is not None else None)
                if route is None:
                    continue  # Nowhere to say so either; it waits for a route.
                owner = state.get_or_create_conversation(
                    *route, provider=state.tasks.default_provider,
                    profile=state.tasks.default_profile,
                ).conversation_id
                receipt["owner"] = str(owner)
                state.save_result_receipt(receipt)
            for owner in state.pending_task_result_conversations():
                # The route is this attempt's input: a result held for want of
                # one is delivered on the pass that finds it usable again.
                error = route_error(owner)
                yield (Attempt(f"deliver:{owner}", error or "routable"),
                       (lambda owner=owner, error=error: undeliverable(owner, error)) if error
                       else attempted(lambda owner=owner: deliver_result(owner)))

        def results() -> Iterator[Owner]:
            try:
                yield from result_owners()
            except (OSError, GitTransportError, Busy, subprocess.CalledProcessError) as error:
                log.warning("result discovery deferred: %s", error)

        # Each conversation repository with a remote exchanges with it as its
        # own owner; every other repository is followed by a reader.
        exchanges = {name: ExchangeDue(fallback=WORLD_EXCHANGE_SECONDS)
                     for name, item in checkpoints.items() if item.transport is not None}
        readers = {}
        events_url = os.environ.get("STEWARD_WORLD_EVENTS_URL")
        if events_url:
            sources = {}
            upstream_sources = {}
            for name, transport in state.tasks.transports.items():
                identities = []
                if transport.upstream is not None:
                    identity = (github_repository(transport.upstream.remote_url),
                                "refs/heads/" + transport.upstream.branch)
                    identities.append(identity)
                    upstream_sources.setdefault(identity, []).append(transport.upstream_exchange)
                if name in checkpoints:
                    continue  # Its own exchange below reads a conversation repository.
                due = ExchangeDue()
                readers[name] = (transport, due)
                identities.append((github_repository(transport.remote_url), "refs/heads/" + transport.branch))
                for identity in identities:
                    sources.setdefault(identity, []).append(due)
            own = {}
            for name in exchanges:
                transport = checkpoints[name].transport
                own.setdefault((github_repository(transport.remote_url), "refs/heads/" + transport.branch),
                               []).append(exchanges[name])

            def notice(notices):
                for source in notices:
                    identity = (source["repository"].lower(), source["ref"])
                    for exchange in own.get(identity, ()):
                        exchange.fallback = 3600
                        exchange.notify()
                    for due in upstream_sources.get(identity, ()):
                        due.fallback = 3600
                        due.notify()
                    for due in sources.get(identity, ()):
                        due.notify()

            self._world_events = Subscription(
                events_url, os.environ.get("STEWARD_WORLD_EVENTS_TOKEN", ""), notice,
            ).start()

        def converge_world(checkpoint, exchange) -> None:
            exchange.begin()
            try:
                published = checkpoint.converge()
            except (Held, WorldPathsUncommitted, WorldContentConflict):
                # The fetch answered; only the integration or push is held.
                # Continue observing both sides on notices and the fallback.
                exchange.finish(checkpoint.world.input_cursor(), True)
                return
            except BaseException:
                exchange.finish(None, False)
                raise
            observed = checkpoint.transport.observed_tip()
            exchange.finish(published or (observed[0] if observed else None), bool(published or observed))
            if published:
                log.info("%s published %s", checkpoint.name, published)

        def converge_repository(checkpoint, exchange) -> None:
            # A conversation repository that also takes tasks has one driver
            # at a time, like any other repository.
            lease = repository_lease(state, checkpoint.name)
            try:
                lease.acquire()
            except Busy:
                return  # Its driver is publishing; the exchange stays due.
            try:
                converge_world(checkpoint, exchange)
            finally:
                lease.release()

        def world_remote() -> Iterator[Owner]:
            # Publication, like repository publication, continues while paused.
            for name, exchange in exchanges.items():
                checkpoint = checkpoints[name]
                head = checkpoint.world.input_cursor()
                if exchange.due(head):
                    yield (Attempt(f"{name}:remote", head),
                           attempted(lambda c=checkpoint, e=exchange: converge_repository(c, e)))

        def refresh_reader(name, transport, due):
            due.begin()
            try:
                with repository_lease(state, name):
                    transport.sync_remote_to_agent(self.config.repositories[name].path, self.broker)
            except BaseException:
                due.finish(None, False)
                raise
            due.finish(None, True)

        def repository_notices() -> Iterator[Owner]:
            for name, (transport, due) in readers.items():
                # Only a scoped notice confirms that this reader is subscribed.
                if (due.pending.is_set() or due.deadline) and due.due(None):
                    yield (Attempt(f"repository-reader:{name}"),
                           attempted(lambda n=name, t=transport, d=due: refresh_reader(n, t, d)))

        lanes = (lambda: self._recover_turns(state, conversations),
                 kernel.owners, probes, rhythm, targets, world_remote, repository_notices)

        next_retention = 0.0
        reports_restored = False

        reclaiming = threading.Lock()

        def reclaim_sessions() -> None:
            # The hourly pass and a storage-short reclaim never retire the
            # same checkout at once; the second waits and then finds less to do.
            with reclaiming:
                for checkpoint in checkpoints.values():
                    prune_world_sessions(checkpoint, self.config.controller.world_session_idle_seconds)

        def reclaim_for_storage() -> None:
            """Reclaim because a turn is waiting on the reserve; nothing recorded can stand in its way."""
            try:
                reclaim_sessions()
            except OPERATIONAL as error:
                log.warning("storage reclaim deferred: %s", deferral_cause(error))

        def retain_workspaces() -> tuple[Outcome, str] | None:
            """Run every retention step, each on its own; say what failed, never stop early.

            Reclaiming checkouts is what keeps the disk, so it runs first. A
            step that fails is retried with the next hourly pass and reported
            once (the attempt backs off to the hour), never by stopping the
            steps after it: one stuck scratch directory must not keep Git
            maintenance or native-home retirement from running for days.
            """
            nonlocal abandoned
            failed = []

            def scratch() -> None:
                nonlocal abandoned
                remaining = {}
                for name, checkpoint in checkpoints.items():
                    try:
                        checkpoint.cleanup_integrations(abandoned.get(name, ()))
                    except Busy:
                        # A turn materialising its checkout holds the world lease
                        # for minutes. The scratch is as abandoned next hour.
                        remaining[name] = abandoned.get(name, ())
                abandoned = remaining

            steps = (
                ("reclaim checkouts", reclaim_sessions),
                ("integration scratch", scratch),
                ("task worktrees", kernel.tasks.reconcile_worktrees),
                ("finished tasks", lambda: prune_tasks(kernel.tasks)),
                ("native homes", lambda: retire_native_homes(
                    state, self.broker, self.config.provider.native_homes,
                    [checkpoint.world.root for checkpoint in checkpoints.values()],
                    {name: repository.path for name, repository in self.config.repositories.items()},
                )),
                ("Git maintenance", lambda: maintain_git(
                    self.broker,
                    [repository.path for repository in self.config.repositories.values()],
                    [state.tasks.path, *(controller_git_dir(state.path, name)
                      for name, repo in self.config.repositories.items() if repo.remote_url is not None)],
                    [(item.world.root, item.lease) for item in checkpoints.values()],
                )),
            )
            if self.config.execution.user is not None:
                # Only a separate execution identity's cache is the steward's
                # to bound; without one, `uv cache dir` is the operator's own.
                steps += (("uv cache", lambda: cap_uv_cache(
                    self.broker, self.config.controller.uv_cache_limit_bytes)),)
            for name, work in steps:
                try:
                    work()
                except (*OPERATIONAL, sqlite3.Error) as error:
                    log.warning("retention step %s deferred: %s", name, deferral_cause(error))
                    failed.append(f"{name}: {deferral_cause(error)}")
            if failed:
                # Unanswered rather than refused: the environment (a lock, the
                # disk) is what failed, and the next hour may differ.
                return "unreachable", "; ".join(failed)
            return None

        def step() -> None:
            nonlocal next_retention, reports_restored
            if not reports_restored:
                state.attempts.flush_reports()
                reports_restored = True
            # A step that failed returns as unanswered: retried hourly, said
            # once, never held for the day a refusal would stand. The hour
            # starts when a pass is accepted, so a pass the ledger still backs
            # off is asked for again on the next poll, not an hour later.
            if time.monotonic() >= next_retention and dispatch.submit(
                    Attempt("workspace-retention"), retain_workspaces):
                next_retention = time.monotonic() + 3600
            elif self._storage_short.is_set():
                self._storage_short.clear()
                # Its own owner, on an input never seen before: no hold applies.
                dispatch.submit(Attempt("storage-reclaim", f"{time.time():.6f}"), reclaim_for_storage)
            # A branch the remote refuses is held by `sync` itself; what is
            # left to fail here is the store or its remote as a whole.
            dispatch.submit(Attempt("task-intake"), attempted(state.tasks.sync, (*OPERATIONAL, ValueError)))
            dispatch.reap()
            self._result_dispatch.reap()
            for attempt, work in results():
                self._result_dispatch.submit(attempt, work)
            kernel.tasks.flush_inputs()
            for attempt, work in chain.from_iterable(lane() for lane in lanes):
                dispatch.submit(attempt, work)

        return step

    def _repository_checkpoint(
        self, state: StateDatabase, name: str, resolve: ResolveTurn,
        transport: ControllerGitTransport | None,
    ) -> WorldTurnCheckpoint:
        """One object owns a conversation repository, its lease, and its acceptance boundary."""
        repository = self.config.repositories[name]
        lock = repository.lock_path(name, state.path)
        return WorldTurnCheckpoint(
            GitWorld(repository.path, execution_broker=self.broker),
            Lease(lock.parent, lock_name=lock.name, require_existing=repository.lock_dir is not None),
            self.config.session_workdir(name),
            execution_broker=self.broker,
            state=state,
            resolve_turn=resolve,
            transport=transport,
            name=name,
        )

    @staticmethod
    def _recover_turns(state: StateDatabase, conversations: ConversationService) -> Iterator[Owner]:
        """Finish every turn no execution owns: accept it, capture it, or end it.

        Retained output is replayed as ordinary work, and its candidate guards
        its own resolver. A claimed turn with no output has nothing to replay
        and no one to produce it, so it is interrupted and said.
        """
        def accept(event_id):
            try:
                conversations.accept_prepared(event_id)
            except OPERATIONAL:
                # A failure recorded by apply has its own input, including
                # blocking edits. An outer hold on the release would hide a
                # change to that input. Failures before application belong to
                # the recovery worker itself.
                if state.attempts.last(f"apply:{event_id}") is None:
                    raise
        def end(event_id):
            # The pass read its rows before asking who executes them, and a
            # turn can end by itself in between. Only the row as it stands
            # now says whether there is anything to end or to report.
            row = conversations.unowned_claim(event_id)
            if row is None:
                return
            # Said before it is done: a report that cannot be written leaves
            # the turn for the next pass, so its ending is never unsaid.
            owner = ConversationId(row["conversation_id"])
            state.attempts.report(
                str(owner),
                f"⚠️ {owner}: {row['turn_id']}, started {row['started_at'][:16]}Z, was still "
                "running with nothing executing it and no reply retained. It is ended as "
                "interrupted. "
                + (f"While this interval is current, /rhythm run {owner.reference} continues it. "
                   "Once the next interval is due, it replaces this work with a fresh checkout."
                   if owner.kind == "rhythm" else
                   "Its checkout keeps whatever it wrote for this owner's next turn."),
                row["turn_id"])
            conversations.end_unowned_turn(row["turn_id"])
        # A turn this process is still executing finishes itself. Recovery
        # beside it would only contend for its own lease and record that as
        # an attempt nobody answered, under an owner no later pass settles.
        for row in state.pending_turns():
            event_id = row["turn_id"]
            if not conversations.executing(event_id):
                yield Attempt(f"recover:{event_id}"), attempted(lambda key=event_id: accept(key))
        for row in state.claimed_turns():
            if conversations.executing(row["turn_id"]):
                continue
            if row["output"] is not None:
                owner = ConversationId(row["conversation_id"])
                yield (Attempt(f"capture:{row['turn_id']}"),
                       attempted(lambda owner=owner: conversations.recover_completion(owner)))
            elif row["state"] == "running":
                yield (Attempt(f"interrupt:{row['turn_id']}"),
                       attempted(lambda key=row["turn_id"]: end(key)))

    def _desk(self, conversations: ConversationService) -> Source | None:
        """The filesystem desk: clients queue messages in its inbox and read replies from its log."""
        desk = self.config.desk
        if desk is None:
            return None
        events = EventLog(desk.events_file)

        def answer(message: InboundMessage) -> None:
            if events.has_reply(message.msg_id):
                return
            if message.profile is not None and desk.profile is None:
                conversation = conversations.conversation_for("desk", str(message.topic_id))
                if conversation.profile != message.profile:
                    conversations.set_profile(
                        conversation.conversation_id, cast(ProviderProfile, message.profile)
                    )
            reply = conversations.run_turn(
                transport="desk",
                transport_key=str(message.topic_id),
                source_event_key=message.msg_id,
                operator_id="desk",
                text=(f"{message.context}\n\n{message.text}" if message.context
                      else message.text),
                episode_input=message.text,
            ).transport_reply
            if reply:
                events.append("reply", reply, message.msg_id)

        return Source(Inbox(desk.inbox_dir), answer)

    def _require_boundary(self) -> None:
        if not self.config.requires_execution_boundary:
            return
        boundary = self.broker.status()
        if not boundary.enforced:
            raise RuntimeError(
                f"untrusted execution boundary unavailable: {boundary.reason}"
            )

    def _notify(self, text: str) -> None:
        """Deliver incident state changes without making transport part of policy."""
        self._notify_topic("incidents", text)

    def _notify_topic(self, topic: str, text: str) -> None:
        service = self._telegram
        if service is None:
            log.info("%s: %s", topic, text)
            return
        topics = service.config.topics
        topic_id = topics.get(topic, topics.get("operator", 0))
        try:
            service.send_reply(service.config.chat_id, topic_id, text)
        except Exception:
            log.exception("%s notification failed", topic)

    def stop(self) -> None:
        """Release the lease last, after every other writer has finished.

        With one pass there is nothing to co-ordinate: the pass *is* the
        writer, and it has already returned by the time this runs. Only the
        threads genuinely concurrent with it have to be waited for.
        """
        self._stop.set()
        if self._world_events is not None:
            self._world_events.close()
        if self._telegram is not None:
            self._telegram.request_stop()
        if self._inbox is not None:
            self._inbox.request_stop()
        if self._kernel is not None:
            # Task turns have no routine deadline; draining writers would wait
            # on them indefinitely unless they are asked to end first.
            self._kernel.tasks.interrupt_running()
            self._kernel.stop()
        if self._result_dispatch is not None:
            self._result_dispatch.stop()
        # Inbound answers reply through Telegram, so they finish before it closes.
        if self._inbox is not None:
            self._inbox.stop()
        if self._telegram is not None:
            self._telegram.stop()
        if self._health is not None:
            self._health.stop()


__all__ = ["KernelCommands", "StewardDaemon"]
