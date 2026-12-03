"""Reclaim materialized checkouts only after their owners have accepted the work."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from steward_harness.git import ISOLATED_GIT_ENV, git_operation_paths, agent_git, hardened_git_argv, run_contained
from steward_harness.kernel import repository_lease
from steward_harness.state import ConversationId, TaskId
from steward_harness.task_lock import task_lock
from steward_harness.lease import Busy
from steward_harness.runtime.native_evidence import EVIDENCE_PENDING, storage_reserve

log = logging.getLogger(__name__)


def _head_if_clean(broker, repository: Path, path: Path) -> str:
    """Validate custody: no local changes, untracked files or interrupted Git operations.

    Ignored files do not block. The repository declares them regenerable, and
    without this rule every venv or dependency cache retains its checkout forever.
    """
    def git(*args, cwd=path):
        return agent_git(broker, *args, cwd=cwd, timeout=60)

    if broker.path_exists(path / EVIDENCE_PENDING):
        raise ValueError("native evidence preservation is pending")
    if broker.is_symlink(path):
        raise ValueError("symlink checkout")
    if Path(git("rev-parse", "--show-toplevel")) != path:
        raise ValueError("unexpected checkout root")
    common_args = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if git(*common_args) != git(*common_args, cwd=repository):
        raise ValueError("checkout belongs to another repository")
    # Status and worktree remove both trust these index flags. Native records
    # deliberately absent from disk are safe. A provider can have written back
    # a skipped path during an interrupted turn, including a dangling symlink.
    listing = broker.run(hardened_git_argv("ls-files", "-v", "-z"), cwd=path,
                         timeout=60, text=False)
    listing.check_returncode()
    for entry in listing.stdout.split(b"\0"):
        if entry[:1].islower():
            raise ValueError("index marks a path assume-unchanged")
        if entry.startswith(b"S "):
            skipped = path / os.fsdecode(entry[2:])
            if broker.path_exists(skipped) or broker.is_symlink(skipped):
                raise ValueError("skip-worktree path is present on disk")
    if git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise ValueError("dirty or untracked files")
    for marker, marker_path in git_operation_paths(git).items():
        if broker.path_exists(marker_path):
            raise ValueError(f"unfinished Git operation: {marker}")
    return git("rev-parse", "HEAD")


def _remove(broker, repository: Path, path: Path) -> None:
    # No force and no filesystem fallback: Git gets the final refusal. It
    # deletes ignored files and refuses modified or untracked ones.
    agent_git(broker, "worktree", "remove", str(path), cwd=repository, timeout=60)
    agent_git(broker, "worktree", "prune", cwd=repository, timeout=60)
    log.info("pruned accepted workspace %s", path)


def prune_tasks(runner) -> None:
    """Use accepted task status, then recheck under repository and task locks."""
    for task in runner.state.tasks.all():
        if task.status.value not in {"done", "cancelled"}:
            continue
        task_id = task.task_id
        repository = runner.repositories.get(task.repository)
        path = runner.worktrees_root / str(task_id)
        if repository is None or not runner.broker.path_exists(path):
            continue
        lock = task_lock(runner.state.tasks.locks_root, task_id)
        try:
            lock.acquire()
        except Busy:
            continue
        try:
            with repository_lease(runner.state, task.repository), runner.state.tasks.lease:
                current = runner.state.tasks.get(task_id)
                # This retention operation owns the lock; it is not cognition.
                if replace(current, running=False).status.value not in {"done", "cancelled"}:
                    continue
                head = _head_if_clean(runner.broker, Path(repository.path), path)
                # A task cancelled before its first slice retained no work, so
                # task Git never holds the base its checkout was made at. A
                # clean checkout of a published commit holds nothing of its own.
                transport = runner.transports.get(task.repository)
                if not (runner.state.tasks.contains(head, current.revision)
                        or (transport is not None and transport.published_contains(head))):
                    raise ValueError("HEAD is not retained in accepted task Git")
                _remove(runner.broker, Path(repository.path), path)
        except Busy:
            continue
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            log.warning("retained task workspace %s: %s", path, error)
        finally:
            lock.release()


def _crowded(checkpoint) -> bool:
    """Is the disk short of one more checkout of this world, beyond the storage reserve?"""
    sizes = agent_git(checkpoint.broker, "ls-tree", "-r", "--format=%(objectsize)", "HEAD",
                      cwd=checkpoint.world.root, timeout=60)
    usage = shutil.disk_usage(checkpoint.worktrees_root)
    return usage.free - sum(map(int, sizes.split())) < storage_reserve(usage.total)


def _accepted_world_checkout(checkpoint, path: Path, connection=None) -> None:
    _head_if_clean(checkpoint.broker, checkpoint.world.root, path)
    # A completed receipt also accepts a candidate rebased past a concurrent writer.
    if checkpoint.unaccepted(path, checkpoint.world.input_cursor(), connection=connection):
        raise ValueError("HEAD is not in the accepted world")


def prune_world_sessions(checkpoint, idle_seconds: int) -> None:
    """Serialize retirement with checkout acquisition and world acceptance.

    A clean checkout the world has accepted is a copy of what Git holds, kept
    so its owner resumes quickly. It goes once idle for `idle_seconds`. While
    the disk lacks room for the next checkout, the longest idle go first
    whatever their age: the copies an instance keeps warm are the ones that fit.
    """
    state = checkpoint.state
    cutoff = datetime.now(UTC) - timedelta(seconds=idle_seconds)
    with state.connect() as connection:
        owners = [row[0] for row in connection.execute(
            "SELECT conversation_id FROM turns WHERE execution_turn_id IS NULL "
            "GROUP BY conversation_id ORDER BY MAX(completed_at), conversation_id")]
    for owner in owners:
        path = checkpoint.workspace(ConversationId(owner).workspace)
        retiring = path.with_name(f"retiring-{path.name}")
        try:
            # Finish a move whose controller stopped before removal. Check custody
            # again, including any work written to the moved tree since the crash.
            if checkpoint.broker.path_exists(retiring):
                _accepted_world_checkout(checkpoint, retiring)
                agent_git(checkpoint.broker, "worktree", "remove", str(retiring),
                          cwd=checkpoint.world.root, timeout=600)
            if not checkpoint.broker.path_exists(path):
                continue
            # A running turn predates the snapshot, or it must still acquire
            # the world lease in checkout() before its provider can use a path.
            with checkpoint.lease, state.connect() as connection:
                latest = connection.execute(
                    "SELECT completed_at FROM turns WHERE conversation_id=? AND execution_turn_id IS NULL "
                    "ORDER BY completed_at DESC NULLS FIRST LIMIT 1", (owner,),
                ).fetchone()
                if latest is None or latest["completed_at"] is None:
                    continue
                if datetime.fromisoformat(latest["completed_at"]) >= cutoff and not _crowded(checkpoint):
                    continue
                pending = connection.execute(
                    "SELECT 1 FROM turns WHERE conversation_id=? AND state != 'completed' "
                    "AND episode_input IS NOT NULL LIMIT 1", (owner,),
                ).fetchone()
                receipt = state.path.with_suffix(".world-completions") / (
                    hashlib.sha256(owner.encode()).hexdigest() + ".json"
                )
                if pending or receipt.exists():
                    log.warning("retained world workspace %s: pending world turn or completion", path)
                    continue
                _accepted_world_checkout(checkpoint, path, connection)
                agent_git(checkpoint.broker, "worktree", "move", str(path), str(retiring),
                          cwd=checkpoint.world.root, timeout=60)
            # The owner can already check out afresh. Finish deletion before
            # sampling free space for the next owner's eviction decision.
            agent_git(checkpoint.broker, "worktree", "remove", str(retiring),
                      cwd=checkpoint.world.root, timeout=600)
            log.info("pruned accepted workspace %s", path)
        except Busy:
            continue
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            log.warning("retained world workspace %s: %s", path, error)


# Runs as the execution identity, which owns the homes and the repositories.
_VERIFY_HOME = r'''
import json, os, pathlib, subprocess, sys, time
home, repository, commit, mappings, quiet_seconds = json.load(sys.stdin)
home = pathlib.Path(home)
env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
def git(*args, text=None):
    return subprocess.run(['git', *args], cwd=repository, input=text, capture_output=True,
                          text=True, env=env, timeout=240, check=True).stdout
newest = 0
for directory, _, names in os.walk(home):
    for name in names:
        newest = max(newest, os.lstat(os.path.join(directory, name)).st_mtime)
if newest > time.time() - quiet_seconds:
    print(json.dumps({'retire': False, 'reason': 'changed within the quiet period'}))
    sys.exit()
records = []
for name, relative in mappings.items():
    root = home / name
    if root.is_symlink():
        # A home from before capture wrote into a checkout. A missing target
        # was a clean checkout removed after commit; an existing one is checked.
        root = pathlib.Path(os.readlink(root))
    if not root.is_dir():
        continue
    for directory, _, names in os.walk(root):
        for file in names:
            path = pathlib.Path(directory) / file
            if path.is_file() and not path.is_symlink():
                records.append((relative + '/' + path.relative_to(root).as_posix(), str(path)))
if records:
    blobs = git('hash-object', '--no-filters', '--stdin-paths',
                text=''.join(path + '\n' for _, path in records)).split()
    tree = {}
    for line in git('ls-tree', '-r', '-z', commit, '--', *mappings.values()).split('\0'):
        if line:
            meta, path = line.split('\t', 1)
            tree[path] = meta.split()[2]
    missing = [path for (path, _), blob in zip(records, blobs) if tree.get(path) != blob]
    if missing:
        print(json.dumps({'retire': False, 'reason': f'{len(missing)} records not in {commit[:12]}, e.g. {missing[0]}'}))
        sys.exit()
print(json.dumps({'retire': True, 'records': len(records)}))
'''


def _home_key(provider: str, generation: int) -> str:
    return hashlib.sha256(json.dumps([provider, generation]).encode()).hexdigest()[:16]


def retire_native_homes(state, broker, native_homes, world_root, repositories,
                        *, quiet_seconds: int = 3600) -> None:
    """Remove provider homes whose records Git already holds and no run needs.

    A home is superseded when its owner's lineage moved to another generation
    or provider, or its task finished. Its records must match the accepted
    world head (or the task's tip) byte for byte, nothing in it may have
    changed for an hour, and its owner may have no running turn. Its private
    provider state (databases, caches) goes with it. Unknown owners stay.
    """
    homes = {family: Path(path) for family, path in native_homes.items()}
    with state.connect() as connection:
        lineages = {row[0]: (row[1], row[2]) for row in connection.execute(
            "SELECT conversation_id, provider, generation FROM conversations")}
        running = {row[0] for row in connection.execute(
            "SELECT DISTINCT conversation_id FROM turns WHERE state='running'")}
    owners = {hashlib.sha256(owner.encode()).hexdigest()[:32]: owner for owner in lineages}
    tasks = {str(task.session_id): task for task in state.tasks.all()}
    world_head = agent_git(broker, "rev-parse", "HEAD", cwd=world_root, timeout=60) if world_root else None
    for family, root in homes.items():
        if not broker.path_exists(root):
            continue
        for home in broker.child_directories(root):
            name = home.name
            if name.startswith(".steward-owner-"):
                prefix, _, key = name[len(".steward-owner-"):].partition("-")
                owner = owners.get(prefix)
                if owner is None or owner in running:
                    continue
                provider, generation = lineages[owner]
                current = {_home_key(p, generation + (p != provider)) for p in homes}
                task = tasks.get(owner)
                if task is not None:
                    finished = task.status.value in {"done", "cancelled"}
                    if task.status.value in {"running", "queued"} or task.tip is None:
                        continue
                    repository = repositories.get(task.repository)
                    target = (Path(repository), task.tip) if repository else None
                else:
                    finished = False
                    target = (Path(world_root), world_head) if world_head else None
                if (key in current and not finished) or target is None:
                    continue
            elif name.startswith(".steward-launch-"):
                if not world_head:
                    continue
                target = (Path(world_root), world_head)
            else:
                continue
            _retire(broker, family, home, target, quiet_seconds)


def _retire(broker, family, home: Path, target, quiet_seconds: int) -> None:
    from steward_harness.runtime.native_evidence import record_mappings

    repository, commit = target
    checked = broker.run([broker.python_executable, "-I", "-c", _VERIFY_HOME], cwd="/", timeout=600,
                         input_text=json.dumps([str(home), str(repository), commit,
                                                record_mappings(family), quiet_seconds]))
    if checked.returncode:
        log.warning("native home %s kept: verification failed: %s", home, checked.stderr.strip()[-300:])
        return
    verdict = json.loads(checked.stdout)
    if not verdict["retire"]:
        log.debug("native home %s kept: %s", home, verdict["reason"])
        return
    removed = broker.run([broker.python_executable, "-I", "-c",
                          "import shutil,sys; shutil.rmtree(sys.argv[1])", str(home)],
                         cwd="/", timeout=600)
    if removed.returncode:
        log.warning("native home %s could not be removed: %s", home, removed.stderr.strip()[-300:])
    else:
        log.info("retired native home %s: %d records held at %s", home, verdict["records"], commit[:12])


# The only Git maintenance the steward runs: harness and execution Git have
# auto-maintenance off, because it detaches and the invocation's unit kills it.
# Here it runs in the foreground with its own deadline. Git's thresholds are
# restored explicitly, since `-c` overrides the environment that turned them off.
GIT_MAINTENANCE_SECONDS = 1800
_GC = ("-c", "gc.auto=6700", "-c", "gc.autoPackLimit=50", "-c", "gc.autoDetach=false",
       "gc", "--auto", "--quiet")
# A world's objects are per-turn session records and media of hundreds of
# kilobytes each, and every checkpoint of an append-only record stores a whole
# new loose copy of it. gc.auto counts objects, so gigabytes of loose copies
# accumulate before it acts. Packing a world's loose objects every pass keeps
# that volume to one hour's ingest: in a pack each copy becomes a delta against
# the last. The pack is incremental, so its cost is that hour's objects, not
# the whole store. Only this runs under the world lease, which turns give up
# on after seconds; `gc --auto`, which may consolidate the whole store, runs
# outside it as for any repository, and expires unreachable loose objects.
_PACK_LOOSE = ("repack", "-d", "-l", "-q")
# A lock older than two deadlines outlived the run that took it, and Git never
# expires gc.pid.lock on its own: while it stands, no gc runs at all.
_STALE_LOCK_MINUTES = 2 * GIT_MAINTENANCE_SECONDS // 60


def _clear_stale_gc_lock(broker, root) -> str:
    git_dir = agent_git(broker, "rev-parse", "--absolute-git-dir", cwd=root, timeout=60)
    # Agent-owned: removed as the execution identity, never as root.
    removed = broker.run(
        ["find", git_dir, "-maxdepth", "1", "-name", "gc.pid.lock",
         "-mmin", f"+{_STALE_LOCK_MINUTES}", "-print", "-delete"],
        cwd=root, timeout=60,
    ).stdout.strip()
    if removed:
        log.warning("removed stale Git maintenance lock %s", removed)
    return git_dir


# Matches task_store.ABANDONED_PACK_SECONDS: nothing has written to a partial
# pack for this long, so the process that wrote it is gone.
_ABANDONED_PACK_MINUTES = 60


def _remove_abandoned_packs(broker, root, git_dir: str) -> None:
    """Remove the partial packs a killed repack, gc or fetch left behind.

    Git keeps them for two weeks, and each can be as large as the pack it was
    writing. Agent-owned: removed as the execution identity.
    """
    removed = broker.run(
        ["find", f"{git_dir}/objects/pack", "-maxdepth", "1", "-type", "f",
         "(", "-name", "tmp_pack_*", "-o", "-name", ".tmp-*pack*", ")",
         "-mmin", f"+{_ABANDONED_PACK_MINUTES}", "-print", "-delete"],
        cwd=root, timeout=60,
    ).stdout.split()
    for path in removed:
        log.warning("removed abandoned partial pack %s", path)


def _pack_loose_world(broker, root, lease) -> None:
    counts = dict(line.split(": ", 1) for line in agent_git(
        broker, "count-objects", "-v", cwd=root, timeout=60).splitlines())
    loose = int(counts["size"]) * 1024
    if not loose:
        return
    # The new pack is written before any loose copy goes, so packing needs
    # room for the loose bytes on top of what new work keeps back.
    usage = shutil.disk_usage(root)
    if usage.free < loose + storage_reserve(usage.total):
        log.warning("left %s's %d MiB of loose objects unpacked: %d MiB free is under "
                    "that plus the %d MiB storage reserve", root, loose // 2**20,
                    usage.free // 2**20, storage_reserve(usage.total) // 2**20)
        return
    try:
        with lease:
            agent_git(broker, *_PACK_LOOSE, cwd=root, timeout=GIT_MAINTENANCE_SECONDS)
    except Busy:
        log.info("packing %s left for the next pass: a world turn holds its lease", root)


def maintain_git(broker, agent_roots, controller_git_dirs, worlds=()) -> None:
    """Pack each repository when Git's own thresholds say so, one at a time.

    A world (`worlds`, each root with its world lease) also packs its loose
    objects every pass, under that lease as the world's Git store rules
    require, when the disk has room for it. While a world turn holds the
    lease, the next pass packs.
    """
    worlds = {Path(root): lease for root, lease in worlds}
    for root in agent_roots:
        if Path(root) in worlds:
            continue
        try:
            _clear_stale_gc_lock(broker, root)
            agent_git(broker, *_GC, cwd=root, timeout=GIT_MAINTENANCE_SECONDS)
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired,
                subprocess.CalledProcessError) as error:
            log.warning("Git maintenance deferred for %s: %s", root, error)
    for root, lease in worlds.items():
        try:
            git_dir = _clear_stale_gc_lock(broker, root)
            _remove_abandoned_packs(broker, root, git_dir)
            _pack_loose_world(broker, root, lease)
            agent_git(broker, *_GC, cwd=root, timeout=GIT_MAINTENANCE_SECONDS)
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired,
                subprocess.CalledProcessError) as error:
            log.warning("Git maintenance deferred for %s: %s", root, error)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | ISOLATED_GIT_ENV
    for git_dir in controller_git_dirs:
        lock = Path(git_dir) / "gc.pid.lock"
        try:
            if lock.exists() and time.time() - lock.stat().st_mtime > _STALE_LOCK_MINUTES * 60:
                lock.unlink()
                log.warning("removed stale Git maintenance lock %s", lock)
            # A timed-out gc must not leave its repack writing behind it.
            argv = hardened_git_argv(f"--git-dir={git_dir}", *_GC)
            done = run_contained(argv, env=env, timeout=GIT_MAINTENANCE_SECONDS)
            if done.returncode:
                raise subprocess.CalledProcessError(done.returncode, argv, done.stdout, done.stderr)
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            log.warning("Git maintenance deferred for %s: %s", git_dir, error)
