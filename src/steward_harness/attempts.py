"""One rule for trying again: an owner is attempted only on an input it has not been attempted on.

An attempt reads an input it did not write. When the other side answered no,
the same input gets the same answer, so the owner is held until its input
changes. When nobody answered (contention, a deadline, the network) it waits
out a growing backoff. A hold is said to the operator once; the row that
records it survives restart, so a crash loop repeats neither the attempt nor
the report.

Rows exist only for owners whose last attempt did not succeed.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from steward_harness.git import redact_command_output

log = logging.getLogger(__name__)

Outcome = Literal["moved", "unmoved", "refused", "unreachable"]
#: Outcomes that stand until the input changes.
HELD = ("refused", "unmoved")
#: A hold on work that runs no model is tried again this often: the
#: environment can change behind an identical input (a renewed token, freed disk).
REPROBE_SECONDS = 86_400
#: The longest wait between attempts nobody answered.
BACKOFF_CAP_SECONDS = 3600
#: How the detail of a fault begins: an error that left a worker and ended the
#: controller, as distinct from an answer the work itself returned.
FAULT = "fault: "
#: Work whose input is a record it writes itself moves that input before it
#: can fault, so no hold on an input stops it. After this many faults in a
#: row it is held whatever its input.
FAULT_LIMIT = 2
#: The least wait after a fault nobody answered. Every repeat costs a start,
#: and a supervisor that bounds starts per hour turns a fast loop into an outage.
FAULT_WAIT_SECONDS = 900

DDL = """
CREATE TABLE IF NOT EXISTS attempts (
    owner TEXT PRIMARY KEY,
    input TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('unmoved', 'refused', 'unreachable')),
    detail TEXT NOT NULL,
    count INTEGER NOT NULL CHECK (count >= 1),
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL
) STRICT
"""


@dataclass(frozen=True, slots=True)
class Attempt:
    """Who would act, and on what.

    `owner` names one thing that can be attempted (`push:<ref>`,
    `apply:<turn>`, `task:<id>`); `input` is everything it reads and did not
    write. `model` says the attempt starts cognition, which is never repeated
    on a clock. `writes_input` says the work itself moves its input, as a task
    slice commits to the task record it was attempted on.
    """

    owner: str
    input: str = ""
    model: bool = False
    cause: str = ""
    writes_input: bool = False


@dataclass(frozen=True, slots=True)
class Last:
    """An owner's last attempt, which did not succeed."""

    owner: str
    input: str
    outcome: str
    detail: str
    count: int
    first_at: str
    at: float


@dataclass(frozen=True, slots=True)
class Wait:
    until: float


@dataclass(frozen=True, slots=True)
class Hold:
    detail: str


class Held(Exception):
    """This owner is not attempted now: held on its input, waiting, or already running."""

    def __init__(self, message: str, refused: bool = False) -> None:
        super().__init__(message)
        #: The other side answered no to this input; waiting will not change it.
        self.refused = refused


def backoff(count: int) -> float:
    return min(2.0 ** min(count, 12), BACKOFF_CAP_SECONDS)


def unreachable(error: BaseException) -> bool:
    """Whether nobody answered. Everything else is a refusal: failing closed is a hold, not a loop."""
    return bool(getattr(error, "unreachable", False)) or isinstance(
        error, (TimeoutError, ConnectionError, subprocess.TimeoutExpired))


def decide(attempt: Attempt, last: Last | None, now: float,
           spent: int = 0, limit: int = 8) -> Wait | Hold | None:
    """Why this attempt must not run now, or None when it may."""
    faulted = last is not None and last.detail.startswith(FAULT)
    if faulted and attempt.writes_input and last.count >= FAULT_LIMIT:
        return Hold(last.detail)
    if last is not None and last.input == attempt.input:
        if last.outcome in HELD and (attempt.model or now - last.at <= REPROBE_SECONDS):
            return Hold(last.detail)
        wait = backoff(last.count)
        if faulted:
            wait = max(wait, FAULT_WAIT_SECONDS)
        if last.outcome == "unreachable" and now < last.at + wait:
            return Wait(last.at + wait)
    if attempt.model and spent >= limit:
        return Hold(f"{spent} model starts since {attempt.cause}")
    return None


class Attempts:
    """The durable record of unsuccessful attempts, beside the state it guards."""

    def __init__(self, state) -> None:
        self._state = state
        #: Set when the controller is stopping. A drain takes in-flight
        #: children with it, so a failure seen from then on established nothing.
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._notice_lock = threading.RLock()
        self._running: set[str] = set()
        #: Per owner, the day of a lasting wait this process already said
        #: again. The receipt is the memory; this only spares asking it hourly.
        self._restated: dict[str, str] = {}

    def _rows(self, where: str = "", *arguments: str) -> list[Last]:
        with self._state.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM attempts {where} ORDER BY first_at, owner", arguments).fetchall()
        return [Last(row["owner"], row["input"], row["outcome"], row["detail"], row["count"],
                     row["first_at"], datetime.fromisoformat(row["last_at"]).timestamp())
                for row in rows]

    def last(self, owner: str) -> Last | None:
        return next(iter(self._rows("WHERE owner=?", owner)), None)

    def held(self) -> list[Last]:
        """Every owner standing on a refusal, oldest first."""
        return self._rows("WHERE outcome IN ('refused', 'unmoved')")

    def waiting_rhythms(self) -> list[tuple[Last, float]]:
        """Failed rhythms whose next attempt is still paced by this ledger."""
        waiting = []
        now = time.time()
        for last in self._rows("WHERE owner LIKE 'rhythm:%' AND outcome='unreachable'"):
            verdict = decide(Attempt(last.owner, model=True), last, now)
            if isinstance(verdict, Wait):
                waiting.append((last, verdict.until))
        return waiting

    def verdict(self, attempt: Attempt) -> Wait | Hold | None:
        return decide(attempt, self.last(attempt.owner), time.time())

    def due(self, attempt: Attempt) -> bool:
        return self.verdict(attempt) is None

    def settle(self, attempt: Attempt, outcome: Outcome, detail: str = "", *,
               report_hold: bool = True, fault: bool = False) -> None:
        """Record how an attempt ended, and say a new hold once.

        `fault` says the work did not end at all: an error left its worker.
        Faults in a row are counted across inputs.
        """
        previous = self.last(attempt.owner)
        if outcome == "moved":
            if previous is not None:
                self.release(attempt.owner)
            return
        if self.stopping.is_set():
            return
        # Nobody answering is a fact about the other side, so its count runs
        # across inputs; a refusal is a fact about one input.
        repeated = (previous is not None and previous.outcome == outcome
                    and (outcome == "unreachable" or previous.input == attempt.input))
        detail = redact_command_output(detail, tail=True) or outcome
        owner = attempt.owner
        twice = False
        if fault:
            detail = FAULT + detail
            again = previous is not None and previous.detail.startswith(FAULT)
            twice = again and attempt.writes_input and previous.count + 1 == FAULT_LIMIT
            if again and attempt.writes_input:
                # Held from here whatever it was: the hold is what /status lists.
                outcome = "refused"
            repeated = again and (repeated or attempt.writes_input)
        count = previous.count + 1 if repeated else 1
        now = datetime.fromtimestamp(time.time(), UTC).isoformat()
        first_at = previous.first_at if repeated else now
        notice, identity = None, f"{attempt.input}:{first_at}"
        if twice and report_hold:
            notice = (
                f"⚠️ Held {owner}: it ended the controller {count} times in a row, last with {detail}\n"
                "Its input moved in between, so it is held whatever its input, "
                f"until `/retry {owner}`.")
        elif outcome in HELD and not repeated and report_hold:
            notice = (
                f"⚠️ Held {owner}: {detail}\n"
                + (f"Caused by {attempt.cause}. " if attempt.cause else "")
                + "It is not attempted again until its input changes"
                + ("" if attempt.model else ", or once a day")
                + f", or `/retry {owner}`.")
        elif outcome == "unreachable" and backoff(count) == BACKOFF_CAP_SECONDS:
            # Said when the wait first reaches its cap, and then once a day
            # for as long as nobody answers: a wait that was said once and
            # goes on for a week is otherwise a week of silence.
            days = int((time.time() - datetime.fromisoformat(first_at).timestamp()) // REPROBE_SECONDS)
            again = f"{first_at}:day{days}"
            first = backoff(count - 1) < BACKOFF_CAP_SECONDS
            if first or (days and self._restated.get(owner) != again):
                notice = (
                    f"⚠️ {owner} has {'' if first else 'still '}had no answer in {count} attempts "
                    f"since {first_at[:16]}Z: {detail}\n"
                    f"It is still tried every hour, or at once on `/retry {owner}`.")
                if not first:
                    identity = self._restated[owner] = again
        with self._state.connect(write=True) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                (owner, attempt.input, outcome, detail, count, first_at, now))

            if notice:
                connection.execute(
                    "INSERT OR REPLACE INTO attempt_notices VALUES (?, ?, ?)",
                    (owner, identity, notice))
        if notice:
            self.flush_reports()

    def flush_reports(self) -> None:
        """Finish receipt writes interrupted after the attempt was recorded."""
        with self._notice_lock:
            with self._state.connect() as connection:
                pending = connection.execute("SELECT * FROM attempt_notices").fetchall()
            for owner, identity, notice in pending:
                self.report(owner, notice, identity)
                with self._state.connect(write=True) as connection:
                    connection.execute("DELETE FROM attempt_notices WHERE owner=? AND identity=?",
                                       (owner, identity))

    @contextmanager
    def attempting(self, attempt: Attempt, *, report_hold: bool = True) -> Iterator[None]:
        """Run the body as one attempt: refused while held, settled by how it ends."""
        with self._lock:
            if attempt.owner in self._running:
                raise Held(f"{attempt.owner} is already being attempted")
            self._running.add(attempt.owner)
        try:
            verdict = self.verdict(attempt)
            if isinstance(verdict, Hold):
                raise Held(f"{attempt.owner} is held: {verdict.detail}", refused=True)
            if verdict is not None:
                raise Held(f"{attempt.owner} waits {verdict.until - time.time():.0f}s "
                           "after an attempt nobody answered")
            try:
                yield
            except Exception as error:
                self.settle(attempt, "unreachable" if unreachable(error) else "refused",
                            f"{type(error).__name__}: {error}", report_hold=report_hold)
                raise
            self.settle(attempt, "moved")
        finally:
            with self._lock:
                self._running.discard(attempt.owner)

    def release(self, owner: str) -> bool:
        """Forget an owner's last attempt, so it is attempted again."""
        with self._state.connect(write=True) as connection:
            return connection.execute("DELETE FROM attempts WHERE owner=?", (owner,)).rowcount > 0

    def report(self, owner: str, text: str, input: str | None = None) -> bool:
        """Tell the operator once per owner and input, without a model.

        A condition with no input of its own is said once per UTC day. The
        receipt is the memory: the result lane delivers it to the operator
        route, and a restart finds it already written. A watcher that hands
        its findings to cognition fails exactly when cognition does.
        """
        key = f"hold:{owner}:{int(time.time() // 86_400) if input is None else input}"
        with self._notice_lock:
            if self._state.result_receipt(key):
                return False
            log.warning("operator report %s: %s", owner, text)
            text = text[:3500]
            self._state.save_result_receipt({"owner": None, "task_id": None, "source_key": key,
                                             "result_text": text, "reply": text})
        return True
