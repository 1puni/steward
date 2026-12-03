"""A world rhythm is an ordinary world turn, once per interval, reported to its owner."""

from __future__ import annotations

import sqlite3
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from steward_harness.config.schema import StewardConfig
from steward_harness.daemon import StewardDaemon
from state_fixtures import reports
from steward_harness.lease import Busy
from steward_harness.procedures import Procedures
from steward_harness.cognition import NO_PROVIDER_PREFIX
from steward_harness.runtime.contracts import RuntimeExecutionError, RuntimeUnavailable
from steward_harness.state import ConversationBusy, ConversationId
from steward_harness.world.turn_checkpoint import WorldContentConflict, WorldUpdatePending
from test_world_durability import Crash, EditingCognition, runtime

DAY = 86400
NOW = DAY * 20 + 3600


@pytest.fixture(autouse=True)
def _the_wall_clock_is_in_interval_twenty(monkeypatch):
    """Attempts are stamped by the wall clock, and these tests name interval 20.

    An interval that is over no longer stands in front of the current one, so
    a backoff measured from an attempt's real timestamp must not also move the
    rhythm's clock fifty years of intervals on. Wall-clock times read as NOW;
    a test that passes its own small `now` still moves between intervals.
    """
    import steward_harness.procedures as module
    real = module.interval
    monkeypatch.setattr(module, "interval",
                        lambda rhythms, name, now: real(rhythms, name, NOW if now > 10 ** 9 else now))


def _config(root, world_root):
    instructions = root / "sleep.md"
    instructions.write_text("Consolidate the world. Do not commit; the harness accepts the world.\n")
    workdir = root / "work"
    workdir.mkdir(exist_ok=True)
    return StewardConfig.model_validate({
        "identity": {"name": "test", "slug": "test"},
        "provider": {"state_db": str(root / "state.db"), "workdir": str(workdir),
                     "fallback_families": []},
        "world": {"root": str(world_root)},
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"operator": 3}},
        "procedures": {"sleep": {"instructions": str(instructions), "provider": "codex",
                                 "model": {"model": "night-model", "effort": "high"},
                                 "access": "workspace-write"}},
        "rhythms": {"sleep": {"schedule": DAY, "procedure": "sleep", "input": "world",
                              "owner": "telegram:3"}},
    })


def _rhythm(tmp_path, cognition=None):
    state, checkpoint, service, cognition = runtime(tmp_path, cognition)
    config = _config(tmp_path, checkpoint.world.root)
    return config, state, checkpoint, service, cognition, Procedures(config, state, {})


def test_a_conversation_in_the_world_is_told_the_harness_commits_its_edits(tmp_path):
    """The same acceptance makes the commit whatever started the turn."""
    seen = []
    state, checkpoint, service, cognition = runtime(tmp_path, EditingCognition(before_return=seen.append))
    for transport in ("telegram", "desk"):
        service.run_turn(transport=transport, transport_key="3", source_event_key="update-1",
                         operator_id="7", text="Note the decision.")
        prompt = seen[-1].prompt
        assert prompt.count("the harness commits the edits you\nleave uncommitted") == 1
        assert "delete freely" not in prompt
    # The edit it left uncommitted is in the accepted commit, with its reply.
    world = checkpoint.world.root
    show = subprocess.run(["git", "-C", str(world), "log", "--stat", "--format=%B", "-2"],
                          capture_output=True, text=True, check=True).stdout
    assert "decision.md" in show and "Reply:\nInvestigation saved." in show


def test_world_rhythm_runs_once_per_interval_as_a_world_turn(tmp_path):
    seen = []
    config, state, checkpoint, service, cognition, procedures = _rhythm(
        tmp_path, EditingCognition(before_return=seen.append))
    due = list(procedures.due_world_rhythms(now=NOW))
    assert due == [("sleep", "rhythm:sleep:20")]
    procedures.run_world_rhythm(service, *due[0])

    # An ordinary accepted world turn, with the procedure's model (no fallback is configured).
    assert (checkpoint.world.root / "decision.md").exists()
    request = seen[0]
    assert request.model.model == "night-model" and request.provider_order == ("codex",)
    assert request.sandbox_mode == "workspace-write"
    assert "Consolidate the world." in request.prompt and "TASK_PROPOSAL" not in request.prompt
    # It is told that nothing is sent unless it asks.
    assert request.prompt.count('operation="notify"') == 1
    assert request.prompt.count("Final replies from automatic runs are recorded only.") == 1
    # It is told which conversation its notifications reach.
    assert "This run's owner is the\nconversation telegram:3." in request.prompt
    # History is the world's Git, not a section of its files.
    assert "The world is Git." in request.prompt and "delete freely" in request.prompt
    # The harness points at the workspace's entry files once; the procedure adds its own text.
    assert request.prompt.count("Read AGENTS.md and README.md") == 1
    assert request.prompt.count("AGENTS.md") == 1 and request.prompt.count("README.md") == 2
    # A rhythm receives a notification capability; it cannot admit tasks.
    assert request.task_call_socket is not None
    assert state.tasks.all() == []
    # Its reply asked to notify no one: recorded, not sent.
    receipt = state.result_receipt("rhythm:sleep:20")
    assert receipt["owner"] == "telegram:3" and receipt["done"] and receipt["recorded_only"]
    assert receipt["reply"] == "" and receipt["result_text"].startswith("Investigation saved.")

    assert list(procedures.due_world_rhythms(now=NOW + 600)) == []
    # A restarted controller reads the same settled interval.
    state, checkpoint, service, cognition = runtime(tmp_path, cognition)
    restarted = Procedures(config, state, {})
    assert list(restarted.due_world_rhythms(now=NOW + 600)) == []
    assert list(restarted.due_world_rhythms(now=NOW + DAY)) == [("sleep", "rhythm:sleep:21")]
    assert cognition.calls == 1
    # The world carries the night's work; the next interval does not resume its session.
    assert state.lineage(ConversationId("rhythm:sleep")).provider_session_id == "session"
    restarted.run_world_rhythm(service, "sleep", "rhythm:sleep:21")
    assert cognition.calls == 2 and seen[-1].provider_session_id is None


def test_crash_after_acceptance_replays_the_turn_without_repeating_cognition(tmp_path, monkeypatch):
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path)

    def crash(_receipt):
        raise Crash

    monkeypatch.setattr(state, "save_result_receipt", crash)
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    monkeypatch.undo()
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    procedures = Procedures(config, state, {})
    assert list(procedures.due_world_rhythms(now=NOW)) == [("sleep", "rhythm:sleep:20")]
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 1
    assert state.result_receipt("rhythm:sleep:20")["result_text"].startswith("Investigation saved.")


def test_a_failed_interval_is_held_until_its_next_interval_is_due_and_is_then_over(tmp_path):
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise RuntimeExecutionError("provider failed")

    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, Failing())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert list(procedures.due_world_rhythms(now=NOW)) == []
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "held"
    # A run that did not succeed is not restarted on a later day: the next
    # interval is the obligation, and the old one is named as over.
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("sleep", "rhythm:sleep:21")]
    tomorrow = procedures.world_rhythm_observations(now=NOW + DAY)["sleep"]
    assert tomorrow["progress"] == "overdue" and tomorrow["superseding"] == ["rhythm:sleep:20"]
    assert not (checkpoint.world.root / "decision.md").exists()


def test_an_attempt_no_provider_ran_is_continued_by_itself_after_a_backoff(tmp_path):
    """A usage limit or an expired login refuses the turn before native work.

    Nothing external can have happened, so the controller queues the same
    continuation `/rhythm run` would, once the backoff since the attempt has
    passed. Polling inside the backoff queues nothing, so a provider that
    keeps refusing is asked at most twice an hour, not every pass.
    """
    class Unavailable(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            raise RuntimeUnavailable(f"{NO_PROVIDER_PREFIX}: codex: unavailable: usage limit")

    config, state, checkpoint, service, cognition, _ = _rhythm(tmp_path, Unavailable())
    alerts = []
    procedures = Procedures(config, state, {}, world=checkpoint.world,
                            alert=lambda key, text: alerts.append((key, text)))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    [(key, text)] = alerts
    assert key == "held-retrying:sleep" and "retried every thirty minutes" in text
    real = time.time()
    assert procedures.world_rhythm_observations(now=real)["sleep"]["progress"] == "held"
    assert procedures.continue_unreached_world_rhythms(now=real) == []
    assert procedures.world_rhythm_observations(now=real)["sleep"]["progress"] == "held"

    later = real + Procedures.HELD_RETRY_SECONDS + 1
    assert procedures.continue_unreached_world_rhythms(now=later) == ["rhythm:sleep:20"]
    observed = procedures.world_rhythm_observations(now=later)["sleep"]
    assert observed["progress"] == "continuation_queued" and observed["eligible"]
    assert list(procedures.due_world_rhythms(now=later)) == [("sleep", "rhythm:sleep:20")]
    # Queued once: the next pass finds the continuation, not a second one.
    assert procedures.continue_unreached_world_rhythms(now=later) == []
    turns = state.rhythm_turns(ConversationId("rhythm:sleep"))
    assert [turn.source_event_key for turn in turns] == [
        "rhythm:sleep:20", f"rhythm:sleep:20:continue:{turns[0].turn_id}"]
    assert "Consolidate the world." in turns[1].input_text and "Continue the open obligation" in turns[1].input_text
    # The rhythm pass runs it through the same path as the explicit command.
    procedures.advance_rhythms(now=later)
    assert cognition.calls == 1  # Still refusing: the retry is a queued source, not a provider call here.
    # The provider refuses the continuation too; the next retry restates the
    # instruction once rather than nesting one continuation inside another.
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 2
    assert procedures.world_rhythm_observations(now=later)["sleep"]["progress"] == "held"
    again = later + Procedures.HELD_RETRY_SECONDS + 1
    assert procedures.continue_unreached_world_rhythms(now=again) == ["rhythm:sleep:20"]
    turns = state.rhythm_turns(ConversationId("rhythm:sleep"))
    assert turns[-1].source_event_key == f"rhythm:sleep:20:continue:{turns[1].turn_id}"
    assert turns[-1].input_text.count("Continue the open obligation") == 1
    assert turns[-1].input_text.startswith(turns[1].input_text.split("\n\nContinue")[0])


def test_a_hold_needing_the_operator_alerts_after_a_self_retrying_one(tmp_path):
    """The daily quiet belongs to the hold that retries by itself, not to the rhythm.

    The retry reaches a provider, runs native work and fails: that hold waits
    for `/rhythm run`, and the operator must hear it the same day.
    """
    class RefusedThenFailing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeUnavailable(f"{NO_PROVIDER_PREFIX}: codex: unavailable: usage limit")
            request()
            raise RuntimeExecutionError("provider failed")

    config, state, checkpoint, service, cognition, _ = _rhythm(tmp_path, RefusedThenFailing())
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    later = time.time() + Procedures.HELD_RETRY_SECONDS + 1
    assert procedures.continue_unreached_world_rhythms(now=later) == ["rhythm:sleep:20"]
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 2
    [refused, failed] = reports(state)
    assert "retried every thirty minutes" in refused
    assert "provider failed" in failed and "Once the cause is fixed" in failed
    # The second hold ran native work, so nothing continues it but the operator.
    assert procedures.continue_unreached_world_rhythms(now=later + DAY) == []


def test_one_rhythm_that_cannot_queue_does_not_stop_the_next(tmp_path):
    """Each held rhythm's trouble is its own, and it backs off like a refusal."""
    class Unavailable(EditingCognition):
        def run(self, request, *, execution_id=None):
            raise RuntimeUnavailable(f"{NO_PROVIDER_PREFIX}: codex: unavailable: usage limit")

    state, checkpoint, service, cognition = runtime(tmp_path, Unavailable())
    base = _config(tmp_path, checkpoint.world.root).model_dump()
    config = StewardConfig.model_validate({**base, "rhythms": {
        "dream": {**base["rhythms"]["sleep"]}, "sleep": {**base["rhythms"]["sleep"]}}})
    procedures = Procedures(config, state, {})
    procedures.run_world_rhythm(service, "dream", "rhythm:dream:20")
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    later = time.time() + Procedures.HELD_RETRY_SECONDS + 1
    queue, failures = procedures._queue_continuation, []
    def first_fails(name, key):
        if name == "dream":
            failures.append(key)
            raise OSError("instructions unreadable")
        queue(name, key)
    procedures._queue_continuation = first_fails
    assert procedures.continue_unreached_world_rhythms(now=later) == ["rhythm:sleep:20"]
    assert failures == ["rhythm:dream:20"]
    # The failure advanced dream's own backoff: the next poll does not ask again.
    assert procedures.continue_unreached_world_rhythms(now=later + 60) == []
    assert failures == ["rhythm:dream:20"]
    procedures._queue_continuation = queue
    again = later + Procedures.HELD_RETRY_SECONDS + 1
    assert procedures.continue_unreached_world_rhythms(now=again) == ["rhythm:dream:20"]


def test_nothing_held_asks_for_no_lease_and_a_busy_lease_is_not_news(tmp_path, caplog):
    class Unavailable(EditingCognition):
        def run(self, request, *, execution_id=None):
            raise RuntimeUnavailable(f"{NO_PROVIDER_PREFIX}: codex: unavailable: usage limit")

    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, Unavailable())
    def busy():
        raise Busy("a world rhythm is running")
    procedures._world_rhythm_lease = busy
    with caplog.at_level("DEBUG", logger="steward_harness.procedures"):
        assert procedures.continue_unreached_world_rhythms(now=time.time()) == []
        assert not caplog.records  # Nothing held: the lease was never asked for.
        del procedures._world_rhythm_lease
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
        procedures._world_rhythm_lease = busy
        caplog.clear()
        later = time.time() + Procedures.HELD_RETRY_SECONDS + 1
        assert procedures.continue_unreached_world_rhythms(now=later) == []
    assert [record.levelname for record in caplog.records
            if "retry deferred" in record.message] == ["DEBUG"]


def test_a_preparation_failure_waits_for_the_operator_as_its_alert_says(tmp_path):
    """An unreadable instructions file fails the same way on every retry."""
    config, state, checkpoint, service, cognition, _ = _rhythm(tmp_path)
    alerts = []
    procedures = Procedures(config, state, {}, alert=lambda key, text: alerts.append((key, text)))
    instructions = Path(config.procedures["sleep"].instructions)
    saved = instructions.read_text()
    instructions.unlink()
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    [(key, text)] = alerts
    assert key == "held:sleep"
    assert "Once the cause is fixed" in text and "retried" not in text
    instructions.write_text(saved)
    later = time.time() + DAY
    assert procedures.world_rhythm_observations(now=later)["sleep"]["progress"] == "held"
    assert procedures.continue_unreached_world_rhythms(now=later) == []
    assert len(state.rhythm_turns(ConversationId("rhythm:sleep"))) == 1


def test_a_paused_rhythm_is_not_continued_by_itself(tmp_path):
    class Unavailable(EditingCognition):
        def run(self, request, *, execution_id=None):
            raise RuntimeUnavailable(f"{NO_PROVIDER_PREFIX}: codex: unavailable: usage limit")

    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, Unavailable())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    later = time.time() + Procedures.HELD_RETRY_SECONDS + 1
    state.set_rhythm_paused("sleep", True)
    assert procedures.continue_unreached_world_rhythms(now=later) == []
    state.set_rhythm_paused("sleep", False)
    state.set_paused(True)
    assert procedures.continue_unreached_world_rhythms(now=later) == []
    state.set_paused(False)
    assert procedures.continue_unreached_world_rhythms(now=later) == ["rhythm:sleep:20"]


def test_an_attempt_that_ran_native_work_keeps_its_hold_for_explicit_continuation(tmp_path):
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise RuntimeExecutionError("provider failed")

    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, Failing())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    later = time.time() + DAY
    assert procedures.continue_unreached_world_rhythms(now=later) == []
    procedures.advance_rhythms(now=later)
    assert procedures.world_rhythm_observations(now=later)["sleep"]["progress"] == "held"
    assert len(state.rhythm_turns(ConversationId("rhythm:sleep"))) == 1


def test_a_held_interval_from_another_schedule_is_not_the_obligation(tmp_path):
    """An index means what the schedule configured now says it means.

    `rhythm:sleep:20` is captured under `schedule: DAY`. If the rhythm's
    `schedule` is reconfigured afterward, nothing stores what the index meant
    when it was captured, and the held interval used to be reread, and
    displayed, as the twentieth bucket of the new schedule. The obligation is
    the current interval of the current schedule; the old hold is not it.
    """
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise RuntimeExecutionError("provider failed")

    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, Failing())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    before = procedures.world_rhythm_observations(now=NOW)["sleep"]
    assert before["progress"] == "held" and before["due_at"] == 20 * DAY

    reconfigured = config.model_copy(update={"rhythms": {
        **config.rhythms, "sleep": config.rhythms["sleep"].model_copy(update={"schedule": DAY * 12})}})
    rescaled = Procedures(reconfigured, state, {})
    after = rescaled.world_rhythm_observations(now=NOW + DAY)["sleep"]
    assert after["event"] == "rhythm:sleep:1" and after["progress"] == "overdue"
    assert list(rescaled.due_world_rhythms(now=NOW + DAY)) == [("sleep", "rhythm:sleep:1")]
    # The held interval is older work though its index, 20, is the larger:
    # it is said to be over, and the run that replaces it does not meet or
    # commit what it left in the rhythm's checkout.
    assert after["superseding"] == ["rhythm:sleep:20"]
    workspace = checkpoint.workspace(ConversationId("rhythm:sleep").workspace)
    (workspace / "left-by-the-dead-run.md").write_text("partial\n")
    seen = []
    state, checkpoint, service, success = runtime(tmp_path, EditingCognition(
        before_return=lambda request: seen.append(sorted(path.name for path in request.cwd.iterdir()))))
    alerts = []
    rescaled = Procedures(reconfigured, state, {}, world=checkpoint.world,
                          alert=lambda key, text: alerts.append(key))
    rescaled.run_world_rhythm(service, "sleep", "rhythm:sleep:1")
    assert state.result_receipt("rhythm:sleep:1") and alerts == ["superseded:sleep"]
    assert seen == [[name for name in seen[0] if name != "left-by-the-dead-run.md"]]
    tracked = subprocess.run(["git", "-C", str(checkpoint.world.root), "ls-files"],
                             capture_output=True, text=True, check=True).stdout
    assert "left-by-the-dead-run.md" not in tracked
    assert state.rhythm_turns(ConversationId("rhythm:sleep"))[0].status_reason.startswith(
        "superseded by rhythm:sleep:1: provider failed")


def _replying(output, *, write=None, notify=None):
    def edit(request):
        if notify:
            import os
            from test_task_calls import call
            request.on_process_started(os.getpid(), None)
            receipt = call(request.task_call_socket, operation="notify", key="notice", text=notify)
            assert receipt["accepted"]
        for path, text in (write or {}).items():
            (request.cwd / path).write_text(text)

    class Replying(EditingCognition):
        def run(self, request, *, execution_id=None):
            return replace(super().run(request, execution_id=execution_id), output=output)
    return Replying(before_return=edit)


# Every reply here reached gg's World topic under the old rule, which sent any
# reply that was not blank: the word joiner and the parenthetical before
# ac3a18b9, and "SILENT", "(empty)", "<br>" and the staging sentence after it.
@pytest.mark.parametrize("output", [
    "", " \n", "\u2060", "\u200b\ufeff ", "SILENT", "(empty)", "<br>",
    "*(Empty reply \u2014 the brief carries the morning.)*",
    "Staging pass complete. No new episodes since the last deep sleep.",
    "NOTIFY: NONE", "NOTIFY:\n\u2060",
])
def test_a_world_rhythm_that_does_not_ask_to_notify_sends_nothing(tmp_path, output):
    import time
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, _replying(output))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert (checkpoint.world.root / "decision.md").exists()
    receipt = state.result_receipt("rhythm:sleep:20")
    assert receipt["done"] and receipt["reply"] == ""
    assert state.pending_result_receipts() == []
    assert list(procedures.due_world_rhythms(now=NOW)) == []
    # Silence is recorded where it can be counted, never lost.
    recorded = bool(output.strip())
    assert receipt["recorded_only"] is recorded
    assert state.recorded_not_sent(time.time() - 60) == (["rhythm:sleep:20"] if recorded else [])


@pytest.mark.parametrize("output,message", [
    ("Filed the night.\nNOTIFY: The calendar write failed again.", "The calendar write failed again."),
    ("**NOTIFY:** Sleep did not complete.\nREM wrote no brief.", "Sleep did not complete.\nREM wrote no brief."),
    ("- notify: One thing needs you.", "One thing needs you."),
])
def test_a_world_rhythm_does_not_interpret_notification_markers(tmp_path, output, message):
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, _replying(output))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    receipt = state.result_receipt("rhythm:sleep:20")
    assert receipt["reply"] == "" and receipt["done"] and receipt["recorded_only"]
    assert receipt["result_text"] == output.strip()


def test_writing_a_dated_brief_does_not_send_it(tmp_path):
    brief = "2026-10-03\nGood morning, V.\n" + "x" * 12050
    config, state, checkpoint, service, cognition, procedures = _rhythm(
        tmp_path, _replying("Brief written.", write={"morning_brief.md": brief}))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert (checkpoint.world.root / "morning_brief.md").read_text() == brief
    assert state.result_receipt("rhythm:sleep:20")["reply"] == ""
    assert not state.pending_result_receipts()


def test_removed_deliver_key_is_not_silently_accepted(tmp_path):
    (tmp_path / "world").mkdir()
    data = _config(tmp_path, tmp_path / "world").model_dump(mode="json")
    data["rhythms"]["sleep"]["deliver"] = "morning_brief.md"
    with pytest.raises(ValueError, match="Extra inputs"):
        StewardConfig.model_validate(data)


def test_pass_runs_the_rhythm_and_delivers_its_reply_to_the_owner_topic(tmp_path):
    config, state, checkpoint, service, cognition, procedures = _rhythm(
        tmp_path, _replying("Investigation saved.", notify="Investigation saved for the morning."))
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    daemon._procedures = procedures
    sent = []
    daemon._telegram = SimpleNamespace(config=config.telegram,
                                       send_result=lambda *args: sent.append(args))
    queued = []
    kernel = SimpleNamespace(
        dispatch=SimpleNamespace(submit=lambda key, work: queued.append((key, work)),
                                 reap=lambda: None),
        owners=lambda: (), tasks=SimpleNamespace(flush_inputs=lambda: None),
    )
    daemon._result_dispatch = kernel.dispatch
    step = daemon._pass(state, service, kernel, SimpleNamespace(), None)
    for _ in range(3):
        queued.clear()
        step()
        for key, work in queued:
            if key.owner in {"rhythm:world", "rhythms"} or key.owner.startswith("deliver:"):
                work()
    assert cognition.calls == 1
    assert state.tasks.all() == []
    assert len(sent) == 1
    chat, topic, text, source = sent[0]
    assert (chat, topic) == (1, 3) and source.startswith("notify:")
    assert text == "Investigation saved for the morning."
    assert state.lineage(ConversationId("rhythm:sleep")).provider == "codex"


def test_paused_controller_does_not_start_a_world_rhythm(tmp_path):
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path)
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    daemon._procedures = procedures
    queued = []
    kernel = SimpleNamespace(
        dispatch=SimpleNamespace(submit=lambda key, work: queued.append((key, work)),
                                 reap=lambda: None),
        owners=lambda: (), tasks=SimpleNamespace(flush_inputs=lambda: None),
    )
    state.set_paused(True)
    daemon._pass(state, service, kernel, SimpleNamespace(), None)()
    assert not [key for key, _ in queued if key.owner in {"rhythm:world", "rhythms"}]


def test_a_paused_world_rhythm_admits_nothing_until_resumed(tmp_path):
    """The captured obligation stays; only admission stops, and no skipped bucket is backfilled."""
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path)
    assert list(procedures.due_world_rhythms(now=NOW)) == [("sleep", "rhythm:sleep:20")]
    state.set_rhythm_paused("sleep", True)
    assert list(procedures.due_world_rhythms(now=NOW)) == []
    state.set_rhythm_paused("sleep", False)
    assert list(procedures.due_world_rhythms(now=NOW)) == [("sleep", "rhythm:sleep:20")]
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("sleep", "rhythm:sleep:21")]


def test_rhythm_command_reports_the_obligation_and_refuses_an_extra_run(tmp_path):
    from typing import cast

    from steward_harness.conversations import ConversationService
    from steward_harness.daemon import KernelCommands
    from steward_harness.repository_reconciler import RepositoryReconciler
    from steward_harness.runtime.execution import UntrustedExecutionBroker
    from steward_harness.config.schema import UntrustedExecutionConfig

    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path)
    commands = KernelCommands(
        config, state, cast(ConversationService, SimpleNamespace()),
        cast(RepositoryReconciler, SimpleNamespace()), {},
        UntrustedExecutionBroker(UntrustedExecutionConfig()), procedures=procedures,
    )
    assert "sleep: every 86400s, sleep, repositories/world/main, owner=telegram:3; this interval: not run yet" in (
        commands("rhythm", "list", 1, 3, 7))
    assert "no interrupted obligation" in commands("rhythm", "run sleep", 1, 3, 7)
    assert state.tasks.all() == []


def _night(root, world_root, rhythms, **procedure):
    """Sleep, then REM, then Dream Away: a chain of world rhythms."""
    config = _config(root, world_root).model_dump()
    config["procedures"]["sleep"] |= procedure
    config["rhythms"] = rhythms
    if any(rhythm.get("repair") for rhythm in rhythms.values()):
        # The repository that owns the rhythms' mechanism, where repairs land.
        config["repositories"]["app"] = {"path": str(root / "app"),
                                         "remote_url": "https://example.com/app.git"}
    return StewardConfig.model_validate(config)


CHAIN = {
    "sleep": {"schedule": DAY, "procedure": "sleep", "input": "world", "owner": "telegram:3"},
    "rem": {"after": "sleep", "procedure": "sleep", "input": "world", "owner": None},
    "dream-away": {"after": "rem", "procedure": "sleep", "input": "world", "owner": None},
}


def _chain(tmp_path, cognition=None, rhythms=CHAIN):
    state, checkpoint, service, cognition = runtime(tmp_path, cognition)
    config = _night(tmp_path, checkpoint.world.root, rhythms)
    return config, state, checkpoint, service, cognition, Procedures(
        config, state, {}, world=checkpoint.world)


def test_the_pass_starts_one_world_rhythm_at_a_time_in_configured_order(tmp_path):
    # Staging and REM both came due the moment Sleep finished, and started in
    # the same second. They are one owner now: REM runs, then Staging.
    staging = {"schedule": 3600, "procedure": "sleep", "input": "world", "owner": None}
    rhythms = {"sleep": CHAIN["sleep"] | {"owner": None}, "rem": CHAIN["rem"], "staging": staging}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    daemon._procedures = procedures
    ran = []
    run = procedures.run_world_rhythm
    procedures.run_world_rhythm = lambda service, name, key: (ran.append(name), run(service, name, key))[1]
    queued = []
    kernel = SimpleNamespace(
        dispatch=SimpleNamespace(submit=lambda key, work: queued.append((key, work)),
                                 reap=lambda: None),
        owners=lambda: (), tasks=SimpleNamespace(flush_inputs=lambda: None),
    )
    step = daemon._pass(state, service, kernel, SimpleNamespace(), None)
    for _ in range(4):
        queued.clear()
        step()
        world = [work for key, work in queued if key.owner == "rhythm:world"]
        assert len(world) <= 1
        for work in world:
            work()
    assert ran == ["sleep", "rem", "staging"]
    assert cognition.calls == 3


def test_a_chain_runs_each_rhythm_after_its_predecessor_completes(tmp_path):
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path)
    ran = []
    for _ in range(4):
        for name, key in list(procedures.due_world_rhythms(now=NOW)):
            ran.append(key)
            procedures.run_world_rhythm(service, name, key)
    # Each dependent keys on its predecessor's interval, and one poll never
    # starts a dependent whose predecessor has not yet been accepted.
    assert ran == ["rhythm:sleep:20", "rhythm:rem:20", "rhythm:dream-away:20"]
    assert cognition.calls == 3

    # A restarted controller reads the same settled chain and repeats nothing.
    state, checkpoint, service, cognition = runtime(tmp_path, cognition)
    restarted = Procedures(config, state, {}, world=checkpoint.world)
    assert list(restarted.due_world_rhythms(now=NOW + 600)) == []
    assert list(restarted.due_world_rhythms(now=NOW + DAY)) == [("sleep", "rhythm:sleep:21")]
    assert cognition.calls == 3


def test_a_dependent_waits_for_an_accepted_predecessor(tmp_path):
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path)
    # Started but not accepted: the dependent has nothing to follow yet.
    state.open_conversation(ConversationId("rhythm:sleep"), provider="codex", profile="balanced")
    state.start_turn(ConversationId("rhythm:sleep"), "rhythm:sleep:20", "harness:rhythm", "Sleep.")
    assert list(procedures.due_world_rhythms(now=NOW)) == []


def test_a_failed_predecessor_holds_the_chain_for_its_interval_only(tmp_path):
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise RuntimeExecutionError("provider failed")

    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, Failing())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert list(procedures.due_world_rhythms(now=NOW)) == []
    assert procedures.world_rhythm_observations(now=NOW)["rem"]["progress"] == "predecessor_held"
    # The next night is a night of its own: Sleep runs afresh, and the chain
    # follows that run. Nothing of the failed night is resumed or backfilled.
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("sleep", "rhythm:sleep:21")]
    from test_world_durability import runtime
    state, checkpoint, service, success = runtime(tmp_path)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert "no interrupted obligation" in procedures.continue_world_rhythm("sleep", now=NOW + DAY)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:21")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("rem", "rhythm:rem:21")]
    procedures.run_world_rhythm(service, "rem", "rhythm:rem:21")
    assert next(procedures.due_world_rhythms(now=NOW + DAY)) == ("dream-away", "rhythm:dream-away:21")
    procedures.run_world_rhythm(service, "dream-away", "rhythm:dream-away:21")
    assert success.calls == 3 and cognition.calls == 1
    assert state.get_turn(state.rhythm_turns(ConversationId("rhythm:sleep"))[0].turn_id).status_reason.startswith(
        "superseded by rhythm:sleep:21: provider failed")


def test_a_later_accepted_interval_settles_an_older_interrupted_one(tmp_path):
    # gg's inbox and night chain stopped on interruptions from days earlier,
    # although later accepted runs had already read past them.
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise RuntimeExecutionError("provider failed")

    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path)
    for name in CHAIN:
        procedures.run_world_rhythm(service, name, f"rhythm:{name}:21")
    state, checkpoint, service, failing = runtime(tmp_path, Failing())
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert failing.calls == 1

    # Neither the interrupted night nor its dependents hold today's chain.
    state, checkpoint, service, success = runtime(tmp_path)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert list(procedures.due_world_rhythms(now=NOW + 2 * DAY)) == [("sleep", "rhythm:sleep:22")]
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:22")
    assert list(procedures.due_world_rhythms(now=NOW + 2 * DAY)) == [("rem", "rhythm:rem:22")]
    assert success.calls == 1


def test_a_dependent_accepted_before_its_receipt_replays_after_restart(tmp_path, monkeypatch):
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")

    def crash(_receipt):
        raise Crash

    monkeypatch.setattr(state, "save_result_receipt", crash)
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "rem", "rhythm:rem:20")
    monkeypatch.undo()
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    # The accepted turn, not its receipt, is what the next rhythm follows.
    assert list(procedures.due_world_rhythms(now=NOW)) == [
        ("rem", "rhythm:rem:20"), ("dream-away", "rhythm:dream-away:20")]
    procedures.run_world_rhythm(service, "rem", "rhythm:rem:20")
    assert cognition.calls == 2
    assert [name for name, _ in procedures.due_world_rhythms(now=NOW)] == ["dream-away"]


def test_an_offset_moves_where_the_interval_starts(tmp_path):
    rhythms = {"sleep": CHAIN["sleep"] | {"offset": 3600}, "rem": CHAIN["rem"]}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    assert list(procedures.due_world_rhythms(now=DAY * 20 + 3599)) == [("sleep", "rhythm:sleep:19")]
    assert list(procedures.due_world_rhythms(now=DAY * 20 + 3600)) == [("sleep", "rhythm:sleep:20")]


@pytest.mark.parametrize(("rhythms", "error"), [
    ({"rem": CHAIN["rem"]}, "must follow a configured world rhythm"),
    ({"sleep": CHAIN["sleep"] | {"after": "rem"}, "rem": CHAIN["rem"]}, "exactly one of schedule or after"),
    ({"sleep": CHAIN["rem"] | {"after": "rem"}, "rem": CHAIN["rem"]}, "cycle"),
    ({"sleep": CHAIN["rem"] | {"after": "sleep"}}, "cycle"),
    ({"sleep": {k: v for k, v in CHAIN["sleep"].items() if k != "schedule"}},
     "exactly one of schedule or after"),
    ({"sleep": CHAIN["sleep"] | {"offset": DAY}}, "offset"),
    ({"sleep": CHAIN["sleep"] | {"paths": ["../outside"]}}, "inside the world"),
    ({"sleep": CHAIN["sleep"] | {"paths": ["/episodes"]}}, "inside the world"),
])
def test_configuration_refuses_an_unfollowable_chain(tmp_path, rhythms, error):
    with pytest.raises(ValueError, match=error):
        _night(tmp_path, tmp_path / "world", rhythms)


def test_after_and_paths_belong_to_world_rhythms(tmp_path):
    config = _config(tmp_path, tmp_path / "world").model_dump()
    config["repositories"]["app"] = {"path": str(tmp_path / "app"),
                                     "remote_url": "https://example.com/app.git"}
    config["procedures"]["review"] = config["procedures"]["sleep"] | {"access": "read-only"}
    review = {"schedule": DAY, "procedure": "review", "input": "repositories/app/main", "owner": None}
    config["rhythms"] = {"review": review, "rem": CHAIN["rem"] | {"after": "review"}}
    with pytest.raises(ValueError, match="must follow a configured world rhythm"):
        StewardConfig.model_validate(config)
    config["rhythms"] = {"review": review | {"paths": ["episodes/"]}}
    with pytest.raises(ValueError, match="only to world rhythms"):
        StewardConfig.model_validate(config)


class Consolidating(EditingCognition):
    """A sleep that also rewrites the episodes it reads."""

    def run(self, request, *, execution_id=None):
        if callable(request):
            request = request()
        (request.cwd / "episodes").mkdir(exist_ok=True)
        (request.cwd / "episodes" / "digest.md").write_text(f"Digest {self.calls}.\n")
        return super().run(request, execution_id=execution_id)


def _world_commit(world_root, name):
    import subprocess

    path = world_root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(name)
    subprocess.run(["git", "add", name], cwd=world_root, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@x", "commit", "-q", "-m", name],
                   cwd=world_root, check=True)


def test_paths_gate_calls_no_model_without_new_episodes(tmp_path):
    rhythms = {"sleep": CHAIN["sleep"] | {"paths": ["episodes/", "episodes.md"]}}
    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, Consolidating(), rhythms=rhythms)
    # No accepted run yet: the first interval runs.
    assert list(procedures.due_world_rhythms(now=NOW)) == [("sleep", "rhythm:sleep:20")]
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert (checkpoint.world.root / "episodes" / "digest.md").exists()

    # Its own write under its paths, and a change elsewhere, are not input.
    _world_commit(checkpoint.world.root, "notes/unrelated.md")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == []
    assert list(procedures.due_world_rhythms(now=NOW + DAY + 3000)) == []

    # A new episode later in the same interval is: the first poll that sees it runs.
    _world_commit(checkpoint.world.root, "episodes/2026-09-27.md")
    assert list(procedures.due_world_rhythms(now=NOW + DAY + 3600)) == [("sleep", "rhythm:sleep:21")]
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:21")
    assert cognition.calls == 2
    _world_commit(checkpoint.world.root, "episodes.md")
    assert list(procedures.due_world_rhythms(now=NOW + 2 * DAY)) == [("sleep", "rhythm:sleep:22")]
    # A cursor Git can no longer read admits the run rather than silencing it.
    assert checkpoint.world.changed("0" * 40, ("episodes/",))


def _world_git(world_root, *args):
    import subprocess

    subprocess.run(["git", *args], cwd=world_root, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@x", "commit", "-q", "-m",
                    " ".join(args)], cwd=world_root, check=True)


def test_paths_gate_ignores_archiving_and_deletion_but_not_new_content(tmp_path):
    # Staging's cursor is its own last run. Sleep then archives what it
    # consolidated and deletes nothing new into the paths: nothing to stage.
    rhythms = {"staging": CHAIN["sleep"] | {"paths": ["episodes/", "episodes.md"]}}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    root = checkpoint.world.root
    _world_commit(root, "episodes/2026-09-27.md")
    _world_commit(root, "episodes/2026-09-26.md")
    _world_commit(root, "episodes.md")
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:20")

    (root / "episodes" / "archive").mkdir()
    _world_git(root, "mv", "episodes/2026-09-27.md", "episodes/archive/2026-09-27.md")
    _world_git(root, "rm", "-q", "episodes/2026-09-26.md")
    _world_git(root, "mv", "episodes.md", "index.md")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == []

    # An appended episode is new content, and so is a new one.
    (root / "episodes" / "archive" / "2026-09-27.md").write_text("more\n")
    _world_git(root, "add", "episodes/archive/2026-09-27.md")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("staging", "rhythm:staging:21")]
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:21")
    _world_commit(root, "episodes/2026-09-28.md")
    assert list(procedures.due_world_rhythms(now=NOW + 2 * DAY)) == [("staging", "rhythm:staging:22")]


def test_a_gated_predecessor_that_did_not_run_does_not_start_its_dependent(tmp_path):
    rhythms = {"sleep": CHAIN["sleep"] | {"paths": ["episodes/"]}, "rem": CHAIN["rem"]}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    procedures.run_world_rhythm(service, "rem", "rhythm:rem:20")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == []
    assert cognition.calls == 2


def test_world_rhythm_leads_with_its_preference_and_falls_back_unless_pinned(tmp_path):
    seen = []
    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, EditingCognition(before_return=seen.append), rhythms={"sleep": CHAIN["sleep"]})
    service._provider_order = ("claude", "codex", "glm")
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert seen[-1].provider_order == ("codex", "claude", "glm")
    assert (seen[-1].model.model, seen[-1].model.effort) == ("night-model", "high")

    procedures.config = _night(tmp_path, checkpoint.world.root, {"sleep": CHAIN["sleep"]}, fallback=False)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:21")
    assert seen[-1].provider_order == ("codex",)


def test_rhythm_list_names_a_dependent_by_its_predecessor(tmp_path):
    from typing import cast

    from steward_harness.config.schema import UntrustedExecutionConfig
    from steward_harness.conversations import ConversationService
    from steward_harness.daemon import KernelCommands
    from steward_harness.repository_reconciler import RepositoryReconciler
    from steward_harness.runtime.execution import UntrustedExecutionBroker

    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path)
    commands = KernelCommands(
        config, state, cast(ConversationService, SimpleNamespace()),
        cast(RepositoryReconciler, SimpleNamespace()), {},
        UntrustedExecutionBroker(UntrustedExecutionConfig()), procedures=procedures,
    )
    assert "rem: after sleep, sleep, repositories/world/main, owner=retained only; this interval: not run yet" in (
        commands("rhythm", "list", 1, 3, 7))


def test_moving_or_deleting_an_episode_is_not_new_input(tmp_path):
    import subprocess

    rhythms = {"sleep": CHAIN["sleep"] | {"paths": ["episodes/"]}}
    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, Consolidating(), rhythms=rhythms)
    root = checkpoint.world.root
    _world_commit(root, "episodes/2026-09-27.md")
    _world_commit(root, "episodes/2026-09-28.md")
    cursor = checkpoint.world.input_cursor()

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@x", *args],
                       cwd=root, check=True, capture_output=True)

    # Archiving an episode is a rename within the paths: nothing new to read.
    (root / "episodes" / "archive").mkdir()
    git("mv", "episodes/2026-09-27.md", "episodes/archive/2026-09-27.md")
    git("commit", "-q", "-m", "archive")
    assert not checkpoint.world.changed(cursor, ("episodes/",))
    # Neither is a deletion.
    git("rm", "-q", "episodes/2026-09-28.md")
    git("commit", "-q", "-m", "prune")
    assert not checkpoint.world.changed(cursor, ("episodes/",))
    # A new episode is.
    _world_commit(root, "episodes/2026-09-29.md")
    assert checkpoint.world.changed(cursor, ("episodes/",))


def test_a_world_rhythm_is_bounded_by_its_procedure_budget_and_own_deadline(tmp_path):
    seen = []
    config, state, checkpoint, service, cognition, procedures = _rhythm(
        tmp_path, EditingCognition(before_return=seen.append))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    # Unconfigured, a rhythm keeps the conversational deadline and is unmetered.
    assert seen[-1].token_budget is None and seen[-1].timeout_seconds == service._timeout_seconds

    sleep = config.procedures["sleep"].model_copy(update={"token_budget": 250_000, "timeout_seconds": 5400})
    procedures.config = config.model_copy(update={"procedures": {"sleep": sleep}})
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:21")
    assert (seen[-1].token_budget, seen[-1].timeout_seconds) == (250_000, 5400)


def test_short_interval_cannot_starve_the_night_chain_and_staging(tmp_path, monkeypatch):
    """A 301s inbox used to win every poll and exclude every later rhythm."""
    inbox = CHAIN['sleep'] | {'schedule': 300, 'owner': None}
    staging = CHAIN['sleep'] | {'schedule': 3600, 'owner': None}
    rhythms = {'inbox': inbox, **CHAIN, 'staging': staging}
    rhythms['sleep'] = rhythms['sleep'] | {'offset': 3600}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    clock = [NOW]
    monkeypatch.setattr('steward_harness.procedures.time.time', lambda: clock[0])
    ran = []
    for _ in range(6):
        name, key = next(iter(procedures.due_world_rhythms()))
        ran.append(name)
        procedures.advance_world_rhythm(service)
        clock[0] += 301
    assert ran == ['inbox', 'sleep', 'rem', 'dream-away', 'staging', 'inbox']
    assert cognition.calls == 6
    # Restart derives the same selection; no fairness cursor is persisted.
    restarted = Procedures(config, state, {}, world=checkpoint.world)
    assert list(restarted.due_world_rhythms()) == list(procedures.due_world_rhythms())


def test_queued_world_work_rechecks_bucket_and_pause_at_execution(tmp_path, monkeypatch):
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path)
    daemon = StewardDaemon(config, tmp_path / 'steward.yaml')
    daemon._procedures = procedures
    queued = []
    kernel = SimpleNamespace(
        dispatch=SimpleNamespace(submit=lambda key, work: queued.append((key, work)), reap=lambda: None),
        owners=lambda: (), tasks=SimpleNamespace(flush_inputs=lambda: None))
    clock = [NOW]
    monkeypatch.setattr('steward_harness.procedures.time.time', lambda: clock[0])
    step = daemon._pass(state, service, kernel, SimpleNamespace(), None)
    step()
    work, = [work for key, work in queued if key.owner == 'rhythm:world']
    clock[0] += DAY
    work()
    assert state.turn_for_source(ConversationId('rhythm:sleep'), 'rhythm:sleep:20') is None
    assert state.turn_for_source(ConversationId('rhythm:sleep'), 'rhythm:sleep:21').state == 'completed'
    clock[0] += DAY
    monkeypatch.setattr(state, 'paused', lambda: True)
    work()
    assert cognition.calls == 1


def test_observation_distinguishes_offset_active_failure_and_blocked_chain(tmp_path):
    rhythms = CHAIN | {'sleep': CHAIN['sleep'] | {'offset': 3600}}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    observed = procedures.world_rhythm_observations(now=NOW + 9)
    assert observed['sleep']['due_at'] == NOW
    assert observed['sleep']['overdue_seconds'] == 9
    assert observed['rem']['progress'] == 'awaiting_predecessor'
    owner = ConversationId('rhythm:sleep')
    state.open_conversation(owner, provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner, 'rhythm:sleep:20', 'harness:rhythm', 'synthetic personal evidence')
    assert procedures.world_rhythm_observations(now=NOW + 3600)['sleep']['progress'] == 'recovery_held'
    state.interrupt_turn(turn.turn_id, 'synthetic provider failure')
    observed = procedures.world_rhythm_observations(now=NOW + 3600)
    assert observed['sleep']['progress'] == 'held'
    assert observed['rem']['progress'] == 'predecessor_held'
    assert not observed['sleep']['eligible']
    assert list(procedures.due_world_rhythms(now=NOW + 3600)) == []
    # The hold is its interval's. The next interval is due in its own right.
    tomorrow = procedures.world_rhythm_observations(now=NOW + DAY + 3600)['sleep']
    assert tomorrow['eligible'] and tomorrow['superseding'] == ['rhythm:sleep:20']


def test_observation_uses_world_input_guard_and_retains_completion_timing(tmp_path):
    rhythms = {'sleep': CHAIN['sleep'] | {'paths': ['episodes/']}}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    procedures.run_world_rhythm(service, 'sleep', 'rhythm:sleep:20')
    settled = procedures.world_rhythm_observations(now=NOW)['sleep']
    assert settled['progress'] == 'scheduled'
    assert settled['started_at'] and settled['completed_at']
    _world_commit(checkpoint.world.root, 'maintenance/service.md')
    waiting = procedures.world_rhythm_observations(now=NOW + DAY)['sleep']
    assert waiting['progress'] == 'awaiting_input'
    assert waiting['observed_at'] == NOW + DAY
    _world_commit(checkpoint.world.root, 'episodes/personal.md')
    assert procedures.world_rhythm_observations(now=NOW + DAY)['sleep']['progress'] == 'overdue'


def test_missing_policy_holds_interval_instead_of_starving_other_work(tmp_path):
    rhythms = {'inbox': CHAIN['sleep'] | {'schedule': 300}, 'sleep': CHAIN['sleep']}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    policy = config.procedures['sleep'].instructions
    __import__('pathlib').Path(policy).unlink()
    procedures.run_world_rhythm(service, 'inbox', f'rhythm:inbox:{NOW // 300}')
    observed = procedures.world_rhythm_observations(now=NOW)
    assert observed['inbox']['progress'] == 'held'
    assert list(procedures.due_world_rhythms(now=NOW)) == [('sleep', 'rhythm:sleep:20')]
    assert cognition.calls == 0
    # The hold survives restart without starving other rhythms, and ends
    # with its interval: the next one is asked afresh.
    restarted = Procedures(config, state, {}, world=checkpoint.world)
    assert 'inbox' not in dict(restarted.due_world_rhythms(now=NOW))
    assert dict(restarted.due_world_rhythms(now=NOW + 300))['inbox'] == f'rhythm:inbox:{NOW // 300 + 1}'


@pytest.mark.parametrize("failure", ["timeout", "cancelled", "unavailable"])
def test_explicit_continuation_preserves_attempt_evidence_and_captured_intent(tmp_path, failure):
    from pathlib import Path
    from steward_harness.runtime.contracts import RuntimeUnavailable
    from steward_harness.runtime.process import ProcessTimeout

    seen = []
    class Interrupted(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            if failure == "unavailable":
                raise RuntimeUnavailable("provider unavailable before tools")
            request = request()
            seen.append(request)
            (request.cwd / "partial.md").write_text("retained partial work")
            (request.cwd / "native-evidence.txt").write_text("external action may have happened")
            if failure == "timeout":
                raise ProcessTimeout("deadline after edits")
            raise RuntimeExecutionError("operator cancelled native execution")

    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, Interrupted())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    failed = state.turn_for_source(ConversationId("rhythm:sleep"), "rhythm:sleep:20")
    assert failed.state == "interrupted"
    # Polls and restart never mean permission to repeat the provider.
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert list(procedures.due_world_rhythms(now=NOW + 3600)) == []
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 1
    Path(config.procedures["sleep"].instructions).write_text("CHANGED POLICY MUST NOT REPLACE INTENT")

    def inspect(request):
        assert "Consolidate the world." in request.prompt
        assert "CHANGED POLICY" not in request.prompt
        assert str(failed.turn_id) in request.prompt
        assert "External actions may already have happened" in request.prompt
        if seen:
            assert request.cwd == seen[0].cwd
            assert (request.cwd / "partial.md").read_text() == "retained partial work"
            assert (request.cwd / "native-evidence.txt").read_text() == "external action may have happened"

    success = EditingCognition(inspect)
    state, checkpoint, service, _ = runtime(tmp_path, success)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    procedures.continue_world_rhythm("sleep", now=NOW)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    attempts = state.rhythm_turns(ConversationId("rhythm:sleep"))
    assert len(attempts) == 2
    assert attempts[0] == failed  # The failure itself was not rewritten.
    assert attempts[1].state == "completed"
    assert state.result_receipt("rhythm:sleep:20")
    assert not state.result_receipt(attempts[1].source_event_key)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    procedures.continue_world_rhythm("sleep", now=NOW)
    assert success.calls == 1


def test_uncertain_provider_crash_holds_without_replay_or_starving_other_rhythms(tmp_path):
    def crash(request):
        (request.cwd / "uncertain.md").write_text("possible external action")
        raise Crash()

    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, EditingCognition(crash), rhythms={"sleep": CHAIN["sleep"], "staging": CHAIN["sleep"]})
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("staging", "rhythm:staging:21")]
    answer = procedures.continue_world_rhythm("sleep", now=NOW + DAY)
    assert "recovery held" in answer
    assert cognition.calls == 1
    assert len(state.claimed_turns()) == 1


def test_crashed_claimed_rhythm_turn_is_ended_by_the_next_pass_and_continues_in_its_checkout(tmp_path):
    def crash(request):
        (request.cwd / "unfinished.md").write_text("written before the crash")
        raise Crash()

    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, EditingCognition(crash), rhythms={"sleep": CHAIN["sleep"]})
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    state.interrupt_abandoned_turns()
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    observe = lambda: procedures.world_rhythm_observations(now=NOW + 3600, writer_active=False)["sleep"]
    assert observe()["progress"] == "recovery_held"
    crashed = observe()["turn_id"]
    for attempt, work in StewardDaemon._recover_turns(state, service):
        assert attempt.owner == f"interrupt:{crashed}" and work() is None
    assert observe()["progress"] == "held"
    assert "/rhythm run sleep" in state.result_receipt(f"hold:rhythm:sleep:{crashed}")["result_text"]
    assert list(StewardDaemon._recover_turns(state, service)) == []
    cognition.before_return = lambda request: (request.cwd / "unfinished.md").read_text()
    assert "continuation queued" in procedures.continue_world_rhythm("sleep", now=NOW + 3600)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.result_receipt("rhythm:sleep:20")
    assert (checkpoint.world.root / "unfinished.md").read_text() == "written before the crash"
    assert cognition.calls == 2


def test_continuation_acceptance_crash_recovers_old_receipt_without_provider_replay(tmp_path, monkeypatch):
    def fail(request):
        raise RuntimeExecutionError("stopped after edits")
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, EditingCognition(fail))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    cognition.before_return = lambda request: None
    monkeypatch.setattr(state, "save_result_receipt", lambda _: (_ for _ in ()).throw(Crash()))
    procedures.continue_world_rhythm("sleep", now=NOW)
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    monkeypatch.undo()
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [
        ("sleep", "rhythm:sleep:20"), ("rem", "rhythm:rem:20")]
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 2
    assert state.result_receipt("rhythm:sleep:20")


def test_manual_and_automatic_world_runs_share_exclusion(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()
    def hold(request):
        entered.set()
        assert release.wait(10)

    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, EditingCognition(hold), rhythms={"sleep": CHAIN["sleep"], "staging": CHAIN["sleep"]})
    owner = ConversationId("rhythm:staging")
    state.open_conversation(owner, provider="codex", profile="balanced")
    failed, _ = state.start_turn(owner, "rhythm:staging:20", "harness:rhythm", "Stage episodes.")
    state.interrupt_turn(failed.turn_id, "provider unavailable")
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(procedures.run_world_rhythm, service, "sleep", "rhythm:sleep:20")
        try:
            assert entered.wait(10)
            other = Procedures(config, state, {}, world=checkpoint.world)
            assert "held" in other.continue_world_rhythm("staging", now=NOW)
            other.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
            assert cognition.calls == 1
            assert len(state.rhythm_turns(owner)) == 1
        finally:
            release.set()
        running.result()
    cognition.before_return = lambda request: None
    procedures.continue_world_rhythm("staging", now=NOW)
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:20")
    assert cognition.calls == 2


def test_rhythm_command_continues_held_obligation_under_original_key(tmp_path, monkeypatch):
    from steward_harness.daemon import KernelCommands
    from steward_harness.config.schema import UntrustedExecutionConfig
    from steward_harness.runtime.execution import UntrustedExecutionBroker

    def fail(request):
        raise RuntimeExecutionError("provider failed")
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, EditingCognition(fail))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    cognition.before_return = lambda request: None
    commands = KernelCommands(config, state, service, SimpleNamespace(), {},
                              UntrustedExecutionBroker(UntrustedExecutionConfig()), procedures=procedures)
    monkeypatch.setattr("steward_harness.procedures.time.time", lambda: NOW + 60)
    listing = commands("rhythm", "list", 1, 3, 7)
    assert "obligation=rhythm:sleep:20, held" in listing
    assert "rhythm:sleep:20: continuation queued" in commands("rhythm", "run sleep", 1, 3, 7)
    assert cognition.calls == 1  # The command does no provider work.
    assert "continuation_queued" in commands("rhythm", "run sleep", 1, 3, 7)
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    state.interrupt_abandoned_turns()
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert len(state.rhythm_turns(ConversationId("rhythm:sleep"))) == 2
    assert procedures.world_rhythm_observations(now=NOW + 60)["sleep"]["progress"] == "continuation_queued"
    state.attempts.release("rhythm:sleep")  # The wait after the failed run is over.
    procedures.advance_world_rhythm(service)
    assert state.result_receipt("rhythm:sleep:20")
    assert cognition.calls == 2


def test_retained_provider_output_recovers_after_rollover_without_native_replay(tmp_path, monkeypatch):
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path)
    monkeypatch.setattr(service, "_prepare_completion", lambda _: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    monkeypatch.undo()
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert procedures.world_rhythm_observations(now=NOW + DAY)["sleep"]["progress"] == "acceptance_pending"
    assert next(procedures.due_world_rhythms(now=NOW + DAY)) == ("sleep", "rhythm:sleep:20")
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 1
    assert state.result_receipt("rhythm:sleep:20")
    assert next(procedures.due_world_rhythms(now=NOW + DAY)) == ("rem", "rhythm:rem:20")


def test_captured_candidate_deferred_by_world_contention_is_accepted_without_restart(tmp_path, monkeypatch):
    # 2026-10-01 and 10-03: Staging finished in minutes, its acceptance met a
    # held world lock, and the night owner waited for a daemon restart.
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path)
    apply = type(checkpoint).apply
    contended = []

    def busy_once(self, *args, **kwargs):
        if not contended:
            contended.append(True)
            raise Busy("busy (kernel lock contention)")
        return apply(self, *args, **kwargs)

    monkeypatch.setattr(type(checkpoint), "apply", busy_once)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.pending_turns() and not state.result_receipt("rhythm:sleep:20")
    assert procedures.world_rhythm_observations(now=NOW + 60)["sleep"]["progress"] == "acceptance_pending"
    procedures.advance_world_rhythm(service)
    assert cognition.calls == 1
    assert state.result_receipt("rhythm:sleep:20")



def test_a_rhythm_its_world_refuses_yields_to_the_next_and_then_alerts(tmp_path, monkeypatch):
    # 2026-10-07: Staging wrote into the live world itself instead of its own
    # checkout. Every later application touching that path was refused, and
    # because only the oldest due rhythm ever ran, Sleep, News and Finance
    # stayed silent for five days with nothing telling the operator.
    from datetime import datetime
    stray = []

    def write_outside_checkout(request):
        if not stray:
            (request.cwd / "staging.md").write_text("Staged in the checkout.\n")
            (checkpoint.world.root / "staging.md").write_text("Staged in the live world.\n")
            stray.append(True)

    hourly = {"schedule": 3600, "procedure": "sleep", "input": "world", "owner": None}
    rhythms = {"sleep": CHAIN["sleep"] | {"owner": None}, "staging": hourly}
    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, EditingCognition(write_outside_checkout), rhythms=rhythms)
    alerts = []
    procedures.alert = lambda key, text: alerts.append((key, text))
    monkeypatch.setattr("steward_harness.procedures.time.time", lambda: NOW)

    procedures.advance_world_rhythm(service)
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "acceptance_pending"
    procedures.advance_world_rhythm(service)
    assert cognition.calls == 2
    assert state.result_receipt(f"rhythm:staging:{NOW // 3600}")
    assert not state.result_receipt("rhythm:sleep:20") and not alerts

    [prior] = state.rhythm_turns(ConversationId("rhythm:sleep"))
    later = datetime.fromisoformat(prior.started_at).timestamp() + 2 * 3600
    monkeypatch.setattr("steward_harness.procedures.time.time", lambda: later)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    [hold] = state.attempts.held()
    assert hold.owner.startswith("apply:") and "staging.md" in hold.detail

    (checkpoint.world.root / "staging.md").unlink()
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.result_receipt("rhythm:sleep:20") and cognition.calls == 2

def test_policy_captured_after_admission_failure_survives_later_failures(tmp_path):
    from pathlib import Path
    def fail(request):
        raise RuntimeExecutionError("provider failed after policy capture")
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, EditingCognition(fail))
    policy = Path(config.procedures["sleep"].instructions)
    policy.unlink()
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 0
    policy.write_text("Original recovered policy.")
    procedures.continue_world_rhythm("sleep", now=NOW)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 1
    policy.write_text("Replacement policy must not replace captured intent.")
    def inspect(request):
        assert "Original recovered policy." in request.prompt
        assert "Replacement policy" not in request.prompt
    cognition.before_return = inspect
    procedures.continue_world_rhythm("sleep", now=NOW)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 2
    assert state.result_receipt("rhythm:sleep:20")


def test_queued_continuation_defers_before_checkout_without_losing_authorization(tmp_path, monkeypatch):
    from steward_harness.lease import Busy

    def fail(request):
        raise RuntimeExecutionError("interrupted after edits")
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, EditingCognition(fail))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    procedures.continue_world_rhythm("sleep", now=NOW)
    reserved = state.rhythm_turns(ConversationId("rhythm:sleep"))[-1]
    monkeypatch.setattr(checkpoint, "checkout", lambda **_: (_ for _ in ()).throw(Busy("world owned")))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.get_turn(reserved.turn_id) == reserved
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "continuation_queued"
    monkeypatch.undo()
    cognition.before_return = lambda request: None
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.result_receipt("rhythm:sleep:20")
    assert cognition.calls == 2


def test_claimed_continuation_crash_cannot_reexecute_its_reserved_source(tmp_path):
    def fail(request):
        raise RuntimeExecutionError("interrupted after edits")
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, EditingCognition(fail))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    procedures.continue_world_rhythm("sleep", now=NOW)
    cognition.before_return = lambda _: (_ for _ in ()).throw(Crash())
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    state, checkpoint, service, _ = runtime(tmp_path, cognition)
    state.interrupt_abandoned_turns()
    procedures = Procedures(config, state, {}, world=checkpoint.world)
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == []
    procedures.continue_world_rhythm("sleep", now=NOW + DAY)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 2
    assert len(state.claimed_turns()) == 1
    assert not state.result_receipt("rhythm:sleep:20")


def test_pause_keeps_a_continuation_queued_and_prevents_new_authorization(tmp_path, monkeypatch):
    def fail(request):
        raise RuntimeExecutionError("provider unavailable")
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, EditingCognition(fail))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    state.set_paused(True)
    assert "paused" in procedures.continue_world_rhythm("sleep", now=NOW)
    assert len(state.rhythm_turns(ConversationId("rhythm:sleep"))) == 1
    state.set_paused(False)
    procedures.continue_world_rhythm("sleep", now=NOW)
    state.set_paused(True)
    monkeypatch.setattr("steward_harness.procedures.time.time", lambda: NOW + 60)
    procedures.advance_world_rhythm(service)
    assert cognition.calls == 1
    assert procedures.world_rhythm_observations()["sleep"]["progress"] == "continuation_queued"
    state.set_paused(False)
    cognition.before_return = lambda request: None
    state.attempts.release("rhythm:sleep")  # The wait after the failed run is over.
    procedures.advance_world_rhythm(service)
    assert cognition.calls == 2
    assert state.result_receipt("rhythm:sleep:20")


def test_continuation_replays_prior_notification_receipt_through_native_tool(tmp_path):
    import os
    from steward_harness.runtime.process import ProcessTimeout
    from test_task_calls import call

    notices = []
    sources = []
    def notify_then_interrupt(request):
        request.on_process_started(os.getpid(), None)
        source = sources[0] if sources else request.execution_id
        sources.append(request.execution_id)
        receipt = call(request.task_call_socket, operation="notify", key="night-status",
                       text="The night's work is retained.", source_id=source)
        assert receipt["accepted"], receipt
        notices.append(receipt)
        if len(sources) == 1:
            raise ProcessTimeout("deadline after durable notification")

    config, state, checkpoint, service, cognition, procedures = _rhythm(
        tmp_path, EditingCognition(notify_then_interrupt))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert len([r for r in state.pending_result_receipts() if r["owner"]]) == 1
    # The hold itself is one more receipt, for the operator route.
    assert len(reports(state)) == 1
    assert not notices[0]["replayed"]
    procedures.continue_world_rhythm("sleep", now=NOW)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert sources[0] != sources[1]
    assert notices[1]["replayed"]
    assert notices[1]["receipt"] == notices[0]["receipt"]
    assert notices[1]["owner"] == "telegram:3"
    assert len([r for r in state.pending_result_receipts() if r["owner"]]) == 1
    assert state.result_receipt("rhythm:sleep:20")["done"]
    assert state.tasks.all() == []


def test_a_dependent_added_later_starts_at_its_predecessors_newest_interval():
    from steward_harness.procedures import world_rhythm_interval

    rhythms = {"staging": SimpleNamespace(after=None, offset=0, schedule=300),
               "chaos": SimpleNamespace(after="staging", offset=0, schedule=None)}
    accepted = [SimpleNamespace(state="completed")]
    staging = {20: accepted, 21: accepted, 22: accepted}
    receipt = lambda _key: True
    # New: only the newest accepted predecessor interval, not its history.
    assert world_rhythm_interval(rhythms, "chaos", 23 * 300 + 1, {}, staging, receipt) == 22
    # Established: the same. Intervals its predecessor completed meanwhile
    # are not backfilled one by one; the newest is the one it owes.
    assert world_rhythm_interval(rhythms, "chaos", 23 * 300 + 1, {20: accepted}, staging, receipt) == 22
    assert world_rhythm_interval(rhythms, "chaos", 23 * 300 + 1, {22: accepted}, staging, receipt) == 23


def test_a_held_rhythm_alerts_the_operator_without_a_model(tmp_path):
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            request()
            raise RuntimeExecutionError("provider failed")

    config, state, checkpoint, service, cognition, _ = _chain(tmp_path, Failing())
    alerts = []
    procedures = Procedures(config, state, {}, world=checkpoint.world,
                            alert=lambda key, text: alerts.append((key, text)))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    [(key, text)] = alerts
    assert key == "held:sleep"  # A recurring hold needs one operator notice per day.
    assert "provider failed" in text and "/rhythm run sleep" in text
    assert "retried every thirty minutes" not in text


def test_driving_world_rhythm_submits_owned_task_through_live_capability(tmp_path):
    seen = []
    config, state, checkpoint, service, cognition, procedures = _rhythm(
        tmp_path, EditingCognition(before_return=seen.append))
    config.rhythms['sleep'] = config.rhythms['sleep'].model_copy(update={'drive_tasks': True})
    procedures.run_world_rhythm(service, 'sleep', 'rhythm:sleep:20')
    tasks = state.tasks.all()
    assert len(tasks) == 1
    assert tasks[0].owner == 'telegram:3'
    assert 'Live task operations' in seen[0].prompt
    # It is shown the operations it may call, and no others: a rhythm has no
    # Telegram capability and cannot cancel.
    assert 'telegram' not in seen[0].prompt.lower().replace('conversation telegram:3', '')
    assert '- answer, retry, note: operation' in seen[0].prompt and 'cancel withdraws' not in seen[0].prompt
    assert seen[0].prompt.count('operation="notify"') == 1 and '- notify' not in seen[0].prompt
    assert state.result_receipt('rhythm:sleep:20')['recorded_only']


def test_task_driving_requires_a_result_owner():
    from steward_harness.config.schema import ProcedureRhythmConfig
    driving = dict(schedule=300, procedure='review', input='world', owner='telegram:3', drive_tasks=True)
    with pytest.raises(ValueError, match='requires a result owner'):
        ProcedureRhythmConfig.model_validate(driving | {'owner': None})
    # An organisation rhythm drives tasks from its procedure run.
    assert ProcedureRhythmConfig.model_validate(
        driving | {'input': 'repositories/app/main', 'workdir': '/srv/org'}).drive_tasks


def test_conversation_sources_wake_capture_and_followthrough_without_task_authority(tmp_path):
    rhythms = {
        "staging": CHAIN["sleep"] | {"paths": ["episodes/"], "sources": ["tg_"]},
        "chaos": CHAIN["rem"] | {"after": "staging"},
    }
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:20")
    procedures.run_world_rhythm(service, "chaos", "rhythm:chaos:20")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == []

    # Telegram's owner has already admitted the task; no episode was written.
    service.run_turn(transport="telegram", transport_key="3", source_event_key="tg_101",
                     operator_id="operator", text="Do the work and keep its existing owner.")
    task, = state.tasks.all()
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("staging", "rhythm:staging:21")]
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:21")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("chaos", "rhythm:chaos:21")]
    procedures.run_world_rhythm(service, "chaos", "rhythm:chaos:21")
    # EditingCognition attempts a native submit every time. Both rhythms are
    # refused, leaving the Telegram owner's one task intact.
    assert [t.task_id for t in state.tasks.all()] == [task.task_id]
    assert list(procedures.due_world_rhythms(now=NOW + 2 * DAY)) == []
    assert list(Procedures(config, state, {}, world=checkpoint.world).due_world_rhythms(
        now=NOW + 2 * DAY)) == []
    _world_commit(checkpoint.world.root, "episodes/new-voice.md")
    assert list(procedures.due_world_rhythms(now=NOW + 2 * DAY)) == [("staging", "rhythm:staging:22")]


def test_source_gate_reads_trailers_not_quoted_requests_or_model_outputs(tmp_path):
    rhythms = {"staging": CHAIN["sleep"] | {"sources": ["tg_"]}}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:20")
    world = checkpoint.world
    for index, source in enumerate(("rhythm:chaos:20", "task_result:task-one:done", "target_result:release")):
        world.finish(f"evt-{index}", "Quoted request\n\nSteward-Source: tg_999",
                     "A reply about tg_999", base=world.input_cursor(), source=source)
    _world_commit(world.root, "notes/unrelated.md")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == []
    # An empty tree diff still contains an accepted conversation exchange.
    world.finish("evt-message", "Please remember this.", "Understood.",
                 base=world.input_cursor(), source="tg_102")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("staging", "rhythm:staging:21")]
    assert world.changed("0" * 40, (), ("tg_",))


@pytest.mark.parametrize("sources", [[""], [" tg_"], ["tg_\n"], ["tg_ bad"]])
def test_source_gate_refuses_ambiguous_prefixes(tmp_path, sources):
    config = _config(tmp_path, tmp_path / "world").model_dump()
    config["rhythms"]["sleep"]["sources"] = sources
    with pytest.raises(ValueError, match="source prefixes"):
        StewardConfig.model_validate(config)


def test_source_gate_is_only_for_world_input(tmp_path):
    from steward_harness.config.schema import ProcedureRhythmConfig
    with pytest.raises(ValueError, match="sources apply only to world"):
        ProcedureRhythmConfig(schedule=300, procedure="review",
                             input="repositories/app/main", owner=None, sources=["tg_"])


def test_source_arriving_during_capture_remains_unseen_after_acceptance(tmp_path):
    pending = []
    def concurrent_input(_request):
        if pending:
            world = pending.pop()
            world.finish("evt-late", "A later request", "Recorded", base=world.input_cursor(),
                         source="tg_201")
    rhythms = {"staging": CHAIN["sleep"] | {"sources": ["tg_"]}}
    config, state, checkpoint, service, cognition, procedures = _chain(
        tmp_path, EditingCognition(before_return=concurrent_input), rhythms=rhythms)
    pending.append(checkpoint.world)
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:20")
    assert list(procedures.due_world_rhythms(now=NOW + DAY)) == [("staging", "rhythm:staging:21")]
    procedures.run_world_rhythm(service, "staging", "rhythm:staging:21")
    assert list(procedures.due_world_rhythms(now=NOW + 2 * DAY)) == []


def _watched(tmp_path, cognition=None, *, body, repair=None):
    """A rhythm woken only by its watch: a script that counts its own calls."""
    watch = tmp_path / "watch.sh"
    watch.write_text(f"#!/bin/sh\necho . >> {tmp_path}/watch.calls\n{body}\n")
    watch.chmod(0o755)
    rhythms = {"inbox": CHAIN["sleep"] | {"schedule": 300, "watch": str(watch), "repair": repair}}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, cognition, rhythms=rhythms)
    alerts = []
    procedures.alert = lambda key, text: alerts.append(key)
    calls = lambda: len((tmp_path / "watch.calls").read_text().split()) if (tmp_path / "watch.calls").exists() else 0
    return procedures, service, cognition, alerts, calls


def test_a_watch_that_sees_nothing_calls_no_model_and_asks_once_per_interval(tmp_path):
    event = tmp_path / "mail"
    seen = []
    procedures, service, cognition, alerts, calls = _watched(
        tmp_path, EditingCognition(before_return=seen.append),
        body=f'[ -e {event} ] || exit 1\ncat {event}')
    # A clock tick is not input: no event, no turn, however often it is polled.
    for second in (0, 60, 299):
        assert list(procedures.due_world_rhythms(now=NOW + second)) == []
    assert calls() == 1 and cognition.calls == 0
    observed = procedures.world_rhythm_observations(now=NOW + 1)["inbox"]
    assert observed["progress"] == "awaiting_input" and observed["watch"].endswith("watch.sh")

    # The next interval asks again; what it saw tells the turn why it woke.
    event.write_text("2 new messages since 2026-10-19T09:00Z")
    index = int((NOW + 300) // 300)
    assert list(procedures.due_world_rhythms(now=NOW + 300)) == [("inbox", f"rhythm:inbox:{index}")]
    procedures.run_world_rhythm(service, "inbox", f"rhythm:inbox:{index}")
    assert cognition.calls == 1 and calls() == 2 and not alerts
    assert "2 new messages since 2026-10-19T09:00Z" in seen[0].prompt

    # A run settles its interval; the watch is not asked again until the next.
    assert list(procedures.due_world_rhythms(now=NOW + 400)) == []
    assert calls() == 2


def test_a_watch_event_without_output_still_wakes_the_rhythm(tmp_path):
    procedures, service, cognition, alerts, calls = _watched(tmp_path, body="exit 0")
    assert [name for name, _ in procedures.due_world_rhythms(now=NOW)] == ["inbox"]


@pytest.mark.parametrize("body", ["echo 'keyring locked' >&2; exit 2", "kill -9 $$"])
def test_a_broken_watch_runs_no_model_and_tells_the_operator(tmp_path, body):
    procedures, service, cognition, alerts, calls = _watched(tmp_path, body=body)
    assert list(procedures.due_world_rhythms(now=NOW)) == []
    assert list(procedures.due_world_rhythms(now=NOW + 60)) == []
    assert procedures.world_rhythm_observations(now=NOW)["inbox"]["progress"] == "input_unobserved"
    # One ask per interval, one alert key per rhythm (the alert path rate-limits by key).
    assert calls() == 1 and alerts == ["watch:inbox"] and cognition.calls == 0


def test_world_changes_also_wake_a_watched_rhythm_without_asking_the_watch(tmp_path):
    watch = tmp_path / "watch.sh"
    watch.write_text("#!/bin/sh\nexit 1\n")
    watch.chmod(0o755)
    rhythms = {"x": CHAIN["sleep"] | {"schedule": 300, "watch": str(watch), "sources": ["tg_"]}}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms=rhythms)
    index = int(NOW // 300)
    procedures.run_world_rhythm(service, "x", f"rhythm:x:{index}")
    world = checkpoint.world
    world.finish("evt-v", "Post about the boat comic now.", "Noted.", base=world.input_cursor(),
                 source="tg_301")
    watch.unlink()  # Would fail if asked: the world change alone is the event.
    assert list(procedures.due_world_rhythms(now=NOW + 300)) == [("x", f"rhythm:x:{index + 1}")]


def test_lasting_watch_failure_admits_one_repair_without_running_the_rhythm(tmp_path):
    procedures, service, cognition, alerts, calls = _watched(tmp_path, body="exit 2", repair="app")
    for interval in range(6):
        assert list(procedures.due_world_rhythms(now=NOW + interval * 300)) == []
    [repair] = procedures.state.tasks.all()
    assert repair.repository == "app" and "watch-inbox" in repair.title
    assert "Watch" in repair.brief
    assert cognition.calls == 0 and calls() == 6
    # The incident is said instead of the transport-only watch alert.
    assert [key.split(":")[:2] for key in alerts] == [["incident", "watch-inbox"]]
    # A readable quiet watch resolves its own incident, not a held world turn.
    procedures._observe_rhythm_health("inbox", False, "provider held")
    (tmp_path / "watch.sh").write_text("#!/bin/sh\nexit 1\n")
    assert list(procedures.due_world_rhythms(now=NOW + 1800)) == []
    assert procedures.state.get_incident("watch-inbox").status.value == "healthy"
    assert procedures.state.get_incident("rhythm-inbox").status.value == "failing"
    assert procedures.state.tasks.get(repair.task_id).status.value == "cancelled"
    # Each transition is its own notice: the recovery is not the opening said twice.
    assert [key.split(":")[:2] for key in alerts] == [["incident", "watch-inbox"]] * 2
    assert len(set(alerts)) == 2


def test_transient_watch_failure_recovers_without_repair_or_alert(tmp_path):
    procedures, service, cognition, alerts, calls = _watched(tmp_path, body="exit 2", repair="app")
    assert list(procedures.due_world_rhythms(now=NOW)) == []
    (tmp_path / "watch.sh").write_text("#!/bin/sh\nexit 1\n")
    assert list(procedures.due_world_rhythms(now=NOW + 300)) == []
    assert procedures.state.get_incident("watch-inbox").status.value == "healthy"
    assert procedures.state.tasks.all() == [] and alerts == [] and cognition.calls == 0


@pytest.mark.parametrize("rhythm,error", [
    ({"input": "repositories/app/main", "watch": "/bin/true"}, "watch applies only to world"),
    ({"mode": "conversation", "input": "repositories/world/main", "watch": "watch.sh"},
     "bounded absolute path"),
])
def test_configuration_refuses_a_misplaced_watch(rhythm, error):
    from steward_harness.config.schema import ProcedureRhythmConfig
    with pytest.raises(ValueError, match=error):
        ProcedureRhythmConfig(schedule=300, procedure="sleep", owner=None, **rhythm)


def test_configuration_refuses_a_repair_owner_it_cannot_route(tmp_path):
    config = _night(tmp_path, tmp_path / "world", {"sleep": CHAIN["sleep"] | {"repair": "app"}}).model_dump()
    with pytest.raises(ValueError, match="rhythm repair names a configured repository"):
        StewardConfig.model_validate(config | {"rhythms": {"sleep": CHAIN["sleep"] | {"repair": "missing"}}})
    config["procedures"]["review"] = config["procedures"]["sleep"] | {"access": "read-only"}
    review = {"schedule": DAY, "procedure": "review", "input": "repositories/app/main",
              "owner": None, "repair": "app"}
    with pytest.raises(ValueError, match="rhythm repair names a configured repository"):
        StewardConfig.model_validate(config | {"rhythms": {"review": review}})


def test_configuration_refuses_a_repair_policy_held_runs_cannot_reach(tmp_path):
    config = _night(tmp_path, tmp_path / "world", {"sleep": CHAIN["sleep"] | {"repair": "app"}}).model_dump()
    # The original attempt and three continuations make four observations.
    StewardConfig.model_validate(config | {"incident_policy": {"confirm_after_failures": 3,
                                                               "transient_retries": 1}})
    with pytest.raises(ValueError, match="reaches repair within 4 failures"):
        StewardConfig.model_validate(config | {"incident_policy": {"confirm_after_failures": 4,
                                                                   "transient_retries": 1}})
    # Without a repair owner the incident policy is the pipelines' alone.
    del config["rhythms"]["sleep"]["repair"]
    StewardConfig.model_validate(config | {"incident_policy": {"confirm_after_failures": 9}})


def _repaired(tmp_path, cognition):
    state, checkpoint, service, cognition = runtime(tmp_path, cognition)
    config = _night(tmp_path, checkpoint.world.root, {"sleep": CHAIN["sleep"] | {"repair": "app"}})
    alerts = []
    procedures = Procedures(config, state, {}, world=checkpoint.world,
                            alert=lambda key, text: alerts.append((key, text)))
    return state, service, cognition, procedures, alerts


class AtCapacityOnce(EditingCognition):
    def run(self, request, *, execution_id=None):
        if self.calls == 0:
            self.calls += 1
            request()
            raise RuntimeExecutionError("Selected model is at capacity. Please try a different model.")
        return super().run(request, execution_id=execution_id)


def test_a_transient_hold_continues_by_itself_and_touches_nothing(tmp_path):
    # A provider at capacity mid-turn ran native work, so it is not retried
    # as unreached; with a repair owner it still continues by itself.
    state, service, cognition, procedures, alerts = _repaired(tmp_path, AtCapacityOnce())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "held"
    procedures.continue_held_world_rhythms(now=time.time())  # Too soon: no continuation yet.
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "held"
    procedures.continue_held_world_rhythms(now=time.time() + 3600)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.result_receipt("rhythm:sleep:20")
    assert alerts == [] and state.tasks.all() == []
    assert state.get_incident("rhythm-sleep").status.value == "healthy"


def test_a_confirmed_hold_that_clears_before_any_repair_is_said_to_no_one(tmp_path):
    class AtCapacityTwice(EditingCognition):
        def run(self, request, *, execution_id=None):
            if self.calls < 2:
                self.calls += 1
                request()
                raise RuntimeExecutionError("Selected model is at capacity.")
            return super().run(request, execution_id=execution_id)

    state, service, cognition, procedures, alerts = _repaired(tmp_path, AtCapacityTwice())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    procedures.continue_held_world_rhythms(now=time.time() + 3600)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.get_incident("rhythm-sleep").status.value == "confirmed"
    procedures.continue_held_world_rhythms(now=time.time() + 3600)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.result_receipt("rhythm:sleep:20")
    assert state.get_incident("rhythm-sleep").status.value == "healthy"
    assert alerts == [] and state.tasks.all() == []


def test_a_paused_controller_wakes_no_worker_and_a_failed_observation_stays_contained(tmp_path):
    state, service, cognition, procedures, alerts = _repaired(tmp_path, AtCapacityOnce())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    observations = procedures.world_rhythm_observations(now=time.time() + 3600)
    assert procedures.held_continuation_due(observations, now=time.time() + 3600)
    state.set_paused(True)
    assert not procedures.held_continuation_due(observations, now=time.time() + 3600)
    state.set_paused(False)

    def broken(**_):
        raise sqlite3.OperationalError("database is locked")

    state.observe_incident = broken
    procedures._observe_rhythm_health("sleep", False, "held")  # Logged, not raised.


def test_a_lasting_hold_admits_one_bounded_repair_and_then_tells_the_operator(tmp_path):
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise RuntimeExecutionError("provider adapter no longer understands the stream")

    state, service, cognition, procedures, alerts = _repaired(tmp_path, Failing())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    for _ in range(5):
        procedures.continue_held_world_rhythms(now=time.time() + 3600)
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 4  # The original attempt and three continuations, no more.
    [repair] = state.tasks.all()
    assert repair.repository == "app" and "rhythm-sleep" in repair.title
    assert "change nothing" in repair.brief
    opened, held = (key for key, _ in alerts)
    assert opened.startswith("incident:rhythm-sleep:") and held == "held:rhythm:sleep:20"


def test_the_daemon_pass_wakes_the_world_worker_for_a_held_obligation_alone(tmp_path):
    # A held interval is never eligible, so the worker used to sleep beside it.
    state, service, cognition, procedures, alerts = _repaired(tmp_path, AtCapacityOnce())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    daemon = StewardDaemon(procedures.config, tmp_path / "steward.yaml")
    daemon._procedures = procedures
    queued = []
    kernel = SimpleNamespace(
        dispatch=SimpleNamespace(submit=lambda attempt, work: queued.append((attempt, work)),
                                 reap=lambda: None),
        owners=lambda: (), tasks=SimpleNamespace(flush_inputs=lambda: None),
    )
    step = daemon._pass(state, service, kernel, SimpleNamespace(), None)
    step()
    assert "rhythm:world" not in [attempt.owner for attempt, _ in queued]  # Backing off.
    procedures.HELD_RETRY_SECONDS = 0
    state.attempts.release("rhythm:sleep")  # Its wait after the failed run is over.
    for _ in range(3):
        queued.clear()
        step()
        for attempt, work in queued:
            if attempt.owner == "rhythm:world":
                work()
    assert state.result_receipt("rhythm:sleep:20") and alerts == []


def _stall_config(tmp_path, **x_posting):
    instructions = tmp_path / "proc.md"
    instructions.write_text("Do the thing.\n")
    (tmp_path / "work").mkdir(exist_ok=True)
    procedure = {"instructions": str(instructions), "provider": "codex",
                 "model": {"model": "m", "effort": "low"}, "access": "workspace-write"}
    return StewardConfig.model_validate({
        "identity": {"name": "test", "slug": "test"},
        "provider": {"state_db": str(tmp_path / "state.db"), "workdir": str(tmp_path / "work")},
        "world": {"root": str(tmp_path / "world")},
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"operator": 3}},
        "procedures": {"x-posting": procedure, "staging": procedure, "chaos": procedure},
        "rhythms": {
            "x-posting": {"schedule": 1800, "procedure": "x-posting", "input": "world",
                          "owner": "telegram:3", **x_posting},
            "staging": {"schedule": 300, "procedure": "staging", "input": "world",
                        "paths": ["episodes/"], "owner": "telegram:3"},
            "chaos": {"after": "staging", "procedure": "chaos", "input": "world",
                      "owner": "telegram:3"},
        },
    })


def test_unconditional_world_rhythm_long_silence_is_flagged_stalled(tmp_path):
    procedures = Procedures(_stall_config(tmp_path), None, {})
    stale, fresh = 1800 * 5, 1800 * 2  # past and within four missed intervals
    observations = {
        "x-posting": {"evidence_age_seconds": stale},
        "staging": {"evidence_age_seconds": stale},  # paths-gated: quiet by design
        "chaos": {"evidence_age_seconds": stale},  # after-gated: quiet by design
    }
    assert procedures.stalled_world_rhythms(observations) == ["x-posting"]
    observations["x-posting"]["evidence_age_seconds"] = fresh
    assert procedures.stalled_world_rhythms(observations) == []
    # Never having run is not a stall; there is no cadence to miss yet.
    observations["x-posting"]["evidence_age_seconds"] = None
    assert procedures.stalled_world_rhythms(observations) == []


@pytest.mark.parametrize("gate", [{"watch": "/opt/watch/x-posting-wake"}, {"sources": ["desk"]}])
def test_a_watched_or_sourced_rhythms_silence_is_not_a_stall(tmp_path, gate):
    procedures = Procedures(_stall_config(tmp_path, **gate), None, {})
    assert procedures.stalled_world_rhythms({"x-posting": {"evidence_age_seconds": 1800 * 50}}) == []


@pytest.mark.parametrize("unprepared", [
    WorldContentConflict("accepted world conflicts with retained workspace: index.lock: File exists"),
    WorldUpdatePending("world checkout session-1 was not built"),
])
def test_a_checkout_that_cannot_be_prepared_consumes_no_continuation(tmp_path, monkeypatch, unprepared):
    # A lock left in the retained checkout refused every continuation before
    # any provider started. Each was recorded as an interrupted attempt, the
    # three a repair owner allows were spent on it, and the rhythm then stood
    # held for days after the lock was gone, with its watch never asked.
    state, service, cognition, procedures, alerts = _repaired(tmp_path, AtCapacityOnce())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    procedures.continue_held_world_rhythms(now=time.time() + 3600)
    reserved = state.rhythm_turns(ConversationId("rhythm:sleep"))[-1]
    checkpoint = service._workspace

    def refuse(**_):
        raise unprepared
    monkeypatch.setattr(checkpoint, "checkout", refuse)
    for _ in range(6):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    # No provider received the source: it is still the one queued continuation.
    assert state.get_turn(reserved.turn_id) == reserved
    assert len(state.rhythm_turns(ConversationId("rhythm:sleep"))) == 2
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "continuation_queued"
    # The attempt ledger paces the asking and says a wait that lasts.
    waiting = state.attempts.last("rhythm:sleep")
    assert (waiting.outcome, waiting.count) == ("unreachable", 7)  # The failed run, then six refusals.
    monkeypatch.undo()
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.result_receipt("rhythm:sleep:20")
    assert state.attempts.last("rhythm:sleep") is None and alerts == []


def test_a_first_run_whose_checkout_cannot_be_prepared_stays_due(tmp_path, monkeypatch):
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path)

    def refuse(**_):
        raise WorldContentConflict("accepted world conflicts with retained workspace")
    monkeypatch.setattr(checkpoint, "checkout", refuse)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.rhythm_turns(ConversationId("rhythm:sleep")) == []
    assert list(procedures.due_world_rhythms(now=NOW)) == [("sleep", "rhythm:sleep:20")]
    monkeypatch.undo()
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert state.result_receipt("rhythm:sleep:20") and cognition.calls == 1


def test_an_attempt_a_deferral_ended_is_a_hold_like_any_other(tmp_path):
    # Which error ended the attempt does not decide what it is: an interrupted
    # attempt is a hold, so its health is observed and the operator hears it.
    class LineageMoved(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise ConversationBusy("conversation lineage changed before native session start")

    state, service, cognition, procedures, alerts = _repaired(tmp_path, LineageMoved())
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "held"
    assert state.get_incident("rhythm-sleep").consecutive_failures == 1
    for _ in range(5):
        procedures.continue_held_world_rhythms(now=time.time() + 3600)
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    assert cognition.calls == 4
    [repair] = state.tasks.all()
    assert "rhythm-sleep" in repair.title
    opened, held = alerts
    assert opened[0].startswith("incident:rhythm-sleep:") and held[0] == "held:rhythm:sleep:20"
    assert "/rhythm run sleep" in held[1]


class _LeavesFilesThenFails(EditingCognition):
    """One run that writes product files and dies; every later run succeeds."""

    def run(self, request, *, execution_id=None):
        if self.calls == 0:
            self.calls += 1
            prepared = request()
            (prepared.cwd / "today.md").write_text("the digest of a day that is over\n")
            (prepared.cwd / "half-written.md").write_text("partial\n")
            raise RuntimeExecutionError("provider died mid-run")
        return super().run(request, execution_id=execution_id)


def test_a_fresh_run_after_supersession_neither_sees_nor_commits_what_the_dead_run_left(tmp_path, monkeypatch):
    # A digest resumed three days late in its old checkout would be committed
    # as today's. The run that replaces a dead interval starts from the
    # accepted world instead, and the dead run's files go with its checkout.
    seen = []
    cognition = _LeavesFilesThenFails(before_return=lambda request: seen.append(
        sorted(path.name for path in request.cwd.iterdir())))
    config, state, checkpoint, service, cognition, _ = _rhythm(tmp_path, cognition)
    alerts = []
    procedures = Procedures(config, state, {}, world=checkpoint.world,
                            alert=lambda key, text: alerts.append((key, text)))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    workspace = checkpoint.workspace(ConversationId("rhythm:sleep").workspace)
    assert (workspace / "today.md").exists()
    dead = state.rhythm_turns(ConversationId("rhythm:sleep"))[0]

    # The next day's pass: the old interval is over before the new one runs.
    monkeypatch.setattr("steward_harness.procedures.time.time", lambda: NOW + DAY)
    state.attempts.release("rhythm:sleep")
    procedures.advance_world_rhythm(service)
    assert state.result_receipt("rhythm:sleep:21") and not state.result_receipt("rhythm:sleep:20")
    assert cognition.calls == 2
    [present] = seen
    assert "today.md" not in present and "half-written.md" not in present
    world = checkpoint.world.root
    assert not (world / "today.md").exists() and not (world / "half-written.md").exists()
    tracked = subprocess.run(["git", "-C", str(world), "ls-files"], capture_output=True, text=True,
                             check=True).stdout
    assert "today.md" not in tracked and "half-written.md" not in tracked
    # It ended in a state that says so, with the reason it never completed.
    ended = state.get_turn(dead.turn_id)
    assert ended.state == "interrupted"
    assert ended.status_reason == "superseded by rhythm:sleep:21: provider died mid-run"
    # The operator hears it once, however many passes follow. The first alert
    # is the hold itself, said when it started.
    procedures.advance_world_rhythm(service)
    procedures.supersede_world_rhythms(service)
    assert [key for key, _ in alerts] == ["held:sleep", "superseded:sleep"]
    text = alerts[1][1]
    assert "rhythm:sleep:20" in text and "rhythm:sleep:21 is now due" in text and "provider died mid-run" in text
    # What the removal destroyed is in the report, not only gone.
    assert "2 changed or untracked paths (half-written.md, today.md)" in text
    assert procedures.world_rhythm_observations(now=NOW + DAY)["sleep"]["superseding"] == []
    assert state.rhythm_turns(ConversationId("rhythm:sleep"))[1].source_event_key == "rhythm:sleep:21"


def test_supersession_counts_work_attempted_after_a_different_interval_was_accepted():
    from steward_harness.procedures import stale_intervals

    first = SimpleNamespace(state="interrupted", started_at="01", status_reason="failed")
    accepted = SimpleNamespace(state="completed", started_at="02")
    later = SimpleNamespace(state="interrupted", started_at="03", status_reason="continuation failed")
    assert stale_intervals({30: [first, later], 31: [accepted]}, "sleep", 4, lambda key: True) == [30]


def test_a_continuation_still_queued_when_the_next_interval_is_due_never_runs(tmp_path, monkeypatch):
    def fail(request):
        raise RuntimeExecutionError("provider failed")
    config, state, checkpoint, service, cognition, procedures = _rhythm(tmp_path, EditingCognition(fail))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    procedures.continue_world_rhythm("sleep", now=NOW)
    reserved = state.rhythm_turns(ConversationId("rhythm:sleep"))[-1]
    assert procedures.world_rhythm_observations(now=NOW)["sleep"]["progress"] == "continuation_queued"
    alerts = []
    procedures.alert = lambda key, text: alerts.append(text)
    seen = []
    cognition.before_return = lambda request: seen.append(request.prompt)
    monkeypatch.setattr("steward_harness.procedures.time.time", lambda: NOW + DAY)
    state.attempts.release("rhythm:sleep")
    procedures.advance_world_rhythm(service)
    # Yesterday's continuation is over with its interval; today's run is a fresh one.
    ended = state.get_turn(reserved.turn_id)
    assert ended.state == "interrupted" and ended.status_reason.startswith("superseded by rhythm:sleep:21")
    assert state.result_receipt("rhythm:sleep:21") and not state.result_receipt("rhythm:sleep:20")
    assert any("provider failed" in message for message in alerts)
    [prompt] = seen
    assert "Continue the open obligation" not in prompt


def test_discard_refuses_an_executing_turn_before_claim(tmp_path):
    _, state, checkpoint, service, _, _ = _rhythm(tmp_path)
    owner = ConversationId("rhythm:sleep")
    state.open_conversation(owner, provider="codex", profile="balanced")
    turn, _ = state.start_turn(owner, "rhythm:sleep:20", "rhythm", "sleep")
    service._executing.add(str(turn.turn_id))
    with pytest.raises(ConversationBusy, match="still executes"):
        service.discard_workspace(owner)


def test_work_still_in_hand_outlives_its_interval(tmp_path, monkeypatch):
    # Supersession ends work nobody holds. A run whose output is retained and
    # awaits acceptance is finished, not dropped, when the next day arrives.
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, rhythms={"sleep": CHAIN["sleep"]})
    monkeypatch.setattr(service, "_prepare_completion", lambda _: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    monkeypatch.undo()
    tomorrow = procedures.world_rhythm_observations(now=NOW + DAY, writer_active=False)["sleep"]
    assert tomorrow["event"] == "rhythm:sleep:20" and tomorrow["superseding"] == []
    with pytest.raises(ConversationBusy):
        service.discard_workspace(ConversationId("rhythm:sleep"))


def test_a_watched_rhythm_asks_its_watch_again_once_its_held_interval_is_over(tmp_path):
    # A held interval asks its watch nothing. Held for good, an inbox rhythm
    # went five days without reading mail, its watch never polled.
    rhythms = {"sleep": CHAIN["sleep"] | {"schedule": 300, "watch": "/bin/true"}}

    class FailingOnce(EditingCognition):
        def run(self, request, *, execution_id=None):
            if self.calls == 0:
                self.calls += 1
                request()
                raise RuntimeExecutionError("records could not be captured: index.lock: File exists")
            return super().run(request, execution_id=execution_id)

    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, FailingOnce(), rhythms=rhythms)
    asked = []
    procedures._watch = lambda name, command, index: asked.append(index) or "mail arrived"
    first = NOW // 300
    assert list(procedures.due_world_rhythms(now=NOW)) == [("sleep", f"rhythm:sleep:{first}")]
    procedures.run_world_rhythm(service, "sleep", f"rhythm:sleep:{first}")
    asked.clear()
    assert list(procedures.due_world_rhythms(now=NOW + 60)) == [] and asked == []
    assert list(procedures.due_world_rhythms(now=NOW + 300)) == [("sleep", f"rhythm:sleep:{first + 1}")]
    assert asked == [first + 1]
    procedures.run_world_rhythm(service, "sleep", f"rhythm:sleep:{first + 1}")
    assert state.result_receipt(f"rhythm:sleep:{first + 1}")


def test_a_rhythm_that_fails_every_interval_is_paced_not_started_every_interval(tmp_path, monkeypatch):
    # Without the old interval in front of it, a five-minute rhythm that fails
    # every run would start a model every five minutes for as long as it does.
    class Failing(EditingCognition):
        def run(self, request, *, execution_id=None):
            self.calls += 1
            request()
            raise RuntimeExecutionError("provider failed")

    import steward_harness.attempts as ledger
    rhythms = {"sleep": CHAIN["sleep"] | {"schedule": 300}}
    config, state, checkpoint, service, cognition, procedures = _chain(tmp_path, Failing(), rhythms=rhythms)
    clock = [float(NOW)]
    monkeypatch.setattr(ledger.time, "time", lambda: clock[0])
    for _ in range(24 * 12):  # A day of five-minute intervals.
        procedures.advance_world_rhythm(service)
        clock[0] += 300
    assert 12 <= cognition.calls <= 12 + 24
    assert any("rhythm:sleep has had no answer" in text for text in reports(state))


def test_a_paused_rhythm_is_not_superseded_and_its_checkout_is_not_touched(tmp_path, monkeypatch):
    # An operator pauses a rhythm to look at what a failed run left. The next
    # interval coming due must not delete that from under them.
    config, state, checkpoint, service, cognition, _ = _rhythm(tmp_path, _LeavesFilesThenFails())
    alerts = []
    procedures = Procedures(config, state, {}, world=checkpoint.world,
                            alert=lambda key, text: alerts.append(key))
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:20")
    workspace = checkpoint.workspace(ConversationId("rhythm:sleep").workspace)
    dead = state.rhythm_turns(ConversationId("rhythm:sleep"))[0]
    state.set_rhythm_paused("sleep", True)
    monkeypatch.setattr("steward_harness.procedures.time.time", lambda: NOW + DAY)
    state.attempts.release("rhythm:sleep")
    procedures.advance_world_rhythm(service)
    procedures.supersede_world_rhythms(service)
    procedures.run_world_rhythm(service, "sleep", "rhythm:sleep:21")  # Even asked for by name.
    assert (workspace / "today.md").read_text() == "the digest of a day that is over\n"
    assert state.get_turn(dead.turn_id) == dead and cognition.calls == 1
    assert alerts == ["held:sleep"]
    # Resumed, the rule applies as for any rhythm.
    state.set_rhythm_paused("sleep", False)
    state.attempts.release("rhythm:sleep")
    procedures.advance_world_rhythm(service)
    assert state.result_receipt("rhythm:sleep:21") and not workspace.joinpath("today.md").exists()
    assert alerts == ["held:sleep", "superseded:sleep"]
