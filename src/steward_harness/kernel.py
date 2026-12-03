"""One controller dispatching task and repository owners onto the shared budget."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace

from .attempts import Attempt, Attempts, Outcome, unreachable
from .config.schema import ControllerConfig
from .repository_reconciler import RepositoryReconciler
from .state import StateDatabase, TaskId
from .task_runner import TaskRunner
from .lease import Busy, Lease

log = logging.getLogger(__name__)

# What a lane yields: the attempt, and the work that makes it. Work that ended
# short of moving returns how and why, as `(outcome, detail)`.
Owner = tuple[Attempt, Callable[[], object]]


def repository_lease(state: StateDatabase, repository: str) -> Lease:
    """The one exclusion over a repository: whoever holds it is its driver.

    Every caller that acts on a repository takes this, and it is the only
    thing keeping two of them apart. `promotions.status='running'` was a copy
    of it, and so was the dispatch set that used to stand beside it; both
    excluded a second *owner* while leaving a second *driver* of the same
    owner perfectly possible.
    """
    return Lease(
        state.path.parent,
        lock_name=f".{state.path.name}.{repository}.repository.lock",
        timeout_seconds=0,
    )


class Dispatch:
    """One budget of concurrent work, and the owners currently holding it.

    `controller.workers` bounds background work. Everything the
    steward schedules for itself — task slices, repository publication,
    rhythms and probes — competes for the same
    slots, and the executor's own queue is the assignment: first asked, first
    served. There is no per-lane reservation and no fairness ordering, because
    both are a scheduler, and a scheduler is the thing this row deletes.

    Retained result transport has one independent worker and never runs cognition.
    A live conversation never comes here. The operator talking to their
    steward is answered by the inbox drain, so the budget can be full and they
    still get an answer.

    The dict is deliberately not an exclusion. `task_lock` and
    `repository_lease` are, and unlike a dict they are durable, so they hold
    across the crash that would strand an in-memory claim. It exists only so
    a pass does not enqueue a second copy of a job already queued, which would
    grow the backlog by one entry per poll. With it the backlog holds at most
    one entry per owner, so nobody waits behind a duplicate of themselves.

    Whether an owner is attempted at all is the one attempt rule: `submit`
    asks it and `reap` records how the work ended, so no lane keeps a retry
    clock of its own. An owner that names no input is attempted on the
    running release and configuration.
    """

    def __init__(self, workers: int, attempts: Attempts, boot: str = "") -> None:
        self._pool = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="steward"
        )
        self.attempts, self.boot = attempts, boot
        self._inflight: dict[str, tuple[Attempt, Future]] = {}

    def reap(self) -> None:
        """Free finished slots, re-raising a worker's exception in the caller.

        This is the whole of fault propagation. A fault leaves the pass, then
        `run_forever`, then the process, and the service manager restarts it.
        """
        for owner in [owner for owner, (_, job) in self._inflight.items() if job.done()]:
            attempt, job = self._inflight.pop(owner)
            try:
                ended = job.result()
            except Exception as error:
                try:
                    self.attempts.settle(
                        attempt, "unreachable" if unreachable(error) else "refused",
                        f"{type(error).__name__}: {error}", fault=True)
                except Exception:
                    # A ledger that cannot be written must not replace the
                    # fault it failed to record: that one is the cause.
                    log.exception("the fault of %s could not be recorded: %s: %s",
                                  attempt.owner, type(error).__name__, error)
                raise
            self.attempts.settle(attempt, *(ended if isinstance(ended, tuple) else ("moved",)))

    def submit(self, attempt: Attempt, work: Callable[[], object]) -> bool:
        """Queue the work unless its owner is already queued or not due; say whether it was."""
        if not attempt.input:
            attempt = replace(attempt, input=self.boot)
        if attempt.owner not in self._inflight and self.attempts.due(attempt):
            self._inflight[attempt.owner] = attempt, self._pool.submit(work)
            return True
        return False

    def observation(self) -> dict:
        """Current worker pressure, derived from the executor's existing futures."""
        jobs = {owner: job for owner, (_, job) in self._inflight.items()}
        world = jobs.get("rhythm:world")
        return {"running": sum(job.running() for job in jobs.values()),
                "queued": sum(not job.running() and not job.done() for job in jobs.values()),
                "world": "idle" if world is None or world.done()
                else "running" if world.running() else "queued"}

    def stop(self) -> None:
        # Queued owners remain derivable from durable state after restart.
        # Drain writers that started; shutdown must not start another one.
        self._pool.shutdown(wait=True, cancel_futures=True)


class StewardKernel:
    """Dispatch existing durable work; exclusivity follows the affected owner."""

    def __init__(
        self,
        state: StateDatabase,
        reconciler: RepositoryReconciler,
        tasks: TaskRunner,
        *,
        dispatch: Dispatch | None = None,
    ) -> None:
        self.state = state
        self.reconciler = reconciler
        self.tasks = tasks
        # Shared with every other thing the steward schedules for itself.
        self.dispatch = dispatch or Dispatch(ControllerConfig().workers, state.attempts)

    def owners(self) -> Iterator[Owner]:
        """Every owner this kernel would advance right now, as work to run.

        A derivation, not a schedule. Pause is a filter on it rather than a
        branch around it: pausing stops the steward taking on work, and
        `/pause` says so — *accepted publication remains active* — so the
        repository half is not filtered.

        There is no recovery pass either. A task interrupted by a crash never
        left the queue and its lock died with its worker, so it is yielded
        again here like any other, and `TaskRunner.prepare` resumes the turn
        it finds open.

        Repositories are yielded unfiltered. The filter that used to stand
        here refreshed the whole task-status index to decide which ones were
        worth locking, while a second loop did the Git work for every
        repository on every poll regardless; `_advance_repository` already
        returns having done nothing when nothing is owed.
        """
        if not self.state.paused():
            for task in self.state.tasks.all():
                if task.dispatchable:
                    # Every decision and input is a commit on the task's ref.
                    yield (Attempt(f"task:{task.task_id}", task.revision, model=True, writes_input=True),
                           lambda task_id=task.task_id: self.tasks.prepare(task_id))

        for repository in self.reconciler.repositories:
            yield (
                Attempt(f"repository:{repository}"),
                lambda repository=repository: self._advance_repository(repository),
            )

    def _advance_repository(self, repository: str) -> TaskId | tuple[Outcome, str] | None:
        """Own the repository, then publish whatever it owes, then release it.

        The lock is held across the gate run, for the minutes that takes,
        because running the gates is what owning a repository is *for*, and the
        kernel releases it when its holder dies.

        Deployment follows publication under the same hold, and nothing is
        handed off between them: it is a derivation over the tip publication
        may just have moved, so a pass that publishes and then dies loses
        nothing the next one cannot observe for itself.
        """
        try:
            with repository_lease(self.state, repository):
                return self.reconciler.publish_one(repository)
        except Busy:
            # Someone else has it. Nothing to queue: the work stays durable in
            # the branches and the next pass asks again.
            return

    def stop(self) -> None:
        self.dispatch.stop()
