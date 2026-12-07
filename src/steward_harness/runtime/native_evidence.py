"""Native records reach Git from the home that owns them, never from a copy.

Executed by the execution broker. A retained owner home holds its provider's
records as ordinary files. After each invocation they are staged into the
writable checkout's index at their world paths, so the turn's commit carries
them, Git deltas them, and every push replicates them. The checkout never has
to materialize `artefacts/` or a `steward-held` path; see `held_paths`.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

_CUSTODY = "steward-native-evidence-pending"
_LEGACY_MARKER = "." + _CUSTODY
_REGISTRATION_LOCK = b"steward: native evidence pending\n"

#: Provider-written records under this world path live in owner homes and are
#: captured into Git; world checkouts leave the path out.
CAPTURED_ROOT = "artefacts/"

# Recovered scratch records stay reachable independently of world acceptance.
_RECOVERED_REFS = "refs/steward/native-evidence/"

#: A repository's `.gitattributes` marks further tracked paths a checkout
#: leaves to Git, like `brand/*.png steward-held`.
HELD_ATTRIBUTE = "steward-held"


def held_paths(run: Callable[..., str]) -> list[str]:
    """Tracked paths a checkout leaves in Git: provider records and `steward-held` entries.

    `run` executes git in the checkout and returns its stdout. Attributes are
    read from the index, so a checkout not yet written is judged by its own tree.
    """
    listed = [path for path in run('ls-files', '-z').split('\0') if path]
    if not listed:
        return []
    marks = run('check-attr', '--cached', '-z', '--stdin', HELD_ATTRIBUTE,
                input_text=''.join(f'{path}\0' for path in listed)).split('\0')
    held = {path for path, value in zip(marks[::3], marks[2::3]) if value == 'set'}
    return [path for path in listed
            if path.startswith(CAPTURED_ROOT) or path in held or path == _LEGACY_MARKER]

# Stop admitting native writers before generation growth exhausts disk.
# This is admission backpressure, not a quota on an already-running provider.
MIN_FREE_BYTES = 1024 ** 3
MIN_FREE_FRACTION = 0.05
# A fraction alone scales past sense: 5% of a 1.8 TB laptop disk refused
# every turn with 80 GB free. The reserve stops growth, not a nearly full disk.
MAX_RESERVE_BYTES = 10 * 1024 ** 3

_GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def record_mappings(family: str) -> dict[str, str]:
    """Each provider home directory that holds records, and its world path."""
    if family == 'deepseek':
        return {'sessions': 'artefacts/deepseek/sessions'}
    if family == 'codex':
        return {'sessions': 'artefacts/codex/sessions',
                'archived_sessions': 'artefacts/codex/archived_sessions'}
    return {'projects': f'artefacts/{family}/projects'}


def storage_reserve(total: int) -> int:
    """Free bytes a disk of `total` keeps back from new native work."""
    return min(MAX_RESERVE_BYTES, max(MIN_FREE_BYTES, int(total * MIN_FREE_FRACTION)))


def check_headroom(paths: list[Path], required: int = 0) -> None:
    for path in paths:
        usage = shutil.disk_usage(path)
        if usage.free - required < storage_reserve(usage.total):
            raise RuntimeError('native evidence storage reserve reached; retain evidence and stop new native work')


log = logging.getLogger(__name__)

#: A record past this stays in its home, uncaptured. Hosted Git refuses blobs
#: of 100 MB; on 2026-11-16 one 186 MB transcript, captured into a task
#: branch, kept every task decision from publishing for ten days.
MAX_RECORD_BYTES = 90 * 1024 * 1024


def _run_git(workspace: Path, *args: str, input_text: str | None = None,
             env: dict[str, str] | None = None, durable: bool = False) -> subprocess.CompletedProcess[str]:
    config = ['-c', 'core.hooksPath=/dev/null']
    if durable:
        config += ['-c', 'core.fsync=all']
    return subprocess.run(
        ['git', *config, *args], cwd=workspace, input=input_text, capture_output=True, text=True,
        timeout=240, check=False, env={**os.environ, **_GIT_ENV, **(env or {})},
    )


def _git(workspace: Path, *args: str, input_text: str | None = None,
         env: dict[str, str] | None = None, durable: bool = False) -> str:
    result = _run_git(workspace, *args, input_text=input_text, env=env, durable=durable)
    if result.returncode:
        raise RuntimeError(f'native record capture: git {args[0]} failed: {result.stderr.strip()[-500:]}')
    return result.stdout


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _save_custody(marker: Path, sources: list) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=marker.parent, prefix=f".{_CUSTODY}-",
                                     delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(sources, stream)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(marker)
            _sync_directory(marker.parent)
        finally:
            temporary.unlink(missing_ok=True)


def _lock_registration(git_dir: Path) -> None:
    # Git's worktree lock protects the index and registration even when the
    # path disappears. Keep any lock the operator already owns.
    if not (git_dir / "commondir").is_file():
        return
    try:
        stream = (git_dir / "locked").open("xb")
    except FileExistsError:
        return
    with stream:
        stream.write(_REGISTRATION_LOCK)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(git_dir)


def _unlock_registration(git_dir: Path) -> None:
    lock = git_dir / "locked"
    try:
        with lock.open("rb") as stream:
            ours = stream.read(len(_REGISTRATION_LOCK) + 1) == _REGISTRATION_LOCK
    except FileNotFoundError:
        return
    if ours:
        lock.unlink()
        _sync_directory(git_dir)


def _write_legacy(legacy: Path) -> None:
    # The previous build probes existence when reclaiming, and opens the
    # marker for writing before a provider can start. An outstanding Stage A
    # hold also refuses that old writer, which could otherwise unlink it
    # after a throttled capture. Stage A refreshes the witness read-only.
    descriptor = os.open(legacy, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o400)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("invalid legacy native evidence marker")
        if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) != 0o400:
            os.fchmod(stream.fileno(), 0o400)
        os.fsync(stream.fileno())
    _sync_directory(legacy.parent)


def _hold(workspace: Path, marker: Path, sources: list) -> None:
    _lock_registration(marker.parent)
    legacy = workspace / _LEGACY_MARKER
    _write_legacy(legacy)
    _save_custody(marker, sources)


def _clear(workspace: Path, marker: Path) -> None:
    legacy = workspace / _LEGACY_MARKER
    # The legacy reader may run as soon as this name disappears. All
    # evidence must already be reachable before we get here.
    legacy.unlink(missing_ok=True)
    _sync_directory(workspace)
    if _git(workspace, "ls-files", "--", _LEGACY_MARKER):
        _git(workspace, "update-index", "--skip-worktree", "--", _LEGACY_MARKER, durable=True)
    marker.unlink(missing_ok=True)
    _sync_directory(marker.parent)
    _unlock_registration(marker.parent)


@contextmanager
def _custody(workspace: Path):
    git_dir, top = _git(workspace, "rev-parse", "--absolute-git-dir", "--show-toplevel").splitlines()
    if Path(top) != workspace.resolve():
        raise RuntimeError("native evidence requires the root of a Git checkout")
    marker = Path(git_dir) / _CUSTODY
    # Serialize migration and source updates across broker invocations. Lock
    # the directory so even a read on a full disk need not create a lock file.
    directory = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            descriptor = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            sources = None
        else:
            with os.fdopen(descriptor) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("invalid native evidence custody file")
                sources = json.load(stream)
                if not isinstance(sources, list):
                    raise ValueError("invalid native evidence custody state")
        legacy = workspace / _LEGACY_MARKER
        if not sources and os.path.lexists(legacy):
            # A tracked file on disk is ambiguous: the old writer could
            # have opened it without changing a byte. Only a quiescent
            # inventory can release it. A tracked blob alone is ordinary Git.
            sources = [None]
            _hold(workspace, marker, sources)
        elif sources:
            _lock_registration(marker.parent)
            try:
                legacy_info = legacy.lstat()
            except FileNotFoundError:
                _write_legacy(legacy)
            else:
                if not stat.S_ISREG(legacy_info.st_mode) or stat.S_IMODE(legacy_info.st_mode) != 0o400:
                    _write_legacy(legacy)
        else:
            _unlock_registration(marker.parent)
        yield marker, sources or []
    finally:
        os.close(directory)


#: Touched after each capture into one repository (suffixed with that
#: repository's tag, like the private index); its mtime is when the home's
#: records last reached that repository's index.
CAPTURED_MARKER = '.steward-records-captured'

#: A running session's records reach a repository at most this often.
CAPTURE_INTERVAL = 86400.0


def captured_marker(home: Path, tag: str) -> Path:
    return home / f'{CAPTURED_MARKER}-{tag}'


def due(marker: Path, *, force: bool) -> bool:
    """Whether this home's records should reach Git now.

    A session's records are captured once when it starts (no marker yet), once
    when it ends (`force`, from the caller that knows the session is over) and
    otherwise at most once per `CAPTURE_INTERVAL`.
    """
    return force or not marker.exists() or time.time() - marker.stat().st_mtime >= CAPTURE_INTERVAL


def capture(home: Path, mappings: dict[str, str], workspace: Path, *, force: bool = True,
            recovery_index: Path | None = None) -> int:
    """Stage every record under home/<name> at <relative>/... in `workspace`'s index.

    Each mapping keeps a private Git index in the home, so Git's stat cache
    hashes only what changed since the last capture into this repository.
    Entries are marked skip-worktree: the checkout does not hold these files,
    and a later `git add --all` must not read their absence as deletion. Files
    the provider removed stay in Git; capture only adds and updates. Returns
    -1 when the policy (see `due`) says not now. Scratch recovery writes to
    its own index and leaves the interrupted checkout and its index intact.
    """
    roots = {name: home / name for name in mappings}
    if not any(files for root in roots.values() if root.is_dir() and not root.is_symlink()
               for _, _, files in os.walk(root)):
        return 0  # Nothing written, so nothing to ask Git about.
    git_dir = _git(workspace, 'rev-parse', '--absolute-git-dir').strip()
    common = _git(workspace, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()
    # Blobs live in one repository; an index from another would name missing ones.
    tag = hashlib.sha256(common.encode()).hexdigest()[:16]
    if not due(captured_marker(home, tag), force=force):
        return -1
    entries: list[tuple[str, str, str]] = []
    for name, relative in mappings.items():
        root = home / name
        if root.is_symlink() or not root.is_dir():
            continue
        index = (home / f'.steward-index-{tag}-{name}' if recovery_index is None else
                 recovery_index.with_name('source-index'))
        if recovery_index is not None:
            index.unlink(missing_ok=True)
        # Only this capture writes this index; a lock left by a killed one is stale.
        Path(str(index) + '.lock').unlink(missing_ok=True)
        private = {'GIT_DIR': git_dir, 'GIT_WORK_TREE': str(root), 'GIT_INDEX_FILE': str(index)}
        for attempt in range(2):
            _git(root, 'add', '--all', '--force', '--', '.', env=private,
                 durable=recovery_index is not None)
            # Measure the staged blob even if the provider has since rotated its file.
            try:
                tree = _git(root, 'write-tree', env=private, durable=recovery_index is not None).strip()
                listing = _git(root, 'ls-tree', '-r', '-l', '-z', tree, env=private)
                break
            except RuntimeError:
                if attempt:
                    raise
                # A private index is a cache, not a Git root. An abandoned
                # checkout can leave cached trees/blobs eligible for pruning.
                index.unlink(missing_ok=True)
        for line in listing.split('\0'):
            if not line:
                continue
            meta, path = line.split('\t', 1)
            mode, _kind, blob, object_size = meta.split()
            if mode not in {'100644', '100755'}:
                continue
            size = int(object_size)
            if size > MAX_RECORD_BYTES:
                log.warning('native record %s/%s is %d bytes, over the %d byte retention cap; '
                            'left in the home, not captured', name, path, size, MAX_RECORD_BYTES)
                continue
            entries.append((mode, blob, f'{relative}/{path}'))
    if entries:
        _git(workspace, 'update-index', '--add', '-z', '--index-info', input_text=''.join(
            f'{mode} {blob}\t{target}\0' for mode, blob, target in entries),
            env={'GIT_INDEX_FILE': str(recovery_index)} if recovery_index is not None else None)
    if recovery_index is not None:
        return len(entries)
    if not entries:
        # Looked and found nothing to take (every record over the cap, say):
        # that settles this interval too, or each call would look and log again.
        captured_marker(home, tag).touch()
        return 0
    _git(workspace, 'update-index', '-z', '--skip-worktree', '--stdin',
         input_text=''.join(f'{target}\0' for _, _, target in entries))
    # A checkout from before capture may still hold an older copy. The home is
    # the authority now; left in place, a later release would commit it back.
    root = Path(os.path.realpath(workspace))
    for _, _, target in entries:
        stale = workspace / target
        if Path(os.path.realpath(stale.parent)) == root / Path(target).parent and stale.is_file():
            stale.unlink()
    captured_marker(home, tag).touch()
    return len(entries)


def _recover_scratch(workspace: Path, marker: Path, sources: list) -> None:
    if not sources:
        return
    if None in sources:
        raise RuntimeError("legacy native evidence has no recorded source home")

    # An interrupted rebase/merge can leave an unmerged index. Keep the
    # records through a local ref before clearing custody or removing scratch.
    ref = _RECOVERED_REFS + hashlib.sha256(workspace.name.encode()).hexdigest()
    actor = dict(GIT_AUTHOR_NAME="Steward", GIT_AUTHOR_EMAIL="steward@localhost",
                 GIT_COMMITTER_NAME="Steward", GIT_COMMITTER_EMAIL="steward@localhost")
    tip = None
    with tempfile.TemporaryDirectory(dir=marker.parent, prefix="steward-recovery-") as temporary:
        index = Path(temporary) / "index"
        for home, mappings in sources:
            home = Path(home)
            if not home.is_absolute() or home.is_symlink() or not home.is_dir():
                raise RuntimeError("native evidence source home is unavailable")
            index.unlink(missing_ok=True)
            if not capture(home, mappings, workspace, recovery_index=index):
                continue
            tree = _git(workspace, "write-tree", env={"GIT_INDEX_FILE": str(index)}, durable=True).strip()
            parents = ("-p", tip) if tip else ()
            tip = _git(workspace, "commit-tree", tree, *parents, "-m",
                       f"steward: recover native records from {workspace.name}", env=actor, durable=True).strip()
        if tip is not None:
            _git(workspace, "update-ref", ref, tip, durable=True)
    _clear(workspace, marker)


def leave_to_git(workspace: Path) -> int:
    """Keep committed provider records out of a checkout; Git already holds them.

    Entries become skip-worktree and their clean copies are removed. A record
    with local changes stays, unmarked, so the next commit still takes it.
    Git reports a path beyond a symlink as absent, so nothing outside the
    checkout is ever unlinked.
    """
    listed = [path for path in _git(workspace, 'ls-files', '-z', '--', CAPTURED_ROOT).split('\0') if path]
    if not listed:
        return 0
    _git(workspace, 'update-index', '-z', '--no-skip-worktree', '--stdin',
         input_text=''.join(f'{path}\0' for path in listed))
    # Restat files a merge or checkout just wrote; exit 1 only means "changed".
    subprocess.run(['git', 'update-index', '-q', '--refresh'], cwd=workspace, capture_output=True,
                   timeout=240, check=False, env={**os.environ, **_GIT_ENV})
    changed = set(_git(workspace, 'diff-files', '--name-only', '-z', '--', CAPTURED_ROOT).split('\0'))
    absent = set(_git(workspace, 'ls-files', '--deleted', '-z', '--', CAPTURED_ROOT).split('\0'))
    clean = [path for path in listed if path not in changed]
    for path in clean:
        os.unlink(workspace / path)
    for directory, _, _ in os.walk(workspace / CAPTURED_ROOT, topdown=False):
        try:
            os.rmdir(directory)
        except OSError:
            pass
    released = clean + [path for path in listed if path in absent]
    _git(workspace, 'update-index', '-z', '--skip-worktree', '--stdin',
         input_text=''.join(f'{path}\0' for path in released))
    return len(clean)


def run_evidence(broker, operation, workspace, *, cwd=None, home=None, records=None, force=True):
    """Run capture and custody operations with the same identity as the provider."""
    from steward_harness.runtime.contracts import NativeStorageDeferred, RuntimeExecutionError

    result = broker.run(
        [broker.python_executable, "-I", "-c", _SCRIPT], cwd=cwd or workspace, timeout=300,
        input_text=json.dumps([operation, str(home) if home else None, records or {},
                               str(workspace) if workspace else None, {"force": force}]),
    )
    if result.returncode == 75 and operation == "check":
        raise NativeStorageDeferred(result.stderr.strip()[-500:])
    if result.returncode:
        errors = result.stderr.strip().splitlines()
        detail = errors[-1][-500:] if errors else f"capture process exited {result.returncode}"
        raise RuntimeExecutionError("Native evidence preservation failed; originals retained: "
                                    + detail)
    return result.stdout.strip()


def evidence_pending(broker, workspace: Path) -> bool:
    verdict = run_evidence(broker, "pending", workspace)
    if verdict not in {"clear", "pending"}:
        raise RuntimeError("native evidence custody check gave no verdict")
    return verdict == "pending"


def _main() -> None:
    operation, home, records, workspace, *options = json.load(sys.stdin)
    policy = options[0] if options else {}
    if operation == 'check':
        try:
            check_headroom([Path(home), *map(Path, records.values())])
        except RuntimeError as error:
            print(error, file=sys.stderr)
            sys.exit(75)  # EX_TEMPFAIL: admission deferred, nothing started.
    elif operation in {'pending', 'begin', 'capture', 'recover'}:
        with _custody(Path(workspace)) as (marker, sources):
            source = [home, records]
            if operation == 'pending':
                print("pending" if sources else "clear")
            elif operation == 'begin':
                if None in sources:
                    raise RuntimeError("legacy native evidence requires inspection before writing")
                if source not in sources:
                    _hold(Path(workspace), marker, [*sources, source])
            elif operation == 'recover':
                _recover_scratch(Path(workspace), marker, sources)
            else:
                capture(Path(home), records, Path(workspace), force=policy.get('force', True))
                if source in sources:
                    remaining = [entry for entry in sources if entry != source]
                    if remaining:
                        _save_custody(marker, remaining)
                    else:
                        _clear(Path(workspace), marker)
    elif operation == 'release':
        leave_to_git(Path(workspace))
    else:
        raise ValueError('unknown native evidence operation')


if __name__ == '__main__':
    _main()
else:
    _SCRIPT = Path(__file__).read_text()
