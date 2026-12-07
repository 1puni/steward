"""Focused construction tests for the executable state-native daemon."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from test_world_turn_checkpoint import _git_world as make_world
from steward_harness.attempts import Attempt
from steward_harness.inbox import EventLog, Inbox, Source, settle
from steward_harness.lease import Lease
from steward_harness.world_events import ExchangeDue
from steward_harness.world.turn_checkpoint import WorldContentConflict, WorldUpdatePending
from steward_harness.runtime.contracts import NativeStorageDeferred, RuntimeExecutionError, RuntimeUnavailable
from state_fixtures import (
    submit_turn_task,
    accept_conversation_turn,
    admit_task,
    close_task_slice,
    reports,
    running,

)
from steward_harness.repository_reconciler import RepositoryReconciler
from steward_harness.cognition import Cognition
from steward_harness.config.schema import StewardConfig, UntrustedExecutionConfig
from steward_harness.conversations import ConversationService
from steward_harness.daemon import KernelCommands, StewardDaemon
from steward_harness.deploy.release import ReleaseManager
from steward_harness.git_transport import ControllerGitTransport, GitTransportError
from steward_harness.incidents.kernel import IncidentProbeLoop
from steward_harness.kernel import Dispatch
from steward_harness.runtime.execution import BoundaryStatus, UntrustedExecutionBroker
from steward_harness.task_lock import task_lock
from steward_harness.state import (
    ConversationBusy,
    ConversationId,
    StateDatabase,
)
from steward_harness.state import (
    TaskId,
    TaskSpec,
    TaskStatus,
)
from steward_harness.lease import Busy
from world_fixtures import ReadingAdapter


def test_first_pass_recovers_world_edits_after_starting_services(tmp_path, monkeypatch):
    from test_world_durability import Crash, run, runtime

    state, checkpoint, inbound, cognition = runtime(tmp_path)
    cognition.submit = False  # This fixture tests world recovery, not task dispatch.
    prepare = state.record_candidate

    def crash_after_prepare(*args, **kwargs):
        prepare(*args, **kwargs)
        raise Crash("prepared but not applied")

    monkeypatch.setattr(state, "record_candidate", crash_after_prepare)
    with pytest.raises(Crash):
        run(inbound)
    assert state.pending_turns()
    assert not (checkpoint.world.root / "decision.md").exists()

    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "world": {"root": str(checkpoint.world.root)},
    })
    adapter = ReadingAdapter("unused", lambda _: pytest.fail("startup repeated cognition"))
    daemon = StewardDaemon(config, tmp_path / "steward.yaml", adapters={"codex": adapter})
    conversation = state.get_or_create_conversation(
        "desk", "abandoned", provider="codex", profile="balanced",
    )
    abandoned, _ = state.start_turn(conversation.conversation_id, "old-input", "desk", "Interrupted input")
    observed = threading.Event()
    pending = StateDatabase.pending_task_result_conversations

    def observe_recovered(database):
        if database.pending_turns():
            return pending(database)
        assert (checkpoint.world.root / "decision.md").read_text().startswith("The private consumer")
        with database.connect() as connection:
            assert connection.execute(
                "SELECT state FROM turns WHERE turn_id=?", (str(abandoned.turn_id),),
            ).fetchone()[0] == "interrupted"
        observed.set()
        return pending(database)

    monkeypatch.setattr(StateDatabase, "pending_task_result_conversations", observe_recovered)
    with running(daemon):
        assert observed.wait(5), "the poller did not observe retained turn recovery"
        assert cognition.calls == 1
        assert adapter.requests == []


def _config(tmp_path, **provider_overrides) -> StewardConfig:
    workdir = tmp_path / "work"
    workdir.mkdir()
    provider = {
        "state_db": str(tmp_path / "state.db"),
        "workdir": str(workdir),
        **provider_overrides,
    }
    return StewardConfig.model_validate(
        {"identity": {"name": "Steward", "slug": "test"}, "provider": provider}
    )


def test_daemon_incident_callback_admits_an_ordinary_repair_task(tmp_path) -> None:
    workdir = tmp_path / "work"
    repository = tmp_path / "repository"
    workdir.mkdir()
    repository.mkdir()
    config = StewardConfig.model_validate(
        {
            "identity": {"name": "Steward", "slug": "test"},
            "provider": {
                "state_db": str(tmp_path / "state.db"),
                "workdir": str(workdir),
                "fallback_families": [],
            },
            "incident_policy": {
                "confirm_after_failures": 1,
                "transient_retries": 0,
                "recovery_cooldown_seconds": 0,
                "repair_failure_cooldown_seconds": 0,
            },
            "repositories": {
                "app": {
                    "path": str(repository),
                    "remote_url": str(tmp_path / "remote.git"),
                }
            },
            "pipelines": {
                "health": {
                    "repository": "app",
                    "probe": {
                        "type": "command",
                        "command": {"argv": ["false"]},
                    },
                }
            },
        }
    )
    state = StateDatabase(config.provider.state_db)
    notifications = []

    def notify(message):
        # A separate read sees the admitted task before any transport effect.
        incident = state.get_incident("health")
        assert incident is not None and incident.repair_task_id is not None
        assert state.tasks.get(incident.repair_task_id).status is TaskStatus.QUEUED
        notifications.append(message)

    callback = IncidentProbeLoop(
        # Run the real command as the test user; split-identity enforcement
        # has its own Linux acceptance cases.
        state, config, UntrustedExecutionBroker(config.execution),
         notify=notify,
    )
    callback.observe("health")

    assert state.get_incident("health").last_details == "command: Command exited 1"
    tasks = state.tasks.all()
    assert len(tasks) == 1
    assert tasks[0].repository == "app"
    assert tasks[0].origin_kind.value == "incident_repair"
    assert notifications == [
        f"[health] repair_admitted ({tasks[0].task_id}): repair task admitted"
    ]


def test_daemon_lease_uses_kernel_identity(tmp_path) -> None:
    daemon = StewardDaemon(_config(tmp_path), tmp_path / "steward.yaml", adapters={})

    assert daemon._daemon_lease().path.name == ".state.db.kernel.lock"


def test_daemon_holds_one_process_lease_around_runtime_construction(
    tmp_path, monkeypatch
) -> None:
    config = _config(tmp_path)
    first = StewardDaemon(config, tmp_path / "steward.yaml", adapters={})
    second = StewardDaemon(config, tmp_path / "steward.yaml", adapters={})
    monkeypatch.setattr(
        second,
        "_start_owned",
        lambda: pytest.fail("runtime construction occurred without the daemon lease"),
    )

    with first._daemon_lease(), pytest.raises(Busy):
        second.run_forever(poll_seconds=0.01)


def test_boundary_is_checked_before_runtime_construction(tmp_path, monkeypatch) -> None:
    config = StewardConfig.model_validate(
        {
            "identity": {"name": "Steward", "slug": "test"},
            "provider": {
                "state_db": str(tmp_path / "state.db"),
                "workdir": str(tmp_path / "work"),
            },
            "repositories": {
                "app": {
                    "path": str(tmp_path / "app"),
                    "remote_url": "https://example.invalid/app.git",
                }
            },
        }
    )
    broker = UntrustedExecutionBroker(config.execution)
    monkeypatch.setattr(
        broker,
        "status",
        lambda: BoundaryStatus(False, "no agent identity"),
    )
    daemon = StewardDaemon(
        config, tmp_path / "steward.yaml", broker=broker, adapters={}
    )
    monkeypatch.setattr(
        daemon,
        "_start_owned",
        lambda: pytest.fail("state initialized before boundary validation"),
    )

    with pytest.raises(RuntimeError, match="no agent identity"):
        daemon.run_forever(poll_seconds=0.01)

    assert not (tmp_path / "state.db").exists()


def test_commands_route_multiple_tasks_independently_of_the_steward(tmp_path) -> None:
    config = _config(
        tmp_path,
        default_family="codex",
        fallback_families=["future-provider"],
    )
    state = StateDatabase(config.provider.state_db)
    cognition = Cognition({})
    conversations = ConversationService(
        state,
        cognition,
        provider_order=config.provider.family_order,
        profile="balanced",
        workspace=tmp_path / "work",
        timeout_seconds=10,

    )
    commands = KernelCommands(
        config,
        state,
        conversations,
        cast(RepositoryReconciler, SimpleNamespace()),
        {},
        UntrustedExecutionBroker(config.execution),
    )

    switched = commands("model_family", "future-provider", 1, 42, 7)
    conversation = state.find_conversation("telegram", "42")
    assert conversation is not None
    assert conversation.provider == "future-provider"
    assert "no foreign session" in switched

    tasks = []
    for index in range(2):
        turn, _ = state.start_turn(
            conversation.conversation_id, f"task-{index}", "operator", "Do the work"
        )
        state.bind_conversation_provider(conversation.conversation_id, "codex", "steward-session")
        task_id = submit_turn_task(state, turn.turn_id, TaskSpec("app", f"Task {index}", "Complete this work."))
        accept_conversation_turn(
            state,
            turn.turn_id,
            reply_text="Proposed work",
            provider="codex",
            model="model",
            provider_session_id="steward-session",
        )
        tasks.append(state.tasks.get(task_id))
    first, second = tasks
    assert len({first.session_id, second.session_id, conversation.conversation_id}) == 3
    # A task's session is named after the task, so it cannot be another task's
    # or the topic's without being a different string. The collision a `UNIQUE`
    # column used to refuse is now unwritable: there is no column to rename.
    assert first.session_id == ConversationId.for_task(first.task_id)
    state.bind_conversation_provider(first.session_id, "codex", "task-session")
    commands("model_family", "future-provider", 1, 42, 7)
    assert state.find_conversation(conversation.transport, conversation.transport_key).provider == "future-provider"
    assert state.get_conversation(state.tasks.get(first.task_id).session_id).provider_session_id == "task-session"
    commands("model", "deep", 1, 42, 7)
    commands("model_family", "codex", 1, 42, 7)
    assert "codex/deep" in commands("model", None, 1, 42, 7)
    assert (
        state.get_conversation(state.tasks.get(first.task_id).session_id).provider_session_id == "task-session"
    )
    assert state.get_conversation(state.tasks.get(first.task_id).session_id).profile == "balanced"

    assert "codex/balanced" in commands("task", f"model {first.task_id}", 1, 42, 7)
    commands("task", f"model {first.task_id} fast", 1, 42, 7)
    commands("task", f"model_family {first.task_id} codex", 1, 42, 7)
    assert (
        state.get_conversation(state.tasks.get(first.task_id).session_id).provider_session_id == "task-session"
    )
    commands("task", f"model_family {first.task_id} future-provider", 1, 42, 7)
    changed = state.get_conversation(state.tasks.get(first.task_id).session_id)
    assert changed.provider == "future-provider"
    assert changed.profile == "fast"
    assert changed.generation == 2
    assert changed.provider_session_id is None
    assert "future-provider/fast" in commands(
        "task", f"model_family {first.task_id}", 1, 42, 7
    )
    # An old execution callback cannot restore its session after the switch.
    with pytest.raises(ConversationBusy):
        state.bind_conversation_provider(first.session_id, "codex", "stale-session", expected_generation=1)
    assert state.get_conversation(first.session_id) == changed
    assert state.get_conversation(state.tasks.get(second.task_id).session_id).provider == "codex"
    assert state.get_conversation(state.tasks.get(second.task_id).session_id).profile == "balanced"
    assert "codex/deep" in commands("model", None, 1, 42, 7)
    for verb, value in [("model", "invalid"), ("model_family", "unconfigured")]:
        assert "⚠️" in commands("task", f"{verb} {first.task_id} {value}", 1, 42, 7)
    assert state.get_conversation(first.session_id) == changed
    assert "⚠️" in commands("task", "model no-such-task", 1, 42, 7)

    assert "not configured" in commands("model_family", "unconfigured", 1, 42, 7)

    commands("pause", None, 1, 42, 7)
    assert state.paused()
    commands("resume", None, 1, 42, 7)
    assert not state.paused()


def test_task_cancel_records_an_operator_reason(tmp_path) -> None:
    config = _config(tmp_path, fallback_families=[])
    state = StateDatabase(config.provider.state_db)
    cognition = Cognition({})
    conversations = ConversationService(
        state,
        cognition,
        provider_order=config.provider.family_order,
        profile="balanced",
        workspace=tmp_path / "work",
        timeout_seconds=10,

    )
    commands = KernelCommands(
        config,
        state,
        conversations,
        cast(RepositoryReconciler, SimpleNamespace()),
        {},
        UntrustedExecutionBroker(config.execution),
    )
    task_id = admit_task(
        state,
        TaskSpec("app", "Superseded deployment", "Historical exact SHA failed."),
        provider="codex",
        profile="balanced",
    ).task_id
    state.tasks.hold(task_id, "blocked", "deployment was overtaken")

    reply = commands(
        "task",
        f"cancel {task_id} :: superseded by active descendant",
        1,
        42,
        7,
    )

    cancelled = state.tasks.get(task_id)
    assert "Cancellation recorded" in reply
    assert cancelled.status is TaskStatus.CANCELLED
    assert cancelled.reason == "superseded by active descendant"


def test_one_cancel_closes_several_superseded_tasks(tmp_path) -> None:
    """Bulk cleaning belongs to the command that already cancels.

    The task board reads only, so the operator's second ask — closing work a
    later task made pointless — is served here rather than by a second way of
    cancelling with its own semantics. Each id is attempted on its own: one
    unknown slug must not withdraw nothing else.
    """
    config = _config(tmp_path, fallback_families=[])
    state = StateDatabase(config.provider.state_db)
    conversations = ConversationService(
        state,
        Cognition({}),
        provider_order=config.provider.family_order,
        profile="balanced",
        workspace=tmp_path / "work",
        timeout_seconds=10,

    )
    commands = KernelCommands(
        config,
        state,
        conversations,
        cast(RepositoryReconciler, SimpleNamespace()),
        {},
        UntrustedExecutionBroker(config.execution),
    )
    superseded = [
        admit_task(
            state, TaskSpec("app", f"Historical attempt {ordinal}", "Overtaken.")
        ).task_id
        for ordinal in range(3)
    ]

    reply = commands(
        "task",
        f"cancel {superseded[0]} {superseded[1]} nobody-admitted-this "
        f"{superseded[2]} :: superseded by the consolidated rollout",
        1,
        42,
        7,
    )

    assert reply.count("Cancellation recorded") == 3
    assert "⚠️ nobody-admitted-this: unknown task" in reply
    for task_id in superseded:
        closed = state.tasks.get(task_id)
        assert closed.status is TaskStatus.CANCELLED
        assert closed.reason == "superseded by the consolidated rollout"


def _cancel_conversation_task(
    state: StateDatabase, transport: str, transport_key: str
) -> TaskId:
    conversation = state.get_or_create_conversation(
        transport,  # type: ignore[arg-type]
        transport_key,
        provider="codex",
        profile="balanced",
    )
    turn, _started = state.start_turn(
        conversation.conversation_id,
        f"event-{transport_key}",
        "operator",
        "Please do this",
    )
    task_id = submit_turn_task(state, turn.turn_id, TaskSpec("app", "Report completion", "Do the work."))
    accept_conversation_turn(
        state,
        turn.turn_id,
        reply_text="Task admitted.",
        provider="codex",
        model="gpt",
        provider_session_id=None,
    )
    state.tasks.cancel(task_id, "operator stopped it")
    return task_id


def test_daemon_delivers_task_truth_to_the_desk_that_admitted_it(tmp_path, monkeypatch) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    events = tmp_path / "desk" / "events.jsonl"
    config = StewardConfig.model_validate(
        {
            "identity": {"name": "Steward", "slug": "test"},
            "repositories": {"app": {"path": str(tmp_path / "repo"), "remote_url": "https://example.invalid/app.git"}},
            "provider": {
                "state_db": str(tmp_path / "state.db"),
                "workdir": str(workdir),
                "fallback_families": [],
            },
            "desk": {
                "inbox_dir": str(tmp_path / "inbox"),
                "events_file": str(events),
            },
        }
    )
    reviewer = ReadingAdapter("review-session", lambda request: "")
    daemon = StewardDaemon(
        config, tmp_path / "steward.yaml", adapters={"codex": reviewer}
    )
    daemon.broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    monkeypatch.setattr(daemon, "_require_boundary", lambda: None)
    state = StateDatabase(config.provider.state_db)
    task_id = _cancel_conversation_task(state, "desk", "7")
    sent = threading.Event()
    append = EventLog.append

    def record(events, kind, text, msg_id=""):
        append(events, kind, text, msg_id)
        if kind == "reply":
            sent.set()

    monkeypatch.setattr(EventLog, "append", record)
    with running(daemon) as errors:
        assert sent.wait(5), errors

    assert reviewer.requests == []
    assert str(task_id) in events.read_text()
    assert "Task cancelled" in events.read_text()


@pytest.mark.parametrize("busy_error", [Busy, ConversationBusy, WorldUpdatePending, WorldContentConflict,
                                        NativeStorageDeferred])
def test_daemon_requeues_desk_ingress_when_owner_is_busy(tmp_path, busy_error) -> None:
    config = StewardConfig.model_validate(
        {
            "identity": {"name": "Steward", "slug": "test"},
            "desk": {
                "inbox_dir": str(tmp_path / "inbox"),
                "events_file": str(tmp_path / "events.jsonl"),
            },
        }
    )
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    queued = inbox_dir / "1.000000-busy.json"
    queued.write_text(
        '{"kind":"message","text":"wait","origin":"web","id":"busy"}'
    )
    daemon = StewardDaemon(config, tmp_path / "steward.yaml", adapters={})

    attempts = []

    def busy(**kwargs):
        attempts.append(kwargs["source_event_key"])
        if len(attempts) == 1:
            raise busy_error("Owner is busy")
        return SimpleNamespace(transport_reply="Accepted after deferral")

    desk = daemon._desk(cast(ConversationService, SimpleNamespace(run_turn=busy)))
    assert desk is not None
    ledger = StateDatabase(tmp_path / "state.db").attempts
    assert not settle(desk, desk.inbox.claim(desk.inbox.pending()[0]), ledger)

    assert queued.exists()
    assert not list(inbox_dir.glob("*.failed"))
    assert not Path(config.desk.events_file).exists()
    assert ledger.last(f"message:{inbox_dir.resolve()}:busy").outcome == "unreachable"
    assert settle(desk, desk.inbox.claim(desk.inbox.pending()[0]), ledger)
    assert ledger.last(f"message:{inbox_dir.resolve()}:busy") is None
    assert attempts == ["busy", "busy"]
    assert not queued.exists()
    assert "Accepted after deferral" in Path(config.desk.events_file).read_text()


@pytest.mark.parametrize("refusal", [RuntimeExecutionError, RuntimeUnavailable])
def test_a_provider_refusing_a_desk_turn_fails_the_message_not_the_controller(tmp_path, refusal) -> None:
    # 2026-09-25: a Claude session limit on one desk turn exited gg's controller.
    config = StewardConfig.model_validate({
        "identity": {"name": "Steward", "slug": "test"},
        "desk": {"inbox_dir": str(tmp_path / "inbox"), "events_file": str(tmp_path / "events.jsonl")},
    })
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    (inbox_dir / "1.000000-limit.json").write_text('{"kind":"message","text":"hi","origin":"web","id":"limit"}')
    daemon = StewardDaemon(config, tmp_path / "steward.yaml", adapters={})

    def refuse(**kwargs):
        raise refusal("Claude: You've hit your session limit")

    desk = daemon._desk(cast(ConversationService, SimpleNamespace(run_turn=refuse)))
    assert desk is not None
    assert settle(desk, desk.inbox.claim(desk.inbox.pending()[0]), StateDatabase(tmp_path / "state.db").attempts)
    assert list(inbox_dir.glob("*.failed"))
    assert not list(inbox_dir.glob("*.json"))


# 42 is configured, 582 and 4568 are not, and 0 is General — the topic every
# message sent outside a thread lands in, and the one a live instance's stranded
# results were owed to.
@pytest.mark.parametrize("topic_id", [42, 582, 4568, 0])
@pytest.mark.parametrize("restart_after_failure", [False, True])
def test_daemon_delivers_task_truth_to_the_telegram_topic_that_admitted_it(
    tmp_path, monkeypatch, topic_id, restart_after_failure
) -> None:
    sent: list[tuple[int, int, str]] = []
    delivered = threading.Event()
    failed = threading.Event()
    transport_unavailable = restart_after_failure

    class Telegram:
        def __init__(self, config, *_args, **_kwargs):
            self.config = config
            self.source = Source(Inbox(tmp_path / "telegram-inbox"), lambda _message: None)

        def start(self):
            return None

        def raise_if_failed(self):
            return None

        def send_reply(self, chat_id, topic_id, text):
            sent.append((chat_id, topic_id, text))
            delivered.set()

        def send_result(self, chat_id, topic_id, text, source_key):
            if transport_unavailable:
                failed.set()
                raise OSError("transport unavailable")
            self.send_reply(chat_id, topic_id, text)

        def stop(self):
            return None

        def request_stop(self):
            return None

    monkeypatch.setattr("steward_harness.daemon.TelegramService", Telegram)
    workdir = tmp_path / "work"
    workdir.mkdir()
    config = StewardConfig.model_validate(
        {
            "identity": {"name": "Steward", "slug": "test"},
            "repositories": {"app": {"path": str(tmp_path / "repo"), "remote_url": "https://example.invalid/app.git"}},
            "provider": {
                "state_db": str(tmp_path / "state.db"),
                "workdir": str(workdir),
                "fallback_families": [],
            },
            "telegram": {
                "token_path": str(tmp_path / "token"),
                "chat_id": 99,
                "allowed_users": [7],
                "topics": {"steward": 42},
            },
        }
    )
    reviewer = ReadingAdapter("review-session", lambda request: "SILENT")
    def make_daemon():
        daemon = StewardDaemon(
            config, tmp_path / "steward.yaml", adapters={"codex": reviewer}
        )
        # No external service or split execution identity in this fixture.
        monkeypatch.setattr(daemon, "_require_boundary", lambda: None)
        daemon.broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
        return daemon

    state = StateDatabase(config.provider.state_db)
    task_id = _cancel_conversation_task(state, "telegram", str(topic_id))
    if restart_after_failure:
        with running(make_daemon()) as errors:
            assert failed.wait(5), errors
        receipt, = state.pending_result_receipts()
        assert "reply" in receipt
        assert not receipt.get("done")
        transport_unavailable = False

    daemon = make_daemon()
    with running(daemon) as errors:
        assert delivered.wait(5), errors

    assert reviewer.requests == []
    assert len(sent) == 1
    assert sent[0][:2] == (99, topic_id)
    assert str(task_id) in sent[0][2]
    assert not state.pending_result_receipts()


def test_task_note_command_reports_pending_then_consumed_context(tmp_path):
    from steward_harness.state import CheckpointDisposition

    config = _config(tmp_path, default_family="codex", fallback_families=[])
    state = StateDatabase(config.provider.state_db)
    cognition = Cognition({})
    service = ConversationService(
        state, cognition, provider_order=("codex",), profile="balanced",
        workspace=tmp_path / "work", timeout_seconds=10,

    )
    commands = KernelCommands(
        config, state, service, SimpleNamespace(), {},
        UntrustedExecutionBroker(config.execution),
    )
    task = admit_task(
        state,
        TaskSpec("app", "Inspect consumer", "Return current source evidence."),
        provider="codex",
        profile="balanced",
    )
    reply = commands("task", f"note {task.task_id} Include the private consumer", 1, 42, 7)
    assert "pending input" in reply
    assert "Pending inputs: 1" in commands("task", f"show {task.task_id}", 1, 42, 7)
    assert tuple((k, t) for _, k, t, _ in state.tasks.get(task.task_id).pending)
    # Consumption is not a comparison any more: the slice read these inputs
    # and the commit it made is the record that it did, so closing it deletes
    # them.
    close_task_slice(state, task.task_id, CheckpointDisposition.CONTINUE,
        findings="steward: inspected private consumer",
    )
    reply = commands("task", f"show {task.task_id}", 1, 42, 7)
    assert "Pending inputs: 0" in reply
    # Checkpoint history is the disposition; the commit subject it used to
    # repeat is on the task branch, which is where git already keeps it.
    assert "Recent checkpoints:\n  continue" in reply


def _status_commands(tmp_path) -> KernelCommands:
    """A command surface over one real repository and a real lock directory."""
    repository = tmp_path / "app"
    repository.mkdir()
    config = StewardConfig.model_validate(
        {
            "identity": {"name": "Steward", "slug": "test"},
            "provider": {
                "state_db": str(tmp_path / "state.db"),
                "workdir": str(tmp_path / "work"),
            },
            "repositories": {
                "app": {
                    "path": str(repository),
                    "remote_url": "https://example.invalid/app.git",
                }
            },
        }
    )
    Path(config.provider.workdir).mkdir(parents=True, exist_ok=True)
    return KernelCommands(
        config,
        StateDatabase(config.provider.state_db),
        cast(ConversationService, SimpleNamespace()),
        cast(RepositoryReconciler, SimpleNamespace()),
        {},
        UntrustedExecutionBroker(config.execution),
    )


def test_status_reports_the_steward_its_repositories_and_its_running_owners(
    tmp_path,
) -> None:
    """`/status` had no test at all, and had been raising on every invocation.

    It called `state.scheduled_owners()`, a method deleted in the promotions
    commit whose caller was left behind, so every `/status` since raised
    `AttributeError` and nothing noticed. This walks the whole reply: the
    identity, the pause flag read from durable state, the configured
    repositories, and the running set derived from the task locks.
    """
    commands = _status_commands(tmp_path)

    idle = commands("status", None, 1, 42, 7)
    assert idle == "Steward test: 1 repositories; 0 active owners: idle."

    lock = task_lock(
        commands.state.tasks.locks_root,
        TaskId("refresh-tokens"),
    )
    assert lock.acquire()
    try:
        busy = commands("status", None, 1, 42, 7)
        assert busy == "Steward test: 1 repositories; 1 active owners: refresh-tokens."
        commands("pause", None, 1, 42, 7)
        assert commands("status", None, 1, 42, 7).startswith("Steward test [PAUSED]:")
    finally:
        lock.release()

    commands("resume", None, 1, 42, 7)
    assert commands("status", None, 1, 42, 7) == idle


def test_status_shows_why_a_rhythm_is_paced_and_when_it_can_run(tmp_path, monkeypatch):
    commands = _status_commands(tmp_path)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    commands.state.attempts.settle(Attempt("rhythm:news", model=True), "unreachable", "provider unavailable")
    status = commands("status", None, 1, 42, 7)
    assert "rhythm:news after " in status and " UTC: provider unavailable" in status
    monkeypatch.setattr(time, "time", lambda: now + 3)
    assert "Rhythms waiting" not in commands("status", None, 1, 42, 7)


@pytest.mark.parametrize(
    "deferring_error",
    [
        Busy("busy (thread mutex contention)"),
        GitTransportError("could not read from remote repository"),
        WorldContentConflict("accepted world conflicts with retained workspace"),
        WorldUpdatePending("retained workspace no longer belongs to its world"),
        # Any agent-git command in this lane raises CalledProcessError, which is
        # a SubprocessError and so was caught by neither OSError nor
        # TimeoutExpired. Three live controller crashes in one day came through
        # here (`git commit --allow-empty` exit 1 twice, `git add --all` exit
        # 128 once), each killing the process from `git_world.finish` under
        # `deliver_task_result`.
        subprocess.CalledProcessError(1, ["git", "commit", "--allow-empty"]),
        subprocess.CalledProcessError(128, ["git", "add", "--all"]),
    ],
)
def test_result_delivery_defers_instead_of_killing_the_pass(
    tmp_path, monkeypatch, deferring_error
) -> None:
    """Nothing recoverable in this lane may reach `dispatch.reap`, which re-raises.

    Every other lane reads contention as "someone else has it, ask again next
    pass". The result lane did not, so an ordinary lease collision inside
    `deliver_task_result` propagated out of the worker and exited the process
    — observed on a live instance, ending a five-hour run.

    A transport failure is the same shape. `deliver_task_result` reaches a
    pack transfer on its way to `checkpoint.retain`, and an unreachable remote
    there says nothing about the settled task: the six other call sites that
    touch this boundary already log and return. Neither error queues anything,
    so `pending_task_result_for` hands back the same row on the next pass.

    The failure only appears on the pass *after* the one that submitted the
    work, because that is when `reap()` reads the future.
    """
    owner = ConversationId("desk:busy")
    calls: list[object] = []

    def busy(self, requested, **_kwargs):
        calls.append(requested)
        raise deferring_error

    monkeypatch.setattr(ConversationService, "deliver_task_result", busy)
    monkeypatch.setattr(
        StateDatabase, "pending_task_result_conversations", lambda self: (owner,)
    )
    world = make_world(tmp_path / "world")
    native = tmp_path / "codex-home"
    native.mkdir()
    base = _config(
        tmp_path, fallback_families=[], native_homes={"codex": str(native)}
    ).model_dump()
    config = StewardConfig.model_validate({
        **base, "world": {"root": str(world.root)},
        "desk": {"inbox_dir": str(tmp_path / "inbox"),
                 "events_file": str(tmp_path / "events.jsonl")},
    })
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    with daemon._daemon_lease():
        try:
            step = daemon._start_owned()
            for _ in range(4):
                step()
                time.sleep(0.05)
        finally:
            daemon.stop()
    assert calls, "the result lane never ran"


def test_every_started_run_kind_shares_the_controllers_reference_reader(tmp_path, monkeypatch):
    """A run is told to cite only when offered it, so a dropped reader silences the guidance."""
    from steward_harness.references import References
    from steward_harness.task_runner import TaskRunner
    given = {}
    for service in (ConversationService, TaskRunner):
        def init(self, *args, _init=service.__init__, _name=service.__name__, **kwargs):
            given[_name] = kwargs.get("references")
            _init(self, *args, **kwargs)
        monkeypatch.setattr(service, "__init__", init)
    world = make_world(tmp_path / "world")
    native = tmp_path / "codex-home"
    native.mkdir()
    base = _config(tmp_path, fallback_families=[], native_homes={"codex": str(native)}).model_dump()
    config = StewardConfig.model_validate({**base, "world": {"root": str(world.root)}})
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    with daemon._daemon_lease():
        try:
            daemon._start_owned()
        finally:
            daemon.stop()
    reader = given["ConversationService"]
    assert isinstance(reader, References) and given["TaskRunner"] is reader
    # The legacy world loads as a repository with no remote: it has no
    # published history to read, so only the others are the reader's.
    assert set(reader.repositories) == {
        name for name, repository in config.repositories.items() if repository.remote_url is not None}


def test_rhythm_list_shows_quiet_policy_and_configured_runs_without_history(tmp_path):
    from steward_harness.config.schema import ProcedureRhythmConfig

    commands = _status_commands(tmp_path)
    commands.config.rhythms["light"] = ProcedureRhythmConfig(
        schedule={"quiet": 300}, procedure="reflect", input="repositories/app/main", owner=None)
    commands.config.rhythms["daily"] = ProcedureRhythmConfig(
        schedule=86400, procedure="consolidate", input="repositories/app/main", owner=None)
    output = commands("rhythm", "list", 1, 42, 7)
    assert "light: after 300s of quiet Git activity" in output
    assert "daily: every 86400s" in output
    assert output.count("no accepted run recorded") == 2
    commands.state.set_paused(True)
    assert commands("rhythm", "list", 1, 42, 7).count("automatic admission paused") == 2


def test_rhythm_pause_and_resume_stop_one_rhythm_without_touching_the_rest(tmp_path):
    """`/rhythm pause <name>` is durable, names one rhythm and refuses a manual run."""
    from steward_harness.config.schema import ProcedureRhythmConfig

    commands = _status_commands(tmp_path)
    commands.config.rhythms["light"] = ProcedureRhythmConfig(
        schedule={"quiet": 300}, procedure="reflect", input="repositories/app/main", owner=None)
    commands.config.rhythms["daily"] = ProcedureRhythmConfig(
        schedule=86400, procedure="consolidate", input="repositories/app/main", owner=None)

    paused = commands("rhythm", "pause light", 1, 42, 7)
    assert "light paused" in paused and "/rhythm resume light" in paused
    listing = commands("rhythm", "list", 1, 42, 7)
    assert listing.count("; paused") == 1
    assert next(line for line in listing.splitlines() if line.startswith("light:")).endswith("; paused")
    assert StateDatabase(commands.state.path).rhythm_paused("light")
    assert not commands.state.rhythm_paused("daily")
    refused = commands("rhythm", "run light", 1, 42, 7)
    assert "paused" in refused and "resume" in refused
    commands.state.set_paused(True)
    assert commands("rhythm", "list", 1, 42, 7).count("automatic admission paused") == 2

    assert "light resumed" in commands("rhythm", "resume light", 1, 42, 7)
    assert not commands.state.rhythm_paused("light")
    assert commands.state.paused()  # Resuming one rhythm leaves the global bit alone.
    assert commands("rhythm", "pause nosuch", 1, 42, 7).startswith("Usage: /rhythm")


def test_deferral_cause_names_the_subprocess_failure() -> None:
    """A deferral must be able to state why, not just that a command exited."""
    from steward_harness.daemon import deferral_cause

    failure = subprocess.CalledProcessError(
        128, ["git", "commit", "--allow-empty"],
        output=b"", stderr=b"error: insufficient permission for adding an object\n",
    )
    # `str()` alone is structurally incapable of carrying the reason: this is
    # what 227 world-checkpoint deferrals logged instead of their cause.
    assert "insufficient permission" not in str(failure)
    cause = deferral_cause(failure)
    assert "insufficient permission for adding an object" in cause
    assert "exit status 128" in cause


def test_deferral_cause_redacts_credentials_from_captured_output() -> None:
    """Git stderr reaches the journal, and can quote an authenticated remote."""
    from steward_harness.daemon import deferral_cause

    failure = subprocess.CalledProcessError(
        128, ["git", "push"],
        stderr="fatal: could not read from https://x-access-token:ghs_SECRET@github.com/o/r\n",
    )
    cause = deferral_cause(failure)
    assert "ghs_SECRET" not in cause
    assert "x-access-token" not in cause
    assert "could not read from" in cause


def test_deferral_cause_leaves_an_error_without_captured_output_alone() -> None:
    from steward_harness.daemon import deferral_cause

    assert deferral_cause(OSError("result transport unavailable")) == (
        "result transport unavailable"
    )

class _Inline(Dispatch):
    """The real attempt rule on the caller's thread: a submitted owner has run and settled on return."""

    def __init__(self, attempts) -> None:
        super().__init__(1, attempts)
        self.ran: list[str] = []

    def submit(self, attempt, work) -> None:
        if attempt.owner == "workspace-retention":
            return  # These passes have no workspaces.
        super().submit(attempt, work)
        if attempt.owner in self._inflight:
            self._inflight[attempt.owner][1].exception()
            self.ran.append(attempt.owner)
            self.reap()


def _result_pass(tmp_path, config, state, checkpoint=None, *, checkpoints=None):
    """Real pass, receipt service and attempt rule, on this thread and with no network."""
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    dispatch = _Inline(state.attempts)
    kernel = SimpleNamespace(
        dispatch=dispatch, owners=lambda: (), tasks=SimpleNamespace(flush_inputs=lambda: None),
    )
    daemon._result_dispatch = dispatch
    state.tasks.sync = lambda: None
    service = object.__new__(ConversationService)
    service._state = state
    step = daemon._pass(state, service, kernel, SimpleNamespace(), None, checkpoint,
                        checkpoints=checkpoints)
    return daemon, dispatch.ran, step


def test_invalid_result_route_retains_receipt_and_config_repair_drains_it(tmp_path):
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"operator": 42}},
    })
    state = StateDatabase(config.provider.state_db)
    for sequence in (1, 2):
        state.save_result_receipt({
            "owner": "telegram:99", "task_id": None, "target": "app",
            "sequence": sequence, "source_key": f"target_result:{sequence}",
            "result_text": f"Observation {sequence}", "reply": f"Report {sequence}",
        })
    daemon, ran, step = _result_pass(tmp_path, config, state)
    sent = []
    daemon._telegram = SimpleNamespace(config=config.telegram,
                                       send_result=lambda *args: sent.append(args))
    for _ in range(3):
        step()
    # The unusable route is looked at once, held, and said once on the operator route.
    assert ran.count("deliver:telegram:99") == 1
    [hold] = state.attempts.held()
    assert (hold.owner, hold.detail) == ("deliver:telegram:99", "route is not a configured Telegram topic")
    assert not state.result_receipt("target_result:1").get("done")
    [(_, topic, told, _)] = sent
    assert topic == 42 and "Held deliver:telegram:99" in told
    # The route is the attempt's input: repairing it is all a retry needs.
    config.telegram.topics["repaired"] = 99
    step()
    step()
    assert [args[2] for args in sent if args[1] == 99] == ["Report 1", "Report 2"]
    assert state.pending_result_receipts() == [] and state.attempts.held() == []


def test_unowned_target_waits_for_operator_route_then_delivers_without_task(tmp_path):
    config = _config(tmp_path)
    state = StateDatabase(config.provider.state_db)
    state.save_result_receipt({
        "owner": None, "task_id": None, "target": "external",
        "source_key": "target_result:external", "result_text": "External deployment failed",
        "reply": "External deployment failed",
    })
    daemon, ran, step = _result_pass(tmp_path, config, state)
    step()
    assert state.result_receipt("target_result:external")["owner"] is None
    assert not [owner for owner in ran if owner.startswith("deliver:")]
    daemon.config = StewardConfig.model_validate({
        **config.model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7],
                     "topics": {"operator": 42, "incidents": 43}},
    })
    sent = []
    daemon._telegram = SimpleNamespace(config=daemon.config.telegram,
                                       send_result=lambda *args: sent.append(args))
    step()
    assert sent == [(1, 43, "External deployment failed", "target_result:external")]
    assert state.result_receipt("target_result:external")["done"]
    assert state.tasks.all() == []


def test_owned_live_target_reaches_its_owner_without_a_model_turn(tmp_path):
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"operator": 42, "work": 44}},
    })
    state = StateDatabase(config.provider.state_db)
    state.save_result_receipt({
        "owner": "telegram:44", "task_id": "task-1", "target": "app", "sequence": 1,
        "source_key": "target_result:owned", "result_text": "Target observation",
        "observation": ["a" * 40, "satisfied"], "reply": "app is live at aaaaaaaaaaaa.",
    })
    # The service has no cognition at all: an assessment attempt would raise.
    daemon, _ran, step = _result_pass(tmp_path, config, state)
    sent = []
    daemon._telegram = SimpleNamespace(config=config.telegram,
                                       send_result=lambda *args: sent.append(args))
    step()
    assert sent == [(1, 44, "app is live at aaaaaaaaaaaa.", "target_result:owned")]
    assert state.result_receipt("target_result:owned")["done"]


def _two_results(tmp_path):
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"operator": 42, "work": 44}},
    })
    state = StateDatabase(config.provider.state_db)
    for sequence in (1, 2):
        state.save_result_receipt({
            "owner": "telegram:44", "task_id": None, "target": "app", "sequence": sequence,
            "source_key": f"target_result:{sequence}", "result_text": f"Observation {sequence}",
            "reply": f"Report {sequence}",
        })
    return config, state


def test_a_refused_result_settles_and_the_next_one_for_its_owner_goes(tmp_path):
    """A deleted topic answers every resend with the same 400; later results still go.

    2026-10-03 and again through November: a result was resent every pass, and
    the daily digest every midnight, to topics deleted in September.
    """
    from steward_harness.telegram.service import TelegramContentRejected
    config, state = _two_results(tmp_path)
    daemon, _ran, step = _result_pass(tmp_path, config, state)
    attempts, sent = [], []

    def send_result(_chat, topic, text, _key):
        attempts.append(text)
        if text == "Report 1":
            raise TelegramContentRejected("1 of 1 reply piece(s) failed to deliver: "
                                          "Bad Request: message thread not found")
        sent.append((topic, text))

    daemon._telegram = SimpleNamespace(config=config.telegram, send_result=send_result)
    for _ in range(4):
        step()
    assert attempts.count("Report 1") == 1
    refused = state.result_receipt("target_result:1")
    assert refused["done"] and "thread not found" in refused["rejected"]
    # The operator hears of the refusal once, on their own route.
    [(operator, told), delivered] = sorted(sent)
    assert operator == 42 and delivered == (44, "Report 2")
    assert "Telegram refused a result for telegram:44" in told and "thread not found" in told
    assert state.pending_result_receipts() == []


def test_a_result_telegram_did_not_answer_waits_longer_each_time(tmp_path, monkeypatch):
    """2026-09-09: 1541 delivery attempts in a day, one every pass, with no backoff."""
    from steward_harness import attempts as attempts_module
    from steward_harness.telegram.api import TelegramAPIError
    config, state = _two_results(tmp_path)
    daemon, _ran, step = _result_pass(tmp_path, config, state)
    clock = [1_000_000.0]
    monkeypatch.setattr(attempts_module.time, "time", lambda: clock[0])
    attempts, down = [], [True]

    def send_result(_chat, _topic, text, _key):
        attempts.append(text)
        if down[0]:
            raise TelegramAPIError("sendMessage timed out")

    daemon._telegram = SimpleNamespace(config=config.telegram, send_result=send_result)
    for _pass in range(200):  # Seventeen minutes of five-second passes.
        step()
        clock[0] += 5
    assert 6 <= len(attempts) <= 10, "a timeout is retried, on a growing wait"
    assert state.attempts.held() == [] and reports(state) == [], "nobody answering is not a hold"
    assert state.attempts.last("deliver:telegram:44").outcome == "unreachable"
    down[0] = False
    clock[0] += 3600
    step()
    step()
    assert attempts[-2:] == ["Report 1", "Report 2"]
    assert state.pending_result_receipts() == [] and state.attempts.last("deliver:telegram:44") is None


def test_status_names_results_telegram_refused(tmp_path):
    import time
    commands = _status_commands(tmp_path)
    commands.state.save_result_receipt({
        "owner": "telegram:99", "task_id": None, "source_key": "target_result:refused",
        "result_text": "Retained", "done": True, "rejected": "message thread not found",
        "rejected_at": time.time(),
    })
    reply = commands("status", None, 1, 42, 7)
    assert "Refused by Telegram (24h): telegram:99: message thread not found" in reply


def test_status_names_what_is_held_and_why(tmp_path):
    commands = _status_commands(tmp_path)
    commands.state.attempts.settle(
        Attempt("deliver:telegram:99", "route is not a configured Telegram topic"),
        "refused", "route is not a configured Telegram topic")
    reply = commands("status", None, 1, 42, 7)
    assert "deliver:telegram:99: route is not a configured Telegram topic" in reply
    assert "/retry <owner>" in reply


def test_status_counts_what_rhythms_recorded_without_sending(tmp_path):
    """A silent rhythm and a broken one look alike unless silence is counted."""
    import time
    commands = _status_commands(tmp_path)
    assert "Recorded, not sent" not in commands("status", None, 1, 42, 7)
    for key, at in (("rhythm:staging:1", time.time()), ("rhythm:staging:2", time.time()),
                    ("rhythm:rem:1", time.time()), ("rhythm:rem:0", time.time() - 2 * 86_400)):
        commands.state.save_result_receipt({
            "owner": "telegram:5", "task_id": None, "source_key": key, "result_text": "SILENT",
            "reply": "", "done": True, "recorded_only": True, "recorded_at": at,
        })
    reply = commands("status", None, 1, 42, 7)
    assert "Recorded, not sent (24h): 3: rhythm:rem, rhythm:staging" in reply


def test_result_route_write_failure_defers_discovery(tmp_path, monkeypatch):
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"operator": 42}},
    })
    state = StateDatabase(config.provider.state_db)
    state.save_result_receipt({
        "owner": None, "task_id": None, "target": "external",
        "source_key": "target_result:external", "result_text": "Retained",
    })
    daemon, ran, step = _result_pass(tmp_path, config, state)
    daemon._telegram = SimpleNamespace(config=config.telegram)
    def unavailable(_receipt):
        raise OSError("receipt store temporarily unavailable")
    monkeypatch.setattr(state, "save_result_receipt", unavailable)
    step()
    assert not [owner for owner in ran if owner.startswith("deliver:")]
    assert not state.result_receipt("target_result:external").get("done")


def test_task_cards_and_short_commands_keep_the_existing_git_identity(tmp_path):
    from steward_harness.config.schema import TelegramConfig
    from steward_harness.telegram.format import sanitize_markdown_for_telegram

    commands = _status_commands(tmp_path)
    commands.config = commands.config.model_copy(update={"telegram": TelegramConfig(
        chat_id=1, allowed_users=(7,), task_app_url="https://t.me/steward/tasks",
    )})
    task_id = admit_task(commands.state, TaskSpec("app", "Fix [links] & <labels>", "Make it readable.")).task_id
    listing = sanitize_markdown_for_telegram(commands("tasks", None, 1, 42, 7))
    assert "Fix [links] &amp; &lt;labels&gt;" in listing
    assert str(task_id) not in listing
    assert "startapp=task_" + task_id.short[1:] in listing
    shown = commands("task", f"show {task_id.short}", 1, 42, 7)
    assert "Make it readable." in shown
    assert str(task_id) not in shown
    assert "Note recorded" in commands("task", f"note {task_id.short} Keep the old links working", 1, 42, 7)
    assert commands.state.tasks.get(task_id).pending[-1][2] == "Keep the old links working"
    assert commands("task", f"show {task_id}", 1, 42, 7).startswith("⏳")


def test_retained_result_progresses_with_every_cognition_worker_occupied(tmp_path):
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"operator": 42}},
    })
    state = StateDatabase(config.provider.state_db)
    state.save_result_receipt({"owner": "telegram:42", "task_id": None,
                               "source_key": "notify:retained", "result_text": "Already known",
                               "reply": "Already known"})
    dispatch = Dispatch(2, state.attempts)
    release = threading.Event()
    started = [threading.Event(), threading.Event()]
    def occupy(event):
        event.set()
        assert release.wait(5)
    for n, event in enumerate(started):
        dispatch.submit(Attempt(f"task:{n}"), lambda event=event: occupy(event))
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    delivered = threading.Event()
    daemon._telegram = SimpleNamespace(config=config.telegram,
        send_result=lambda *args: delivered.set())
    service = object.__new__(ConversationService)
    service._state = state  # no cognition exists in this service
    kernel = SimpleNamespace(dispatch=dispatch, owners=lambda: (),
                             tasks=SimpleNamespace(flush_inputs=lambda: None))
    try:
        assert all(event.wait(1) for event in started)
        step = daemon._pass(state, service, kernel, SimpleNamespace(), None)
        step()
        assert delivered.wait(1), "retained delivery waited for cognition capacity"
        assert not release.is_set()
    finally:
        release.set()
        daemon._result_dispatch.stop()
        dispatch.stop()
    assert state.result_receipt("notify:retained")["done"]


def test_unadoptable_telegram_receipts_keep_only_telegram_off(tmp_path, monkeypatch, caplog) -> None:
    """Polling from offset 0 would answer old messages again; the desk need not wait."""
    from steward_harness.telegram.api import TelegramAPI

    token = tmp_path / "token"
    token.write_text("tok")
    legacy = tmp_path / "state.db.telegram-receipts" / "1"
    legacy.mkdir(parents=True)
    (legacy / "90.json").write_text("{truncated")
    workdir = tmp_path / "work"
    workdir.mkdir()
    config = StewardConfig.model_validate({
        "identity": {"name": "Steward", "slug": "test"},
        "provider": {"state_db": str(tmp_path / "state.db"), "workdir": str(workdir),
                     "fallback_families": []},
        "telegram": {"token_path": str(token), "chat_id": 1, "allowed_users": [2]},
        "desk": {"inbox_dir": str(tmp_path / "inbox"), "events_file": str(tmp_path / "events.jsonl")},
    })
    monkeypatch.setattr(TelegramAPI, "get_updates", lambda *a, **kw: pytest.fail("Telegram was polled"))
    daemon = StewardDaemon(config, tmp_path / "steward.yaml", adapters={},
                           broker=UntrustedExecutionBroker(UntrustedExecutionConfig()))
    with daemon._daemon_lease(), caplog.at_level("CRITICAL"):
        try:
            daemon._start_owned()
            assert daemon._telegram is None
            assert daemon._inbox is not None
            assert [source.inbox.dir for source in daemon._inbox.sources] == [tmp_path / "inbox"]
        finally:
            daemon.stop()
    assert "Telegram ingress NOT started" in caplog.text
    assert legacy.joinpath("90.json").read_text() == "{truncated"


def test_world_notices_refresh_only_scoped_repository_labels(tmp_path, monkeypatch):
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        'repositories': {'company': {'path': str(tmp_path / 'company'),
                                     'remote_url': 'git@github-company:one/org-world.git'}},
    })
    state = StateDatabase(config.provider.state_db)
    calls, callbacks = [], []
    state.tasks.transports = {'company': SimpleNamespace(
        remote_url='git@github-company:one/org-world.git', branch='main', upstream=SimpleNamespace(remote_url='https://github.com/public/core.git', branch='main'),
        upstream_exchange=ExchangeDue(),
        sync_remote_to_agent=lambda path, broker: calls.append(path) or 'abc')}
    class Subscription:
        def __init__(self, url, token, callback):
            callbacks.append(callback)
        def start(self):
            return self
    monkeypatch.setenv('STEWARD_WORLD_EVENTS_URL', 'https://example.test/events')
    monkeypatch.setattr('steward_harness.daemon.Subscription', Subscription)
    _, ran, step = _result_pass(tmp_path, config, state)
    step()
    assert 'repository-reader:company' not in ran
    callbacks[0]([{'repository': 'two/org-world', 'ref': 'refs/heads/main'},
                  {'repository': 'one/org-world', 'ref': 'refs/heads/other'}])
    step()
    assert 'repository-reader:company' not in ran
    callbacks[0]([{'repository': 'public/core', 'ref': 'refs/heads/main'}])
    step()
    assert ran.count('repository-reader:company') == 1
    assert state.tasks.transports['company'].upstream_exchange.fallback == 3600
    assert state.tasks.transports['company'].upstream_exchange.pending.is_set()
    assert calls == [config.repositories['company'].path]
    step()
    assert ran.count('repository-reader:company') == 1


@pytest.mark.parametrize('repository', ['world', 'notes'])
def test_world_exchange_follows_remote_notices_and_new_local_commits(tmp_path, monkeypatch, repository):
    config = _config(tmp_path)
    state = StateDatabase(config.provider.state_db)
    callbacks, exchanges = [], []
    head, remote = ['a'], ['a']
    class Subscription:
        def __init__(self, url, token, callback):
            callbacks.append(callback)
        def start(self):
            return self
    def converge():
        exchanges.append(head[0])
        remote[0] = head[0]
    checkpoint = SimpleNamespace(
        name=repository,
        transport=SimpleNamespace(remote_url='git@github-webel:one/org-world.git',
                                  branch='main', observed_tip=lambda: (remote[0], None)),
        world=SimpleNamespace(input_cursor=lambda: head[0]), converge=converge)
    monkeypatch.setenv('STEWARD_WORLD_EVENTS_URL', 'https://example.test/events')
    monkeypatch.setattr('steward_harness.daemon.Subscription', Subscription)
    _, ran, step = _result_pass(tmp_path, config, state, checkpoint)
    def exchanged():
        ran.clear()
        step()
        # The exchange is its repository's own owner, named for it.
        return f'{repository}:remote' in ran
    assert exchanged()
    assert not exchanged()
    callbacks[0]([{'repository': 'unrelated/org-world', 'ref': 'refs/heads/main'}])
    assert not exchanged()
    callbacks[0]([{'repository': 'one/org-world', 'ref': 'refs/heads/main'}])
    assert exchanged()
    head[0] = 'b'
    assert exchanged()
    assert exchanges == ['a', 'a', 'b']
    assert not exchanged()


@pytest.mark.parametrize("receipt_error", [False, True], ids=["receipt-ok", "receipt-fails-once"])
def test_missing_head_defers_only_its_exchange_and_reports_once_per_utc_day(
    tmp_path, monkeypatch, receipt_error,
):
    from test_world_remote import _git

    monkeypatch.delenv("STEWARD_WORLD_EVENTS_URL", raising=False)
    # Cross a UTC midnight without waiting a day or reaching the exchange fallback.
    now = [2_000_000_000 // 86_400 * 86_400 - 1]
    monkeypatch.setattr(time, "time", lambda: now[0])
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"incidents": 42}},
    })
    state = StateDatabase(config.provider.state_db)
    receipt_key = f"hold:world:cursor:{now[0] // 86_400}"
    save_receipt = state.save_result_receipt
    fail_write = receipt_error

    def save(receipt):
        nonlocal fail_write
        if fail_write and receipt["source_key"] == receipt_key:
            fail_write = False
            raise OSError("receipt storage temporarily unavailable")
        save_receipt(receipt)

    monkeypatch.setattr(state, "save_result_receipt", save)
    world = make_world(tmp_path / "world")
    head = world.input_cursor()
    branch = _git("symbolic-ref", "HEAD", cwd=world.root)
    notes_head = [head]
    checkpoints = {
        name: SimpleNamespace(
            name=name, world=checkout,
            transport=SimpleNamespace(observed_tip=lambda: None),
            converge=checkout.input_cursor,
        )
        for name, checkout in {
            "world": world, "notes": SimpleNamespace(input_cursor=lambda: notes_head[0]),
        }.items()
    }
    daemon, ran, step = _result_pass(tmp_path, config, state, checkpoints=checkpoints)
    sent = []
    daemon._telegram = SimpleNamespace(config=config.telegram,
                                       send_result=lambda *args: sent.append(args))
    try:
        step()  # Both exchanges know this SHA already.
        ran.clear()
        _git("update-ref", "-d", branch, cwd=world.root)
        # Make the other repository due on the same pass as the unreadable one.
        notes_head[0] = "new"
        step()
        assert "world:remote" not in ran and "notes:remote" in ran
        assert state.attempts.last("world:remote") is None
        assert bool(state.result_receipt(receipt_key)) == (not receipt_error)
        if receipt_error:
            _git("update-ref", branch, head, cwd=world.root)
        step()
        step()
        [(_, topic, message, _)] = sent
        assert topic == 42 and "could not read HEAD" in message
        retained = state.result_receipt(receipt_key)
        assert retained["done"] and retained["reply"] == message

        if receipt_error:
            assert "world:remote" in ran
            _git("update-ref", "-d", branch, cwd=world.root)
        now[0] += 1
        step()
        step()
        assert len(sent) == 2
        next_receipt = f"hold:world:cursor:{now[0] // 86_400}"
        assert state.result_receipt(next_receipt)["done"]

        _git("update-ref", branch, head, cwd=world.root)
        ran.clear()
        step()  # Same SHA, same daemon, before the fallback.
        assert "world:remote" in ran
        assert len(sent) == 2
    finally:
        daemon._result_dispatch.stop()


@pytest.mark.parametrize("receipt_error", [False, True], ids=["receipt-ok", "receipt-fails-once"])
def test_exchange_retries_publication_when_the_worker_loses_head(tmp_path, monkeypatch, receipt_error):
    from test_world_remote import _checkpoint, _commit, _git, _remote_main

    monkeypatch.delenv("STEWARD_WORLD_EVENTS_URL", raising=False)
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"incidents": 42}},
    })
    world = make_world(tmp_path / "world")
    branch = _git("symbolic-ref", "HEAD", cwd=world.root)
    remote = tmp_path / "remote.git"
    _git("init", "-q", "-b", "main", "--bare", str(remote), cwd=tmp_path)
    _git("push", "-q", str(remote), "HEAD:refs/heads/main", cwd=world.root)
    before = _remote_main(remote)
    accepted = _commit(world.root, "turn.md", "Accepted conversation edit.\n")
    checkpoint = _checkpoint(tmp_path, world.root, remote)
    state = checkpoint.state
    fetch = checkpoint.transport.fetch

    def fetch_then_lose_head():
        tip = fetch()
        _git("update-ref", "-d", branch, cwd=world.root)
        return tip

    monkeypatch.setattr(checkpoint.transport, "fetch", fetch_then_lose_head)
    now = [2_000_000_000 // 86_400 * 86_400]
    monkeypatch.setattr(time, "time", lambda: now[0])
    receipt_key = f"hold:world:cursor:{now[0] // 86_400}"
    save_receipt = state.save_result_receipt

    def fail_once(receipt):
        if receipt["source_key"] == receipt_key:
            monkeypatch.setattr(state, "save_result_receipt", save_receipt)
            raise OSError("receipt storage temporarily unavailable")
        save_receipt(receipt)

    if receipt_error:
        monkeypatch.setattr(state, "save_result_receipt", fail_once)
    daemon, _, step = _result_pass(tmp_path, config, state, checkpoint)
    delivered = []
    daemon._telegram = SimpleNamespace(config=config.telegram,
                                       send_result=lambda _chat, _topic, message, _key: delivered.append(message))
    try:
        step()
        assert _remote_main(remote) == before
        last = state.attempts.last("world:remote")
        assert (last.input, last.outcome) == (accepted, "unreachable")
        assert state.attempts.last("world:publish") is None
        assert bool(state.result_receipt(receipt_key)) == (not receipt_error)

        _git("update-ref", branch, accepted, cwd=world.root)
        monkeypatch.setattr(checkpoint.transport, "fetch", fetch)
        step()
        assert _remote_main(remote) == before

        now[0] += 2
        step()
        assert _remote_main(remote) == accepted
        assert state.attempts.last("world:remote") is None
        step()
        [message] = delivered
        assert "could not read HEAD" in message
        assert state.result_receipt(receipt_key)["done"]
    finally:
        daemon._result_dispatch.stop()


@pytest.fixture
def incoming_exchange(tmp_path, monkeypatch):
    from test_world_remote import _checkpoint, _commit, _git

    monkeypatch.delenv("STEWARD_WORLD_EVENTS_URL", raising=False)
    world = make_world(tmp_path / "world")
    head = world.input_cursor()
    branch = _git("symbolic-ref", "HEAD", cwd=world.root)
    remote = tmp_path / "remote.git"
    other = tmp_path / "writer"
    _git("init", "-q", "-b", "main", "--bare", str(remote), cwd=tmp_path)
    _git("push", "-q", str(remote), "HEAD:refs/heads/main", cwd=world.root)
    _git("clone", "-q", str(remote), str(other), cwd=tmp_path)
    incoming = _commit(other, "incoming.md", "Another writer's edit.\n")
    _git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
    return world, head, branch, incoming, _checkpoint(tmp_path, world.root, remote)


@pytest.mark.parametrize("operation", ["merge-base", "status", "merge"])
def test_exchange_retries_when_git_loses_checkout(tmp_path, monkeypatch, incoming_exchange, operation):
    world, head, _, incoming, checkpoint = incoming_exchange
    state = checkpoint.state
    run_git = checkpoint._git
    moved = tmp_path / "git-metadata"
    failed = False

    def lose_checkout(cwd, *args, **options):
        nonlocal failed
        targeted = args[2] == operation if args[0] == "-c" else args[0] == operation
        if failed or cwd != world.root or not targeted:
            return run_git(cwd, *args, **options)
        failed = True
        metadata = world.root / ".git"
        metadata.rename(moved)
        try:
            return run_git(cwd, *args, **options)
        finally:
            # The next Git command sees the very same SHA again.
            moved.rename(metadata)

    monkeypatch.setattr(checkpoint, "_git", lose_checkout)
    now = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: now[0])
    daemon, _, step = _result_pass(tmp_path, _config(tmp_path), state, checkpoint)
    try:
        step()
        assert failed
        assert world.input_cursor() == head
        owner = "world:integrate" if operation == "merge" else "world:remote"
        assert state.attempts.last(owner).outcome == "unreachable"
        assert state.attempts.held() == []

        now[0] += 2
        step()
        assert world.input_cursor() == incoming
        assert (world.root / "incoming.md").is_file()
        assert state.attempts.last("world:remote") is None
        assert state.attempts.last("world:integrate") is None
    finally:
        daemon._result_dispatch.stop()


def test_exchange_retries_fast_forward_when_head_disappears_during_application(
    tmp_path, monkeypatch, incoming_exchange,
):
    from test_world_remote import _git

    world, head, branch, incoming, checkpoint = incoming_exchange
    (world.root / "untracked.md").write_text("Keep this local work.\n")
    state = checkpoint.state
    dirty_paths = checkpoint._dirty_paths

    def lose_head_after_status():
        dirty = dirty_paths()
        _git("update-ref", "-d", branch, cwd=world.root)
        return dirty

    monkeypatch.setattr(checkpoint, "_dirty_paths", lose_head_after_status)
    now = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: now[0])
    daemon, _, step = _result_pass(tmp_path, _config(tmp_path), state, checkpoint)
    try:
        step()
        assert state.attempts.last("world:integrate").outcome == "unreachable"
        assert state.attempts.held() == []
        assert not (world.root / "incoming.md").exists()
        with pytest.raises(subprocess.CalledProcessError):
            world.input_cursor()

        _git("update-ref", branch, head, cwd=world.root)
        monkeypatch.setattr(checkpoint, "_dirty_paths", dirty_paths)
        now[0] += 2
        step()
        assert world.input_cursor() == incoming
        assert (world.root / "untracked.md").read_text() == "Keep this local work.\n"
        assert state.attempts.last("world:remote") is None
        assert state.attempts.last("world:integrate") is None
    finally:
        daemon._result_dispatch.stop()


@pytest.mark.parametrize("failure", ["ref-lock", "timeout-after-commit"])
def test_exchange_preserves_materialized_content_after_fast_forward_failure(
    tmp_path, monkeypatch, incoming_exchange, failure,
):
    from test_world_remote import _git

    world, head, branch, incoming, checkpoint = incoming_exchange
    state = checkpoint.state
    (world.root / "local.md").write_text("Staged local work.\n")
    _git("add", "local.md", cwd=world.root)
    (world.root / "local.md").write_text("Unstaged local work.\n")
    ref_lock = Path(_git("rev-parse", "--path-format=absolute", "--git-path", branch + ".lock", cwd=world.root))
    run_git = checkpoint._git

    def fail_fast_forward(cwd, *args, **options):
        if cwd != world.root or args[2:3] != ("merge",):
            return run_git(cwd, *args, **options)
        monkeypatch.setattr(checkpoint, "_git", run_git)
        if failure == "ref-lock":
            ref_lock.touch()
            try:
                return run_git(cwd, *args, **options)
            finally:
                ref_lock.unlink()
        run_git(cwd, *args, **options)
        raise subprocess.TimeoutExpired(args, 60)

    monkeypatch.setattr(checkpoint, "_git", fail_fast_forward)
    now = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: now[0])
    daemon, _, step = _result_pass(tmp_path, _config(tmp_path), state, checkpoint)
    try:
        step()
        assert state.attempts.last("world:integrate").outcome == "unreachable"
        assert world.input_cursor() == (head if failure == "ref-lock" else incoming)
        assert _git("show", ":incoming.md", cwd=world.root) == "Another writer's edit."

        now[0] += 2
        step()
        if failure == "ref-lock":
            assert state.attempts.last("world:integrate").outcome == "refused"
            assert world.input_cursor() == head
            # An operator can complete the update Git stopped at the ref lock.
            _git("update-ref", branch, incoming, head, cwd=world.root)
            step()
        assert world.input_cursor() == incoming
        assert _git("status", "--porcelain", cwd=world.root) == "AM local.md"
        assert _git("show", ":local.md", cwd=world.root) == "Staged local work."
        assert (world.root / "local.md").read_text() == "Unstaged local work.\n"
        assert (world.root / "incoming.md").read_text() == "Another writer's edit.\n"
        assert state.attempts.last("world:integrate") is None
    finally:
        daemon._result_dispatch.stop()


def test_exchange_stays_due_during_integration_backoff_on_the_same_head(
    tmp_path, monkeypatch, incoming_exchange,
):
    from test_world_remote import _git

    world, head, branch, incoming, checkpoint = incoming_exchange
    state = checkpoint.state
    dispatched = _git("commit-tree", f"{head}^{{tree}}", "-m", "Before worker", cwd=world.root)
    _git("update-ref", branch, dispatched, head, cwd=world.root)
    fetch = checkpoint.transport.fetch
    apply = checkpoint._apply_revision
    fetched = []

    def fetch_remote():
        fetched.append(now[0])
        return fetch()

    def fetch_then_move_head():
        tip = fetch_remote()
        _git("update-ref", branch, head, dispatched, cwd=world.root)
        monkeypatch.setattr(checkpoint.transport, "fetch", fetch_remote)
        return tip

    def fail_application_once(*_):
        monkeypatch.setattr(checkpoint, "_apply_revision", apply)
        raise WorldUpdatePending("checkout temporarily unavailable")

    monkeypatch.setattr(checkpoint.transport, "fetch", fetch_then_move_head)
    monkeypatch.setattr(checkpoint, "_apply_revision", fail_application_once)
    now = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: now[0])
    daemon, _, step = _result_pass(tmp_path, _config(tmp_path), state, checkpoint)
    try:
        step()
        integration = state.attempts.last("world:integrate")
        assert state.attempts.last("world:remote") is None
        assert integration.outcome == "unreachable"
        assert world.input_cursor() == head

        now[0] += 1
        for _ in range(6):
            step()  # Discovery sees the worker's SHA while integration backs off.
        assert fetched == [now[0] - 1]
        assert state.attempts.last("world:integrate") == integration
        assert world.input_cursor() == head

        now[0] += 1
        step()
        assert world.input_cursor() == incoming
        assert state.attempts.last("world:integrate") is None
    finally:
        daemon._result_dispatch.stop()


def test_rhythm_lane_alerts_the_operator_once_when_an_unconditional_rhythm_stalls(tmp_path) -> None:
    instructions = tmp_path / "x.md"
    instructions.write_text("Evaluate x-posting.\n")
    world = make_world(tmp_path / "world")
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "world": {"root": str(world.root)},
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"incidents": 42}},
        "procedures": {"x": {"instructions": str(instructions), "provider": "codex",
                             "model": {"model": "m", "effort": "low"},
                             "access": "workspace-write"}},
        "rhythms": {"x-posting": {"schedule": 1800, "procedure": "x", "input": "world",
                                  "owner": "telegram:42"}},
    })
    state = StateDatabase(config.provider.state_db)
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    daemon._procedures = SimpleNamespace(
        world_rhythm_observations=lambda *, now=None: {
            "x-posting": {"evidence_age_seconds": 1800 * 5, "eligible": False}},
        stalled_world_rhythms=lambda observations: ["x-posting"],
        held_continuation_due=lambda observations, now=None: False,
        advance_rhythms=lambda: None)
    kernel = SimpleNamespace(
        dispatch=SimpleNamespace(reap=lambda: None, submit=lambda *a, **k: None,
                                 observation=lambda: None),
        owners=lambda: (), tasks=SimpleNamespace(flush_inputs=lambda: None))
    step = daemon._pass(state, SimpleNamespace(), kernel, SimpleNamespace(), None)
    state.set_paused(True)
    step()
    # A pause explains the quiet: the sample still names it, nobody is told.
    assert sorted(reports(state)) == [] and daemon._rhythm_health["stalled"] == ["x-posting"]
    state.set_paused(False)
    step()
    step()  # A stall is one condition however many passes see it.
    daemon._result_dispatch.stop()
    [text] = sorted(reports(state))
    assert "x-posting" in text and "silently broken" in text
    assert daemon._rhythm_health["stalled"] == ["x-posting"]


def test_task_intake_that_cannot_proceed_is_held_and_one_nobody_answered_is_retried(tmp_path, monkeypatch) -> None:
    from steward_harness import attempts as attempts_module
    from steward_harness.task_store import TaskRemoteUnreachable
    config = StewardConfig.model_validate({
        **_config(tmp_path).model_dump(),
        "telegram": {"chat_id": 1, "allowed_users": [7], "topics": {"incidents": 42}},
    })
    state = StateDatabase(config.provider.state_db)
    daemon, ran, step = _result_pass(tmp_path, config, state)
    daemon._telegram = SimpleNamespace(config=config.telegram, send_result=lambda *args: None)
    failure = [RuntimeError("divergent task decisions: refs/heads/tasks/task-a")]
    def failing_sync():
        raise failure[0]
    state.tasks.sync = failing_sync
    for _ in range(3):
        step()  # Recorded, never raised into the pass.
    assert ran.count("task-intake") == 1
    [text] = reports(state)
    assert "Held task-intake" in text and "divergent task decisions" in text

    # The remote not answering is not a refusal: it is asked again, later each time.
    state.attempts.release("task-intake")
    clock = [1_000_000.0]
    monkeypatch.setattr(attempts_module.time, "time", lambda: clock[0])
    failure[0] = TaskRemoteUnreachable("task Git fetch failed (exit 128): could not resolve host")
    ran.clear()
    for _ in range(60):
        step()
        clock[0] += 5
    assert 4 <= ran.count("task-intake") <= 8
    assert len(reports(state)) == 1 and state.attempts.held() == []


def _retention_pass(tmp_path, monkeypatch, cleanup, prune_tasks=lambda runner: None):
    """The real pass, dispatch and ledger around recorded retention steps, on a clock the test turns."""
    import steward_harness.daemon as daemon_module
    config = _config(tmp_path)
    state = StateDatabase(config.provider.state_db)
    clock = SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(daemon_module, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: clock.now))
    ran = []
    monkeypatch.setattr(daemon_module, "prune_world_sessions", lambda item, idle: ran.append("reclaim"))
    monkeypatch.setattr(daemon_module, "prune_tasks", prune_tasks)
    for name in ("retire_native_homes", "maintain_git"):
        monkeypatch.setattr(daemon_module, name, lambda *args, **kwargs: None)
    daemon = StewardDaemon(config, tmp_path / "steward.yaml")
    checkpoint = SimpleNamespace(name="world", cleanup_integrations=cleanup, world=SimpleNamespace(root=tmp_path),
                                 lease=None, transport=None, integration_scratch=lambda: ())
    class Retaining(_Inline):
        def submit(self, attempt, work) -> bool:
            accepted = Dispatch.submit(self, attempt, work)
            if accepted:
                self._inflight[attempt.owner][1].exception()
                self.ran.append(attempt.owner)
                self.reap()
            return accepted

    dispatch = Retaining(state.attempts)
    kernel = SimpleNamespace(dispatch=dispatch, owners=lambda: (), reconciler=SimpleNamespace(exchanges={}),
                             tasks=SimpleNamespace(flush_inputs=lambda: None, reconcile_worktrees=lambda: None))
    daemon._result_dispatch = _Inline(state.attempts)
    state.tasks.sync = lambda: None
    service = object.__new__(ConversationService)
    service._state = state
    step = daemon._pass(state, service, kernel, SimpleNamespace(), None, checkpoint,
                        abandoned={"world": (tmp_path / "integration-old",)})
    return daemon, state, clock, ran, dispatch.ran, step


def test_a_world_lease_held_by_a_checkout_never_ends_the_controller_or_holds_retention(tmp_path, monkeypatch):
    """A turn materialising a 3.6 GB checkout holds the world lease for minutes, routinely."""
    asked = []
    def cleanup(scratch):
        asked.append(scratch)
        if len(asked) == 1:
            raise Busy("world lease is held")
    daemon, state, clock, ran, owners, step = _retention_pass(tmp_path, monkeypatch, cleanup)
    step()  # Without the fix, Busy left the worker as a fault here.
    assert ran == ["reclaim"] and owners.count("workspace-retention") == 1
    assert state.attempts.last("workspace-retention") is None and reports(state) == []
    clock.now += 3600
    step()
    # The scratch that could not be removed is still the next hour's to remove.
    assert asked == [(tmp_path / "integration-old",)] * 2 and ran == ["reclaim"] * 2
    clock.now += 3600
    step()
    assert asked[-1] == ()


def test_a_failing_retention_step_is_retried_hourly_said_once_and_never_stops_the_others(tmp_path, monkeypatch):
    """On a disk that has filled, a day without reclamation is the outage; an hourly alarm is noise."""
    import steward_harness.daemon as daemon_module
    def broken(runner):
        raise OSError("worktree registry unreadable")
    daemon, state, clock, ran, owners, step = _retention_pass(
        tmp_path, monkeypatch, lambda scratch: None, prune_tasks=broken)
    maintained = []
    monkeypatch.setattr(daemon_module, "maintain_git", lambda *args, **kwargs: maintained.append(1))
    # The ledger reads the same clock, so its backoff is measured in the test's hours.
    import steward_harness.attempts as attempts_module
    monkeypatch.setattr(attempts_module, "time", daemon_module.time)
    step()
    # Checkouts were reclaimed, and the steps after the failing one still ran.
    assert ran == ["reclaim"] and maintained == [1]
    last = state.attempts.last("workspace-retention")
    assert last.outcome == "unreachable" and "finished tasks: worktree registry unreadable" in last.detail
    assert state.attempts.held() == [] and reports(state) == []
    # A turn waiting on the reserve reclaims at once, whatever failed.
    for _turn in range(2):
        clock.now += 60
        daemon._storage_short.set()
        step()
    assert ran == ["reclaim"] * 3 and owners.count("storage-reclaim") == 2
    assert not daemon._storage_short.is_set()
    # Every hour tries again; a day of the same failure is said once.
    for _hour in range(23):
        clock.now += 3600
        step()
    assert ran == ["reclaim"] * 26 and len(maintained) == 24
    [told] = reports(state)
    assert "workspace-retention has had no answer" in told
    # A second day of it is said once more, not left as the first day's news.
    for _hour in range(20):
        clock.now += 3600
        step()
    assert len(reports(state)) == 2
    assert "workspace-retention has still had no answer" in reports(state)[-1]


def test_a_backed_off_retention_is_asked_for_again_on_the_next_poll_not_an_hour_later(tmp_path, monkeypatch):
    """The backoff is counted from the end of a pass; counting the hour from its start skipped every other hour."""
    import sqlite3
    import steward_harness.daemon as daemon_module
    import steward_harness.attempts as attempts_module
    def locked(runner):
        raise sqlite3.OperationalError("database is locked")
    daemon, state, clock, ran, owners, step = _retention_pass(
        tmp_path, monkeypatch, lambda scratch: None, prune_tasks=locked)
    monkeypatch.setattr(attempts_module, "time", daemon_module.time)
    step()
    # A locked database is a failed step, not a fault that holds retention for a day.
    assert state.attempts.last("workspace-retention").outcome == "unreachable"
    for _hour in range(30):
        clock.now += 3600
        step()
        clock.now += 30  # the pass's own duration, and the next poll
        step()
    assert owners.count("workspace-retention") == 31


@pytest.mark.parametrize("topic", [0, 7, 77])
def test_topics_navigates_configured_chat_without_touching_context(tmp_path, monkeypatch, topic):
    from steward_harness.config.schema import TelegramConfig
    from test_telegram import _service

    commands = _status_commands(tmp_path)
    chat = -100123456
    telegram = TelegramConfig(
        chat_id=chat, allowed_users=(1,),
        topics={"Workshop [desk]": 7, "Feed": 8}, passive_topics=("Feed",),
    )
    commands.config = commands.config.model_copy(update={"telegram": telegram})
    state = commands.state
    before = [state.get_or_create_conversation("telegram", str(key), provider="codex",
                                             profile="balanced") for key in (0, 7)]
    service = _service(tmp_path, **telegram.model_dump(exclude={"token_path"}))
    service.command_handler = commands
    service.turn_handler = lambda *a: pytest.fail("navigation invoked cognition")
    service._native_turn_handler = lambda *a: pytest.fail("navigation steered an active turn")
    service._ongoing_topics = lambda: (topic,)
    sent = []
    monkeypatch.setattr(service.api, "send_message",
                        lambda chat, text, **kw: sent.append((chat, text, kw)) or 1)
    message = {"chat": {"id": chat}, "from": {"id": 1}, "text": "/topics"}
    if topic:
        message["message_thread_id"] = topic
    service._ingest_update({"update_id": 1, "message": message})

    assert len(sent) == 1
    target, rendered, options = sent[0]
    assert target == chat and options["topic_id"] == topic
    assert 'href="https://t.me/c/123456/1"' in rendered
    assert 'href="https://t.me/c/123456/7"' in rendered
    assert 'href="https://t.me/c/123456/8"' in rendered
    assert "Workshop [desk]" in rendered
    assert "feed only; bot does not answer here" in rendered
    current = {0: "General", 7: "Workshop [desk]", 77: "Topic 77 (not named in configuration)"}[topic]
    assert f"You are in: {current}." in rendered
    assert "/77" not in rendered  # Current unconfigured topic is labelled, not invented as a directory entry.
    assert not service.inbox.pending()  # Control command answered even while this topic is busy.
    assert [state.get_conversation(c.conversation_id) for c in before] == before
    assert state.find_conversation("telegram", "77") is None


def test_topics_handles_missing_configuration_and_non_forum_chat(tmp_path):
    from steward_harness.config.schema import TelegramConfig

    commands = _status_commands(tmp_path)
    assert "configured Telegram chat" in commands("topics", None, 1, 0, 1)
    telegram = TelegramConfig(chat_id=1, allowed_users=(1,))
    commands.config = commands.config.model_copy(update={"telegram": telegram})
    assert "No named Telegram topics" in commands("topics", None, 1, 0, 1)
    telegram = telegram.model_copy(update={"topics": {"Workshop": 7}})
    commands.config = commands.config.model_copy(update={"telegram": telegram})
    assert "https://t.me" not in commands("topics", None, 1, 7, 1)
    assert "Workshop" not in commands("topics", None, 2, 7, 1)


def test_the_pass_packs_the_world_under_its_lease_not_by_gc_thresholds(tmp_path, monkeypatch):
    import steward_harness.daemon as daemon_module
    daemon, state, clock, ran, owners, step = _retention_pass(tmp_path, monkeypatch, lambda scratch: None)
    maintained = []
    monkeypatch.setattr(daemon_module, "maintain_git", lambda *args: maintained.append(args))
    step()
    [(_broker, _roots, _controller, worlds)] = maintained
    # The checkpoint's root and lease: the same lease every world turn takes.
    assert worlds == [(tmp_path, None)]


def test_the_pass_bounds_only_a_separate_execution_identitys_uv_cache(tmp_path, monkeypatch):
    """Without a separate identity, `uv cache dir` is the operator's own cache."""
    import steward_harness.daemon as daemon_module
    capped = []
    monkeypatch.setattr(daemon_module, "cap_uv_cache", lambda broker, limit: capped.append(limit))
    daemon, state, clock, ran, owners, step = _retention_pass(tmp_path, monkeypatch, lambda scratch: None)
    step()
    assert ran == ["reclaim"] and capped == []
    execution = daemon.config.execution.model_copy(update={"user": "steward"})
    daemon.config = daemon.config.model_copy(update={"execution": execution})
    clock.now += 3600
    step()
    assert capped == [3 * 2**30]
