"""Publish accepted task outcomes; retain exploration and publication provenance."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Mapping
from pathlib import Path

from steward_harness.attempts import Attempt, Outcome, unreachable
from steward_harness.config.schema import RepositoryConfig
from steward_harness.git_transport import (
    ControllerGitTransport,
    GitTransportError,
    GitTransportInterrupted,
)
from steward_harness.landing.merger import (
    PromotionEngine,
    Tested,
    ValidationFailure,
    publish,
)
from steward_harness.runtime.contracts import RuntimeExecutionError, RuntimeUnavailable
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.state import StateDatabase, TaskId
from steward_harness.task_lock import task_lock
from steward_harness.lease import Busy
from steward_harness.task_store import Task, TaskWorkConflict
from steward_harness.world.turn_checkpoint import WorldUpdatePending

log = logging.getLogger(__name__)

TASK_PUBLICATION_ERRORS = (
    GitTransportError, RuntimeExecutionError, RuntimeUnavailable, subprocess.TimeoutExpired,
)


class RepositoryReconciler:
    """Gate and push one candidate per repository, holding its lock throughout."""

    def __init__(
        self,
        *,
        state: StateDatabase,
        repositories: Mapping[str, RepositoryConfig],
        transports: Mapping[str, ControllerGitTransport],
        worktrees_root: Path,
        broker: UntrustedExecutionBroker,
        procedures=None,
    ) -> None:
        self.last_outcome: dict[str, str] = {}
        self.procedures = procedures
        self.state = state
        self.repositories = dict(repositories)
        self.transports = dict(transports)
        self.worktrees_root = worktrees_root.resolve()
        self.broker = broker

    def validate_revision(self, name: str, candidate: str, base: str, *, retain: bool = False) -> Tested:
        """The repository's gates and required reviews, for a revision that is not a task's.

        Conversation turns are checked here before acceptance, and what their
        exchange publishes is checked again here before the push: external
        writers that share the checkout's lock never passed acceptance. A
        failure or a pending review keeps the candidate and is asked again.
        """
        repository, transport = self.repositories[name], self.transports[name]
        prepared = PromotionEngine(repository, self.worktrees_root, transport=transport,
                                   execution_broker=self.broker).test_revision(candidate, base, retain=retain)
        try:
            if isinstance(prepared, ValidationFailure):
                raise WorldUpdatePending(prepared.reason)
            if repository.requires:
                if self.procedures is None:
                    raise RuntimeError("publication procedure service is unavailable")
                if not retain:
                    # A review runs as a task over the candidate, so the store must hold it.
                    base = transport.fetch()
                    transport.import_candidate(repository.path, candidate, base, self.broker)
                evidence = self.procedures.require(repository.requires, name, candidate, base)
                if evidence is None or evidence:
                    raise WorldUpdatePending(evidence or "awaiting required procedure evidence")
        except BaseException:
            transport.drop_candidate(candidate)
            raise
        if not retain:
            transport.drop_candidate(candidate)
        return prepared

    def publish_revision(self, name: str, candidate: str, base: str, confirm_push: bool = False) -> bool:
        """Push a checked revision onto exactly `base`; True once the remote holds it."""
        transport = self.transports[name]
        try:
            tested = self.validate_revision(name, candidate, base, retain=True)
            if confirm_push:
                return transport.confirm_publication(candidate, lambda: publish(transport, tested))
            return publish(transport, tested)
        finally:
            try:
                transport.drop_candidate(candidate)
            except GitTransportError as error:
                if not confirm_push:
                    raise
                log.warning("Could not drop candidate %s for %s: %s", candidate, name, error)

    def publish_repository(self, repository_name: str) -> TaskId | None:
        """Publish this repository's oldest unpublished candidate, if any.

        The caller holds the repository lock. Returns the task that landed, or
        ``None`` when no candidate landed. The operator's report in
        ``last_outcome`` includes skipped candidates and the unattempted tail of
        the initial selection, even if publication raises.
        """
        repository = self.repositories.get(repository_name)
        transport = self.transports.get(repository_name)
        if repository is None or transport is None:
            raise LookupError(f"unmanaged repository {repository_name!r}")

        self.last_outcome[repository_name] = "nothing owed"
        tasks = [task for task in self.state.tasks.all() if task.repository == repository_name]
        if any(task.disposition == "idle" and not task.landed and not task.read_only for task in tasks):
            # Observe before deriving: finished work may have landed since the
            # last observation, including a push whose own observation was lost.
            transport.fetch()
            tasks = [task for task in self.state.tasks.all() if task.repository == repository_name]
        # The oldest task whose finished work has not landed. A withdrawal
        # arriving later is read again at the push, the decision that writes.
        publishable = [task for task in tasks if task.publishable]
        if not publishable:
            outstanding = [task for task in tasks if task.status.value != "done"]
            if outstanding:
                self.last_outcome[repository_name] = "; ".join(
                    f"{task.task_id}: {task.status.value}" + (f" ({task.reason})" if task.reason else "")
                    for task in outstanding)
            return None
        self.last_outcome[repository_name] = ""
        remaining = iter(publishable)
        busy_tasks = []
        held_tasks = []
        attempted = None
        try:
            base = transport.sync_remote_to_agent(repository.path, self.broker)
            for task in remaining:
                lock = task_lock(self.state.tasks.locks_root, task.task_id)
                try:
                    lock.acquire()
                except Busy:
                    busy_tasks.append(str(task.task_id))
                    continue
                try:
                    # A retry owes a new slice even if its old tip says idle.
                    task = self.state.tasks.get(task.task_id)
                    if not task.publishable or not task.tip:
                        continue
                    attempt = Attempt(f"publish:{task.task_id}", f"{task.tip}:{base}")
                    if not self.state.attempts.due(attempt):
                        held_tasks.append(str(task.task_id))
                        continue
                    attempted = task.task_id
                    return self._publish_task(task, repository, transport, task.tip, base, attempt)
                finally:
                    lock.release()
        except (Busy, *TASK_PUBLICATION_ERRORS):
            if attempted is not None and not self.last_outcome[repository_name]:
                self.last_outcome[repository_name] = f"Attempted task: {attempted}"
            raise
        finally:
            details = [self.last_outcome[repository_name]]
            if busy_tasks:
                details.append(f"Task lock busy for {', '.join(busy_tasks)}")
            if held_tasks:
                details.append(f"Publication held on the current input for {', '.join(held_tasks)}")
            unattempted = ", ".join(str(task.task_id) for task in remaining)
            if unattempted:
                details.append(f"Initial candidates not attempted: {unattempted}")
            self.last_outcome[repository_name] = ". ".join(filter(None, details)) or "publication deferred"
        return None

    def publish_one(self, repository_name: str) -> TaskId | tuple[Outcome, str] | None:
        """A failed publication affects only its own repository."""
        try:
            return self.publish_repository(repository_name)
        except GitTransportInterrupted as error:
            # The controller is stopping and took its own Git children with it.
            # The work stays durable in the branches and the next pass asks
            # again, exactly as for a busy world — so this is news about the
            # shutdown, not a failure of this repository.
            log.info(
                "Publication of %s stopped with the controller: %s",
                repository_name, error,
            )
            return None
        except TASK_PUBLICATION_ERRORS as error:
            log.error(
                "Could not publish repository %s: %s", repository_name, error
            )
            return ("unreachable" if unreachable(error) else "refused"), str(error)

    def _publish_task(
        self,
        task: Task,
        repository: RepositoryConfig,
        transport: ControllerGitTransport,
        head: str,
        base: str,
        attempt: Attempt,
    ) -> TaskId | None:
        """Collapse, integrate, gate and push exact retained task work.

        The landing commit names the work it lands (`Steward-Work`), so a push
        whose observation was lost is recognized as landed on the next pass
        and never reaches here again.
        """
        # A fresh machine may have only the accepted task graph.
        try:
            self.state.tasks.restore_work(task.task_id, repository, self.broker)
        except TaskWorkConflict as error:
            outcome = self.state.tasks.request_repair(task.task_id, transport,
                task.work_sha, base, ValidationFailure(str(error)))
            self.last_outcome[task.repository] = f"{task.task_id}: {outcome}"
            return None
        prepared = PromotionEngine(
            repository,
            self.worktrees_root,
            transport=transport,
            execution_broker=self.broker,
            # Transcripts only: they are evidence of the task and stay on its
            # ref. A provider's memories are knowledge the next task in this
            # repository starts from, so they publish with the work.
            session_state=tuple(prefix for prefix in self.state.tasks.session_state
                                if prefix.startswith("artefacts/")),
        ).prepare(task.branch, head, base, title=task.title)
        # The candidate ref keeps imported objects alive only for this pass: a
        # repair has copied them into the task store, a push onto the remote,
        # and a later pass imports its own candidate again.
        candidate = getattr(prepared, "tested_sha", None) or getattr(prepared, "candidate", None)
        try:
            if isinstance(prepared, ValidationFailure):
                outcome = self.state.tasks.request_repair(task.task_id, transport, head, base, prepared)
                self.last_outcome[task.repository] = f"{task.task_id}: {outcome}: {prepared.reason}"
                return None

            if repository.requires:
                if self.procedures is None:
                    raise RuntimeError("publication procedure service is unavailable")
                evidence = self.procedures.require(repository.requires, task.repository,
                                                   prepared.tested_sha, prepared.base_sha)
                if evidence is None:
                    self.last_outcome[task.repository] = f"{task.task_id}: awaiting required procedure evidence"
                    return None
                if evidence:
                    failure = ValidationFailure(evidence, candidate=prepared.tested_sha)
                    outcome = self.state.tasks.request_repair(task.task_id, transport, head, base, failure)
                    self.last_outcome[task.repository] = f"{task.task_id}: {outcome}"
                    return None

            # The short decision lease orders a withdrawal against the push. Native
            # work never holds this lock. A push already in progress wins that order.
            with self.state.tasks.lease:
                current = self.state.tasks.get(task.task_id)
                if current.definition.hold or current.dispatchable:
                    return None
                landed = publish(transport, prepared)
            if not landed:
                self.last_outcome[task.repository] = f"{task.task_id}: remote moved or refused; candidate will be revalidated"
                # The remote moved first, or refused. Both leave the branch exactly
                # as it was, which still says there is work to publish. A remote
                # that moved is a new input; one that did not has answered no.
                observed = transport.observed_tip()
                if observed is not None and observed[0] == prepared.base_sha:
                    self.state.attempts.settle(attempt, "refused", (
                        f"{transport.branch} of {task.repository} did not take "
                        f"{prepared.tested_sha} and did not move"))
                return None
            self.state.attempts.settle(attempt, "moved")
            self.last_outcome[task.repository] = f"{task.task_id}: published {prepared.tested_sha}"
            return task.task_id
        finally:
            if candidate:
                transport.drop_candidate(candidate)
