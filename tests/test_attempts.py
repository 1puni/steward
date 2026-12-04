"""An owner is attempted again only on an input it has not been attempted on."""
from __future__ import annotations

import sqlite3
import time

import pytest

from steward_harness import attempts as attempts_module
from steward_harness.attempts import Attempt, Held, Hold, Last, Wait, decide
from steward_harness.daemon import KernelCommands
from steward_harness.lease import Busy
from steward_harness.state import SCHEMA_EPOCH, StateDatabase
from state_fixtures import reports


def _last(attempt: Attempt, outcome: str, *, at: float = 0.0, count: int = 1) -> Last:
    return Last(attempt.owner, attempt.input, outcome, "remote refused", count, "", at)


def test_a_refusal_stands_until_the_input_changes() -> None:
    push = Attempt("push:tasks/a", "sha-1")
    assert decide(push, None, now=0) is None
    assert decide(push, _last(push, "refused"), now=60) == Hold("remote refused")
    assert decide(Attempt("push:tasks/a", "sha-2"), _last(push, "refused"), now=60) is None


def test_only_work_without_a_model_is_probed_again_after_a_day() -> None:
    push = Attempt("push:tasks/a", "sha-1")
    slice_ = Attempt("task:a", "sha-1", model=True)
    assert decide(push, _last(push, "refused"), now=86_401) is None
    assert decide(slice_, _last(slice_, "unmoved"), now=86_401 * 30) == Hold("remote refused")


def test_nobody_answering_waits_longer_each_time_and_never_holds() -> None:
    fetch = Attempt("world:remote", "head")
    waits = [decide(fetch, _last(fetch, "unreachable", at=1000.0, count=count), now=1000.5)
             for count in (1, 5, 40)]
    assert waits == [Wait(1002.0), Wait(1032.0), Wait(4600.0)]
    assert decide(fetch, _last(fetch, "unreachable", at=1000.0, count=40), now=4600.0) is None
    # A changed input is new information about this owner; it does not wait.
    assert decide(Attempt("world:remote", "moved"), _last(fetch, "unreachable", at=1000.0), now=1000.5) is None


def test_a_model_attempt_is_held_once_its_cause_has_spent_its_starts() -> None:
    turn = Attempt("task:a", "sha", model=True, cause="clock:rem:20783")
    assert decide(turn, None, 0, spent=7, limit=8) is None
    assert decide(turn, None, 0, spent=8, limit=8) == Hold("8 model starts since clock:rem:20783")
    assert decide(Attempt("push:tasks/a", "sha"), None, 0, spent=8, limit=8) is None


def test_a_hold_is_reported_once_across_two_restarts(tmp_path) -> None:
    push = Attempt("push:refs/heads/tasks/a", "sha-1")
    for _restart in range(3):
        state = StateDatabase(tmp_path / "state.db")
        if state.attempts.due(push):
            state.attempts.settle(push, "refused", "remote refused: file is 186 MB")
        assert not state.attempts.due(push)
    [text] = reports(state)
    assert "Held push:refs/heads/tasks/a: remote refused: file is 186 MB" in text
    assert "/retry push:refs/heads/tasks/a" in text
    [held] = state.attempts.held()
    assert (held.owner, held.count) == (push.owner, 1), "the refused input was attempted once"

    # The daily probe that is refused again is the same hold, not a new one.
    state.attempts.settle(push, "refused", "remote refused: file is 186 MB")
    assert len(reports(state)) == 1 and state.attempts.held()[0].count == 2

    # A changed input is attempted, and what it is refused for is a new hold.
    moved = Attempt(push.owner, "sha-2")
    assert state.attempts.due(moved)
    state.attempts.settle(moved, "refused", "remote refused: file is 190 MB")
    assert len(reports(state)) == 2


def test_success_forgets_the_owner_and_a_later_hold_is_said_again(tmp_path) -> None:
    state = StateDatabase(tmp_path / "state.db")
    apply = Attempt("apply:turn-1", "candidate:head:dirty", model=True)
    state.attempts.settle(apply, "refused", "dirty path notes.md")
    state.attempts.settle(apply, "moved")
    assert state.attempts.last(apply.owner) is None and state.attempts.due(apply)
    state.attempts.settle(apply, "refused", "dirty path notes.md")
    assert len(reports(state)) == 2


def test_crash_between_settlement_and_receipt_recovers_the_notice(tmp_path, monkeypatch):
    state = StateDatabase(tmp_path / "state.db")
    attempt = Attempt("push:tasks/a", "head")
    def crash(*args):
        raise OSError("receipt disk full")
    monkeypatch.setattr(state.attempts, "report", crash)
    with pytest.raises(OSError):
        state.attempts.settle(attempt, "refused", "permission denied")
    reopened = StateDatabase(state.path)
    assert not reopened.attempts.due(attempt)
    reopened.attempts.flush_reports()
    reopened.attempts.flush_reports()
    assert len(reports(reopened)) == 1


def test_an_attempt_settles_by_how_its_body_ends(tmp_path) -> None:
    state = StateDatabase(tmp_path / "state.db")
    attempt = Attempt("apply:turn-1", "fingerprint", model=True)
    ran = []

    with pytest.raises(Busy):
        with state.attempts.attempting(attempt):
            raise Busy("lease held")
    assert state.attempts.last(attempt.owner).outcome == "unreachable"
    assert state.attempts.held() == [] and reports(state) == []

    state.attempts.release(attempt.owner)
    with pytest.raises(ValueError):
        with state.attempts.attempting(attempt):
            raise ValueError("neither side can use this")
    assert state.attempts.last(attempt.owner).outcome == "refused"

    with pytest.raises(Held, match="neither side can use this"):
        with state.attempts.attempting(attempt):
            ran.append("held work ran")
    assert ran == []

    with state.attempts.attempting(Attempt(attempt.owner, "changed", model=True)):
        # The same owner is never attempted twice at once.
        with pytest.raises(Held, match="already being attempted"):
            with state.attempts.attempting(Attempt(attempt.owner, "changed", model=True)):
                ran.append("a second copy ran")
    assert ran == [] and state.attempts.last(attempt.owner) is None


def test_repeated_silence_is_reported_once_when_the_wait_reaches_an_hour(tmp_path) -> None:
    state = StateDatabase(tmp_path / "state.db")
    for count in range(1, 15):
        # The input moving does not reset how long nobody has answered.
        state.attempts.settle(Attempt("world:remote", f"head-{count}"), "unreachable", "fetch timed out")
        assert len(reports(state)) == (1 if count >= 12 else 0)
    assert "world:remote has had no answer in 12 attempts" in reports(state)[0]
    assert state.attempts.held() == []


def test_a_wait_nobody_answers_is_said_again_once_a_day(tmp_path, monkeypatch) -> None:
    import steward_harness.attempts as ledger

    state = StateDatabase(tmp_path / "state.db")
    attempt = Attempt("rhythm:inbox", "rhythm:inbox:7", model=True)
    for _ in range(14):
        state.attempts.settle(attempt, "unreachable", "checkout could not be prepared")
    assert len(reports(state)) == 1
    clock = time.time()
    for day in (1, 2):
        monkeypatch.setattr(ledger.time, "time", lambda: clock + day * 86_400 + 60)
        for _ in range(3):  # Still asked every hour; said once for the day.
            state.attempts.settle(attempt, "unreachable", "checkout could not be prepared")
        assert len(reports(state)) == 1 + day
    assert "rhythm:inbox has still had no answer in 18 attempts" in reports(state)[-1]
    # A restart forgets nothing: the receipt already says today's.
    StateDatabase(tmp_path / "state.db").attempts.settle(attempt, "unreachable", "checkout could not be prepared")
    assert len(reports(state)) == 3


def test_a_failure_seen_while_stopping_establishes_nothing(tmp_path) -> None:
    state = StateDatabase(tmp_path / "state.db")
    state.attempts.stopping.set()
    state.attempts.settle(Attempt("push:tasks/a", "sha"), "refused", "killed by signal")
    assert state.attempts.last("push:tasks/a") is None and reports(state) == []


def test_a_condition_without_an_input_is_reported_once_a_day(tmp_path, monkeypatch) -> None:
    state = StateDatabase(tmp_path / "state.db")
    clock = [86_400.0 * 100]
    monkeypatch.setattr(attempts_module.time, "time", lambda: clock[0])
    assert state.attempts.report("storage", "disk below the reserve")
    clock[0] += 7200
    # A restart inside the day finds the receipt already written.
    assert not StateDatabase(tmp_path / "state.db").attempts.report("storage", "disk below the reserve")
    clock[0] += 86_400
    assert state.attempts.report("storage", "disk below the reserve")
    assert len(reports(state)) == 2


def test_status_lists_holds_and_retry_releases_one(tmp_path) -> None:
    state = StateDatabase(tmp_path / "state.db")
    commands = object.__new__(KernelCommands)
    commands.state = state
    push = Attempt("push:refs/heads/tasks/a", "sha-1")
    state.attempts.settle(push, "refused", "remote refused")
    assert [hold.owner for hold in state.attempts.held()] == [push.owner]
    assert "will be attempted again" in commands("retry", push.owner, 1, 0, 7)
    assert state.attempts.due(push)
    assert "Nothing is held" in commands("retry", push.owner, 1, 0, 7)
    assert commands("retry", None, 1, 0, 7).startswith("Usage")


def test_the_table_joins_an_existing_database_without_an_epoch_change(tmp_path) -> None:
    path = tmp_path / "state.db"
    StateDatabase(path)
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE attempts")  # A database created by the previous release.
    state = StateDatabase(path)
    state.attempts.settle(Attempt("push:tasks/a", "sha"), "refused", "no")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT epoch FROM steward_schema").fetchone()[0] == SCHEMA_EPOCH
        assert connection.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1


def test_a_fault_on_each_new_release_is_not_a_hold_for_work_that_does_not_move_its_input(tmp_path) -> None:
    """A rhythm attempted on the release faults once per release; a deploy is still its fresh try."""
    from steward_harness.state import StateDatabase
    state = StateDatabase(tmp_path / "state.db")
    for release in ("release-1", "release-2", "release-3"):
        rhythm = Attempt("rhythm:world", release, model=True)
        assert state.attempts.due(rhythm)
        state.attempts.settle(rhythm, "refused", "ValueError: broken", fault=True)
        assert not state.attempts.due(rhythm), "the same release is not tried again"
    task = Attempt("task:a", "revision-1", model=True, writes_input=True)
    state.attempts.settle(task, "refused", "ValueError: broken", fault=True)
    moved = Attempt("task:a", "revision-2", model=True, writes_input=True)
    assert state.attempts.due(moved)
    state.attempts.settle(moved, "refused", "ValueError: broken", fault=True)
    assert not state.attempts.due(Attempt("task:a", "revision-3", model=True, writes_input=True))
