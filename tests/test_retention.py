"""Real Git/SQLite checks for the retain-versus-prune boundary."""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from state_fixtures import prepare_turn, admit_task
from test_task_runner_kernel import (
    EditingAdapter, _repository, _git, publish_task,
)
from test_world_turn_checkpoint import _checkpoint, _git_world, _finish, _commit_all, _git_path
from task_tool_fixtures import TaskCognition as Cognition
from steward_harness.config.schema import RepositoryConfig, UntrustedExecutionConfig
from steward_harness.git_transport import ControllerGitTransport
from steward_harness.kernel import repository_lease
from steward_harness.retention import _head_if_clean, prune_tasks, prune_world_sessions
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.runtime.native_workspace import _owner_prefix
from steward_harness.runtime.native_evidence import run_evidence
from steward_harness.state import ConversationId, StateDatabase, TaskSpec
from steward_harness.task_runner import TaskRunner
from steward_harness.task_lock import task_lock


def _owner_homes(tmp_path, owner):
    home = tmp_path / "codex-home"
    ours = home / (_owner_prefix(owner) + "0123456789abcdef")
    other = home / (_owner_prefix("telegram:someone-else") + "0123456789abcdef")
    for path in (ours, other):
        (path / "cache").mkdir(parents=True)
    return home, ours, other


def test_retention_does_not_migrate_a_foreign_checkouts_marker(tmp_path):
    managed = _git_world(tmp_path / "managed")
    foreign = _git_world(tmp_path / "foreign")
    marker = foreign.root / ".steward-native-evidence-pending"
    marker.touch()
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())

    with pytest.raises(ValueError, match="checkout belongs to another repository"):
        _head_if_clean(broker, managed.root, foreign.root)

    assert marker.is_file()


def test_maintenance_keeps_a_moved_legacy_registration_before_first_inspection(tmp_path, monkeypatch):
    import steward_harness.retention as retention
    from test_world_turn_checkpoint import _git

    world = _git_world(tmp_path / "world")
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    old = tmp_path / "old-checkout"
    _git("worktree", "add", "--detach", str(old), cwd=world.root)
    (old / ".steward-native-evidence-pending").touch()
    record = "artefacts/codex/sessions/record.jsonl"
    (old / record).parent.mkdir(parents=True)
    (old / record).write_text("index-only legacy version")
    _git("add", record, cwd=old)
    (old / record).unlink()
    moved = old.with_name("moved-checkout")
    old.rename(moved)
    _git("config", "gc.worktreePruneExpire", "now", cwd=world.root)
    monkeypatch.setattr(retention, "_GC", tuple(option for option in retention._GC if option != "--auto")
                        + ("--prune=now",))

    retention.maintain_git(broker, [world.root], [])

    _git("worktree", "repair", str(moved), cwd=world.root)
    assert _git("show", f":{record}", cwd=moved) == "index-only legacy version"


@pytest.mark.parametrize("boundary", [
    "published", "cancelled", "unpublished", "locked", "repository_busy",
    "dirty", "ignored", "unaccepted", "merge", "native_pending",
])
def test_task_retention(tmp_path, boundary, caplog):
    bare, clone = _repository(tmp_path)
    state = StateDatabase(tmp_path / "state.db")
    task = admit_task(state, TaskSpec("app", "Result", "Create result.txt"), provider="claude")
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    runner = TaskRunner(
        state=state,
        repositories={"app": RepositoryConfig(path=str(clone), remote_url=str(bare))},
        transports={"app": ControllerGitTransport(state.path, "app", str(bare), "main", allow_local=True)},
        worktrees_root=tmp_path / "worktrees", broker=broker,
        cognition=Cognition({"claude": EditingAdapter()}), provider_fallbacks=(), timeout_seconds=30,
    )
    runner.prepare(task.task_id)
    path = runner.worktrees_root / str(task.task_id)
    if boundary == "cancelled":
        state.tasks.cancel(task.task_id)
    elif boundary != "unpublished":
        publish_task(runner)
    lock = None
    if boundary == "locked":
        lock = task_lock(state.tasks.locks_root, task.task_id)
        lock.acquire()
    elif boundary == "repository_busy":
        # A separate lease instance in the same thread still contends.
        lock = repository_lease(state, "app")
        lock.acquire()
    elif boundary == "native_pending":
        run_evidence(broker, "begin", path, home=tmp_path)
    elif boundary == "dirty":
        (path / "result.txt").write_text("unfinished")
    elif boundary == "ignored":
        common = _git_path(path, "info/exclude")
        common.write_text("cache\n")
        (path / "cache").write_text("unaccepted")
    elif boundary == "unaccepted":
        (path / "extra").write_text("local")
        _commit_all(path, "local commit outside acceptance")
    elif boundary == "merge":
        _git_path(path, "MERGE_HEAD").write_text(_git("rev-parse", "HEAD", cwd=path))
    _, ours, other = _owner_homes(tmp_path, str(task.session_id))
    try:
        prune_tasks(runner)
    finally:
        if lock:
            lock.release()
    assert path.exists() == (boundary not in {"published", "cancelled", "ignored"})
    # Owner homes hold native records outright; no checkout prune touches them.
    assert ours.exists() and other.exists()
    if not path.exists():
        assert str(path) not in _git("worktree", "list", "--porcelain", cwd=clone)
        assert state.tasks.read(task.task_id)[1].work
        prune_tasks(runner)  # Restart/idempotence does not delete task history.
    if boundary in {"dirty", "unaccepted", "merge"}:
        assert "retained task workspace" in caplog.text


@pytest.mark.parametrize("local_commit", [False, True])
def test_a_task_cancelled_before_its_first_slice_gives_up_its_base_checkout(
        tmp_path, local_commit, caplog):
    """No work was retained, so only the published base can vouch for the checkout."""
    bare, clone = _repository(tmp_path)
    state = StateDatabase(tmp_path / "state.db")
    task = admit_task(state, TaskSpec("app", "Result", "Create result.txt"), provider="claude")
    transport = ControllerGitTransport(state.path, "app", str(bare), "main", allow_local=True)
    runner = TaskRunner(
        state=state,
        repositories={"app": RepositoryConfig(path=str(clone), remote_url=str(bare))},
        transports={"app": transport},
        worktrees_root=tmp_path / "worktrees", broker=UntrustedExecutionBroker(UntrustedExecutionConfig()),
        cognition=Cognition({"claude": EditingAdapter()}), provider_fallbacks=(), timeout_seconds=30,
    )
    transport.fetch()
    path = runner.worktrees_root / str(task.task_id)
    runner.worktrees_root.mkdir(exist_ok=True)
    _git("worktree", "add", "-q", "-b", f"tasks/{task.task_id}", str(path), "main", cwd=clone)
    if local_commit:
        (path / "extra").write_text("local")
        _commit_all(path, "local commit outside acceptance")
        # A landing trailer naming the commit does not retain it: only
        # ancestry of the published branch does.
        local_head = _git("rev-parse", "HEAD", cwd=path).strip()
        _git("commit", "--allow-empty", "-m", f"Mention work\n\nSteward-Work: {local_head}", cwd=clone)
        _git("push", "-q", "origin", "main", cwd=clone)
        transport.fetch()
    state.tasks.cancel(task.task_id)
    assert state.tasks.read(task.task_id)[1].work is None

    prune_tasks(runner)

    assert path.exists() == local_commit
    assert ("HEAD is not retained in accepted task Git" in caplog.text) == local_commit
    if not local_commit:
        assert str(path) not in _git("worktree", "list", "--porcelain", cwd=clone)


@pytest.mark.parametrize("boundary", [
    "old", "recent", "running", "interrupted", "interrupted_dirty", "interrupted_unaccepted",
    "interrupted_claimed", "interrupted_hidden", "absent_skipped", "assume_unchanged",
    "pending", "completion", "dirty", "ignored", "unaccepted",
    "git_locked", "merge", "native_pending", "replayed", "replayed_then_unaccepted",
])
def test_world_retention(tmp_path, boundary, caplog):
    checkpoint = _checkpoint(_git_world(tmp_path / "world"), tmp_path)
    state = checkpoint.state
    owner = state.get_or_create_conversation("telegram", "owner", provider="codex", profile="balanced")
    record = "record\rname" if boundary == "interrupted_hidden" else "record"
    if boundary in {"interrupted_hidden", "absent_skipped", "assume_unchanged"}:
        (checkpoint.world.root / record).write_text("accepted")
        _commit_all(checkpoint.world.root, "accepted record")
    turn = checkpoint.checkout(workspace_id=owner.conversation_id.workspace)
    if boundary.startswith("replayed"):
        # A concurrent writer lands first, so acceptance rebases the candidate
        # and the workspace keeps an original the world never contains.
        (checkpoint.world.root / "other.md").write_text("concurrent writer\n")
        _commit_all(checkpoint.world.root, "concurrent world change")
        (turn.path / "note.md").write_text("session work\n")
    _finish(checkpoint, turn, "owner", "input", "reply")
    if boundary == "git_locked":
        _git("worktree", "lock", str(turn.path), cwd=checkpoint.world.root)
    if boundary.startswith("replayed"):
        assert checkpoint._git(turn.path, "merge-base", "--is-ancestor", "HEAD",
                               checkpoint.world.input_cursor(), check=False).returncode == 1
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    if boundary != "recent":
        with state.connect(write=True) as connection:
            connection.execute("UPDATE turns SET completed_at=?", (old,))
    if boundary in {"running", "pending"} or boundary.startswith("interrupted"):
        active, _ = state.start_turn(owner.conversation_id, "next", "operator", "next")
        if boundary == "running":
            # An active execution always holds the checkout, even when the
            # wall clock went back between its admission and the previous turn.
            with state.connect(write=True) as connection:
                connection.execute("UPDATE turns SET started_at=? WHERE turn_id=?", (old, str(active.turn_id)))
        if boundary.startswith("interrupted"):
            state.claim_turn(active.turn_id, episode_input="input", world_root=str(checkpoint.world.root),
                             base_sha=turn.base_sha)
            if boundary == "interrupted_dirty":
                (turn.path / "partial").write_text("work in progress")
            elif boundary == "interrupted_hidden":
                _git("update-index", "--skip-worktree", record, cwd=turn.path)
                (turn.path / record).write_text("interrupted local edit")
                assert not _git("status", "--porcelain", cwd=turn.path)
            elif boundary == "interrupted_unaccepted":
                (turn.path / "extra").write_text("local")
                _commit_all(turn.path, "unaccepted world work")
            if boundary != "interrupted_claimed":
                state.release_claim(active.turn_id)
            state.interrupt_turn(active.turn_id, "interrupted")
            with state.connect(write=True) as connection:
                connection.execute("UPDATE turns SET completed_at=? WHERE turn_id=?", (old, str(active.turn_id)))
        if boundary == "pending":
            prepare_turn(state, str(active.turn_id), world_root=str(checkpoint.world.root),
                base_sha=turn.base_sha, candidate_sha=_git("rev-parse", "HEAD", cwd=turn.path),
                output="reply", provider="codex", model="model", provider_session_id=None, profile="balanced")
    elif boundary == "absent_skipped":
        _git("update-index", "--skip-worktree", record, cwd=turn.path)
        (turn.path / record).unlink()
    elif boundary == "assume_unchanged":
        _git("update-index", "--assume-unchanged", record, cwd=turn.path)
        (turn.path / record).write_text("local edit hidden from Git")
    elif boundary == "completion":
        receipt = state.path.with_suffix(".world-completions") / (hashlib.sha256(str(owner.conversation_id).encode()).hexdigest() + ".json")
        receipt.parent.mkdir()
        receipt.write_text("{}")
    elif boundary == "native_pending":
        run_evidence(checkpoint.broker, "begin", turn.path, home=tmp_path)
    elif boundary == "dirty":
        (turn.path / "unfinished").write_text("local")
    elif boundary == "ignored":
        _git_path(turn.path, "info/exclude").write_text("cache\n")
        (turn.path / "cache").write_text("local")
    elif boundary in {"unaccepted", "replayed_then_unaccepted"}:
        (turn.path / "extra").write_text("local")
        _commit_all(turn.path, "unaccepted world work")
    elif boundary == "merge":
        _git_path(turn.path, "MERGE_HEAD").write_text(turn.base_sha)
    _, ours, other = _owner_homes(tmp_path, str(owner.conversation_id))
    prune_world_sessions(checkpoint, 7 * 86400)
    assert turn.path.exists() == (boundary not in {"old", "interrupted", "absent_skipped", "ignored", "replayed"})
    assert ours.exists() and other.exists()
    if boundary in {"old", "interrupted", "absent_skipped", "ignored", "replayed"}:
        assert str(turn.path) not in _git("worktree", "list", "--porcelain", cwd=checkpoint.world.root)
        prune_world_sessions(checkpoint, 7 * 86400)
        assert checkpoint.checkout(workspace_id=owner.conversation_id.workspace).path.exists()
    if boundary == "interrupted_hidden":
        assert (turn.path / record).read_text() == "interrupted local edit"
    if boundary == "interrupted_dirty":
        assert (turn.path / "partial").read_text() == "work in progress"
    if boundary in {"dirty", "unaccepted", "merge", "completion", "replayed_then_unaccepted",
                    "interrupted_dirty", "interrupted_unaccepted", "interrupted_claimed"}:
        assert "retained world workspace" in caplog.text


def test_world_removal_allows_new_turn_admission_and_checkout(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import steward_harness.retention as retention

    checkpoint = _checkpoint(_git_world(tmp_path / "world"), tmp_path)
    state = checkpoint.state
    owner = state.get_or_create_conversation("telegram", "owner", provider="codex", profile="balanced")
    turn = checkpoint.checkout(workspace_id=owner.conversation_id.workspace)
    _finish(checkpoint, turn, "owner", "input", "reply")
    git = retention.agent_git
    admitted = []

    def admit():
        state.start_turn(owner.conversation_id, "new", "operator", "new")
        return checkpoint.checkout(workspace_id=owner.conversation_id.workspace)

    def admit_during_removal(broker, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            assert not turn.path.exists()
            with ThreadPoolExecutor(1) as executor:
                admitted.append(executor.submit(admit).result(timeout=10))
        return git(broker, *args, **kwargs)

    monkeypatch.setattr(retention, "agent_git", admit_during_removal)
    prune_world_sessions(checkpoint, 0)
    assert [new_turn.path for new_turn in admitted] == [turn.path]
    assert turn.path.is_dir()


def test_restart_recovers_retiring_checkout_only_when_accepted(tmp_path):
    checkpoint = _checkpoint(_git_world(tmp_path / "world"), tmp_path)
    owner = checkpoint.state.get_or_create_conversation("telegram", "owner", provider="codex", profile="balanced")
    turn = checkpoint.checkout(workspace_id=owner.conversation_id.workspace)
    _finish(checkpoint, turn, "owner", "input", "reply")
    retiring = turn.path.with_name(f"retiring-{turn.path.name}")
    _git("worktree", "move", str(turn.path), str(retiring), cwd=checkpoint.world.root)
    partial = retiring / "unpublished"
    partial.write_text("keep this")
    prune_world_sessions(checkpoint, 0)
    assert partial.read_text() == "keep this"
    partial.unlink()
    prune_world_sessions(checkpoint, 0)
    assert not retiring.exists()
    assert str(retiring) not in _git("worktree", "list", "--porcelain", cwd=checkpoint.world.root)


def _world_with_records(tmp_path, records):
    world = tmp_path / "world"
    world.mkdir()
    _git("init", "-q", cwd=world)
    for path, text in records.items():
        (world / path).parent.mkdir(parents=True, exist_ok=True)
        (world / path).write_text(text)
    _commit_all(world, "records")
    return world


def _owner_home(root, owner, provider, generation, files, *, age=7200):
    import json
    import os
    import time
    from steward_harness.retention import _home_key
    home = root / (_owner_prefix(owner) + _home_key(provider, generation))
    home.mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        (home / relative).parent.mkdir(parents=True, exist_ok=True)
        (home / relative).write_text(text)
    (home / "state_5.sqlite").write_text("private provider state")
    old = time.time() - age
    for directory, _, names in os.walk(home):
        for name in names:
            os.utime(os.path.join(directory, name), (old, old))
    return home


def test_superseded_homes_retire_only_once_git_holds_their_records(tmp_path):
    from steward_harness.retention import retire_native_homes

    world = _world_with_records(tmp_path, {
        "artefacts/codex/sessions/2026/a.jsonl": "first generation\n",
    })
    state = StateDatabase(tmp_path / "state.db")
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    codex = tmp_path / "codex-home"
    owner = ConversationId("telegram:8")
    state.open_conversation(owner, provider="codex", profile="balanced")
    with state.connect(write=True) as connection:
        connection.execute("UPDATE conversations SET generation=3 WHERE conversation_id=?", (str(owner),))
    retired = _owner_home(codex, str(owner), "codex", 1, {"sessions/2026/a.jsonl": "first generation\n"})
    uncommitted = _owner_home(codex, str(owner), "codex", 2, {"sessions/2026/b.jsonl": "never accepted\n"})
    current = _owner_home(codex, str(owner), "codex", 3, {"sessions/2026/a.jsonl": "first generation\n"})
    fallback = _owner_home(codex, str(owner), "claude", 4, {})  # claude runs at generation + 1
    recent = _owner_home(codex, str(owner), "codex", 0, {}, age=60)
    unknown = _owner_home(codex, "telegram:gone", "codex", 1, {})
    retire_native_homes(state, broker, {"codex": codex, "claude": tmp_path / "claude-home"}, world, {})
    assert not retired.exists()
    assert uncommitted.exists() and current.exists() and fallback.exists()
    assert recent.exists() and unknown.exists()


def test_a_running_owner_keeps_every_home(tmp_path):
    from steward_harness.retention import retire_native_homes

    world = _world_with_records(tmp_path, {"README.md": "world\n"})
    state = StateDatabase(tmp_path / "state.db")
    owner = ConversationId("rhythm:staging")
    state.open_conversation(owner, provider="claude", profile="balanced")
    with state.connect(write=True) as connection:
        connection.execute("UPDATE conversations SET generation=5 WHERE conversation_id=?", (str(owner),))
    claude = tmp_path / "claude-home"
    old = _owner_home(claude, str(owner), "claude", 1, {})
    state.start_turn(owner, "rhythm:staging:1", "harness:rhythm", "Staging.")
    retire_native_homes(state, UntrustedExecutionBroker(UntrustedExecutionConfig()),
                        {"claude": claude}, world, {})
    assert old.exists()


def test_a_crowded_disk_gives_up_its_longest_idle_checkout_first(tmp_path, monkeypatch):
    import shutil
    import steward_harness.retention as retention

    checkpoint = _checkpoint(_git_world(tmp_path / "world"), tmp_path)
    state = checkpoint.state
    turns = {}
    for name in ("earlier", "later"):
        owner = state.get_or_create_conversation("telegram", name, provider="codex", profile="balanced")
        turns[name] = checkpoint.checkout(workspace_id=owner.conversation_id.workspace)
        _finish(checkpoint, turns[name], name, "input", "reply")
    # The longer execution started first and finished last. Its checkout has
    # been idle for less time, even though its turn began two days ago.
    now = datetime.now(UTC)
    with state.connect(write=True) as connection:
        connection.execute("UPDATE turns SET started_at=?, completed_at=? WHERE source_event_key='later'",
                           ((now - timedelta(days=2)).isoformat(), now.isoformat()))
        connection.execute("UPDATE turns SET started_at=?, completed_at=? WHERE source_event_key='earlier'",
                           ((now - timedelta(hours=3)).isoformat(), (now - timedelta(hours=2)).isoformat()))
    # Both are far inside the idle period.
    prune_world_sessions(checkpoint, 7 * 86400)
    assert turns["earlier"].path.exists() and turns["later"].path.exists()

    total = 100 * 2**30

    def disk_usage(_path):
        # Renaming alone frees no space; the relocated tree must be deleted.
        materialized = checkpoint.broker.child_directories(checkpoint.worktrees_root)
        left = 2**20 if len(materialized) == 2 else total // 2
        return shutil._ntuple_diskusage(total, total - left, left)

    monkeypatch.setattr(retention.shutil, "disk_usage", disk_usage)
    prune_world_sessions(checkpoint, 7 * 86400)
    assert not turns["earlier"].path.exists()
    assert turns["later"].path.exists()
