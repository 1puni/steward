"""Retained session environments and disposable world integration checkouts."""

from __future__ import annotations

from state_fixtures import prepare_turn

import hashlib
import errno
import json
import os
import sys
import subprocess
import time
import threading
from pathlib import Path

import pytest

from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness.runtime.contracts import RuntimeRequest, resolve_model
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.runtime.process import ProcessController
from steward_harness.runtime.providers.claude import ClaudeRuntime
from steward_harness.state import StateDatabase
from steward_harness.world.git_world import GitWorld
from steward_harness.lease import Lease
from steward_harness.world.turn_checkpoint import (
    STALE_INDEX_LOCK_MINUTES, WorldContentConflict, WorldTurnCheckpoint, WorldUpdatePending,
)


def _broker() -> UntrustedExecutionBroker:
    return UntrustedExecutionBroker(UntrustedExecutionConfig())


def _git_world(root: Path) -> GitWorld:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@x",
            "commit",
            "--allow-empty",
            "-m",
            "init",
            "-q",
        ],
        cwd=root,
        check=True,
    )
    return GitWorld(root, execution_broker=_broker())


def _head(root: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _git_path(root: Path, marker: str) -> Path:
    return Path(
        subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", marker],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )


def _commit_all(root: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@x",
            "commit",
            "-q",
            "-m",
            message,
        ],
        cwd=root,
        check=True,
    )
    return _head(root)


def _episodes(root: Path) -> list[dict[str, str]]:
    """Each accepted turn's exchange, oldest first, read back from its commit."""
    log = subprocess.run(
        ["git", "log", "--reverse", "--format=%(trailers:key=Steward-Turn,valueonly)%x00%B%x01"],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout
    episodes = []
    for record in log.split("\x01"):
        event, _, message = record.strip("\n").partition("\0")
        if not event.strip():
            continue
        body = message.split("\n\nInput:\n", 1)[1].rsplit("\n\nSteward-Turn:", 1)[0]
        user, _, steward = body.partition("\n\nReply:\n")
        episodes.append({"event_id": event.strip(), "user": user, "steward": steward})
    return episodes


def _checkpoint(world: GitWorld, tmp_path: Path) -> WorldTurnCheckpoint:
    lease = Lease(tmp_path / "lock", timeout_seconds=5.0)
    return WorldTurnCheckpoint(
        world,
        lease,
        tmp_path / "world-turns",
        execution_broker=_broker(),
        state=StateDatabase(tmp_path / "state.db"),
        # The daemon always supplies a resolver, so None is a shape production
        # never constructs. This one declines to resolve, which is what these
        # tests are about: an unresolved conflict must retain the candidate
        # and leave the world untouched.
        resolve_turn=lambda _turn: None,
    )


def _finish(checkpoint, turn, event, user, reply):
    state = checkpoint.state
    conversation = state.get_or_create_conversation(
        "telegram",
        event,
        provider="codex",
        profile="balanced",
    )
    source, _ = state.start_turn(conversation.conversation_id, event, "operator", user)
    event_id = str(source.turn_id)
    base, sha = turn.base_sha, checkpoint.retain(turn, event_id, user, reply, event)
    prepare_turn(state, event_id,
        world_root=str(checkpoint.world.root),
        base_sha=base,
        candidate_sha=sha,
        output=reply,
        provider="codex",
        model="model",
        provider_session_id=None,
        profile="balanced",
    )
    return checkpoint.apply(
        event_id,
        lambda: state.accept_turn(event_id),
    )


def test_checkout_creates_a_detached_worktree_at_current_head(tmp_path: Path) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)

    turn = checkpoint.checkout(workspace_id="conversation-first")

    assert turn.path.is_dir()
    assert turn.path != world.root
    assert _head(turn.path) == _head(world.root)
    assert checkpoint.checkout(workspace_id="conversation-first").path == turn.path


def test_finish_merges_cleanly_when_head_has_not_moved(tmp_path: Path) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")
    (turn.path / "note.md").write_text("hello\n")

    _finish(checkpoint, turn, "turn_" + "a" * 32, "hi", "hello there")

    assert turn.path.is_dir()
    assert not list(checkpoint.worktrees_root.glob("integration-*"))
    assert (world.root / "note.md").read_text() == "hello\n"
    episodes = _episodes(world.root)
    assert len(episodes) == 1
    assert episodes[0]["user"] == "hi"
    assert episodes[0]["steward"] == "hello there"


def test_delivery_artifact_in_the_world_root_does_not_block_application(
    tmp_path: Path,
) -> None:
    """A delivered file is untracked in the world root and touches no revision.

    Telegram writes deliveries into `delivery_roots`, which is configured to a
    directory *inside* the world. Nothing but an application ever commits the
    world root, so requiring a wholly clean tree let the first delivery after
    an accepted turn wedge every later one permanently.
    """
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")
    delivery = world.root / "artifacts" / "delivery" / "preview.png"
    delivery.parent.mkdir(parents=True)
    delivery.write_bytes(b"\x89PNG delivered mid-turn")

    (turn.path / "note.md").write_text("hello\n")
    _finish(checkpoint, turn, "turn_" + "d" * 32, "hi", "hello there")

    assert (world.root / "note.md").read_text() == "hello\n"
    assert delivery.read_bytes() == b"\x89PNG delivered mid-turn"
    assert len(_episodes(world.root)) == 1


def test_delivery_artifact_also_created_in_the_turn_checkout_holds_its_application(
    tmp_path: Path,
) -> None:
    """The turn prompt says so: the same path written in both places collides."""
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")
    for root in (world.root, turn.path):
        delivery = root / "artifacts" / "delivery" / "preview.png"
        delivery.parent.mkdir(parents=True)
        delivery.write_bytes(b"\x89PNG delivered mid-turn")

    with pytest.raises(WorldUpdatePending, match="uncommitted work on paths"):
        _finish(checkpoint, turn, "turn_" + "c" * 32, "hi", "sent it")


def test_the_harness_commits_the_turn_on_top_of_whatever_the_run_left(tmp_path: Path) -> None:
    """The rhythm prompt says the harness commits what the run leaves uncommitted.

    A commit the run makes itself is not lost, and is not the turn either: it
    enters the world beneath the turn's commit, carrying no turn trailer.
    """
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")
    (turn.path / "own.md").write_text("committed by the run\n")
    own = _commit_all(turn.path, "a commit the run made itself")
    (turn.path / "note.md").write_text("left uncommitted\n")
    _finish(checkpoint, turn, "turn_" + "f" * 32, "hi", "hello there")

    log = subprocess.run(
        ["git", "log", "--format=%H%x00%(trailers:key=Steward-Turn,valueonly)", "-2"],
        cwd=world.root, check=True, capture_output=True, text=True).stdout.split("\n")
    (turn_sha, turn_trailer), (below_sha, below_trailer) = (
        line.split("\0") for line in log if line.strip())
    assert turn_trailer.strip() and below_sha == own and not below_trailer.strip()
    changed = subprocess.run(["git", "show", "--format=", "--name-only", turn_sha],
                             cwd=world.root, check=True, capture_output=True, text=True).stdout.split()
    assert changed == ["note.md"]


def test_uncommitted_work_on_an_applied_path_still_defers(tmp_path: Path) -> None:
    """The guard narrowed to collisions, so it must still catch a real one."""
    world = _git_world(tmp_path / "world")
    (world.root / "note.md").write_text("committed\n")
    _commit_all(world.root, "seed note.md")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")

    (turn.path / "note.md").write_text("from the turn\n")
    # An unlocked writer leaves the same path dirty in the world root.
    (world.root / "note.md").write_text("edited in place, uncommitted\n")
    stable_head = _head(world.root)

    with pytest.raises(WorldUpdatePending, match="uncommitted work on paths"):
        _finish(checkpoint, turn, "turn_" + "e" * 32, "hi", "hello there")

    assert _head(world.root) == stable_head
    assert (world.root / "note.md").read_text() == "edited in place, uncommitted\n"


def test_finish_rebases_past_a_concurrent_non_conflicting_commit(
    tmp_path: Path,
) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")

    # Simulate a second writer (another conversation, or a rhythm) landing
    # while this turn's cognition is still running, unlocked.
    (world.root / "other.md").write_text("from someone else\n")
    interloper = _commit_all(world.root, "steward: checkpoint turn_other")
    assert interloper != turn.path and _head(world.root) != _head(turn.path)

    (turn.path / "note.md").write_text("hello\n")
    _finish(checkpoint, turn, "turn_" + "b" * 32, "hi", "hello there")

    assert (world.root / "other.md").read_text() == "from someone else\n"
    assert (world.root / "note.md").read_text() == "hello\n"
    episodes = _episodes(world.root)
    assert len(episodes) == 1
    assert episodes[0]["user"] == "hi"


@pytest.mark.parametrize("conflict", [False, True])
def test_apply_preserves_its_outcome_when_scratch_cleanup_fails(tmp_path, monkeypatch, conflict):
    world = _git_world(tmp_path / "world")
    (world.root / "note.md").write_text("base\n")
    _commit_all(world.root, "base")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="owner")
    (turn.path / "note.md").write_text("candidate\n")
    concurrent_path = "note.md" if conflict else "other.md"
    (world.root / concurrent_path).write_text("concurrent\n")
    _commit_all(world.root, "concurrent")

    remove = checkpoint._remove_worktree

    def refuse_removal(path):
        (path / ".git").write_bytes(b"gitdir: missing-\xff\n")
        remove(path)

    monkeypatch.setattr(checkpoint, "_remove_worktree", refuse_removal)
    if conflict:
        with pytest.raises(WorldContentConflict, match="world content conflict"):
            _finish(checkpoint, turn, "apply", "hi", "hello")
        assert (world.root / "note.md").read_text() == "concurrent\n"
    else:
        receipt = _finish(checkpoint, turn, "apply", "hi", "hello")
        assert receipt["state"] == "completed"
        assert (world.root / "note.md").read_text() == "candidate\n"
    path, = checkpoint.worktrees_root.glob("integration-*")
    notice, = [receipt for receipt in checkpoint.state.pending_result_receipts()
               if ":integration-scratch:" in receipt["source_key"]]
    assert path.name in notice["reply"]


@pytest.mark.parametrize("filename", ["shared.md", "memories/glm/MEMORY.md"])
def test_conflict_retains_the_candidate_without_changing_the_world(
    tmp_path: Path, filename: str,
) -> None:
    world = _git_world(tmp_path / "world")
    (world.root / filename).parent.mkdir(parents=True, exist_ok=True)
    (world.root / filename).write_text("value: 0\n")
    _commit_all(world.root, "seed shared.md")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")

    # A concurrent writer changes the exact same line this turn also edits.
    (world.root / filename).write_text("value: 1\n")
    _commit_all(world.root, "steward: checkpoint turn_conflict")
    stable_head = _head(world.root)

    (turn.path / filename).write_text("value: 2\n")

    with pytest.raises(RuntimeError, match="world content conflict"):
        _finish(checkpoint, turn, "turn_" + "c" * 32, "hi", "hello there")

    assert _head(world.root) == stable_head
    assert (world.root / filename).read_text() == "value: 1\n"
    assert _episodes(world.root) == []
    leftover = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=world.root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert str(turn.path) in leftover
    assert (turn.path / filename).read_text() == "value: 2\n"
    assert not list(checkpoint.worktrees_root.glob("integration-*"))


def test_native_memory_follows_turn_acceptance_and_next_checkout(tmp_path):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-memory")
    runtime = ClaudeRuntime(
        native_home=tmp_path / "private-native",
        controller=ProcessController(_broker()),
    )
    command = runtime._command(RuntimeRequest(
        execution_id="native-memory", resolved=resolve_model("claude", "fast"),
        provider_session_id=None, prompt="remember", cwd=turn.path,
        timeout_seconds=10, sandbox_mode="workspace-write",
    ), None)
    memory = Path(json.loads(command[command.index("--settings") + 1])["autoMemoryDirectory"])
    relative = Path("memories/claude/MEMORY.md")
    assert memory == (turn.path / relative).parent
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("scope-owned knowledge\n")
    assert not (world.root / relative).exists()

    _finish(checkpoint, turn, "native-memory", "remember", "saved")

    assert (world.root / relative).read_text() == "scope-owned knowledge\n"
    next_turn = checkpoint.checkout(workspace_id="conversation-memory")
    assert next_turn.path == turn.path
    assert (next_turn.path / relative).read_text() == "scope-owned knowledge\n"


def test_restart_retains_only_durably_unprepared_owner_work(tmp_path: Path) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    conversation = checkpoint.state.get_or_create_conversation(
        "telegram", "unfinished", provider="codex", profile="balanced"
    )
    source, _ = checkpoint.state.start_turn(
        conversation.conversation_id, "unfinished", "operator", "keep this"
    )
    workspace_id = f"conversation-{conversation.conversation_id}"
    turn = checkpoint.checkout(workspace_id=workspace_id)
    (turn.path / "note.md").write_text("never committed\n")
    checkpoint.state.interrupt_turn(source.turn_id, "provider stopped")
    original_head = _head(world.root)

    restarted = _checkpoint(world, tmp_path)
    restarted.cleanup_integrations()
    resumed = restarted.checkout(workspace_id=workspace_id)

    assert resumed.path == turn.path
    assert (resumed.path / "note.md").read_text() == "never committed\n"
    assert _head(world.root) == original_head
    assert _episodes(world.root) == []


def test_startup_cleanup_removes_integration_worktree_left_after_acceptance(
    tmp_path: Path, monkeypatch,
) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")
    (turn.path / "note.md").write_text("accepted\n")
    # A concurrent world commit makes acceptance integrate in scratch.
    (world.root / "other.md").write_text("concurrent\n")
    _commit_all(world.root, "concurrent")
    # Reproduce process loss after acceptance, before apply's scratch cleanup.
    with monkeypatch.context() as patch:
        patch.setattr(checkpoint, "_remove_worktree", lambda _path: None)
        _finish(checkpoint, turn, "first", "save", "saved")
    integration, = checkpoint.worktrees_root.glob("integration-*")
    assert integration.is_dir()

    restarted = _checkpoint(world, tmp_path)
    restarted.cleanup_integrations()

    assert not integration.exists()
    assert turn.path.exists()
    leftover = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=world.root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert str(integration) not in leftover
    assert str(turn.path) in leftover


def test_workspace_reconciliation_reclaims_space_when_git_cleanup_cannot_write(
    tmp_path: Path, monkeypatch,
) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    obsolete = checkpoint.worktrees_root / f"integration-{'f' * 32}"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(obsolete), "HEAD"],
        cwd=world.root, check=True, capture_output=True,
    )
    (obsolete / "large-provider-record").write_text("reclaim me\n")
    git = checkpoint._git

    def full_disk(cwd, *args, **kwargs):
        if args[:2] == ("worktree", "remove") and obsolete.exists():
            return subprocess.CompletedProcess(args, 1, "", "out of diskspace")
        return git(cwd, *args, **kwargs)

    monkeypatch.setattr(checkpoint, "_git", full_disk)
    checkpoint.cleanup_integrations()

    assert not obsolete.exists()


def test_concurrent_turns_from_real_threads_both_land(tmp_path: Path) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    barrier = threading.Barrier(2, timeout=10)
    errors: list[BaseException] = []

    def run_turn(name: str) -> None:
        try:
            turn = checkpoint.checkout(workspace_id=f"conversation-{name}")
            # Force both turns to be cognating (unlocked) at the same time,
            # so their eventual finish() calls genuinely race for the lease
            # rather than happening to run one after the other.
            barrier.wait()
            (turn.path / f"{name}.md").write_text(f"from {name}\n")
            _finish(checkpoint, turn, f"turn-{name}", name, f"done {name}")
        except BaseException as error:  # noqa: BLE001 - surfaced via `errors`
            errors.append(error)

    threads = [
        threading.Thread(target=run_turn, args=(name,))
        for name in ("aaaaaaaa", "bbbbbbbb")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not errors, errors
    assert not any(thread.is_alive() for thread in threads)
    assert (world.root / "aaaaaaaa.md").read_text() == "from aaaaaaaa\n"
    assert (world.root / "bbbbbbbb.md").read_text() == "from bbbbbbbb\n"
    episodes = _episodes(world.root)
    assert {entry["user"] for entry in episodes} == {"aaaaaaaa", "bbbbbbbb"}
    leftover = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=world.root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert len(list(checkpoint.worktrees_root.glob("session-*"))) == 2
    assert not list(checkpoint.worktrees_root.glob("integration-*"))
    assert "integration-" not in leftover


def test_completed_sessions_retain_environment_and_refresh_accepted_world(tmp_path):
    world = _git_world(tmp_path / "world")
    (world.root / ".gitignore").write_text(".venv/\n")
    _commit_all(world.root, "ignore local environment")
    checkpoint = _checkpoint(world, tmp_path)
    first = checkpoint.checkout(workspace_id="conversation-first")
    second = checkpoint.checkout(workspace_id="conversation-second")
    (second.path / ".venv").mkdir()
    artifact = second.path / ".venv" / "installed"
    artifact.write_text("keep this environment")
    inode = artifact.stat().st_ino
    (first.path / "first.svg").write_text("first")
    (second.path / "second.svg").write_text("second")
    _finish(checkpoint, first, "first", "create first", "done")
    _finish(checkpoint, second, "second", "create second", "done")
    checkpoint.cleanup_integrations()
    assert first.path.exists() and second.path.exists()
    assert artifact.stat().st_ino == inode
    resumed = checkpoint.checkout(workspace_id="conversation-second")
    assert (resumed.path / "first.svg").read_text() == "first"
    (resumed.path / "second.svg").write_text("revised")
    _finish(checkpoint, resumed, "revision", "revise second", "done")
    assert (world.root / "first.svg").read_text() == "first"
    assert (world.root / "second.svg").read_text() == "revised"
    assert len(_episodes(world.root)) == 3
    checkpoint.cleanup_integrations()
    assert first.path.exists() and second.path.exists()
    assert artifact.read_text() == "keep this environment"
    assert artifact.stat().st_ino == inode


def test_world_refresh_cannot_overwrite_an_ignored_local_environment(tmp_path):
    world = _git_world(tmp_path / "world")
    (world.root / ".gitignore").write_text(".venv/\n")
    _commit_all(world.root, "ignore environments")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-environment")
    (turn.path / ".venv").mkdir()
    installed = turn.path / ".venv" / "installed"
    installed.write_text("local environment")
    (world.root / ".venv").mkdir()
    (world.root / ".venv" / "installed").write_text("other content")
    subprocess.run(["git", "add", "--force", ".venv/installed"], cwd=world.root, check=True)
    _commit_all(world.root, "another writer tracks the same path")
    with pytest.raises(RuntimeError, match="conflicts with retained workspace"):
        checkpoint.checkout(workspace_id="conversation-environment")
    assert installed.read_text() == "local environment"


@pytest.mark.parametrize("filename", ["tasks.md", "shared tasks.md"])
def test_world_refresh_aborts_a_conflicted_merge_and_names_what_conflicted(tmp_path, filename):
    """A refused refresh must leave the workspace mergeable, and say what blocked it.

    Two independent appends to the same end-of-file region are the ordinary
    shape of a shared list. Parking that conflict in the checkout makes every
    later refresh return early on a dirty tree, so the session resumes on top
    of conflict markers and commits them as its own work.
    """
    world = _git_world(tmp_path / "world")
    (world.root / filename).write_text("- one\n")
    _commit_all(world.root, "a shared list")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-list")

    (turn.path / filename).write_text("- one\n- from the session\n")
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@x",
         "commit", "-qam", "session appends"], cwd=turn.path, check=True,
    )
    session_head = _head(turn.path)
    (world.root / filename).write_text("- one\n- from the world\n")
    _commit_all(world.root, "another writer appends")
    accepted_head = _head(world.root)

    for _ in range(2):
        with pytest.raises(RuntimeError, match="conflicts with retained workspace") as failure:
            checkpoint.checkout(workspace_id="conversation-list")
        assert filename in str(failure.value)
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=turn.path,
            capture_output=True, text=True, check=True,
        )
        assert status.stdout == ""
        assert not _git_path(turn.path, "MERGE_HEAD").exists()
        assert _head(turn.path) == session_head
        assert _head(world.root) == accepted_head
        assert (turn.path / filename).read_text() == "- one\n- from the session\n"
        assert (world.root / filename).read_text() == "- one\n- from the world\n"


def test_world_refresh_leaves_an_interrupted_revert_for_its_session(tmp_path):
    """An unfinished Git operation belongs to its session, not to acceptance."""
    world = _git_world(tmp_path / "world")
    (world.root / "shared.md").write_text("base\n")
    _commit_all(world.root, "base content")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="interrupted-revert")

    # A provider killed mid-`git revert` leaves the marker behind with a clean
    # tree, because reverting an empty commit changes no file. Status alone
    # cannot see that the session has unresolved work.
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@x",
         "commit", "-q", "--allow-empty", "-m", "empty change"],
        cwd=turn.path, check=True,
    )
    subprocess.run(["git", "revert", "--no-commit", "HEAD"], cwd=turn.path, check=False)
    session_head = _head(turn.path)
    assert not subprocess.run(
        ["git", "status", "--porcelain"], cwd=turn.path,
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert _git_path(turn.path, "REVERT_HEAD").exists()

    (world.root / "shared.md").write_text("accepted\n")
    _commit_all(world.root, "accepted edit")

    resumed = checkpoint.checkout(workspace_id="interrupted-revert")

    assert resumed.path == turn.path
    assert _head(turn.path) == session_head
    assert _git_path(turn.path, "REVERT_HEAD").exists()
    assert (turn.path / "shared.md").read_text() == "base\n"


def test_world_acceptance_preserves_a_sessions_reconciliation_merge(tmp_path):
    world = _git_world(tmp_path / 'world')
    (world.root / 'shared.md').write_text('base\n')
    _commit_all(world.root, 'base content')
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id='reconciled-session')
    (turn.path / 'shared.md').write_text('session side\n')
    _commit_all(turn.path, 'native session edit')
    (world.root / 'shared.md').write_text('accepted side\n')
    accepted = _commit_all(world.root, 'another accepted edit')
    # The same identity every other commit here carries. A merge needs one even
    # to reach its conflict, so leaving it ambient made this test assert the
    # runner's `git config` rather than the reconciliation it is named for.
    conflict = subprocess.run(
        ['git', '-c', 'user.name=T', '-c', 'user.email=t@x', 'merge', accepted],
        cwd=turn.path, capture_output=True,
    )
    assert conflict.returncode == 1, conflict.stderr.decode()
    (turn.path / 'shared.md').write_text('both sides reconciled\n')
    merged = _commit_all(turn.path, 'native reconciliation')

    _finish(checkpoint, turn, 'reconciled', 'save', 'saved')

    assert (world.root / 'shared.md').read_text() == 'both sides reconciled\n'
    subprocess.run(['git', 'merge-base', '--is-ancestor', merged, 'HEAD'], cwd=world.root, check=True)
    assert turn.path.is_dir()


def test_retry_after_unprepared_commit_replaces_only_that_attempt(tmp_path, monkeypatch):
    world = _git_world(tmp_path / "world")
    world.finish("earlier-event", "earlier input", "accepted history",
                 base=_head(world.root), source="earlier")
    checkpoint = _checkpoint(world, tmp_path)
    state = checkpoint.state
    conversation = state.get_or_create_conversation(
        "telegram", "retry", provider="codex", profile="balanced",
    )
    source, _ = state.start_turn(conversation.conversation_id, "retry", "operator", "input")
    event_id = str(source.turn_id)
    worktree = checkpoint.checkout(workspace_id=conversation.conversation_id.workspace)
    (worktree.path / "first.txt").write_text("work from the first attempt")
    # The first attempt commits but is never prepared (a crash before SQL).
    checkpoint.retain(worktree, event_id, "input", "first reply", "retry")
    assert state.prepared_turn(event_id) is None
    assert _episodes(worktree.path)[-1]["steward"] == "first reply"

    resumed = checkpoint.checkout(workspace_id=conversation.conversation_id.workspace)
    (resumed.path / "second.txt").write_text("work from the resumed attempt")
    base, candidate = resumed.base_sha, checkpoint.retain(resumed, event_id, "input", "resumed reply", "retry")
    prepare_turn(state, event_id, world_root=str(world.root), base_sha=base, candidate_sha=candidate,
        output="resumed reply", provider="codex", model="model",
        provider_session_id=None, profile="balanced",
    )
    with pytest.raises(WorldUpdatePending, match="prepared world turns"):
        checkpoint.retain(resumed, event_id, "input", "must not replace prepared output", "retry")
    checkpoint.apply(event_id, lambda: state.accept_turn(event_id))
    assert (world.root / "first.txt").read_text() == "work from the first attempt"
    assert (world.root / "second.txt").read_text() == "work from the resumed attempt"
    entries = _episodes(world.root)
    assert [entry["steward"] for entry in entries] == ["accepted history", "resumed reply"]
    assert sum(entry["event_id"] == event_id for entry in entries) == 1


@pytest.mark.parametrize("checkpoints", [1, 2])
def test_refresh_advances_accepted_candidate_history_after_world_revises_it(tmp_path, checkpoints):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="accepted-session")
    # Force acceptance to rebase, leaving the session's original candidate
    # outside world ancestry. Include native commits covered by the receipt.
    (world.root / "other.md").write_text("concurrent writer\n")
    _commit_all(world.root, "concurrent world change")
    for index in range(checkpoints):
        (turn.path / "note.md").write_text(f"session version {index}\n")
        _commit_all(turn.path, "native edit")
        _finish(checkpoint, turn, f"accepted-{index}", "save", "saved")
    candidate = _head(turn.path)
    (world.root / "note.md").write_text("later accepted revision\n")
    current = _commit_all(world.root, "another turn revises the same paragraph")
    assert checkpoint._git(world.root, "merge-base", "--is-ancestor", candidate, current,
                           check=False).returncode == 1

    # A fresh checkpoint instance must derive consumption from durable receipts.
    resumed = _checkpoint(world, tmp_path).checkout(workspace_id="accepted-session")
    assert resumed.base_sha == current
    assert _head(resumed.path) == current
    assert (resumed.path / "note.md").read_text() == "later accepted revision\n"
    assert not _git_path(resumed.path, "MERGE_HEAD").exists()
    assert checkpoint._git(world.root, "cat-file", "-t", candidate).stdout.strip() == "commit"


@pytest.mark.parametrize("remaining", ["commit", "dirty", "operation", "ignored", "pending", "other-world"])
def test_accepted_refresh_preserves_work_without_authority_to_discard_it(tmp_path, remaining):
    world = _git_world(tmp_path / "world")
    (world.root / ".gitignore").write_text("environment\n")
    _commit_all(world.root, "ignore environment")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="accepted-session")
    (world.root / "other.md").write_text("concurrent writer\n")
    _commit_all(world.root, "force rebase")
    (turn.path / "note.md").write_text("accepted candidate\n")
    _finish(checkpoint, turn, "accepted", "save", "saved")
    (world.root / "note.md").write_text("later accepted revision\n")
    _commit_all(world.root, "revise accepted paragraph")
    if remaining == "commit":
        (turn.path / "note.md").write_text("unaccepted local commit\n")
        _commit_all(turn.path, "unaccepted work")
    elif remaining == "dirty":
        (turn.path / "note.md").write_text("uncommitted local work\n")
    elif remaining == "operation":
        _git_path(turn.path, "REVERT_HEAD").write_text(_head(turn.path) + "\n")
    elif remaining == "ignored":
        (turn.path / "environment").write_text("local environment\n")
        (world.root / "environment").write_text("world file\n")
        checkpoint._git(world.root, "add", "--force", "environment")
        _commit_all(world.root, "track environment collision")
    else:
        with checkpoint.state.connect(write=True) as connection:
            if remaining == "pending":
                connection.execute("UPDATE turns SET state='running', completed_at=NULL, reply_text=NULL")
            else:
                connection.execute("UPDATE turns SET world_root='/another-world'")
    original = _head(turn.path)
    content = (turn.path / "note.md").read_text()
    if remaining in {"dirty", "operation"}:
        checkpoint.checkout(workspace_id="accepted-session")
    else:
        with pytest.raises(RuntimeError, match="conflicts with retained workspace"):
            checkpoint.checkout(workspace_id="accepted-session")
    assert _head(turn.path) == original
    assert (turn.path / "note.md").read_text() == content
    assert not _git_path(turn.path, "MERGE_HEAD").exists()
    if remaining == "ignored":
        assert (turn.path / "environment").read_text() == "local environment\n"
def test_identical_concurrent_edits_keep_both_exchanges(tmp_path: Path) -> None:
    """A rebase must not drop a closing commit whose change the world already has."""
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    first = checkpoint.checkout(workspace_id="conversation-first")
    second = checkpoint.checkout(workspace_id="conversation-second")
    for turn in (first, second):
        (turn.path / "same.md").write_text("identical\n")
    _finish(checkpoint, first, "first", "write it", "done")
    _finish(checkpoint, second, "second", "write it too", "also done")
    assert [entry["user"] for entry in _episodes(world.root)] == ["write it", "write it too"]
    assert checkpoint.state.pending_turns() == []


def test_a_rebase_rewrites_only_the_trailer_base_not_the_exchange(tmp_path: Path) -> None:
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")
    (turn.path / "mine.md").write_text("mine\n")
    (world.root / "theirs.md").write_text("theirs\n")
    moved = _commit_all(world.root, "concurrent")
    _finish(checkpoint, turn, "first", "quote it", "Steward-Base: quoted, not a trailer")
    assert _episodes(world.root)[-1]["steward"] == "Steward-Base: quoted, not a trailer"
    assert world.trailers("HEAD")["Steward-Base"] == moved


def test_startup_cleanup_preserves_interrupted_native_evidence(tmp_path):
    world = _git_world(tmp_path / 'world')
    checkpoint = _checkpoint(world, tmp_path)
    integration = checkpoint.worktrees_root / 'integration-interrupted-native'
    subprocess.run(['git', 'worktree', 'add', '--detach', str(integration), 'HEAD'],
                   cwd=world.root, check=True, capture_output=True)
    (integration / ".steward-native-evidence-pending").touch()
    (integration / 'native-result').write_text('not yet archived')
    checkpoint.cleanup_integrations()
    assert (integration / 'native-result').read_text() == 'not yet archived'
    assert (integration / ".steward-native-evidence-pending").is_file()
    # Later reads see the migrated hold even after the compatibility file is lost.
    (integration / ".steward-native-evidence-pending").unlink()
    restarted = _checkpoint(world, tmp_path)
    with pytest.raises(WorldUpdatePending, match='native evidence preservation is pending'):
        restarted._remove_worktree(integration)


def test_cleanup_finds_new_scratch_and_continues_past_a_refusal(tmp_path):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    checkpoint.cleanup_integrations()
    refused = checkpoint.worktrees_root / "integration-a"
    obsolete = checkpoint.worktrees_root / "integration-b"
    for path in (refused, obsolete):
        checkpoint._add_worktree(path, world.input_cursor())
    (refused / ".steward-native-evidence-pending").touch()

    checkpoint.cleanup_integrations()

    assert refused.is_dir()
    assert not obsolete.exists()


def test_cleanup_reports_each_path_and_cause_once_across_restart(tmp_path, monkeypatch):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    paths = [
        checkpoint.worktrees_root / "integration-a",
        checkpoint.worktrees_root / "integration-b",
    ]
    for path in paths:
        checkpoint._add_worktree(path, world.input_cursor())
        (path / ".steward-native-evidence-pending").touch()
    checkpoint.cleanup_integrations()
    original = checkpoint.state.pending_result_receipts()
    assert len(original) == 2

    restarted = _checkpoint(world, tmp_path)
    restarted.cleanup_integrations()
    assert restarted.state.pending_result_receipts() == original

    remove = restarted._remove_worktree
    failures = iter([
        OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), "first-temporary-file"),
        OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), "second-temporary-file"),
        OSError(errno.EACCES, os.strerror(errno.EACCES), "second-temporary-file"),
    ])

    def refuse_one(path, **kwargs):
        if path == paths[0]:
            raise next(failures)
        remove(path, **kwargs)

    monkeypatch.setattr(restarted, "_remove_worktree", refuse_one)
    restarted.cleanup_integrations()
    after_first_error = restarted.state.pending_result_receipts()
    assert len(after_first_error) == 3
    restarted.cleanup_integrations()
    assert restarted.state.pending_result_receipts() == after_first_error
    restarted.cleanup_integrations()
    assert len(restarted.state.pending_result_receipts()) == 4


def test_cleanup_leaves_integration_running_outside_world_lease(tmp_path):
    world = _git_world(tmp_path / "world")
    (world.root / "world.md").write_text("base\n")
    _commit_all(world.root, "base")
    checkpoint = _checkpoint(world, tmp_path)
    other = WorldTurnCheckpoint(
        world, Lease(tmp_path / "other-lock"), checkpoint.worktrees_root,
        execution_broker=checkpoint.broker, state=StateDatabase(tmp_path / "other.db"),
    )
    turn = checkpoint.checkout(workspace_id="owner")
    (turn.path / "world.md").write_text("candidate edit\n")
    (world.root / "world.md").write_text("concurrent edit\n")
    _commit_all(world.root, "concurrent")
    checked = []

    def resolve(resolution):
        other.cleanup_integrations()
        assert resolution.worktree.is_dir()
        (resolution.worktree / "world.md").write_text("resolved edit\n")
        checked.append(resolution.worktree)

    checkpoint.resolve_turn = resolve
    _finish(checkpoint, turn, "active-scratch", "save", "saved")

    path, = checked
    assert not path.exists()
    assert (world.root / "world.md").read_text() == "resolved edit\n"


def test_cleanup_bounds_a_batch_and_reaches_scratch_after_persistent_refusals(tmp_path):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    for name in ("a", "b", "c", "d"):
        path = checkpoint.worktrees_root / f"integration-{name}"
        checkpoint._add_worktree(path, world.input_cursor())
        if name != "d":
            (path / ".steward-native-evidence-pending").touch()

    checkpoint.cleanup_integrations()

    assert path.exists()
    checkpoint.cleanup_integrations()
    assert not path.exists()


def test_cleanup_respects_an_operator_worktree_lock(tmp_path):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.worktrees_root / "integration-operator-locked"
    checkpoint._add_worktree(path, world.input_cursor())
    (path / "scratch").write_text("held by the operator")
    _git("worktree", "lock", str(path), cwd=world.root)

    checkpoint.cleanup_integrations()

    assert (path / "scratch").read_text() == "held by the operator"
    _git("worktree", "unlock", str(path), cwd=world.root)
    checkpoint.cleanup_integrations()
    assert not path.exists()


def test_cleanup_retires_checkout_with_committed_legacy_marker(tmp_path):
    world = _git_world(tmp_path / "world")
    marker = ".steward-native-evidence-pending"
    (world.root / marker).touch()
    _commit_all(world.root, "historical marker")
    checkpoint = _checkpoint(world, tmp_path)
    integration = checkpoint.worktrees_root / "integration-committed-marker"
    checkpoint._add_worktree(integration, world.input_cursor())
    assert not (integration / marker).exists()
    assert _git("ls-files", "--", marker, cwd=integration) == marker

    checkpoint.cleanup_integrations()

    assert not integration.exists()
    assert (world.root / marker).is_file()


def test_upgrade_retains_a_capture_hidden_by_committed_marker(tmp_path):
    world = _git_world(tmp_path / "world")
    marker = ".steward-native-evidence-pending"
    (world.root / marker).touch()
    _commit_all(world.root, "historical marker")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.worktrees_root / "integration-before-upgrade"
    _git("worktree", "add", "--detach", str(path), "HEAD", cwd=world.root)
    with (path / marker).open("ab"):
        pass  # The previous writer opened the inherited file without truncating it.
    native = path / "artefacts/codex/sessions/only-copy.jsonl"
    native.parent.mkdir(parents=True)
    native.write_text("unfinished record")

    checkpoint.cleanup_integrations()

    assert native.read_text() == "unfinished record"
    assert (path / marker).exists()


def test_pending_registration_survives_a_raw_move_and_git_prune(tmp_path):
    from steward_harness.runtime.native_evidence import evidence_pending, run_evidence

    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.worktrees_root / "integration-interrupted"
    checkpoint._add_worktree(path, world.input_cursor())
    home = tmp_path / "native"
    run_evidence(checkpoint.broker, "begin", path, home=home, records={"sessions": "artefacts/sessions"})
    moved = path.with_name("operator-moved")
    path.rename(moved)

    _git("worktree", "prune", "--expire=now", cwd=world.root)
    _git("worktree", "repair", str(moved), cwd=world.root)

    assert evidence_pending(checkpoint.broker, moved)
    assert (moved / ".steward-native-evidence-pending").is_file()


def test_cleanup_recovers_native_records_before_retiring_scratch(tmp_path):
    from steward_harness.runtime.native_evidence import run_evidence

    world = _git_world(tmp_path / "world")
    (world.root / "note").write_text("base\n")
    _commit_all(world.root, "base")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.worktrees_root / "integration-recovery"
    checkpoint._add_worktree(path, world.input_cursor())
    (path / "note").write_text("candidate\n")
    _commit_all(path, "candidate")
    (world.root / "note").write_text("concurrent\n")
    other = _commit_all(world.root, "concurrent")
    assert checkpoint._git(path, "-c", "user.name=T", "-c", "user.email=t@x",
                           "merge", other, check=False).returncode == 1
    conflicted = _git("ls-files", "--unmerged", cwd=path)
    assert conflicted
    home = tmp_path / "native-home"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions/record.jsonl").write_text("original native record\n")
    run_evidence(checkpoint.broker, "begin", path, home=home,
                 records={"sessions": "artefacts/codex/sessions"})
    with pytest.raises(WorldUpdatePending, match="native evidence preservation is pending"):
        checkpoint._remove_worktree(path)

    restarted = _checkpoint(world, tmp_path)
    ref = "refs/steward/native-evidence/" + hashlib.sha256(path.name.encode()).hexdigest()
    lock = _git_path(world.root, ref + ".lock")
    lock.parent.mkdir(parents=True)
    lock.touch()
    restarted.cleanup_integrations()
    assert _git("ls-files", "--unmerged", cwd=path) == conflicted
    assert (home / "sessions/record.jsonl").is_file()

    lock.unlink()
    restarted.cleanup_integrations()
    assert not path.exists()
    _git("gc", "--prune=now", cwd=world.root)
    assert _git("show", f"{ref}:artefacts/codex/sessions/record.jsonl",
                cwd=world.root) == "original native record"
    assert _head(world.root) == other


def test_scratch_recovery_extends_a_pin_after_interruption(tmp_path, monkeypatch):
    from steward_harness.runtime import native_evidence

    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.worktrees_root / "integration-pin-retry"
    checkpoint._add_worktree(path, world.input_cursor())
    home = tmp_path / "home"
    (home / "sessions").mkdir(parents=True)
    record = home / "sessions/round.jsonl"
    record.write_text("before rotation")
    mappings = {"sessions": "artefacts/sessions"}
    native_evidence.run_evidence(checkpoint.broker, "begin", path, home=home, records=mappings)
    # Kill recovery after the durable ref update and before releasing custody.
    git = native_evidence._git

    def interrupt_after_pin(workspace, *args, **kwargs):
        result = git(workspace, *args, **kwargs)
        if args[0] == "update-ref":
            raise InterruptedError
        return result

    with monkeypatch.context() as patch:
        patch.setattr(native_evidence, "_git", interrupt_after_pin)
        with native_evidence._custody(path) as (marker, sources), pytest.raises(InterruptedError):
            native_evidence._recover_scratch(path, marker, sources)
    ref = "refs/steward/native-evidence/" + hashlib.sha256(path.name.encode()).hexdigest()
    first = _git("rev-parse", ref, cwd=world.root)
    assert path.exists()
    record.write_text("after rotation")

    checkpoint.cleanup_integrations()
    _git("gc", "--prune=now", cwd=world.root)

    _git("merge-base", "--is-ancestor", first, ref, cwd=world.root)
    assert _git("show", f"{first}:artefacts/sessions/round.jsonl", cwd=world.root) == "before rotation"
    assert _git("show", f"{ref}:artefacts/sessions/round.jsonl", cwd=world.root) == "after rotation"
    assert not path.exists()


@pytest.mark.parametrize("partial", ["empty", "missing-root", "skipped", "missing-index", "git-skips"])
def test_scratch_recovery_refuses_incomplete_source_inventory(tmp_path, partial):
    from steward_harness.runtime.native_evidence import evidence_pending, run_evidence

    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.worktrees_root / "integration-missing-records"
    checkpoint._add_worktree(path, world.input_cursor())
    home = tmp_path / "home"
    root = home / "sessions"
    root.mkdir(parents=True)
    if partial == "missing-root":
        root.rmdir()
    if partial == "skipped":
        (root / "real.jsonl").write_text("only part of inventory")
        (root / "link.jsonl").symlink_to("real.jsonl")
    if partial == "missing-index":
        (root / "real.jsonl").write_text("known home is readable")
        _git_path(path, "index").unlink()
    if partial == "git-skips":
        (root / ".git").mkdir()
        (root / ".git/record").write_text("Git can ignore an entry despite a successful return")
        (root / "real.jsonl").write_text("other record cannot stand in for an omitted one")
    run_evidence(checkpoint.broker, "begin", path, home=home, records={"sessions": "artefacts/sessions"})

    checkpoint.cleanup_integrations()

    assert path.exists()
    assert evidence_pending(checkpoint.broker, path)
    assert not _git("for-each-ref", "refs/steward/native-evidence", cwd=world.root)


def test_scratch_recovery_preserves_checkout_and_index_versions_before_removal(tmp_path):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.worktrees_root / "integration-local-records"
    checkpoint._add_worktree(path, world.input_cursor())
    relative = "artefacts/codex/sessions/record.jsonl"
    file = path / relative
    file.parent.mkdir(parents=True)
    file.write_text("index only")
    _git("add", "--", relative, cwd=path)
    file.write_text("checkout only")

    checkpoint.cleanup_integrations()
    _git("gc", "--prune=now", cwd=world.root)

    assert not path.exists()
    [ref] = _git("for-each-ref", "--format=%(refname)", "refs/steward/native-evidence",
                 cwd=world.root).splitlines()
    commits = _git("rev-list", ref, cwd=world.root).splitlines()
    assert {_git("show", f"{commit}:{relative}", cwd=world.root) for commit in commits} == {
        "index only", "checkout only",
    }


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def test_checkouts_leave_provider_records_to_git(tmp_path):
    """A world keeps every session; no owner checkout needs to hold them."""
    world = _git_world(tmp_path / "world")
    record = "artefacts/codex/sessions/2026/10/04/rollout-old.jsonl"
    (world.root / record).parent.mkdir(parents=True)
    (world.root / record).write_text("another owner's session\n")
    (world.root / "tasks.md").write_text("- one\n")
    _commit_all(world.root, "records and knowledge")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-records")
    assert (turn.path / "tasks.md").read_text() == "- one\n"
    assert not (turn.path / "artefacts").exists()
    assert _git("status", "--porcelain", cwd=turn.path) == ""
    (turn.path / "tasks.md").write_text("- one\n- two\n")
    _finish(checkpoint, turn, "records", "add two", "added")
    assert _git("show", f"HEAD:{record}", cwd=world.root) == "another owner's session"
    # Another writer's new and changed records arrive by merge and leave again.
    newer = "artefacts/codex/sessions/2026/10/04/rollout-new.jsonl"
    (world.root / newer).write_text("new session\n")
    (world.root / record).write_text("another owner's session\nresumed\n")
    _commit_all(world.root, "more records")
    again = checkpoint.checkout(workspace_id="conversation-records")
    assert again.path == turn.path
    assert _git("show", f"HEAD:{newer}", cwd=again.path) == "new session"
    assert not (again.path / "artefacts").exists()
    assert (again.path / "tasks.md").read_text() == "- one\n- two\n"
    assert _git("status", "--porcelain", cwd=again.path) == ""


def test_checkouts_leave_steward_held_paths_to_git(tmp_path):
    """A repository marks what stays in Git; absence on disk is not a deletion."""
    world = _git_world(tmp_path / "world")
    panel = "projects/comic/panel.png"
    (world.root / panel).parent.mkdir(parents=True)
    (world.root / panel).write_bytes(b"\x89PNG first")
    (world.root / "projects/comic/notes.md").write_text("draft\n")
    (world.root / ".gitattributes").write_text("*.png steward-held\n")
    _commit_all(world.root, "media and notes")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-media")
    assert (turn.path / "projects/comic/notes.md").read_text() == "draft\n"
    assert not (turn.path / panel).exists()
    assert _git("ls-files", "-v", panel, cwd=turn.path) == f"S {panel}"
    assert _git("status", "--porcelain", cwd=turn.path) == ""
    (turn.path / "projects/comic/notes.md").write_text("draft\nrevised\n")
    _finish(checkpoint, turn, "media-notes", "revise notes", "revised")
    assert (world.root / panel).read_bytes() == b"\x89PNG first"


def test_a_checkout_from_before_capture_gives_its_records_back(tmp_path):
    world = _git_world(tmp_path / "world")
    record = "artefacts/claude/projects/steward/session.jsonl"
    (world.root / record).parent.mkdir(parents=True)
    (world.root / record).write_text("committed\n")
    _commit_all(world.root, "records")
    checkpoint = _checkpoint(world, tmp_path)
    legacy = checkpoint.workspace("conversation-legacy")
    _git("worktree", "add", "--detach", str(legacy), "HEAD", cwd=world.root)
    assert (legacy / record).exists()
    checkpoint.checkout(workspace_id="conversation-legacy")
    assert not (legacy / record).exists()
    assert _git("status", "--porcelain", cwd=legacy) == ""


def test_a_checkout_cut_short_leaves_nothing_to_resume(tmp_path: Path, monkeypatch) -> None:
    world = _git_world(tmp_path / "world")
    (world.root / "kept.md").write_text("the world\n")
    _commit_all(world.root, "content")
    checkpoint = _checkpoint(world, tmp_path)
    git = checkpoint._git

    def full_disk(cwd, *args, **kwargs):
        if args[0] == "checkout-index":
            raise RuntimeError("git checkout-index failed: No space left on device")
        return git(cwd, *args, **kwargs)

    monkeypatch.setattr(checkpoint, "_git", full_disk)
    path = checkpoint.workspace("owner")
    with pytest.raises(WorldUpdatePending, match="No space left on device"):
        checkpoint.checkout(workspace_id="owner")
    # Left behind, its index would list a world its files lack, and the owner's
    # next turn would resume there and commit the difference as a deletion.
    assert not path.exists()
    assert str(path) not in git(world.root, "worktree", "list", "--porcelain").stdout

    monkeypatch.setattr(checkpoint, "_git", git)
    assert (checkpoint.checkout(workspace_id="owner").path / "kept.md").read_text() == "the world\n"


def _retained(checkpoint):
    """The one prepared turn still waiting to be applied, and how to accept it."""
    [row] = checkpoint.state.pending_turns()
    event_id = row["turn_id"]
    return event_id, lambda: checkpoint.state.accept_turn(event_id)


def test_an_application_a_stray_edit_refuses_is_attempted_once_until_the_edit_goes(tmp_path, monkeypatch):
    """One attempt and one report per blocked input; clearing the path needs no operator.

    2026-09-19: one untracked file refused every world turn, retried every
    35 seconds. 2026-10-07..12: a stray live-world edit refused one Staging
    candidate every 16 seconds for five days.
    """
    from state_fixtures import reports
    world = _git_world(tmp_path / "world")
    (world.root / "note.md").write_text("committed\n")
    _commit_all(world.root, "seed note.md")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-first")
    (turn.path / "note.md").write_text("from the turn\n")
    (world.root / "note.md").write_text("edited in place, uncommitted\n")
    with pytest.raises(WorldUpdatePending, match="uncommitted work on paths"):
        _finish(checkpoint, turn, "turn_" + "e" * 32, "hi", "hello there")
    event_id, accept = _retained(checkpoint)

    # Every later message, rhythm pass and restart asks again. None of them
    # reaches the world: the answer on this input is already known.
    for _replay in range(3):
        restarted = _checkpoint(world, tmp_path)
        merges = []
        monkeypatch.setattr(restarted, "_apply_revision", merges.append)
        with pytest.raises(WorldUpdatePending, match="is held: .*note.md"):
            restarted.apply(event_id, accept)
        assert merges == []
    [text] = reports(checkpoint.state)
    assert f"Held apply:{event_id}" in text and "note.md" in text

    # Unrelated dirt is not this application's input.
    (world.root / "delivery.png").write_bytes(b"\x89PNG")
    with pytest.raises(WorldUpdatePending, match="is held"):
        checkpoint.apply(event_id, accept)

    _git("checkout", "--", "note.md", cwd=world.root)
    checkpoint.apply(event_id, accept)
    assert (world.root / "note.md").read_text() == "from the turn\n"
    assert len(_episodes(world.root)) == 1
    assert checkpoint.state.attempts.held() == [] and len(reports(checkpoint.state)) == 1


def test_an_unresolved_conflict_runs_its_resolver_once_per_world_head(tmp_path):
    """A retained candidate is not reconciled again on the input that already refused it.

    Each replay of a conflicted turn (a requeued message every second, the
    remote exchange every minute) used to start the resolver model again.
    """
    from state_fixtures import reports
    world = _git_world(tmp_path / "world")
    (world.root / "shared.md").write_text("value: 0\n")
    _commit_all(world.root, "seed shared.md")
    checkpoint = _checkpoint(world, tmp_path)
    resolver_runs = []
    checkpoint.resolve_turn = resolver_runs.append
    turn = checkpoint.checkout(workspace_id="conversation-first")
    (world.root / "shared.md").write_text("value: 1\n")
    _commit_all(world.root, "steward: checkpoint turn_conflict")
    (turn.path / "shared.md").write_text("value: 2\n")
    with pytest.raises(RuntimeError, match="world content conflict"):
        _finish(checkpoint, turn, "turn_" + "c" * 32, "hi", "hello there")
    event_id, accept = _retained(checkpoint)
    ran = len(resolver_runs)
    assert ran >= 1

    for _replay in range(4):
        with pytest.raises(WorldUpdatePending, match="is held: .*world content conflict"):
            checkpoint.apply(event_id, accept)
    assert len(resolver_runs) == ran and len(reports(checkpoint.state)) == 1
    assert not list(checkpoint.worktrees_root.glob("integration-*"))

    # The world moving is new input: one more attempt, and one more answer.
    (world.root / "other.md").write_text("from someone else\n")
    _commit_all(world.root, "steward: checkpoint turn_other")
    with pytest.raises(RuntimeError, match="world content conflict"):
        checkpoint.apply(event_id, accept)
    assert len(resolver_runs) == 2 * ran


def test_a_stale_index_lock_in_a_retained_checkout_is_cleared_and_a_fresh_one_is_left(tmp_path):
    """A Git command killed mid-write leaves `index.lock`, which Git never expires.

    One left in a rhythm's checkout during a full disk refused every later
    attempt identically until the checkout itself was retired days later.
    """
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="conversation-locked")
    lock = Path(_git("rev-parse", "--absolute-git-dir", cwd=turn.path).strip()) / "index.lock"
    (world.root / "note.md").write_text("accepted elsewhere\n")
    _commit_all(world.root, "another writer")

    # A young lock may belong to a live command: the checkout is refused, as
    # a deferral, and the lock stands.
    lock.write_text("")
    with pytest.raises(RuntimeError, match="index.lock"):
        checkpoint.checkout(workspace_id="conversation-locked")
    assert lock.exists()

    # Older than any deadline a Git step here is given, no command holds it.
    old = time.time() - (STALE_INDEX_LOCK_MINUTES + 2) * 60
    os.utime(lock, (old, old))
    if sys.platform.startswith("linux"):
        # Age alone cannot clear a live Git process's lock or index.
        for opened in (lock, lock.with_name("index")):
            with opened.open("rb"):
                with pytest.raises(RuntimeError, match="index.lock"):
                    checkpoint.checkout(workspace_id="conversation-locked")
            assert lock.exists()
    again = checkpoint.checkout(workspace_id="conversation-locked")
    assert not lock.exists()
    assert (again.path / "note.md").read_text() == "accepted elsewhere\n"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux proc descriptor visibility")
def test_unrelated_nondumpable_process_does_not_hold_every_checkout_lock(tmp_path):
    from steward_harness.world.index_lock import retire

    lock = tmp_path / "index.lock"
    lock.touch()
    # Same UID, but Linux disallows inspecting this unrelated process's fds.
    child = subprocess.Popen([
        sys.executable, "-c",
        "import ctypes,sys; assert ctypes.CDLL(None).prctl(4, 0) == 0; "
        "print('ready', flush=True); sys.stdin.read()",
    ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        retire(tmp_path, age=0)
        assert not lock.exists()
    finally:
        child.communicate(timeout=5)


def test_discarding_an_owners_checkout_removes_unaccepted_work_and_keeps_a_clean_copy(tmp_path, caplog):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    turn = checkpoint.checkout(workspace_id="rhythm-over")
    # A clean copy of accepted work costs only time to rebuild: it stays.
    assert checkpoint.discard(workspace_id="rhythm-over") is None
    assert turn.path.exists()
    # Unaccepted work can be explicitly discarded when capture is complete.
    (turn.path / "half-written.md").write_text("partial\n")
    with caplog.at_level("WARNING"):
        left = checkpoint.discard(workspace_id="rhythm-over")
    assert not turn.path.exists()
    # What stopped existing is recorded before it does: returned and logged.
    assert left.changed == ("?? half-written.md",) and left.commits == ()
    assert "1 changed or untracked path (half-written.md)" == left.summary()
    assert "?? half-written.md" in caplog.text
    fresh = checkpoint.checkout(workspace_id="rhythm-over")
    assert fresh.base_sha == _head(world.root) and not (fresh.path / "half-written.md").exists()
    # A local commit no acceptance took is unaccepted work too.
    (fresh.path / "note.md").write_text("committed by the dead run\n")
    subprocess.run(["git", "add", "note.md"], cwd=fresh.path, check=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@x", "commit", "-qm", "local digest"],
                   cwd=fresh.path, check=True)
    left = checkpoint.discard(workspace_id="rhythm-over")
    assert len(left.commits) == 1 and left.commits[0].endswith(" local digest")
    assert "1 unaccepted commit" in left.summary() and "local digest" in left.summary()
    assert checkpoint.discard(workspace_id="rhythm-over") is None  # Nothing left to remove.


def test_discard_keeps_checkout_while_native_capture_is_pending(tmp_path):
    from steward_harness.runtime.native_evidence import run_evidence

    checkpoint = _checkpoint(_git_world(tmp_path / "world"), tmp_path)
    path = checkpoint.checkout(workspace_id="owner").path
    run_evidence(checkpoint.broker, "begin", path, home=tmp_path)
    with pytest.raises(WorldUpdatePending, match="native evidence preservation is pending"):
        checkpoint.discard(workspace_id="owner")
    assert path.is_dir()

@pytest.mark.parametrize("failure", ["wrong_repository", "inventory_failed", "symlink"])
def test_discard_preserves_a_checkout_it_cannot_verify_or_inventory(tmp_path, monkeypatch, failure):
    world = _git_world(tmp_path / "world")
    checkpoint = _checkpoint(world, tmp_path)
    path = checkpoint.checkout(workspace_id="owner").path
    if failure == "wrong_repository":
        (path / ".git").unlink()
        _git("init", "-q", cwd=path)
    elif failure == "symlink":
        relocated = path.rename(tmp_path / "relocated")
        path.symlink_to(relocated, target_is_directory=True)
    else:
        original = checkpoint._git

        def fail_status(cwd, *args, **kwargs):
            if args[0] == "status":
                raise RuntimeError("unreadable index")
            return original(cwd, *args, **kwargs)

        monkeypatch.setattr(checkpoint, "_git", fail_status)
    (path / "unfinished").write_text("keep")
    with pytest.raises(RuntimeError):
        checkpoint.discard(workspace_id="owner")
    assert (path / "unfinished").read_text() == "keep"
