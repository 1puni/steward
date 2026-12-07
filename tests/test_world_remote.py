"""A world with a remote takes in other writers' commits and publishes its own."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from steward_harness.attempts import Held
from steward_harness.config.schema import StewardConfig, UntrustedExecutionConfig
from steward_harness.git_reconcile import ResolverTurn
from steward_harness.git_transport import ControllerGitTransport, GitTransportError
from steward_harness.lease import Lease
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.state import StateDatabase
from steward_harness.world.git_world import GitWorld
from steward_harness.world.turn_checkpoint import WorldContentConflict, WorldPathsUncommitted, WorldTurnCheckpoint


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@x", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(root: Path, path: str, text: str) -> str:
    (root / path).write_text(text)
    _git("add", "-A", cwd=root)
    _git("commit", "-q", "-m", f"write {path}", cwd=root)
    return _git("rev-parse", "HEAD", cwd=root)


@pytest.fixture
def setup(tmp_path: Path):
    """A world, its bare remote, and a second clone that writes like the Mac."""
    remote = tmp_path / "remote.git"
    world = tmp_path / "world"
    _git("init", "-q", "-b", "main", "--bare", str(remote), cwd=tmp_path)
    _git("init", "-q", "-b", "main", str(world), cwd=tmp_path)
    _commit(world, "shared.md", "one\ntwo\nthree\n")
    _git("push", "-q", str(remote), "HEAD:refs/heads/main", cwd=world)
    other = tmp_path / "other"
    _git("clone", "-q", str(remote), str(other), cwd=tmp_path)
    return tmp_path, remote, world, other


def _checkpoint(tmp_path: Path, world: Path, remote: Path, resolve=lambda _turn: None):
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    return WorldTurnCheckpoint(
        GitWorld(world, execution_broker=broker),
        Lease(tmp_path / "lock", timeout_seconds=5.0),
        tmp_path / "world-turns",
        execution_broker=broker,
        state=StateDatabase(tmp_path / "state.db"),
        resolve_turn=resolve,
        transport=ControllerGitTransport(
            tmp_path / "state.db", "world", str(remote), "main", allow_local=True),
    )


def _remote_main(remote: Path) -> str:
    return _git("rev-parse", "refs/heads/main", cwd=remote)


def test_an_accepted_turn_is_published(setup) -> None:
    tmp_path, remote, world, _other = setup
    head = _commit(world, "turn.md", "GG wrote this\n")

    assert _checkpoint(tmp_path, world, remote).converge() == head
    assert _remote_main(remote) == head


def test_another_writers_push_fast_forwards_the_world(setup) -> None:
    tmp_path, remote, world, other = setup
    pushed = _commit(other, "voice.md", "Guru wrote this\n")
    _git("push", "-q", "origin", "main", cwd=other)

    assert _checkpoint(tmp_path, world, remote).converge() is None
    assert _git("rev-parse", "HEAD", cwd=world) == pushed
    assert (world / "voice.md").read_text() == "Guru wrote this\n"


def test_concurrent_writers_on_different_files_are_merged_and_published(setup) -> None:
    tmp_path, remote, world, other = setup
    theirs = _commit(other, "voice.md", "Guru\n")
    _git("push", "-q", "origin", "main", cwd=other)
    ours = _commit(world, "turn.md", "GG\n")

    published = _checkpoint(tmp_path, world, remote).converge()

    assert published == _git("rev-parse", "HEAD", cwd=world) == _remote_main(remote)
    parents = _git("log", "-1", "--format=%P", published, cwd=world).split()
    assert set(parents) == {ours, theirs}
    assert not list((tmp_path / "world-turns").glob("integration-*"))


def test_an_unresolved_conflict_leaves_world_and_remote_untouched(setup) -> None:
    tmp_path, remote, world, other = setup
    _commit(other, "shared.md", "one\nMAC\nthree\n")
    _git("push", "-q", "origin", "main", cwd=other)
    theirs = _remote_main(remote)
    ours = _commit(world, "shared.md", "one\nGG\nthree\n")

    with pytest.raises(WorldContentConflict, match="shared.md"):
        _checkpoint(tmp_path, world, remote).converge()

    assert _git("rev-parse", "HEAD", cwd=world) == ours
    assert _remote_main(remote) == theirs
    assert not list((tmp_path / "world-turns").glob("integration-*"))


def test_remote_change_releases_a_held_merge_without_repeating_the_resolver(setup) -> None:
    tmp_path, remote, world, other = setup
    _commit(world, "shared.md", "one\nGG\nthree\n")
    _commit(other, "shared.md", "one\nMAC\nthree\n")
    _git("push", "-q", "origin", "main", cwd=other)
    turns = []
    checkpoint = _checkpoint(tmp_path, world, remote, turns.append)

    with pytest.raises(WorldContentConflict):
        checkpoint.converge()
    with pytest.raises(Held):
        _checkpoint(tmp_path, world, remote, turns.append).converge()
    assert len(turns) == 1

    _commit(other, "shared.md", "one\nGG\nthree\n")
    _git("push", "-q", "origin", "main", cwd=other)
    assert checkpoint.converge() == _remote_main(remote)
    assert len(turns) == 1
    assert checkpoint.state.attempts.held() == []


def test_cleaning_a_dirty_path_releases_held_fast_forward(setup) -> None:
    tmp_path, remote, world, other = setup
    _commit(other, "shared.md", "from remote\n")
    _git("push", "-q", "origin", "main", cwd=other)
    (world / "shared.md").write_text("keep me\n")
    checkpoint = _checkpoint(tmp_path, world, remote)
    with pytest.raises(WorldPathsUncommitted):
        checkpoint.converge()
    with pytest.raises(Held):
        checkpoint.converge()
    assert (world / "shared.md").read_text() == "keep me\n"

    _git("restore", "shared.md", cwd=world)
    assert checkpoint.converge() is None
    assert (world / "shared.md").read_text() == "from remote\n"
    assert checkpoint.state.attempts.held() == []


def test_markerless_unmerged_index_holds_fast_forward_until_resolved(setup) -> None:
    tmp_path, remote, world, other = setup
    incoming = _commit(other, "incoming.md", "from remote\n")
    _git("push", "-q", "origin", "main", cwd=other)
    head = _git("rev-parse", "HEAD", cwd=world)
    blob = _git("rev-parse", "HEAD:shared.md", cwd=world)
    index_info = f"0 {'0' * len(blob)}\tshared.md\n" + "".join(
        f"100644 {blob} {stage}\tshared.md\n" for stage in (1, 2, 3))
    subprocess.run(["git", "update-index", "--index-info"], cwd=world,
                   input=index_info, text=True, check=True)
    assert _git("status", "--porcelain", cwd=world) == "UU shared.md"
    checkpoint = _checkpoint(tmp_path, world, remote)

    with pytest.raises(WorldPathsUncommitted, match="unmerged index entries"):
        checkpoint.converge()
    with pytest.raises(Held) as failure:
        checkpoint.converge()
    assert failure.value.refused
    assert _git("rev-parse", "HEAD", cwd=world) == head
    assert _git("status", "--porcelain", cwd=world) == "UU shared.md"

    _git("add", "shared.md", cwd=world)
    checkpoint.converge()
    assert _git("rev-parse", "HEAD", cwd=world) == incoming
    assert checkpoint.state.attempts.held() == []


@pytest.mark.parametrize(("dirty", "incoming"), [
    ("nested/file", "nested/file"),
    ("nested", "nested/file"),
    ("nested/file", "nested"),
])
def test_cleaning_an_untracked_file_releases_a_diverged_world(setup, dirty, incoming) -> None:
    tmp_path, remote, world, other = setup
    _commit(world, "ours.md", "local work\n")
    (other / incoming).parent.mkdir(exist_ok=True)
    _commit(other, incoming, "remote work\n")
    _git("push", "-q", "origin", "main", cwd=other)
    obstruction = world / dirty
    obstruction.parent.mkdir(exist_ok=True)
    obstruction.write_text("untracked work\n")
    checkpoint = _checkpoint(tmp_path, world, remote)
    with pytest.raises(WorldPathsUncommitted):
        checkpoint.converge()
    with pytest.raises(Held):
        checkpoint.converge()
    assert obstruction.read_text() == "untracked work\n"
    obstruction.unlink()
    assert checkpoint.converge() == _remote_main(remote)
    assert (world / incoming).read_text() == "remote work\n"


def test_cleaning_the_source_of_a_rename_releases_a_held_world(setup) -> None:
    tmp_path, remote, world, other = setup
    _commit(world, "ours.md", "local work\n")
    _git("mv", "shared.md", "renamed.md", cwd=other)
    _git("commit", "-qm", "rename shared", cwd=other)
    _git("push", "-q", "origin", "main", cwd=other)
    (world / "shared.md").write_text("uncommitted work\n")
    checkpoint = _checkpoint(tmp_path, world, remote)
    with pytest.raises(WorldPathsUncommitted):
        checkpoint.converge()
    with pytest.raises(Held):
        checkpoint.converge()
    _git("restore", "shared.md", cwd=world)
    assert checkpoint.converge() == _remote_main(remote)
    assert (world / "renamed.md").is_file()


def test_a_resolved_conflict_is_published(setup) -> None:
    tmp_path, remote, world, other = setup
    _commit(other, "shared.md", "one\nMAC\nthree\n")
    _git("push", "-q", "origin", "main", cwd=other)
    _commit(world, "shared.md", "one\nGG\nthree\n")
    turns: list[ResolverTurn] = []

    def resolve(turn: ResolverTurn) -> None:
        turns.append(turn)
        (turn.worktree / "shared.md").write_text("one\nGG\nMAC\nthree\n")

    published = _checkpoint(tmp_path, world, remote, resolve).converge()

    assert [turn.conflicted_files for turn in turns] == [("shared.md",)]
    assert _remote_main(remote) == published
    assert (world / "shared.md").read_text() == "one\nGG\nMAC\nthree\n"


def test_push_with_no_ref_status_backs_off_instead_of_holding_the_revision(setup, monkeypatch) -> None:
    tmp_path, remote, world, _other = setup
    _commit(world, "turn.md", "GG wrote this\n")
    checkpoint = _checkpoint(tmp_path, world, remote)
    original_run = checkpoint.transport._run_result

    def lose_push(*args, **options):
        if args[0] == "push" and "--porcelain" in args:
            return subprocess.CompletedProcess(args, 128, "", "connection lost")
        return original_run(*args, **options)

    monkeypatch.setattr(checkpoint.transport, "_run_result", lose_push)
    with pytest.raises(GitTransportError, match="no ref status"):
        checkpoint.converge()
    assert checkpoint.state.attempts.last("world:publish").outcome == "unreachable"


def test_nothing_new_on_either_side_publishes_nothing(setup) -> None:
    tmp_path, remote, world, _other = setup
    before = _remote_main(remote)

    assert _checkpoint(tmp_path, world, remote).converge() is None
    assert _remote_main(remote) == before


def test_world_without_remote_does_not_converge(setup) -> None:
    tmp_path, _remote, world, _other = setup
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    checkpoint = WorldTurnCheckpoint(
        GitWorld(world, execution_broker=broker), Lease(tmp_path / "lock"),
        tmp_path / "world-turns", execution_broker=broker,
        state=StateDatabase(tmp_path / "state.db"),
    )

    assert checkpoint.converge() is None


def test_world_remote_config_validates_branch() -> None:
    def world(**fields):
        return StewardConfig.model_validate(dict(identity=dict(name="t", slug="t"), world=dict(
            root="/srv/world", remote_url="git@github.com:o/w.git", **fields)))
    assert world().repositories["world"].default_branch == "main"
    with pytest.raises(ValidationError):
        world(branch="-x")
