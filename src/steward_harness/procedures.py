"""Configured procedures create ordinary accepted tasks over exact Git inputs.

A `mode: conversation` rhythm is the one exception: it is an ordinary world turn
in its own conversation, accepted like an operator's, not a task.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import subprocess
import time
from pathlib import Path
from datetime import UTC, datetime

from steward_harness.attempts import Attempt
from steward_harness.cognition import NO_PROVIDER_PREFIX
from steward_harness.config.schema import HELD_CONTINUATIONS
from steward_harness.git_transport import GitTransportError
from steward_harness.lease import Busy, Lease
from steward_harness.runtime.contracts import RuntimeExecutionError, RuntimeUnavailable
from steward_harness.state import ConversationBusy, ConversationId, TaskId, TaskSpec, TaskStatus
from steward_harness.task_store import ProcedureRun
from steward_harness.task_calls import rhythm_submissions
from steward_harness.world.turn_checkpoint import WorldContentConflict, WorldUpdatePending

log = logging.getLogger(__name__)


def resolve_input(reference, transports, *, fetch=True):
    _, repository, branch = reference.split("/", 2)
    transport = transports[repository]
    if fetch:
        transport.fetch()
    candidate = transport._run("rev-parse", "--verify", f"refs/steward/remote/{branch}^{{commit}}")
    parents = transport._run("rev-list", "--parents", "-n", "1", candidate).split()
    return repository, candidate, parents[1] if len(parents) > 1 else candidate


def captured(runs):
    """Every commit a rhythm's finished runs captured: the input it has seen.

    Only a finished run covers its input; a blocked or cancelled one reported
    nothing about it.
    """
    return {sha for task in runs if task.status is TaskStatus.DONE
            for sha in (task.procedure.candidate, *(task.procedure.activity or {}).values())}


def interval(rhythms, name, now):
    """The interval a rhythm is in; a dependent rhythm is in its predecessor's."""
    rhythm = rhythms[name]
    if rhythm.after is not None:
        return interval(rhythms, rhythm.after, now)
    return int((now - rhythm.offset) // rhythm.schedule)


def rhythm_attempts(runs):
    """Group immutable execution sources by their captured interval."""
    grouped = {}
    for run in runs:
        parts = run.source_event_key.split(":")
        if len(parts) >= 3 and parts[0] == "rhythm":
            grouped.setdefault(int(parts[2]), []).append(run)
    return grouped


CONTINUATION_MARKER = "\n\nContinue the open obligation "


def never_reached_provider(attempt):
    """Did this interrupted attempt stop because every provider declined it?

    The cognition's own refusal is the one record that says no native work
    ran and that asking again can succeed: a usage limit resets, a login is
    renewed. A hold from anything else waits for the operator, including a
    preparation failure that left only the scheduling placeholder: an
    unreadable instructions file fails the same way on every retry.
    """
    return (attempt.status_reason or "").startswith(NO_PROVIDER_PREFIX)


#: How a superseded attempt's reason begins: its interval is over, not held.
SUPERSEDED_PREFIX = "superseded by "


def world_rhythm_interval(rhythms, name, now, runs, predecessors, receipt, queued=frozenset()):
    """The one interval a rhythm owes now; an older unfinished one is over.

    A run that did not succeed is not restarted once the rhythm's next
    interval is due: the next run reads from the rhythm's own cursor, and a
    digest, a consolidation or a post resumed days late is the wrong day's
    work under today's name. So the obligation is the current interval, and
    an interrupted older one no longer stands in front of it. A root rhythm's
    current interval is the clock's. A dependent's is the newest interval its
    predecessor completed and it has not, since that is when its own next run
    is due; older ones are not backfilled.

    Only work still in hand outlives its interval: an attempt that is running
    or holds retained output, and a completed one whose receipt is not yet
    written. A continuation queued for an older interval is not in hand
    (`queued` names those), because no provider has received it.
    Offline readers pass a receipt lookup returning None (unknown).
    """
    due = interval(rhythms, name, now)
    if rhythms[name].after is not None:
        done = [index for index, attempts in predecessors.items()
                if index <= due and attempts[-1].state == "completed"]
        mine = max((index for index, attempts in runs.items()
                    if attempts[-1].state == "completed"), default=None)
        if done and (mine is None or mine < max(done)):
            due = max(done)

    def in_hand(index, attempts):
        last = attempts[-1]
        if last.state == "running":
            return str(last.turn_id) not in queued
        return last.state == "completed" and receipt(f"rhythm:{name}:{index}") is False
    older = [index for index, attempts in runs.items() if index < due and in_hand(index, attempts)]
    return min(older) if older else due


def stale_intervals(runs, name, index, receipt, queued=frozenset()):
    """Unfinished intervals other than `index` that nothing has yet said are over.

    Ordered by when they were attempted, never by their index: an index means
    what the schedule configured now says, so after a schedule change an old
    interval can carry a larger index than the current one and still be the
    older work. Only those attempted since the rhythm's latest accepted run
    count: what came before it was settled by that run and is nobody's news.
    """
    accepted = max((attempts[-1].started_at for i, attempts in runs.items()
                    if attempts[-1].state == "completed" and receipt(f"rhythm:{name}:{i}")), default="")

    def over(attempts):
        last = attempts[-1]
        if last.state == "running":
            return str(last.turn_id) in queued
        return (last.state == "interrupted"
                and not (last.status_reason or "").startswith(SUPERSEDED_PREFIX))
    return [i for _, i in sorted((attempts[-1].started_at, i) for i, attempts in runs.items()
                                 if i != index and over(attempts) and attempts[-1].started_at > accepted)]


def world_rhythm_observation(rhythms, name, now, *, run=None, latest=None,
                             receipt=None, before=None, changed=None, index=None,
                             recoverable=False, queued=False, writer_active=None):
    """Describe the captured obligation admission uses; unknown input is not due.

    Callers supply canonical turns/receipts and the world's change guard. An
    offline reader that cannot check that guard passes None, never guesses.
    """
    rhythm = rhythms[name]
    root = rhythm
    while root.after is not None:
        root = rhythms[root.after]
    index = interval(rhythms, name, now) if index is None else index
    start = index * root.schedule + root.offset
    key = f"rhythm:{name}:{index}"
    last = run or latest
    stamp = (last.completed_at or last.started_at) if last else None
    updated = datetime.fromisoformat(stamp).timestamp() if stamp else None
    value = dict(event=key, last_event=last.source_event_key if last else None,
                 status=last.state if last else "never_started",
                 started_at=last.started_at if last else None,
                 completed_at=last.completed_at if last else None,
                 updated=updated, evidence_age_seconds=max(0, now - updated) if updated else None,
                 observed_at=now, due_at=start, interval_end=start + root.schedule,
                 schedule=({'after': rhythm.after} if rhythm.after else
                           {'interval': rhythm.schedule, 'offset': rhythm.offset}),
                 paths=list(rhythm.paths or []), sources=list(rhythm.sources),
                 watch=rhythm.watch, eligible=False,
                 obligation=("accepted" if run and run.state == "completed"
                             else "open" if run or before else "uncaptured"),
                 turn_id=str(run.turn_id) if run else None)
    if queued:
        progress = "continuation_queued"
        value["eligible"] = True
    elif recoverable:
        progress = "acceptance_pending"
        value["eligible"] = True
    elif run and run.state == "interrupted":
        progress = "held"
    elif receipt:
        progress = "scheduled"
        value['due_at'] = start + root.schedule
    elif run and run.state == "completed" and receipt is None:
        progress = "accepted_receipt_unobserved"
    elif run:
        progress = ("receipt_pending" if run.state == "completed" else
                    "recovery_held" if writer_active is False else "active")
        value['eligible'] = run.state == "completed"  # Never replay uncertain native work.
    elif rhythm.after and (before is None or before.state != "completed"):
        progress = "predecessor_held" if before and before.state == "interrupted" else "awaiting_predecessor"
    elif (rhythm.paths or rhythm.sources or rhythm.watch) and changed is None:
        progress = "input_unobserved"
    elif (rhythm.paths or rhythm.sources or rhythm.watch) and not changed:
        progress = "awaiting_input"
    else:
        progress = "overdue" if now > start else "due"
        value['eligible'] = True
    value['progress'] = progress
    value['overdue_seconds'] = max(0, now - start) if progress == "overdue" else 0
    return value


class Procedures:
    def __init__(self, config, state, transports, *, world=None, alert=None, worlds=None):
        self.config, self.state, self.transports = config, state, transports
        self.alert = alert or (lambda key, text: state.attempts.report(key, text))
        # The conversation repository's world, and any other repository a
        # conversation rhythm is bound to, by name.
        self.world = world
        self.worlds = dict(worlds or {})
        # Per quiet rhythm: the commits seen so far, and when the newest arrived.
        self._quiet = {}
        # Per procedure rhythm: the bucket whose fetch it has already made.
        self._observed_bucket = {}
        # Per watched world rhythm: (interval, its watch's answer and output).
        self._watched = {}
        # Per held world rhythm: when queueing its own continuation last failed.
        self._continuation_failed = {}

    def request(self, name, repository, candidate, base, *, event="", owner=None, activity=None, workdir=None):
        config = self.config.procedures[name]
        instructions = Path(config.instructions).read_text()
        # Defaults left unsaid keep the identity every earlier run was accepted under.
        unsaid = ({"fallback"} if config.fallback else set()) | ({"models"} if config.models is None else set())
        payload = config.model_dump(mode="json", exclude=unsaid)
        payload["text"] = instructions
        if workdir is not None:
            payload["workdir"] = workdir
        identity = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        key = json.dumps([name, identity, repository, candidate, base, event, owner])
        source = "procedure:" + hashlib.sha256((event or key).encode()).hexdigest()
        import uuid
        task_id = TaskId("task-" + uuid.uuid5(uuid.NAMESPACE_URL, source).hex)
        if "refs/heads/tasks/" + str(task_id) in self.state.tasks.refs():
            return task_id
        transport = self.transports[repository]
        with self.state.tasks.lease:
            self.state.tasks.git("fetch", "--no-tags", "--no-write-fetch-head", "--",
                                 str(transport.git_dir), candidate)
            run = ProcedureRun(**(config.model_dump() | {"instructions": instructions}),
                               name=name, identity=identity, candidate=candidate, base=base,
                               event=event, activity=activity, workdir=workdir)
            title = f"{name}: {candidate[:12]}"
            brief = f"Execute {name} on candidate {candidate} against base {base}."
            if event.startswith("rhythm:"):
                # The accepted procedure owns its scope; a title or brief that
                # names one contradicts every procedure scoped otherwise.
                title = f"{name} ({event.rsplit(':', 1)[-1][:12]})"
                brief = (
                    f"Execute {name}.\n\n"
                    "Follow the accepted procedure; discover changes and provenance through Git "
                    "and report unavailable evidence explicitly."
                )
            task_id, _ = self.state.tasks.create(
                TaskSpec(repository, title, brief),
                source=source, procedure=run, owner=owner)
        return task_id

    def require(self, names, repository, candidate, base):
        """None means pending; empty text passes; other text is accepted failure."""
        pending, failures = [], []
        for name in names:
            task_id = self.request(name, repository, candidate, base)
            task = self.state.tasks.get(task_id)
            if task.definition.hold or task.dispatchable or task.verdict is None:
                pending.append(str(task_id))
            elif task.verdict != "pass":
                failures.append(f"{name} ({task_id}): {(task.findings or '')[-4000:]}")
        return "\n\n".join(failures) if failures else (None if pending else "")

    def observe(self, rhythm, definitions=None, heads=None, *, fetch=True, fetched=None, name=None):
        """(repository, candidate, base, activity): the input a run would capture.

        A repository rhythm's input is its candidate. An organisation rhythm
        (`workdir`) reads across everything, so its input is also every observed
        remote head and every ordinary task's accepted work. Task documents,
        their acceptance commits and procedure runs' evidence are the steward's
        own bookkeeping and never appear: a run cannot supply its successor's input.
        Nor can the tasks a driving rhythm `name` submitted: their work is its own
        output, and counting it woke nsnodes' light three times in 35 minutes.
        With `paths`, only the keys under them count, and only the repositories
        they name are fetched: a repository that cannot wake the rhythm is not
        worth a network round trip on every poll.

        `fetch` is True (fetch what it reads), False (read the refs as the last
        fetch left them) or the repository names to fetch. `heads` and
        `fetched` let one pass share what it has already read and fetched.
        """
        heads = {} if heads is None else heads
        fetched = set() if fetched is None else fetched
        prefixes = tuple(path.rstrip("/") for path in rhythm.paths)

        def remote(name):
            wanted = fetch is True or (bool(fetch) and name in fetch)
            if name not in heads or (wanted and name not in fetched):
                transport = self.transports[name]
                if wanted:
                    transport.fetch()
                    transport.fetch_upstream()
                    fetched.add(name)
                heads[name] = dict(line.split()[::-1] for line in transport._run(
                    "for-each-ref", "--format=%(objectname) %(refname:strip=3)",
                    "refs/steward/remote/").splitlines())
                if transport.upstream is not None:
                    heads[name].update((f"upstream/{branch}", sha) for sha, branch in
                        (line.split() for line in transport._run(
                            "for-each-ref", "--format=%(objectname) %(refname:strip=3)",
                            f"refs/steward/upstream/{transport.upstream.branch}").splitlines()))
            return heads[name]

        _, repository, _ = rhythm.input.split("/", 2)
        remote(repository)
        repository, candidate, base = resolve_input(rhythm.input, self.transports, fetch=False)
        if rhythm.workdir is None:
            return repository, candidate, base, None
        watched = [name for name in self.transports if not prefixes or any(
            prefix == f"repositories/{name}" or prefix.startswith(f"repositories/{name}/")
            for prefix in prefixes)]
        activity = {f"repositories/{name}/{ref}": sha
                    for name in watched for ref, sha in remote(name).items()}
        if definitions is None:
            definitions = {str(task.task_id): task.definition for task in self.state.tasks.all()}
        own = rhythm_submissions(name) if name else None
        activity.update({f"tasks/{task_id}": d.work for task_id, d in definitions.items()
                         if d.work and not (d.procedure and (d.procedure.access == "read-only"
                                                             or d.procedure.event.startswith("rhythm:")))
                         and not (own and (d.source or "").startswith(own))})
        if prefixes:
            # What the rhythm is for, not everything it can read: its runs
            # capture only these keys, so nothing outside them is ever new.
            activity = {key: sha for key, sha in activity.items()
                        if any(key == prefix or key.startswith(prefix + "/") for prefix in prefixes)}
        return repository, candidate, base, activity

    def advance_rhythms(self, *, now=None):
        """Admit each rhythm whose input holds a commit none of its finished runs saw.

        An interval rhythm admits at most one run per interval and only then;
        a quiet rhythm admits once its new input has stopped moving for its
        quiet period.

        Rhythms are not a second fetcher. A repository some target follows is
        fetched by that target's own observation, at least once a minute, and
        a rhythm reads its refs as that fetch left them. The rest, and the
        rhythm's own input repository, are fetched on the rhythm's first
        observation in each bucket: its interval, or its quiet period. An
        idle bucket therefore costs local ref reads and no network, and no
        repository goes unfetched for longer than a bucket.
        """
        observed_now = time.monotonic() if now is None else now
        now = time.time() if now is None else now
        self.continue_unreached_world_rhythms(now=now)
        tasks = self.state.tasks.all()
        definitions = {str(task.task_id): task.definition for task in tasks}
        heads, fetched = {}, set()
        refreshed = {target.ref.split("/", 2)[1] for target in self.config.targets.values()}
        for name, rhythm in self.config.rhythms.items():
            if rhythm.mode == "conversation":
                continue  # A world turn, not a task: see `due_world_rhythms`.
            if self.state.rhythm_paused(name):
                continue  # A pause stops admission only; an open run finishes.
            prefix = f"rhythm:{name}:"
            runs = [task for task in tasks if task.procedure and task.procedure.event.startswith(prefix)]
            # Cancellation ends recurrence's obligation once native execution
            # has stopped. Holds and reopened idle slices still prevent overlap.
            # A blocked run is not running, and nothing retries it: the
            # rhythm's next admission supersedes it rather than waiting forever.
            open_runs = [task for task in runs if task.status not in {TaskStatus.DONE, TaskStatus.CANCELLED}]
            if any(task.status is not TaskStatus.BLOCKED for task in open_runs):
                continue
            periodic = isinstance(rhythm.schedule, int)
            event = f"{prefix}{interval(self.config.rhythms, name, now)}" if periodic else None
            if periodic and any(task.procedure.event == event for task in runs):
                continue
            bucket = (interval(self.config.rhythms, name, now) if periodic
                      else int(now // rhythm.schedule.quiet))
            fetch = set()
            if self._observed_bucket.get(name) != bucket:
                fetch = {rhythm.input.split("/", 2)[1], *(set(self.transports) - refreshed)}
            try:
                repository, candidate, base, activity = self.observe(
                    rhythm, definitions, heads, fetch=fetch, fetched=fetched, name=name)
            except GitTransportError as error:
                log.warning("Rhythm %s input unavailable this poll: %s", name, error)
                continue
            self._observed_bucket[name] = bucket
            # With `paths`, only what they name is input, the candidate included:
            # a writing rhythm's own landing moves its input repository.
            observed = ({*(activity or {}).values()} if rhythm.paths and activity is not None
                        else {candidate, *(activity or {}).values()})
            guard, cursor = rhythm.guard, (self._guard_cursor(name) if rhythm.guard else {})
            # The last admitted run: the guard's own record, or, for a guard
            # added to a rhythm that already ran, its newest run's admission.
            # Without the fallback a rhythm whose input had stopped moving
            # would never reach `max_stale`.
            ran_at = cursor.get("ran_at")
            if guard and ran_at is None and runs:
                ran_at = max(datetime.fromisoformat(task.created_at).timestamp() for task in runs)
            if observed <= captured(runs):
                self._quiet.pop(name, None)
                # A guard's staleness cap forces a run even without new input;
                # otherwise this interval's unconditional skip is unchanged.
                stale = (guard and guard.max_stale is not None and ran_at is not None
                         and now - ran_at >= guard.max_stale)
                if not stale:
                    if guard:
                        self._save_guard_cursor(name, cursor, checked_at=now)
                    log.debug("Rhythm %s has no new input since its last run", name)
                    continue
            elif guard and not open_runs:
                # New input is held until it has sat quiet for `debounce` and
                # the last run is at least `window` old. Re-evaluated each
                # poll, so a run admits as soon as both are satisfied. A
                # blocked run being superseded (`open_runs` not empty) skips
                # this throttle: nothing waits on a blocked run forever.
                seen = sorted(observed)
                seen_at = cursor.get("seen_at", now) if cursor.get("seen") == seen else now
                self._save_guard_cursor(name, cursor, seen=seen, seen_at=seen_at, checked_at=now)
                cursor = {**cursor, "seen": seen, "seen_at": seen_at}
                due = (now - seen_at >= guard.debounce
                       and (ran_at is None or now - ran_at >= guard.window))
                if not due:
                    continue
            if not periodic:
                known, since = self._quiet.get(name, (set(), observed_now))
                since = observed_now if observed - known else since
                self._quiet[name] = (known | observed, since)
                if observed_now - since < rhythm.schedule.quiet:
                    continue
                digest = json.dumps(activity if activity is not None else candidate, sort_keys=True)
                event = f"{prefix}quiet:{hashlib.sha256(digest.encode()).hexdigest()}"
                if any(task.procedure.event == event for task in runs):
                    continue  # This exact input's run blocked or was cancelled.
            for task in open_runs:
                self.state.tasks.cancel(task.task_id, f"superseded by {event}")
            try:
                self.request(rhythm.procedure, repository, candidate, base, event=event,
                             owner=rhythm.owner, activity=activity, workdir=rhythm.workdir)
                if guard:
                    self._save_guard_cursor(name, cursor, ran_at=now, checked_at=now)
            except (OSError, ValueError) as error:
                # A refused admission consumes no input; keep other rhythms and
                # operator ingress alive while the operator repairs its policy.
                log.error("Rhythm %s admission failed: %s", name, error)

    def _guard_cursor(self, name):
        """The receipt a guarded interval rhythm's debounce and window read."""
        return self.state.result_receipt(f"rhythm-cursor:{name}")

    def _save_guard_cursor(self, name, cursor, **updates):
        """Record the guard's cursor: no task, no delivery, just a timestamped receipt.

        Bumping `checked_at` when the guard is evaluated, admitted or not,
        keeps a guarded rhythm from reading as never-started to anything
        watching its receipts. A bump alone is written once per interval:
        rewriting the receipt on every poll would say nothing more.
        """
        receipt = {
            "source_key": f"rhythm-cursor:{name}", "owner": None, "task_id": None, "done": True,
            "noop": True, "seen": cursor.get("seen"), "seen_at": cursor.get("seen_at"),
            "ran_at": cursor.get("ran_at"), "checked_at": cursor.get("checked_at"), **updates,
        }
        if (cursor.get("checked_at") is not None
                and all(cursor.get(key) == value for key, value in receipt.items() if key != "checked_at")
                and interval(self.config.rhythms, name, cursor["checked_at"])
                == interval(self.config.rhythms, name, receipt["checked_at"])):
            return
        self.state.save_result_receipt(receipt)

    def world_rhythm_observations(self, *, now=None, writer_active=None):
        """Fresh admission facts; no persisted cursor besides turns and receipts."""
        now = time.time() if now is None else now
        observations = {}
        if writer_active is None:
            writer_active = self._world_rhythm_lease().held()
        histories = {name: rhythm_attempts(self.state.rhythm_turns(ConversationId(f"rhythm:{name}")))
                     for name, rhythm in self.config.rhythms.items() if rhythm.mode == "conversation"}
        claims = {row["turn_id"]: row for row in self.state.claimed_turns()}
        # Retained output is accepted without new cognition, whether or not its
        # candidate was captured before acceptance last deferred.
        retained = {row["turn_id"] for row in [*claims.values(), *self.state.pending_turns()]
                    if row["output"] is not None}
        in_hand = set(claims) | retained
        receipted = lambda key: bool(self.state.result_receipt(key))
        for name, runs in histories.items():
            rhythm = self.config.rhythms[name]
            predecessors = histories.get(rhythm.after, {})
            queued = self._queued(runs, in_hand)
            index = world_rhythm_interval(self.config.rhythms, name, now, runs, predecessors,
                                         receipted, queued)
            key = f"rhythm:{name}:{index}"
            attempts = runs.get(index, [])
            prior = attempts[-1] if attempts else None
            before = predecessors.get(index, [None])[-1]
            receipt = bool(self.state.result_receipt(key))
            changed = None
            if ((rhythm.paths or rhythm.sources or rhythm.watch) and prior is None and not receipt
                    and (not rhythm.after or (before and before.state == "completed"))):
                if rhythm.paths or rhythm.sources:
                    changed = self._world_changed(name, rhythm.paths, rhythm.sources)
                if rhythm.watch and not changed:
                    woke = self._watch(name, rhythm.watch, index)
                    # Empty output on exit 0 is still an event; a broken watch is unknown.
                    changed = None if woke is None else woke is not False
            claim = claims.get(str(prior.turn_id)) if prior else None
            observations[name] = world_rhythm_observation(
                self.config.rhythms, name, now, run=prior,
                latest=self.state.latest_rhythm_turn(ConversationId(f"rhythm:{name}")),
                receipt=receipt, before=before, changed=changed, index=index,
                recoverable=bool(prior and str(prior.turn_id) in retained),
                queued=bool(prior and prior.state == "running" and prior.rhythm_continuation
                            and claim is None), writer_active=writer_active)
            # Older intervals that are over and not yet said to be.
            observations[name]["superseding"] = [
                f"rhythm:{name}:{stale}" for stale in stale_intervals(runs, name, index, receipted, queued)]
        return observations

    @staticmethod
    def _queued(runs, in_hand):
        """Continuations no provider has received: reserved, never claimed."""
        return frozenset(str(attempts[-1].turn_id) for attempts in runs.values()
                         if attempts[-1].state == "running" and attempts[-1].rhythm_continuation
                         and str(attempts[-1].turn_id) not in in_hand)

    # Missed intervals in a row before an unconditional world rhythm's quiet
    # counts as a stall rather than ordinary backpressure.
    _STALL_INTERVALS = 4

    def stalled_world_rhythms(self, observations: dict) -> list[str]:
        """Name world rhythms owed a turn every interval that have produced none for several.

        A rhythm gated by `after`, `paths`, `sources` or `watch` is quiet by design and is never listed.
        """
        return [name for name, value in observations.items()
                if (rhythm := self.config.rhythms[name]).after is None
                and not (rhythm.paths or rhythm.sources or rhythm.watch)
                and isinstance(rhythm.schedule, int)
                and value.get('evidence_age_seconds') is not None
                and value['evidence_age_seconds'] > rhythm.schedule * self._STALL_INTERVALS]

    def due_world_rhythms(self, *, now=None):
        # Oldest captured interval first; configured order breaks ties (including
        # a night chain). A short-period rhythm cannot continually jump ahead
        # of an hourly/daily rhythm while both are due. No catch-up buckets.
        observations = self.world_rhythm_observations(now=now)
        for name, value in sorted(observations.items(), key=lambda item: item[1]['due_at']):
            if value['eligible'] and not self.state.rhythm_paused(name):
                yield name, value['event']

    def advance_world_rhythm(self, conversations):
        # Resolve at execution, not enqueue: backpressure may span intervals.
        # Still one world writer, oldest first; a rhythm that cannot proceed
        # yields to the next due one instead of silencing every rhythm behind
        # it. From 2026-10-07 one Staging candidate, refused by a stray world
        # edit, held Sleep, News and Finance for five days.
        if self.state.paused():
            return
        self.supersede_world_rhythms(conversations)
        self.continue_held_world_rhythms()
        for name, key in self.due_world_rhythms():
            # A rhythm that deferred or failed is asked again after a growing
            # wait, not on every pass or every interval, and the operator
            # hears if it does not clear. The wait is the rhythm's, whatever
            # interval it has reached: a five-minute rhythm that fails every
            # run would otherwise start a model every five minutes.
            if not self.state.attempts.due(Attempt(f"rhythm:{name}", model=True)):
                continue
            if self.run_world_rhythm(conversations, name, key) in {"ran", "busy"}:
                return

    # A held rhythm with a repair owner continues by itself: a provider at
    # capacity or a usage window is gone within the hour, and the continuation
    # reconciles retained work exactly as `/rhythm run` does. One "model at
    # capacity" mid-turn once held a nightly rhythm, and the one chained after
    # it, for two nights because only an operator could say "try again".
    HELD_RETRY_SECONDS = 1800
    _HELD_CONTINUATIONS = HELD_CONTINUATIONS

    def continue_held_world_rhythms(self, *, now=None):
        """Continue held obligations a repair owner watches, within bounds."""
        now = time.time() if now is None else now
        for name, observed in self.world_rhythm_observations(now=now).items():
            if self._continuable(name, observed, now):
                log.info("world rhythm %s continues its held obligation automatically: %s",
                         observed["event"], self.continue_world_rhythm(name, now=now))

    def held_continuation_due(self, observations, *, now=None):
        """Whether the world worker must wake for a held obligation alone."""
        if self.state.paused():
            return False
        now = time.time() if now is None else now
        return any(self._continuable(name, observed, now) for name, observed in observations.items())

    def _continuable(self, name, observed, now):
        # The bound is the obligation's own attempts, which are durable turns:
        # a restart neither forgets nor resets it.
        if (self.config.rhythms[name].repair is None or observed["progress"] != "held"
                or self.state.rhythm_paused(name) or observed["updated"] is None
                or now - observed["updated"] < self.HELD_RETRY_SECONDS):
            return False
        index = int(observed["event"].split(":")[2])
        attempts = rhythm_attempts(self.state.rhythm_turns(ConversationId(f"rhythm:{name}")))[index]
        # Past its own bounds, only a landed repair earns one more attempt;
        # that attempt's outcome resolves or escalates the incident. Either
        # way a continuation belongs to this interval: once the next is due,
        # the held one is over (see `supersede_world_rhythms`).
        return len(attempts) <= self._HELD_CONTINUATIONS or self._repair_landed(name)

    def supersede_world_rhythms(self, conversations):
        """End every interval a newer one has made stale, under the rhythm lease."""
        try:
            with self._world_rhythm_lease():
                for name, observed in self.world_rhythm_observations(writer_active=False).items():
                    if observed["superseding"] and not self.state.rhythm_paused(name):
                        self._supersede(conversations, name, int(observed["event"].split(":")[2]))
        except Busy as error:
            log.debug("world rhythm supersession deferred: %s", error)

    def _supersede(self, conversations, name, index):
        """End `name`'s unfinished intervals older than `index`; False if one could not be yet.

        The dead run's checkout goes first, so the run that replaces it starts
        from the accepted world and can neither read nor commit what the dead
        one left. Provider records are not in that checkout: they live in the
        owner's native home, are staged from there by this owner's next run,
        and the home is retired only once an accepted commit holds them byte
        for byte. Then the operator is told, and the attempt is marked, which
        is what makes all of this happen once.
        """
        # A paused rhythm is the operator's to inspect: its failed run is not
        # declared over and its checkout is not touched until it is resumed.
        if self.state.rhythm_paused(name):
            return False
        owner = ConversationId(f"rhythm:{name}")
        runs = rhythm_attempts(self.state.rhythm_turns(owner))
        in_hand = ({row["turn_id"] for row in self.state.claimed_turns()}
                   | {row["turn_id"] for row in self.state.pending_turns()})
        stale = stale_intervals(runs, name, index, lambda key: bool(self.state.result_receipt(key)),
                                self._queued(runs, in_hand))
        if not stale:
            return True
        by = f"rhythm:{name}:{index}"
        try:
            left = conversations.discard_workspace(owner)
        except (Busy, ConversationBusy, WorldUpdatePending, RuntimeError, OSError,
                subprocess.SubprocessError) as error:
            log.info("world rhythm %s cannot yet replace %s: %s", by, stale, error)
            return False
        said = []
        for old in stale:
            attempts = runs[old]
            reason = next((attempt.status_reason for attempt in reversed(attempts)
                           if attempt.status_reason), "its queued continuation never ran").strip()
            said.append(f"rhythm:{name}:{old}, started {attempts[0].started_at[:16]}Z, "
                        f"{len(attempts)} attempt{'s' if len(attempts) != 1 else ''}, last: {reason[-400:]}")
            log.warning("world rhythm rhythm:%s:%s is over, superseded by %s: %s", name, old, by, reason)
        # Said before it is marked: a report that cannot be written leaves the
        # interval stale for the next pass, so its ending is never unsaid.
        self.alert(f"superseded:{name}",
                   f"⚠️ The {name} rhythm did not complete "
                   + ("an interval" if len(said) == 1 else f"{len(said)} intervals")
                   + f", and {by} is now due, so nothing continues the old work: a run is not "
                   "restarted once its next interval has come.\n" + "\n".join(said)
                   + (f"\nIts checkout was removed with what that work left: {left.summary()}. "
                      "The controller log lists all of it. " if left else
                      "\nIts checkout held nothing an accepted commit does not. ")
                   + "Provider records stay in the owner's home for its next accepted run to commit.")
        for old in stale:
            self.state.supersede_turn(runs[old][-1].turn_id, f"{SUPERSEDED_PREFIX}{by}")
        return True

    def _repair_landed(self, name):
        incident = self.state.get_incident(f"rhythm-{name}")
        return bool(incident and incident.repair_task_id
                    and self.state.tasks.get(incident.repair_task_id).status is TaskStatus.DONE)

    def _observe_rhythm_health(self, name, healthy, details, *, source="rhythm"):
        """A world rhythm's runs are its health; incident policy decides any repair."""
        rhythm = self.config.rhythms[name]
        if rhythm.repair is None:
            return
        pipeline = f"{source}-{name}"
        before = self.state.get_incident(pipeline)
        if healthy and before is None:
            return
        observed_at = datetime.now(UTC).isoformat()
        try:
            notice = self.state.observe_incident(
                pipeline=pipeline, repository=rhythm.repair, healthy=healthy, details=details,
                observed_at=observed_at, rule=self.config.incident_policy,
                automatic_repair=True, provider=self.config.provider.default_family,
                profile=self.config.provider.default_profile,
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            # Health bookkeeping must not take the rhythm worker with it; the
            # run's own hold or receipt is already recorded.
            log.error("rhythm %s health observation failed: %s", pipeline, error)
            return
        # A hold that cleared by itself, before any repair was admitted, is no
        # one's business. Each transition is said once: keyed by the pipeline
        # alone, the report of a condition with no input of its own is said
        # once per UTC day, so a repair opened in the morning would silence
        # the same day's recovery.
        unrepaired = before is not None and before.repair_task_id is None and before.status.value in {
            "healthy", "failing", "confirmed"}
        if notice and not (healthy and unrepaired):
            self.alert(f"incident:{pipeline}:{observed_at}", notice)

    def _world_changed(self, name, paths, sources=()):
        """Did paths or turn sources change since this rhythm's last accepted run?

        The cursor is that run's own candidate, not its base: what it wrote is
        in both sides of the comparison, so its writes never retrigger it,
        while anything another turn wrote since its base still counts.
        """
        last = self.state.last_world_candidate(ConversationId(f"rhythm:{name}"))
        return last is None or self._world_of(name).changed(last, paths, sources)

    def _world_of(self, name):
        """The repository a conversation rhythm is bound to."""
        return self.worlds.get(self.config.rhythms[name].input.split("/", 2)[1], self.world)

    def _watch(self, name, command, index):
        """Ask the rhythm's watch, once per interval, whether anything happened.

        The question costs no model: the agent runs the instance's executable
        in the accepted world, where the rhythm keeps its own cursor (a wake
        time it chose, the last mail it read). Exit 0 is an event and its
        output says what woke the turn; exit 1 is none. Anything else is a
        broken watch, so the interval runs no model and the operator is told:
        a probe that fails quietly looks exactly like a quiet world.
        """
        cached = self._watched.get(name)
        if cached is not None and cached[0] == index:
            return cached[1]
        try:
            world = self._world_of(name)
            done = world.execution_broker.run([command], cwd=world.root, timeout=30)
            woke = done.stdout.strip() if done.returncode == 0 else (False if done.returncode == 1 else None)
            detail = (done.stderr or done.stdout or f"exit {done.returncode}").strip()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            woke, detail = None, str(error)
        if woke is None:
            log.error("rhythm %s watch failed: %s", name, detail[-600:])
            if self.config.rhythms[name].repair is None:
                self.alert(f"watch:{name}", f"⚠️ The {name} rhythm's watch failed, so it cannot "
                           f"wake: {detail[-600:]}")
        self._observe_rhythm_health(
            name, woke is not None,
            f"Watch {command}: {detail[-600:]}" if woke is None else f"Watch {command} readable",
            source="watch",
        )
        self._watched[name] = (index, woke)
        return woke

    def _world_rhythm_lease(self):
        # Commands and the automatic dispatcher share this exclusion boundary.
        return Lease(self.state.path.parent, lock_name=self.state.path.name + ".rhythms.lock",
                     timeout_seconds=0)

    # An attempt that never reached a provider is retried on its own after this
    # long; one that ran native work waits for `/rhythm run`.

    def continue_world_rhythm(self, name, *, now=None):
        """Persist one continuation source for the ordinary budgeted rhythm worker."""
        try:
            with self._world_rhythm_lease():
                if self.state.paused():
                    return "World rhythm admission is paused."
                observed = self.world_rhythm_observations(now=now, writer_active=False)[name]
                key = observed["event"]
                if observed["progress"] in {"continuation_queued", "receipt_pending", "acceptance_pending"}:
                    return f"{key}: {observed['progress']}; awaiting the rhythm worker."
                if observed["progress"] == "recovery_held":
                    return (f"{key}: recovery held; its turn retained no provider completion. "
                            "The next controller pass ends it as interrupted; ask again then.")
                if observed["progress"] != "held":
                    return f"{key}: {observed['progress']}; no interrupted obligation to continue."
                self._queue_continuation(name, key)
                return f"{key}: continuation queued."
        except (Busy, ConversationBusy, OSError, ValueError) as error:
            return f"{name}: held; {error}"

    def continue_unreached_world_rhythms(self, *, now=None):
        """Retry held intervals whose last attempt never reached a provider.

        A usage limit or an expired login refuses the turn before any native
        work, so nothing external can have happened and the continuation
        repeats nothing. Each held rhythm is retried at most once per
        `HELD_RETRY_SECONDS`, measured from its latest attempt. An attempt that
        ran native work and was interrupted keeps its hold for explicit
        continuation. Returns the keys queued.
        """
        if self.state.paused():
            return []
        # Most passes hold nothing: look before asking for the lease, which a
        # running world rhythm keeps for as long as it runs.
        if not any(attempts[-1].state == "interrupted" and never_reached_provider(attempts[-1])
                   for name, rhythm in self.config.rhythms.items() if rhythm.mode == "conversation"
                   for attempts in rhythm_attempts(
                       self.state.rhythm_turns(ConversationId(f"rhythm:{name}"))).values()):
            return []
        now = time.time() if now is None else now
        queued = []
        try:
            with self._world_rhythm_lease():
                for name, observed in self.world_rhythm_observations(now=now, writer_active=False).items():
                    if observed["progress"] != "held" or self.state.rhythm_paused(name):
                        continue
                    key = observed["event"]
                    owner = ConversationId(f"rhythm:{name}")
                    prior = rhythm_attempts(self.state.rhythm_turns(owner))[int(key.split(":")[2])][-1]
                    if not never_reached_provider(prior):
                        continue
                    stamp = max(datetime.fromisoformat(prior.completed_at or prior.started_at).timestamp(),
                                self._continuation_failed.get(name, 0))
                    if now - stamp < self.HELD_RETRY_SECONDS:
                        continue
                    try:
                        self._queue_continuation(name, key)
                    except (ConversationBusy, OSError, ValueError) as error:
                        # This rhythm's own trouble: it waits out a backoff
                        # like a refusal, and the rhythms after it still go.
                        self._continuation_failed[name] = now
                        log.warning("world rhythm %s: continuation not queued: %s", key, error)
                        continue
                    log.info("world rhythm %s: no provider ran its last attempt; continuation queued", key)
                    queued.append(key)
        except Busy as error:
            log.debug("held world rhythm retry deferred: %s", error)
        return queued

    def _queue_continuation(self, name, key):
        """Queue one continuation of the held obligation `key` under the rhythm lease."""
        owner = ConversationId(f"rhythm:{name}")
        attempts = rhythm_attempts(self.state.rhythm_turns(owner))[int(key.split(":")[2])]
        prior = attempts[-1]
        original = next((attempt.input_text for attempt in attempts
                         if attempt.input_text != f"Scheduled {name} rhythm ({key})."), None)
        if original is None:
            procedure = self.config.procedures[self.config.rhythms[name].procedure]
            original = Path(procedure.instructions).read_text()
        # A continuation of a continuation restates the instruction once, not
        # once per attempt: a provider refusing for days must not grow the prompt.
        original = original.split(CONTINUATION_MARKER)[0]
        text = (original + CONTINUATION_MARKER + key +
                f". Previous attempt: {prior.turn_id}. "
                "Inspect retained workspace and native records before acting. "
                "External actions may already have happened; reconcile their evidence "
                "instead of repeating them blindly. Complete only what remains.")
        self.state.start_turn(owner, f"{key}:continue:{prior.turn_id}", "harness:rhythm", text)

    def run_world_rhythm(self, conversations, name, key):
        """Run/recover one obligation without overlapping a manual continuation."""
        try:
            with self._world_rhythm_lease():
                return self._run_world_rhythm(conversations, name, key)
        except Busy as error:
            log.info("world rhythm %s deferred: %s", key, error)
            return "busy"

    def _run_world_rhythm(self, conversations, name, key):
        rhythm = self.config.rhythms[name]
        procedure = self.config.procedures[rhythm.procedure]
        owner = ConversationId(f"rhythm:{name}")
        runs = rhythm_attempts(self.state.rhythm_turns(owner))
        index = int(key.split(":")[2])
        attempts = runs.get(index, [])
        prior = attempts[-1] if attempts else None
        if self.state.result_receipt(key):
            return
        if prior and prior.state == "interrupted":
            return
        # What older intervals left unfinished ends here, before this one can
        # meet their checkout.
        if not self._supersede(conversations, name, index):
            self.state.attempts.settle(Attempt(f"rhythm:{name}", model=True), "unreachable",
                                       f"{key} waits for an older interval's checkout to be retired")
            return None
        source = prior.source_event_key if prior else key
        self.state.open_conversation(owner, provider=procedure.lead_provider,
                                     profile=self.state.tasks.default_profile)
        if not attempts:
            self.state.bind_conversation_provider(owner, procedure.lead_provider, None)
        try:
            text = prior.input_text if prior else Path(procedure.instructions).read_text()
            woke = self._watched.get(name, (None, None))
            if not prior and woke[0] == index and woke[1]:
                text += f"\n\nWhat woke this run, from its watch:\n{woke[1][-4000:]}"
            result = conversations.run_turn(
                transport="rhythm", transport_key=name, source_event_key=source,
                operator_id="harness:rhythm", text=text,
                episode_input=f"Scheduled {name} rhythm ({key}).",
                allow_empty_output=True, procedure=procedure, notify_owner=rhythm.owner,
                drive_tasks=rhythm.drive_tasks,
                tool_servers=self.config.tool_servers_for(procedure=rhythm.procedure),
                reserved_rhythm=bool(prior and prior.rhythm_continuation),
            )
        except (Busy, ConversationBusy, WorldContentConflict, WorldUpdatePending,
                RuntimeExecutionError, RuntimeUnavailable, OSError, ValueError) as error:
            # A held lease stops every rhythm alike; anything else is this one's own.
            if isinstance(error, Busy):
                log.info("world rhythm %s deferred: %s", key, error)
                return "busy"
            # What the attempt left decides, not which error ended it. A
            # deferral that consumed nothing is asked again by the attempt
            # ledger, which paces it and says a lasting one. One that ended
            # the attempt is a hold like any other: read as a deferral it was
            # counted against the obligation's continuations while its health
            # went unobserved and nobody was told.
            left = self.state.turn_for_source(owner, source)
            if (isinstance(error, (ConversationBusy, WorldContentConflict, WorldUpdatePending))
                    and not (left is not None and left.state == "interrupted")):
                log.info("world rhythm %s deferred: %s", key, error)
                self.state.attempts.settle(Attempt(f"rhythm:{name}", model=True), "unreachable", str(error))
                return None
            # Keep a visible hold even when preparation failed before a source
            # could be created. Other rhythms can still use the world owner.
            if left is None:
                failed, _ = self.state.start_turn(
                    owner, source, "harness:rhythm", f"Scheduled {name} rhythm ({key}).")
                self.state.interrupt_turn(failed.turn_id, str(error))
            log.error("world rhythm %s held: %s", key, error)
            # A failed run paces the rhythm's next attempt, in this interval
            # or the next, exactly as a deferral does.
            self.state.attempts.settle(Attempt(f"rhythm:{name}", model=True), "unreachable",
                                       f"{key} held: {str(error)[-600:]}")
            self._observe_rhythm_health(name, False, f"{key} held: {str(error)[-600:]}")
            attempts = rhythm_attempts(self.state.rhythm_turns(owner)).get(index, [])
            if rhythm.repair is not None and len(attempts) <= self._HELD_CONTINUATIONS:
                return "ran"  # It continues by itself; a lasting hold reaches incident policy.
            # A refusal by every provider is retried by itself and said once a
            # day per rhythm. A hold requiring the operator has its own notice.
            held = self.state.turn_for_source(owner, source)
            retried = held is not None and never_reached_provider(held)
            notice = f"held-retrying:{name}" if retried else (
                f"held:{name}" if rhythm.repair is None else f"held:{key}")
            self.alert(notice,
                       f"⚠️ The {name} rhythm is held ({key}): {str(error)[-600:]}\n"
                       + ("No provider ran it, so it is retried every thirty minutes until one does; "
                          if retried else "Once the cause is fixed, ")
                       + f"`/rhythm run {name}` continues it. Its next interval replaces it "
                       "with a fresh run.")
            return "ran"
        self.state.attempts.settle(Attempt(f"rhythm:{name}", model=True), "moved")
        recorded = result.reply_text.strip()
        if recorded:
            log.info("world rhythm %s: reply recorded, not delivered", key)
        # Record completion independently of any notification operation.
        self.state.save_result_receipt({
            "owner": rhythm.owner, "task_id": None, "source_key": key,
            "result_text": recorded, "reply": "", "done": True,
            "recorded_only": bool(recorded
                                  and str(result.turn_id) not in self.state.notification_sources()),
            "recorded_at": time.time(),
        })
        self._observe_rhythm_health(name, True, f"{key} accepted")
        return "ran"
