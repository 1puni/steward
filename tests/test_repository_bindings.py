"""Conversations write an ordinary configured repository, not a special world."""

from __future__ import annotations

import subprocess
import sys
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from state_fixtures import admit_task
from steward_harness.config.schema import StewardConfig, UntrustedExecutionConfig
from steward_harness.conversations import ConversationService
from steward_harness.daemon import StewardDaemon
from steward_harness.git_transport import ControllerGitTransport, GitTransportError, controller_transport
from steward_harness.kernel import repository_lease
from steward_harness.lease import Lease
from steward_harness.repository_reconciler import RepositoryReconciler
from steward_harness.runtime.contracts import RuntimeExecutionError, RuntimeUnavailable
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.state import ConversationId, StateDatabase, TaskSpec
from steward_harness.task_lock import task_lock
from steward_harness.world.turn_checkpoint import WorldContentConflict, WorldUpdatePending
from test_task_runner_kernel import EditingAdapter
from test_world_durability import EditingCognition
from test_world_remote import _commit, _git
from world_fixtures import ReadingAdapter

IDENTITY = dict(name="Test", slug="test")
PROCEDURE = dict(instructions="/etc/steward/sleep.md", provider="codex", model=dict(model="m"))


def _repository(root: Path, name: str) -> dict:
    checkout, remote = root / name, root / f"{name}.git"
    _git("init", "-q", "-b", "main", str(checkout), cwd=root)
    _commit(checkout, "README.md", f"{name}\n")
    _git("init", "-q", "-b", "main", "--bare", str(remote), cwd=root)
    _git("push", "-q", str(remote), "main", cwd=checkout)
    return dict(path=str(checkout), remote_url=str(remote))


def _bound(tmp_path: Path, **policy):
    work = tmp_path / "work"
    work.mkdir()
    config = StewardConfig.model_validate(dict(
        identity=IDENTITY,
        provider=dict(workdir=str(work), state_db=str(tmp_path / "state" / "state.db")),
        repositories=dict(notes=_repository(tmp_path, "notes") | policy, app=_repository(tmp_path, "app")),
        conversations=dict(repository="notes"),
    ))
    state = StateDatabase(config.provider.state_db)
    daemon = StewardDaemon(config, tmp_path / "steward.yaml",
                           broker=UntrustedExecutionBroker(UntrustedExecutionConfig()))
    transport = controller_transport(config, "notes")
    checkpoint = daemon._repository_checkpoint(state, "notes", lambda _turn: None, transport)
    return config, state, checkpoint


def test_a_legacy_world_loads_as_the_repository_it_always_was():
    config = StewardConfig.model_validate(dict(
        identity=IDENTITY, provider=dict(workdir="/srv/work"),
        procedures=dict(sleep=PROCEDURE | dict(access="workspace-write")),
        rhythms=dict(sleep=dict(schedule=86400, procedure="sleep", input="world", owner=None)),
        world=dict(root="/srv/world", remote_url="git@github.com:owner/world.git", branch="trunk",
                   lock_dir="/srv/locks"),
    ))
    assert not config.task_repositories
    assert not config.requires_execution_boundary
    world = config.repositories["world"]
    # The same transport name, checkout, lock and retained session location:
    # an unfinished turn recovers over exactly the same Git objects.
    assert config.conversations.repository == "world"
    assert (world.path, world.remote_url, world.default_branch, world.lock_dir) == (
        "/srv/world", "git@github.com:owner/world.git", "trunk", "/srv/locks")
    assert config.session_workdir("world") == "/srv/work/world-turns"
    assert (config.rhythms["sleep"].input, config.rhythms["sleep"].mode) == (
        "repositories/world/trunk", "conversation")
    dumped = config.model_dump()
    assert "world" not in dumped
    assert StewardConfig.model_validate(dumped) == config


def test_a_legacy_world_keeps_its_default_lock(tmp_path):
    state = StateDatabase(tmp_path / "state.db")
    config = StewardConfig.model_validate(dict(
        identity=IDENTITY, provider=dict(workdir=str(tmp_path / "work"), state_db=str(state.path)),
        world=dict(root=str(tmp_path / "world"))))
    _git("init", "-q", str(tmp_path / "world"), cwd=tmp_path)
    daemon = StewardDaemon(config, tmp_path / "steward.yaml",
                           broker=UntrustedExecutionBroker(UntrustedExecutionConfig()))
    checkpoint = daemon._repository_checkpoint(state, "world", lambda _turn: None, None)
    # External writers already coordinate on this file.
    assert checkpoint.lease.path == tmp_path / ".state.db.world.lock"
    assert checkpoint.worktrees_root == (tmp_path / "work" / "world-turns").resolve()


@pytest.mark.parametrize("change, error", [
    (dict(conversations=dict(repository="missing")), "unknown repository"),
    (dict(world=dict(root="/srv/other")), "either a legacy world or conversations"),
    (dict(repositories=dict(notes=dict(path="/srv/notes", remote_url=None, gates=[dict(argv=["true"])]))),
     "require a repository remote"),
    (dict(repositories=dict(notes=dict(path="/srv/notes", remote_url="git@github.com:o/n.git"),
                            app=dict(path="/srv/app", remote_url="git@github.com:o/a.git",
                                     lock_dir="/srv/locks"))),
     "apply only to a conversation repository"),
    (dict(repositories=dict(notes=dict(path="/srv/notes", remote_url=None)),
          procedures=dict(review=PROCEDURE),
          rhythms=dict(review=dict(schedule=60, procedure="review", input="repositories/notes/main",
                                   owner=None))),
     "requires a repository remote"),
    (dict(procedures=dict(sleep=PROCEDURE | dict(access="workspace-write")),
          rhythms=dict(sleep=dict(schedule=60, procedure="sleep", mode="conversation",
                                  input="repositories/notes/other", owner=None))),
     "default branch"),
])
def test_conversation_bindings_name_configured_repositories(change, error):
    base = dict(identity=IDENTITY,
                repositories=dict(notes=dict(path="/srv/notes", remote_url="git@github.com:o/n.git")),
                conversations=dict(repository="notes"))
    with pytest.raises(ValidationError, match=error):
        StewardConfig.model_validate(base | change)


def test_a_local_only_repository_holds_conversations_without_publication_authority():
    config = StewardConfig.model_validate(dict(
        identity=IDENTITY, repositories=dict(notes=dict(path="/srv/notes", remote_url=None)),
        conversations=dict(repository="notes")))
    assert not config.requires_execution_boundary
    broker = UntrustedExecutionBroker.for_steward(config)
    assert not any("controller Git store" in label for label in broker._protected_paths)
    with pytest.raises(ValueError, match="no remote"):
        controller_transport(config, "notes")


def test_a_named_repository_accepts_turns_and_publishes_them_as_its_own_owner(tmp_path):
    config, state, checkpoint = _bound(tmp_path)
    cognition = EditingCognition()
    cognition.submit = False
    service = ConversationService(state, cognition, provider_order=("codex",), profile="balanced",
                                  workspace=checkpoint, timeout_seconds=30)
    turn = service.run_turn(transport="desk", transport_key="operator", source_event_key="e1",
                            operator_id="operator", text="Write it down.")
    assert state.get_turn(turn.turn_id).state == "completed"
    head = checkpoint.world.input_cursor()
    assert checkpoint.converge() == head
    assert _git("rev-parse", "main", cwd=Path(config.repositories["notes"].remote_url)) == head
    # The other repository is untouched by the conversation.
    assert not (Path(config.repositories["app"].path) / "decision.md").exists()


def test_a_named_repository_holds_its_refused_merge_under_its_own_name(tmp_path):
    config, state, checkpoint = _bound(tmp_path)
    notes = Path(config.repositories["notes"].path)
    _commit(notes, "shared.md", "one\ntwo\nthree\n")
    _git("push", "-q", config.repositories["notes"].remote_url, "main", cwd=notes)
    other = tmp_path / "other"
    _git("clone", "-q", config.repositories["notes"].remote_url, str(other), cwd=tmp_path)
    _commit(other, "shared.md", "one\nTHEIRS\nthree\n")
    _git("push", "-q", "origin", "main", cwd=other)
    _commit(notes, "shared.md", "one\nOURS\nthree\n")
    with pytest.raises(WorldContentConflict, match="shared.md"):
        checkpoint.converge()
    assert [hold.owner for hold in state.attempts.held()] == ["notes:integrate"]


def test_a_reader_leaves_the_conversation_checkout_to_its_acceptance(tmp_path):
    config, state, checkpoint = _bound(tmp_path)
    notes = Path(config.repositories["notes"].path)
    before = _git("rev-parse", "HEAD", cwd=notes)
    other = tmp_path / "other"
    _git("clone", "-q", config.repositories["notes"].remote_url, str(other), cwd=tmp_path)
    published = _commit(other, "new.md", "from another writer\n")
    _git("push", "-q", "origin", "main", cwd=other)
    unpublished = []
    transport = checkpoint.transport
    transport.on_unpublished = unpublished.append
    transport.moves_checkout = False
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    assert transport.sync_remote_to_agent(notes, broker) == published
    # Task work still sees the published branch; the checkout itself moves
    # only when its acceptance takes the remote in, under its own lease.
    assert _git("rev-parse", "refs/remotes/origin/main", cwd=notes) == published
    assert _git("rev-parse", "HEAD", cwd=notes) == before
    assert checkpoint.converge() is None
    assert _git("rev-parse", "HEAD", cwd=notes) == published
    assert unpublished == []


def _gated(tmp_path, **policy):
    """The daemon's wiring: the repository's own publication policy checks its turns."""
    config, state, checkpoint = _bound(tmp_path, **policy)
    reconciler = RepositoryReconciler(
        state=state, repositories=config.repositories, transports={"notes": checkpoint.transport},
        worktrees_root=tmp_path / "work" / "gates", broker=checkpoint.broker)
    checkpoint.validate_revision = lambda candidate, base: reconciler.validate_revision(
        "notes", candidate, base)
    checkpoint.publish_revision = partial(reconciler.publish_revision, "notes")
    cognition = EditingCognition()
    cognition.submit = False
    service = ConversationService(state, cognition, provider_order=("codex",), profile="balanced",
                                  workspace=checkpoint, timeout_seconds=30)
    return config, state, checkpoint, reconciler, service, cognition


def _turn(service, event):
    return service.run_turn(transport="desk", transport_key="operator", source_event_key=event,
                            operator_id="operator", text="Write it down.")


@pytest.fixture
def manual_reconcile(tmp_path, monkeypatch):
    @contextmanager
    def start(*, legacy=False, **policy):
        monkeypatch.delenv("STEWARD_WORLD_EVENTS_URL", raising=False)
        world = _repository(tmp_path, "world")
        work = tmp_path / "work"
        work.mkdir()
        if legacy:
            binding = dict(world=dict(root=world["path"], remote_url=world["remote_url"]))
        else:
            binding = dict(repositories=dict(world=world | policy),
                           conversations=dict(repository="world"))
        config = StewardConfig.model_validate(dict(
            identity=IDENTITY, provider=dict(workdir=str(work), state_db=str(tmp_path / "state.db")),
            controller=dict(health_bind="127.0.0.1:0"), **binding,
        ))

        def edit(request):
            (request.cwd / "decision.md").write_text("Accepted conversation edit.\n")
            return "Saved."

        daemon = StewardDaemon(config, tmp_path / "steward.yaml",
                               adapters={"codex": ReadingAdapter("session", edit),
                                         "claude": EditingAdapter()},
                               broker=UntrustedExecutionBroker(UntrustedExecutionConfig()))
        operator = []
        monkeypatch.setattr(daemon, "_start_telegram", lambda *args: operator.extend(args[:3]))
        with daemon._daemon_lease():
            try:
                daemon._start_owned()  # Start services without running the background pass.
                state, conversations, commands = operator
                yield SimpleNamespace(
                    state=state, conversations=conversations, commands=commands,
                    checkout=Path(world["path"]), remote=Path(world["remote_url"]),
                    tasks=daemon._kernel.tasks,
                )
            finally:
                daemon.stop()

    return start


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-world", "explicit-binding"])
def test_git_reconcile_publishes_the_accepted_turn_once(manual_reconcile, monkeypatch, legacy):
    pushes = []
    push_candidate = ControllerGitTransport.push_candidate

    def record_push(transport, candidate, base):
        pushes.append(candidate)
        return push_candidate(transport, candidate, base)

    monkeypatch.setattr(ControllerGitTransport, "push_candidate", record_push)
    with manual_reconcile(legacy=legacy) as harness:
        before = _git("rev-parse", "main", cwd=harness.remote)
        turn = _turn(harness.conversations, "manual")
        assert harness.state.get_turn(turn.turn_id).state == "completed"
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)
        assert accepted != before
        assert _git("rev-parse", "main", cwd=harness.remote) == before

        response = _reconcile(harness)
        assert f"published {accepted}" in response
        assert _git("rev-parse", "main", cwd=harness.remote) == accepted
        assert _reconcile(harness) == "world: nothing owed."
        assert _git("rev-parse", "main", cwd=harness.remote) == accepted
        assert pushes == [accepted]


def test_git_reconcile_defers_a_conversation_exchange_refused_by_its_gate(manual_reconcile):
    gate = dict(argv=[sys.executable, "-c", "raise SystemExit(1)"])
    with manual_reconcile(gates=[gate]) as harness:
        before = _git("rev-parse", "main", cwd=harness.remote)
        _commit(harness.checkout, "stray.md", "unchecked\n")

        response = _reconcile(harness)
        assert "conversation exchange deferred" in response
        assert "Gate failed" in response
        assert "nothing owed" not in response
        assert _git("rev-parse", "main", cwd=harness.remote) == before


def _reconcile(harness):
    return harness.commands("git", "reconcile world", 1, 42, 7)


@pytest.mark.parametrize("error", [GitTransportError, RuntimeExecutionError, RuntimeUnavailable,
                                  lambda message: subprocess.TimeoutExpired(message, 1)])
def test_git_reconcile_reports_conversation_sha_when_task_publication_fails(
    manual_reconcile, monkeypatch, error,
):
    with manual_reconcile() as harness:
        _finish_manual_task(harness)
        _turn(harness.conversations, "manual")
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)

        def offline(_name):
            assert _git("rev-parse", "main", cwd=harness.remote) == accepted
            raise error("task publication failed")

        monkeypatch.setattr(harness.commands.reconciler, "publish_repository", offline)
        response = _reconcile(harness)
        assert f"conversations: published {accepted}" in response
        assert "world tasks: Publication check failed" in response
        assert "task publication failed" in response


@pytest.mark.parametrize("mode", ["legacy", "gated", "gated-observation"])
@pytest.mark.parametrize("observable", [True, False], ids=["visible", "unknown"])
def test_git_reconcile_observes_a_conversation_push_with_a_lost_response(
    manual_reconcile, monkeypatch, mode, observable,
):
    policy = {} if mode == "legacy" else dict(gates=[dict(argv=[sys.executable, "-c", "pass"])])
    with manual_reconcile(legacy=mode == "legacy", **policy) as harness:
        _turn(harness.conversations, "manual")
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)
        pushes = []
        observations = 0
        push_candidate = ControllerGitTransport.push_candidate
        fetch = ControllerGitTransport.fetch

        def lose_response(transport, candidate, base):
            assert push_candidate(transport, candidate, base)
            pushes.append(candidate)
            if mode != "gated-observation":
                raise GitTransportError("push response lost")
            return True

        def observe(transport):
            nonlocal observations
            if pushes:
                observations += 1
                if not observable or (mode == "gated-observation" and observations == 1):
                    raise GitTransportError("remote observation unavailable")
            return fetch(transport)

        with monkeypatch.context() as injected:
            injected.setattr(ControllerGitTransport, "push_candidate", lose_response)
            injected.setattr(ControllerGitTransport, "fetch", observe)
            response = _reconcile(harness)

        assert _git("rev-parse", "main", cwd=harness.remote) == accepted
        if observable:
            assert f"conversations: published {accepted}" in response
        else:
            assert f"conversations: publication outcome unknown for {accepted}" in response
        assert _reconcile(harness) == "world: nothing owed."
        assert pushes == [accepted]


@pytest.mark.parametrize("delivered", [True, False], ids=["descendant", "unrelated"])
def test_git_reconcile_checks_conversation_ancestry_after_task_publication(
    manual_reconcile, monkeypatch, delivered,
):
    with manual_reconcile(gates=[dict(argv=[sys.executable, "-c", "pass"])]) as harness:
        base = _git("rev-parse", "main", cwd=harness.remote)
        task_id = _finish_manual_task(harness)
        _turn(harness.conversations, "manual")
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)
        pushes = []
        observations = []
        push_candidate = ControllerGitTransport.push_candidate
        fetch = ControllerGitTransport.fetch

        def push(transport, candidate, expected_base):
            pushes.append((candidate, expected_base))
            if candidate == accepted and not delivered:
                return False
            return push_candidate(transport, candidate, expected_base)

        def observe(transport):
            if pushes and len(observations) < 2:
                observations.append(None)
                raise GitTransportError("remote observation unavailable")
            tip = fetch(transport)
            if pushes:
                observations.append(tip)
            return tip

        monkeypatch.setattr(ControllerGitTransport, "push_candidate", push)
        monkeypatch.setattr(ControllerGitTransport, "fetch", observe)
        response = _reconcile(harness)

        tip = _git("rev-parse", "main", cwd=harness.remote)
        task_base = accepted if delivered else base
        assert _git("rev-parse", "main^", cwd=harness.remote) == task_base
        assert f"{task_id}: published {tip}" in response
        assert pushes == [(accepted, base), (tip, task_base)]
        assert observations == [None, None, task_base, task_base, tip]
        if delivered:
            assert f"conversations: published {accepted}" in response
            assert "outcome unknown" not in response
        else:
            assert f"conversations: publication outcome unknown for {accepted}" in response


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-world", "explicit-binding"])
def test_git_reconcile_retries_the_operations_blocked_by_the_repository_lease(manual_reconcile, legacy):
    with manual_reconcile(legacy=legacy) as harness:
        before = _git("rev-parse", "main", cwd=harness.remote)
        _turn(harness.conversations, "manual")
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)

        with repository_lease(harness.state, "world"):
            response = _reconcile(harness)
            assert "conversation exchange" in response
            assert ("task publication" in response) is (not legacy)
            assert "repository lease is busy" in response
            assert "Retry /git reconcile world." in response
            assert _git("rev-parse", "main", cwd=harness.remote) == before

        assert f"published {accepted}" in _reconcile(harness)
        assert _git("rev-parse", "main", cwd=harness.remote) == accepted


def _finish_manual_task(harness, *, priority=0):
    spec = TaskSpec("world", "Add task result", "Write a result file.", priority=priority)
    task = admit_task(harness.state, spec, provider="claude")
    harness.tasks.prepare(task.task_id)
    assert harness.state.tasks.get(task.task_id).publishable
    return task.task_id


def test_git_reconcile_retries_a_busy_world_lock_and_reports_the_landed_task(manual_reconcile):
    with manual_reconcile() as harness:
        task_id = _finish_manual_task(harness)
        _turn(harness.conversations, "manual")
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)
        lock = harness.commands.config.repositories["world"].lock_path("world", harness.state.path)

        with Lease(lock.parent, lock_name=lock.name):
            response = _reconcile(harness)
            assert "conversation exchange is busy" in response
            task_commit = _git("rev-parse", "main", cwd=harness.remote)
            assert harness.state.tasks.get(task_id).landed == task_commit
            assert f"{task_id}: published {task_commit}" in response
            assert _git("rev-parse", "HEAD", cwd=harness.checkout) == accepted

        response = _reconcile(harness)
        merged = _git("rev-parse", "main", cwd=harness.remote)
        assert f"published {merged}" in response
        assert set(_git("show", "-s", "--format=%P", merged, cwd=harness.remote).split()) == {
            accepted, task_commit,
        }
        assert _reconcile(harness) == "world: nothing owed."


@pytest.mark.parametrize("another_task", [False, True], ids=["only-task", "another-task-can-land"])
def test_git_reconcile_reports_a_skipped_task_lock_and_publishes_conversations(
    manual_reconcile, another_task,
):
    with manual_reconcile() as harness:
        blocked = _finish_manual_task(harness, priority=1)
        other = _finish_manual_task(harness) if another_task else None
        _turn(harness.conversations, "manual")
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)

        with task_lock(harness.state.tasks.locks_root, blocked):
            response = _reconcile(harness)
            assert f"conversations: published {accepted}" in response
            assert f"Task lock busy for {blocked}" in response
            assert harness.state.tasks.get(blocked).publishable
            tip = _git("rev-parse", "main", cwd=harness.remote)
            if other is not None:
                assert harness.state.tasks.get(other).landed == tip
                assert f"{other}: published {tip}" in response
                assert _git("rev-parse", "main^", cwd=harness.remote) == accepted
            else:
                assert tip == accepted

        response = _reconcile(harness)
        tip = _git("rev-parse", "main", cwd=harness.remote)
        assert harness.state.tasks.get(blocked).landed == tip
        assert f"{blocked}: published {tip}" in response
        assert _reconcile(harness) == "world: nothing owed."


def test_git_reconcile_reports_initial_candidates_after_one_attempt(manual_reconcile):
    with manual_reconcile() as harness:
        first = _finish_manual_task(harness, priority=1)
        second = _finish_manual_task(harness)
        response = _reconcile(harness)
        tip = _git("rev-parse", "main", cwd=harness.remote)
        assert f"{first}: published {tip}" in response
        assert f"Initial candidates not attempted: {second}" in response
        assert harness.state.tasks.get(second).publishable

        response = _reconcile(harness)
        tip = _git("rev-parse", "main", cwd=harness.remote)
        assert f"{second}: published {tip}" in response
        assert _reconcile(harness) == "world: nothing owed."


def test_git_reconcile_reports_cancelled_task_as_an_unattempted_initial_candidate(
    manual_reconcile, monkeypatch,
):
    with manual_reconcile() as harness:
        first = _finish_manual_task(harness, priority=1)
        second = _finish_manual_task(harness)
        reconciler = harness.commands.reconciler
        publish_task = reconciler._publish_task

        def cancel_second(task, *args):
            assert task.task_id == first
            harness.state.tasks.cancel(second)
            return publish_task(task, *args)

        monkeypatch.setattr(reconciler, "_publish_task", cancel_second)
        response = _reconcile(harness)

        tip = _git("rev-parse", "main", cwd=harness.remote)
        assert f"{first}: published {tip}" in response
        assert harness.state.tasks.cancelled(second)
        assert not harness.state.tasks.get(second).publishable
        assert f"Initial candidates not attempted: {second}" in response
        assert "Eligible tasks remaining" not in response


def test_git_reconcile_keeps_skipped_tasks_when_task_store_is_busy(manual_reconcile, monkeypatch):
    with manual_reconcile() as harness:
        first, second, attempted, remaining = [
            _finish_manual_task(harness, priority=priority) for priority in (3, 2, 1, 0)
        ]
        _turn(harness.conversations, "manual")
        accepted = _git("rev-parse", "HEAD", cwd=harness.checkout)
        store_lock = harness.state.tasks.lease.path
        monkeypatch.setattr(harness.state.tasks, "lease",
                            Lease(store_lock.parent, lock_name=store_lock.name, timeout_seconds=0))
        locks = harness.state.tasks.locks_root

        with (Lease(store_lock.parent, lock_name=store_lock.name),
              task_lock(locks, first), task_lock(locks, second)):
            response = _reconcile(harness)
            assert f"conversations: published {accepted}" in response
            assert "Task store lease is busy" in response
            assert f"Task lock busy for {first}, {second}" in response
            assert f"Attempted task: {attempted}" in response
            assert f"Initial candidates not attempted: {remaining}" in response
            assert all(harness.state.tasks.get(task).publishable for task in
                       (first, second, attempted, remaining))
            assert _git("rev-parse", "main", cwd=harness.remote) == accepted


def _published(config):
    return _git("rev-parse", "main", cwd=Path(config.repositories["notes"].remote_url))


def _wait_out_backoff(monkeypatch, seconds=3):
    """A gate or review that said "not yet" is asked again after a wait, not on every pass."""
    later = time.time() + seconds
    monkeypatch.setattr("steward_harness.attempts.time.time", lambda: later)


def test_a_failing_gate_keeps_a_turn_out_of_its_repository_until_it_passes(tmp_path, monkeypatch):
    gate = tmp_path / "gate.py"
    gate.write_text("raise SystemExit(1)\n")
    config, state, checkpoint, _, service, cognition = _gated(
        tmp_path, gates=[dict(argv=[sys.executable, str(gate)])])
    before = checkpoint.world.input_cursor()
    with pytest.raises(WorldUpdatePending, match="Gate failed"):
        _turn(service, "blocked")
    assert checkpoint.world.input_cursor() == before
    assert len(state.pending_turns()) == 1
    gate.write_text("# Repaired.\n")
    with pytest.raises(WorldUpdatePending, match="waits"):
        service.accept_prepared(state.pending_turns()[0]["turn_id"])
    _wait_out_backoff(monkeypatch)
    service.accept_prepared(state.pending_turns()[0]["turn_id"])
    assert checkpoint.world.input_cursor() != before
    assert checkpoint.converge() == checkpoint.world.input_cursor() == _published(config)
    assert cognition.calls == 1  # Acceptance is recovered; the model's work is never repeated.


@pytest.mark.parametrize("move_before_acceptance,remove_policy", [(False, False), (True, False), (True, True)])
def test_a_required_review_is_owed_before_acceptance_and_again_before_publication(
        tmp_path, monkeypatch, move_before_acceptance, remove_policy):
    config, state, checkpoint, reconciler, service, cognition = _gated(tmp_path)
    reconciler.repositories["notes"] = config.repositories["notes"].model_copy(
        update={"requires": ("review",)})
    verdict, calls = [None], []
    reconciler.procedures = SimpleNamespace(require=lambda *args: calls.append(args) or verdict[0])
    before = checkpoint.world.input_cursor()
    if move_before_acceptance:
        def advance(_):
            _commit(checkpoint.world.root, "concurrent.txt", "from another turn")
        cognition.before_return = advance
    with pytest.raises(WorldUpdatePending, match="required procedure evidence"):
        _turn(service, "reviewed")
    assert (checkpoint.world.input_cursor() != before) == move_before_acceptance
    if move_before_acceptance:
        # A retry must use the retained object, even if a fresh rebase could
        # coincidentally reproduce its SHA in this wall-clock second.
        monkeypatch.setattr(checkpoint, "_add_worktree", lambda *args: pytest.fail("repeated rebase"))
    if remove_policy:
        checkpoint.validate_revision = checkpoint.publish_revision = None
    verdict[0] = ""
    _wait_out_backoff(monkeypatch)
    service.accept_prepared(state.pending_turns()[0]["turn_id"])
    head = checkpoint.world.input_cursor()
    assert checkpoint.converge() == head == _published(config)
    # Refused, accepted, then checked again for publication, always for this repository.
    assert [(call[1], call[2]) for call in calls] == [("notes", head)] * (1 if remove_policy else 3)
    with state.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM turn_integrations").fetchone()[0] == 0
    assert not _git("for-each-ref", "refs/steward/turn-integrations", cwd=checkpoint.world.root)
    assert cognition.calls == 1


def test_an_unaccepted_local_commit_is_not_published_past_a_failing_gate(tmp_path):
    gate = tmp_path / "gate.py"
    gate.write_text("from pathlib import Path\nraise SystemExit(Path('stray.md').exists())\n")
    config, state, checkpoint, _, _, _ = _gated(
        tmp_path, gates=[dict(argv=[sys.executable, str(gate)])])
    before = _published(config)
    # An external writer sharing the checkout committed without acceptance.
    _commit(Path(config.repositories["notes"].path), "stray.md", "unchecked\n")
    with pytest.raises(WorldUpdatePending, match="Gate failed"):
        checkpoint.converge()
    assert _published(config) == before


def _two(tmp_path, gates=()):
    """`notes` holds the default conversation; `desk:app` writes `app` by binding."""
    work = tmp_path / "work"
    work.mkdir()
    repositories = {name: _repository(tmp_path, name) | dict(gates=gates) for name in ("notes", "app")}
    config = StewardConfig.model_validate(dict(
        identity=IDENTITY,
        provider=dict(workdir=str(work), state_db=str(tmp_path / "state" / "state.db")),
        repositories=repositories,
        conversations=dict(repository="notes", bindings={"desk:app": "app"}),
    ))
    state = StateDatabase(config.provider.state_db)
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    daemon = StewardDaemon(config, tmp_path / "steward.yaml", broker=broker)
    transports = {name: controller_transport(config, name) for name in repositories}
    checkpoints = {name: daemon._repository_checkpoint(state, name, lambda _turn: None, transports[name])
                   for name in repositories}
    reconciler = RepositoryReconciler(state=state, repositories=config.repositories, transports=transports,
                                      worktrees_root=work / "gates", broker=broker)
    for name, checkpoint in checkpoints.items():
        checkpoint.validate_revision = lambda candidate, base, name=name: reconciler.validate_revision(
            name, candidate, base)
        checkpoint.publish_revision = partial(reconciler.publish_revision, name)
    cognition = EditingCognition()
    cognition.submit = False
    service = ConversationService(state, cognition, provider_order=("codex",), profile="balanced",
                                  workspace=checkpoints["notes"], workspaces={"desk:app": checkpoints["app"]},
                                  timeout_seconds=30)
    return config, state, service, cognition, checkpoints


def test_discard_only_clears_the_owners_bound_checkout(tmp_path):
    _, _, service, _, checkpoints = _two(tmp_path)
    owner = ConversationId("desk:app")
    for checkpoint in checkpoints.values():
        checkout = checkpoint.checkout(workspace_id=owner.workspace)
        (checkout.path / "unfinished.md").write_text("abandoned")
    service.discard_workspace(owner)
    assert not checkpoints["app"].workspace(owner.workspace).exists()
    assert (checkpoints["notes"].workspace(owner.workspace) / "unfinished.md").is_file()


def _desk(service, owner, event):
    return service.run_turn(transport="desk", transport_key=owner, source_event_key=event,
                            operator_id="operator", text=f"Write for {owner}.")


def test_bindings_name_configured_repositories_and_conversation_owners():
    base = dict(identity=IDENTITY, repositories=dict(
        notes=dict(path="/srv/notes", remote_url=None), app=dict(path="/srv/app", remote_url=None)))
    config = StewardConfig.model_validate(base | dict(
        conversations=dict(repository="notes", bindings={"telegram:7": "app"})))
    assert config.conversation_repositories == {"notes", "app"}
    assert config.conversation_repository("telegram:7") == "app"
    assert config.conversation_repository("telegram:8") == "notes"
    for bindings, error in (({"telegram:7": "missing"}, "unknown repository"),
                            ({"rhythm:sleep": "app"}, "invalid conversation binding")):
        with pytest.raises(ValidationError, match=error):
            StewardConfig.model_validate(base | dict(conversations=dict(repository="notes", bindings=bindings)))


def test_each_bound_repository_accepts_and_publishes_only_its_own_turns(tmp_path):
    config, state, service, cognition, checkpoints = _two(tmp_path)
    for owner, event in (("operator", "n1"), ("operator", "n2"), ("app", "a1")):
        assert state.get_turn(_desk(service, owner, event).turn_id).state == "completed"
    for name, checkpoint in checkpoints.items():
        assert checkpoint.converge() == checkpoint.world.input_cursor()
        history = _git("log", "--format=%B", cwd=Path(config.repositories[name].remote_url))
        assert ("Write for operator." in history) == (name == "notes")
        assert ("Write for app." in history) == (name == "app")
    assert cognition.calls == 3


@pytest.mark.parametrize("owner, repository", [("operator", "notes"), ("app", "app")])
def test_each_binding_meets_its_own_repository_gate(tmp_path, owner, repository):
    gate = tmp_path / "gate.py"
    gate.write_text("raise SystemExit(1)\n")
    config, state, service, _, checkpoints = _two(tmp_path, [dict(argv=[sys.executable, str(gate)])])
    before = {name: checkpoint.world.input_cursor() for name, checkpoint in checkpoints.items()}
    with pytest.raises(WorldUpdatePending, match="Gate failed"):
        _desk(service, owner, "blocked")
    assert {name: checkpoint.world.input_cursor() for name, checkpoint in checkpoints.items()} == before
    assert state.pending_turns()[0]["world_root"] == str(checkpoints[repository].world.root)


def test_retained_output_is_accepted_in_the_repository_it_was_written_in(tmp_path, monkeypatch):
    gate = tmp_path / "gate.py"
    gate.write_text("raise SystemExit(1)\n")
    config, state, service, cognition, checkpoints = _two(tmp_path, [dict(argv=[sys.executable, str(gate)])])
    with pytest.raises(WorldUpdatePending, match="Gate failed"):
        _desk(service, "app", "blocked")
    # The binding changes while the output waits; the output does not follow it.
    service._workspaces.update({"desk:app": checkpoints["notes"], "rhythm:reflect": checkpoints["app"]})
    gate.write_text("# Repaired.\n")
    _wait_out_backoff(monkeypatch)
    service.accept_prepared(state.pending_turns()[0]["turn_id"])
    assert (checkpoints["app"].world.root / "decision.md").exists()
    assert not (checkpoints["notes"].world.root / "decision.md").exists()
    assert cognition.calls == 1


def test_a_native_session_is_not_carried_into_another_repository(tmp_path):
    _, _, service, cognition, checkpoints = _two(tmp_path)
    _desk(service, "operator", "n1")
    service._workspaces["desk:operator"] = checkpoints["app"]
    with pytest.raises(ValueError, match="clear its native session"):
        _desk(service, "operator", "n2")
    assert cognition.calls == 1
    assert not (checkpoints["app"].world.root / "decision.md").exists()


def test_conversation_rhythms_bind_any_repository_without_a_default_conversation(tmp_path):
    from steward_harness.procedures import Procedures

    config, state, _, cognition, checkpoints = _two(tmp_path)
    instructions = tmp_path / "reflect.md"
    instructions.write_text("Reflect on this repository.\n")
    bound = StewardConfig.model_validate(config.model_dump() | dict(
        conversations=None,
        procedures={"reflect": dict(instructions=str(instructions), provider="codex",
                                    model=dict(model="m"), access="workspace-write")},
        rhythms={name: dict(schedule=60, procedure="reflect", mode="conversation",
                            input=f"repositories/{name}/main", owner=None, paths=["README.md"])
                 for name in checkpoints}))
    assert bound.conversation_repositories == {"notes", "app"}
    assert bound.conversation_repository("rhythm:app") == "app"
    assert bound.conversation_repository("desk:operator") is None
    service = ConversationService(state, cognition, provider_order=("codex",), profile="balanced",
                                  workspace=tmp_path, timeout_seconds=30,
                                  workspaces={f"rhythm:{name}": item for name, item in checkpoints.items()})
    procedures = Procedures(bound, state, {}, worlds={name: item.world for name, item in checkpoints.items()})
    for name in ("notes", "app"):
        assert procedures.run_world_rhythm(service, name, f"rhythm:{name}:1") == "ran"
        assert (checkpoints[name].world.root / "decision.md").exists()
    assert cognition.calls == 2
