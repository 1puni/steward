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
from steward_harness.runtime.native_evidence import evidence_pending, storage_reserve

log = logging.getLogger(__name__)


def _head_if_clean(broker, repository: Path, path: Path) -> str:
    """Validate custody: no local changes, untracked files or interrupted Git operations.

    Ignored files do not block. The repository declares them regenerable, and
    without this rule every venv or dependency cache retains its checkout forever.
    """
    def git(*args, cwd=path):
        return agent_git(broker, *args, cwd=cwd, timeout=60)

    if broker.is_symlink(path):
        raise ValueError("symlink checkout")
    if Path(git("rev-parse", "--show-toplevel")) != path:
        raise ValueError("unexpected checkout root")
    common_args = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if git(*common_args) != git(*common_args, cwd=repository):
        raise ValueError("checkout belongs to another repository")
    if evidence_pending(broker, path):
        raise ValueError("native evidence preservation is pending")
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


def retire_native_homes(state, broker, native_homes, world_roots, repositories,
                        *, quiet_seconds: int = 3600) -> None:
    """Remove provider homes whose records Git already holds and no run needs.

    A home is superseded when its owner's lineage moved to another generation
    or provider, or its task finished. Its records must match the accepted
    world head (or the task's tip) byte for byte, nothing in it may have
    changed for an hour, and its owner may have no running turn. Its private
    provider state (databases, caches) goes with it. Unknown owners stay.

    `world_roots` are the conversation repositories' checkouts (one path, or
    several). A conversation's home is checked against the one its latest
    accepted turn was written in.
    """
    roots = ([str(world_roots)] if isinstance(world_roots, (str, Path))
             else [str(root) for root in world_roots or ()])
    homes = {family: Path(path) for family, path in native_homes.items()}
    with state.connect() as connection:
        lineages = {row[0]: (row[1], row[2]) for row in connection.execute(
            "SELECT conversation_id, provider, generation FROM conversations")}
        running = {row[0] for row in connection.execute(
            "SELECT DISTINCT conversation_id FROM turns WHERE state='running'")}
    owners = {hashlib.sha256(owner.encode()).hexdigest()[:32]: owner for owner in lineages}
    tasks = {str(task.session_id): task for task in state.tasks.all()}
    heads = {root: agent_git(broker, "rev-parse", "HEAD", cwd=root, timeout=60) for root in roots}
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
                    root = state.last_world_root(ConversationId(owner)) if len(roots) > 1 else next(iter(roots), None)
                    target = (Path(root), heads[root]) if root in heads else None
                if (key in current and not finished) or target is None:
                    continue
            elif name.startswith(".steward-launch-"):
                # A launch home names no owner, so only a single world can vouch for it.
                if len(heads) != 1:
                    continue
                root, head = next(iter(heads.items()))
                target = (Path(root), head)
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
# Before Stage A inspects a moved legacy checkout, its registration can be
# the only root holding index records. Maintenance must leave it available.
_GC = ("-c", "gc.auto=6700", "-c", "gc.autoPackLimit=50", "-c", "gc.autoDetach=false",
       "-c", "gc.worktreePruneExpire=never",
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


# uv has no size bound of its own, and test suites regrow the execution
# identity's cache to their dependency closure within a day of a clear. The
# hourly pass bounds it instead.
UV_CACHE_QUIET_SECONDS = 3600
# Passes in a row that found the cache locked before a cap that never runs
# is said as a warning rather than noted.
UV_CACHE_BUSY_WARN_PASSES = 3
_uv_cache_busy: dict[str, int] = {}

# Runs as the execution identity, which owns the cache. Only a directory uv
# marked as its cache (CACHEDIR.TAG with the standard signature) is touched,
# and only inside buckets named like `archive-v0`. The unit is one entry of a
# bucket: an unpacked wheel under archive-v*, and whole per-index trees under
# wheels-v*, sdists-v* or git-v*; uv treats a missing entry as a miss and
# fetches or builds it again. An entry is first renamed to a `.retiring-`
# sibling, so uv sees it whole or not at all, then deleted; a deletion an
# earlier pass did not finish is finished first. Only bytes the cache alone
# holds count: a file a venv, or a cached environment under environments-v*,
# still hardlinks costs the disk whether or not the cache keeps it, so it
# neither counts toward the bound nor makes its entry worth removing. uv
# holds its cache lock shared while any uv command runs, including the child
# of `uv run`; holding it exclusive, as `uv cache clean` does, means no
# running uv loses an entry under it.
_CAP_UV_CACHE = r"""
import fcntl, json, os, re, shutil, sys, time
cache, limit, quiet = json.load(sys.stdin)
verdict = {'held': 0, 'linked': 0, 'removed': 0, 'freed': 0, 'failures': 0,
           'busy': False, 'cache': True}
if not os.path.isdir(cache) or os.path.islink(cache):
    print(json.dumps(verdict))
    sys.exit()
tag = os.path.join(cache, 'CACHEDIR.TAG')
try:
    if os.path.islink(tag):
        raise OSError
    with open(tag, 'rb') as handle:
        marked = handle.read(43) == b'Signature: 8a477f597d28d172789f06886806bc55'
except OSError:
    marked = False
if not marked:
    verdict['cache'] = False
    print(json.dumps(verdict))
    sys.exit()
lock = os.open(os.path.join(cache, '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    verdict['busy'] = True
    print(json.dumps(verdict))
    sys.exit()

def measure(path):
    info = os.lstat(path)
    newest, held, linked = info.st_mtime, 0, 0
    if os.path.isdir(path):
        for root, directories, files in os.walk(path):
            newest = max(newest, os.lstat(root).st_mtime)
            for name in files:
                info = os.lstat(os.path.join(root, name))
                newest = max(newest, info.st_mtime)
                if info.st_nlink == 1:
                    held += info.st_blocks * 512
                else:
                    linked += info.st_blocks * 512
    elif info.st_nlink == 1:
        held = info.st_blocks * 512
    else:
        linked = info.st_blocks * 512
    return newest, held, linked

def delete(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)

entries = []
for bucket in sorted(os.listdir(cache)):
    bucket_path = os.path.join(cache, bucket)
    if (not re.fullmatch(r'[a-z]+(?:-[a-z]+)*-v[0-9]+', bucket)
            or os.path.islink(bucket_path) or not os.path.isdir(bucket_path)):
        continue
    for name in sorted(os.listdir(bucket_path)):
        path = os.path.join(bucket_path, name)
        if name.startswith('.retiring-'):
            try:
                delete(path)
            except OSError:
                verdict['failures'] += 1
            continue
        if name.startswith('.') or os.path.islink(path):
            continue
        newest, held, linked = measure(path)
        verdict['held'] += held
        verdict['linked'] += linked
        entries.append((newest, held, bucket_path, name))
now = time.time()
for newest, held, bucket_path, name in sorted(entries):
    if verdict['held'] <= limit:
        break
    if newest > now - quiet or not held:
        continue
    retiring = os.path.join(bucket_path, '.retiring-' + name)
    try:
        os.rename(os.path.join(bucket_path, name), retiring)
    except OSError:
        verdict['failures'] += 1
        continue
    verdict['removed'] += 1
    verdict['held'] -= held
    try:
        delete(retiring)
    except OSError:
        # Gone from uv's view; the next pass finishes the deletion.
        verdict['failures'] += 1
        continue
    verdict['freed'] += held
print(json.dumps(verdict))
"""


def _mib(size: int) -> str:
    return f"{size / 2**20:.0f} MiB"


def cap_uv_cache(broker, limit_bytes: int, cache_dir: Path | None = None) -> None:
    """Keep the bytes only the uv cache holds under a bound, oldest entries first.

    An entry written within the quiet window stays: it is what the last suite
    just fetched, and what the next one most likely wants. Evicting an entry
    costs one future download or build of it; existing environments keep
    their linked files.
    """
    if cache_dir is None:
        try:
            located = broker.run(["uv", "cache", "dir"], cwd="/", timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            log.info("uv cache left uncapped: %s", error)
            return
        if located.returncode or not located.stdout.strip():
            log.info("uv cache left uncapped: uv reported no cache directory")
            return
        cache_dir = Path(located.stdout.strip().splitlines()[-1])
    checked = broker.run(
        [broker.python_executable, "-I", "-c", _CAP_UV_CACHE], cwd="/", timeout=600,
        input_text=json.dumps([str(cache_dir), limit_bytes, UV_CACHE_QUIET_SECONDS]))
    if checked.returncode:
        raise RuntimeError(f"uv cache cap failed: {checked.stderr.strip()[-300:]}")
    try:
        verdict = json.loads(checked.stdout)
    except ValueError as error:
        raise RuntimeError(f"uv cache cap gave no verdict: {error}") from error
    if not verdict["cache"]:
        log.warning("uv cache %s left alone: it carries no cache directory tag", cache_dir)
        return
    if verdict["busy"]:
        busy = _uv_cache_busy[str(cache_dir)] = _uv_cache_busy.get(str(cache_dir), 0) + 1
        if busy >= UV_CACHE_BUSY_WARN_PASSES:
            log.warning("uv cache %s uncapped for %d passes in a row: a uv command held "
                        "its lock each time", cache_dir, busy)
        else:
            log.info("uv cache %s left for the next pass: a uv command holds it", cache_dir)
        return
    _uv_cache_busy.pop(str(cache_dir), None)
    if verdict["removed"] or verdict["failures"]:
        log.info("capped uv cache %s: removed %d entries, freed %s, %d failed; "
                 "%s held, %s linked from environments, %s bound",
                 cache_dir, verdict["removed"], _mib(verdict["freed"]), verdict["failures"],
                 _mib(verdict["held"]), _mib(verdict["linked"]), _mib(limit_bytes))
    if verdict["held"] > limit_bytes:
        log.warning("uv cache %s stays at %s held over its %s bound: the rest was written "
                    "within the quiet window or could not be removed",
                    cache_dir, _mib(verdict["held"]), _mib(limit_bytes))
