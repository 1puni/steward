"""Git maintenance runs in retention, never detached inside an invocation."""

import os
from collections import namedtuple
import subprocess
import time

import pytest

from steward_harness import retention
from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness.git import hardened_git_argv
from steward_harness.lease import Lease
from steward_harness.retention import maintain_git
from steward_harness.runtime.execution import GIT_AUTO_MAINTENANCE_OFF, UntrustedExecutionBroker


_Usage = namedtuple("_Usage", "total used free")


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def _loose(git_dir, count=600):
    """Enough reachable loose objects that every objects/xx directory Git samples has some."""
    payload = git_dir.parent / f"payload-{git_dir.name}"
    payload.mkdir(exist_ok=True)
    for index in range(count):
        (payload / f"{index}").write_text(f"object {index}\n")
    work = ["git", f"--git-dir={git_dir}", f"--work-tree={payload}",
            "-c", "user.name=t", "-c", "user.email=t@t", "-c", "gc.auto=0"]
    subprocess.run([*work, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*work, "commit", "-q", "-m", "objects"], check=True, capture_output=True)


def _counts(git_dir):
    lines = _git(f"--git-dir={git_dir}", "count-objects", "-v").splitlines()
    return dict(line.split(": ") for line in lines)


@pytest.fixture
def low_threshold(monkeypatch):
    # Git samples objects/17 against gc.auto/256; a low threshold makes a
    # small fixture cross it the way a real backlog does.
    gc = list(retention._GC)
    gc[gc.index("gc.auto=6700")] = "gc.auto=1"
    monkeypatch.setattr(retention, "_GC", tuple(gc))


def test_invocations_and_harness_git_never_auto_maintain():
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    environment = broker._command_environment()
    assert {k: environment[k] for k in GIT_AUTO_MAINTENANCE_OFF} == GIT_AUTO_MAINTENANCE_OFF
    argv = hardened_git_argv("status")
    assert "gc.auto=0" in argv and "maintenance.auto=false" in argv
    assert argv.index("gc.auto=0") < argv.index("status")


def test_retention_packs_agent_and_controller_repositories(tmp_path, low_threshold):
    checkout = tmp_path / "checkout"
    _git("init", "-q", str(checkout))
    store = tmp_path / "store.git"
    _git("init", "-q", "--bare", str(store))
    _loose(checkout / ".git")
    _loose(store)

    maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [checkout], [store])

    for git_dir in (checkout / ".git", store):
        counts = _counts(git_dir)
        assert counts["count"] == "0", counts
        assert int(counts["in-pack"]) >= 600


def test_a_stale_gc_lock_is_cleared_and_a_fresh_one_respected(tmp_path, low_threshold, caplog):
    stale, fresh = tmp_path / "stale.git", tmp_path / "fresh.git"
    for git_dir in (stale, fresh):
        _git("init", "-q", "--bare", str(git_dir))
        _loose(git_dir)
        (git_dir / "gc.pid.lock").write_text("")
    old = time.time() - (retention._STALE_LOCK_MINUTES + 5) * 60
    os.utime(stale / "gc.pid.lock", (old, old))

    maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [], [stale, fresh])

    assert not (stale / "gc.pid.lock").exists()
    assert _counts(stale)["count"] == "0"
    # A recent lock may belong to a gc still running: never taken over.
    assert (fresh / "gc.pid.lock").exists()
    assert _counts(fresh)["count"] != "0"
    assert "Git maintenance deferred" in caplog.text


def test_an_agent_repository_stale_lock_is_cleared_as_the_execution_identity(tmp_path, low_threshold):
    checkout = tmp_path / "checkout"
    _git("init", "-q", str(checkout))
    _loose(checkout / ".git")
    lock = checkout / ".git" / "gc.pid.lock"
    lock.write_text("")
    old = time.time() - (retention._STALE_LOCK_MINUTES + 5) * 60
    os.utime(lock, (old, old))

    maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [checkout], [])

    assert not lock.exists()
    assert _counts(checkout / ".git")["count"] == "0"


def _record_checkpoints(world, versions):
    """An append-only record committed at every checkpoint, the way a world keeps session records."""
    record = world / "record.jsonl"
    commit = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "gc.auto=0", "commit", "-q"]
    for version in range(versions):
        with record.open("a") as handle:
            for line in range(200):
                handle.write(f'{{"turn": {version}, "line": {line}, "text": "{os.urandom(24).hex()}"}}\n')
        _git("add", "record.jsonl", cwd=world)
        _git(*commit, "-m", f"checkpoint {version}", cwd=world)


def test_a_world_packs_its_loose_objects_every_pass_under_its_lease(tmp_path):
    # Far fewer objects than gc.auto would act on: a world's loose volume,
    # not its object count, is what reaches the storage reserve.
    world = tmp_path / "world"
    _git("init", "-q", str(world))
    _loose(world / ".git", count=40)
    lease = Lease(tmp_path / "world-lock")

    maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [world], [], [(world, lease)])

    counts = _counts(world / ".git")
    assert counts["count"] == "0", counts
    assert int(counts["in-pack"]) >= 40
    # The lease is free again for the next world turn.
    with Lease(tmp_path / "world-lock", timeout_seconds=0):
        pass


def test_packing_a_world_reclaims_the_copies_each_checkpoint_left_loose(tmp_path):
    world = tmp_path / "world"
    _git("init", "-q", str(world))
    _record_checkpoints(world, 30)
    loose = _counts(world / ".git")
    assert int(loose["count"]) >= 90 and int(loose["size"]) > 0

    maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [], [],
                 [(world, Lease(tmp_path / "world-lock"))])

    packed = _counts(world / ".git")
    assert packed["count"] == "0", packed
    # Every checkpoint stored the whole record again; packed, each version is
    # a delta against the last, so the store keeps a fraction of the bytes.
    assert int(packed["size-pack"]) * 4 < int(loose["size"]), (loose, packed)
    assert _git("fsck", "--connectivity-only", cwd=world) == ""


def test_a_busy_world_lease_defers_packing_to_the_next_pass(tmp_path, caplog):
    world = tmp_path / "world"
    _git("init", "-q", str(world))
    _loose(world / ".git", count=40)
    lease = Lease(tmp_path / "world-lock", timeout_seconds=0)
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())

    # A world turn holds the lease through its own lease instance.
    with Lease(tmp_path / "world-lock"), caplog.at_level("INFO"):
        maintain_git(broker, [], [], [(world, lease)])

    assert int(_counts(world / ".git")["count"]) >= 40
    assert "left for the next pass" in caplog.text

    maintain_git(broker, [], [], [(world, lease)])

    assert _counts(world / ".git")["count"] == "0"


def test_a_held_world_lease_never_holds_back_gc_auto(tmp_path, low_threshold, caplog):
    # Consolidation can take the whole store's time; turns wait seconds at
    # most for the lease, so gc --auto runs outside it.
    world = tmp_path / "world"
    _git("init", "-q", str(world))
    _loose(world / ".git")
    lease = Lease(tmp_path / "world-lock", timeout_seconds=0)

    with Lease(tmp_path / "world-lock"), caplog.at_level("INFO"):
        maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [], [], [(world, lease)])

    assert "left for the next pass" in caplog.text
    assert _counts(world / ".git")["count"] == "0"


def test_a_world_without_room_for_the_pack_stays_loose(tmp_path, monkeypatch, caplog):
    world = tmp_path / "world"
    _git("init", "-q", str(world))
    _loose(world / ".git", count=40)
    loose = int(_counts(world / ".git")["size"]) * 1024
    total = 100 * 2**30
    reserve = retention.storage_reserve(total)
    # One byte short of the loose bytes plus the reserve.
    monkeypatch.setattr(retention.shutil, "disk_usage", lambda path: _Usage(
        total, total - loose - reserve + 1, loose + reserve - 1))

    maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [], [],
                 [(world, Lease(tmp_path / "world-lock"))])

    assert int(_counts(world / ".git")["count"]) >= 40
    assert "unpacked" in caplog.text and "storage reserve" in caplog.text


def test_abandoned_partial_packs_are_removed_and_fresh_ones_kept(tmp_path, caplog):
    world = tmp_path / "world"
    _git("init", "-q", str(world))
    packs = world / ".git" / "objects" / "pack"
    packs.mkdir(parents=True, exist_ok=True)
    old = time.time() - 2 * 3600
    for name in ("tmp_pack_abandoned", ".tmp-4242-pack-abandoned.pack"):
        (packs / name).write_bytes(b"x" * 1024)
        os.utime(packs / name, (old, old))
    (packs / "tmp_pack_writing").write_bytes(b"x")

    maintain_git(UntrustedExecutionBroker(UntrustedExecutionConfig()), [], [],
                 [(world, Lease(tmp_path / "world-lock"))])

    assert sorted(path.name for path in packs.iterdir()) == ["tmp_pack_writing"]
    assert "removed abandoned partial pack" in caplog.text
