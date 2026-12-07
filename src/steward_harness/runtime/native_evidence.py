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
import signal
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
        errors="surrogateescape", timeout=240, check=False,
        env={**os.environ, **_GIT_ENV, **(env or {})},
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
    lock = git_dir / "locked"
    if not os.path.lexists(lock):
        with tempfile.NamedTemporaryFile(dir=git_dir, prefix=".steward-worktree-lock-") as stream:
            stream.write(_REGISTRATION_LOCK)
            stream.flush()
            os.fsync(stream.fileno())
            try:
                os.link(stream.name, lock)
            except FileExistsError:
                pass
            _sync_directory(git_dir)
    if not stat.S_ISREG(lock.lstat().st_mode):
        raise ValueError("invalid worktree registration lock")


def _unlock_registration(git_dir: Path) -> None:
    lock = git_dir / "locked"
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("invalid worktree registration lock")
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
    if _git(workspace, "ls-files", "--", _LEGACY_MARKER):
        _git(workspace, "update-index", "--skip-worktree", "--", _LEGACY_MARKER, durable=True)
    legacy.unlink(missing_ok=True)
    _sync_directory(workspace)
    marker.unlink(missing_ok=True)
    _sync_directory(marker.parent)
    _unlock_registration(marker.parent)


def _valid_source(source: object) -> bool:
    if source is None:
        return True
    if not isinstance(source, list) or len(source) != 2:
        return False
    home, mappings = source
    return (isinstance(home, str) and Path(home).is_absolute() and isinstance(mappings, dict)
            and all(isinstance(name, str) and name not in {"", ".", ".."} and "/" not in name
                    and isinstance(path, str) and path and not path.startswith(("/", ":"))
                    and all(component not in {"", ".", "..", ".git"} for component in path.split("/"))
                    for name, path in mappings.items()))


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
                if not isinstance(sources, list) or not all(map(_valid_source, sources)):
                    raise ValueError("invalid native evidence custody state")
        legacy = workspace / _LEGACY_MARKER
        try:
            legacy_info = legacy.lstat()
        except FileNotFoundError:
            legacy_info = None
        if not sources and legacy_info is not None:
            # A tracked file on disk is ambiguous: the old writer could
            # have opened it without changing a byte. Only a quiescent
            # inventory can release it. A tracked blob alone is ordinary Git.
            sources = [None]
            _hold(workspace, marker, sources)
        elif sources:
            _lock_registration(marker.parent)
            if (legacy_info is None or not stat.S_ISREG(legacy_info.st_mode)
                    or stat.S_IMODE(legacy_info.st_mode) != 0o400):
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


class IncompleteEvidence(RuntimeError):
    """An inventory could not establish every record."""


def _inventory(root: Path, *, optional: bool = False) -> dict[str, os.stat_result]:
    def unreadable(error: OSError) -> None:
        raise error

    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        if optional:
            return {}
        raise
    if not stat.S_ISDIR(mode):
        raise IncompleteEvidence(f"native record root is not a directory: {root.name}")
    files = {}
    for directory, children, names in os.walk(root, onerror=unreadable):
        for child in children:
            if not stat.S_ISDIR((Path(directory) / child).lstat().st_mode):
                raise IncompleteEvidence(f"native record directory was skipped: {child}")
        for name in names:
            path = Path(directory) / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
                raise IncompleteEvidence(f"native record is not a readable regular file: {name}")
            files[path.relative_to(root).as_posix()] = info
    return files


def _stamp(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify_inventory(root: Path, previous: dict[str, os.stat_result], *, optional: bool = False) -> None:
    current = _inventory(root, optional=optional)
    if {p: _stamp(i) for p, i in previous.items()} != {p: _stamp(i) for p, i in current.items()}:
        raise IncompleteEvidence(f"native records changed during capture: {root.name}")


def _record_blobs(workspace: Path, root: Path, files: dict[str, os.stat_result], *, write: bool) -> dict:
    records = {}
    names = sorted(files)
    flags = ("-w",) if write else ()
    for start in range(0, len(names), 128):
        batch = names[start:start + 128]
        blobs = _git(workspace, "hash-object", "--no-filters", *flags, "--",
                     *(str(root / name) for name in batch), durable=write).splitlines()
        for name, blob in zip(batch, blobs, strict=True):
            mode = "100755" if files[name].st_mode & stat.S_IXUSR else "100644"
            records[name] = (mode, blob)
    return records


def _stage_records(workspace: Path, entries: list[tuple[str, str, str]], *,
                   index: Path | None = None, verify_under: tuple[str, ...] = ()) -> None:
    env = {"GIT_INDEX_FILE": str(index)} if index is not None else None
    _git(workspace, "update-index", "--add", "-z", "--index-info",
         input_text="".join(f"{mode} {blob}\t{path}\0" for mode, blob, path in entries),
         env=env, durable=bool(verify_under))
    if verify_under:
        # update-index can skip an invalid path with a successful exit.
        indexed = set(_git(workspace, "ls-files", "--stage", "-z", "--", *verify_under, env=env).split("\0"))
        if any(f"{mode} {blob} 0\t{path}" not in indexed for mode, blob, path in entries):
            raise IncompleteEvidence("native records did not reach the capture index")


def capture(home: Path, mappings: dict[str, str], workspace: Path, *, force: bool = True,
            recovery_index: Path | None = None, verify: bool = False) -> int:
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
    if verify and (not home.is_absolute() or not stat.S_ISDIR(home.lstat().st_mode)):
        raise IncompleteEvidence("native evidence source home is unavailable")
    inventory = {name: _inventory(root) for name, root in roots.items()} if verify else {}
    if not verify and not any(files for root in roots.values() if root.is_dir() and not root.is_symlink()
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
        if verify:
            for path, info in inventory[name].items():
                if info.st_size > MAX_RECORD_BYTES:
                    raise IncompleteEvidence(f"native record exceeds the retention cap: {path}")
            entries.extend((mode, blob, f"{relative}/{path}") for path, (mode, blob) in
                           _record_blobs(workspace, root, inventory[name], write=True).items())
            continue
        if root.is_symlink() or not root.is_dir():
            continue
        index = home / f'.steward-index-{tag}-{name}'
        # Only this capture writes this index; a lock left by a killed one is stale.
        Path(str(index) + '.lock').unlink(missing_ok=True)
        private = {'GIT_DIR': git_dir, 'GIT_WORK_TREE': str(root), 'GIT_INDEX_FILE': str(index)}
        for attempt in range(2):
            _git(root, 'add', '--all', '--force', '--', '.', env=private)
            # Measure the staged blob even if the provider has since rotated its file.
            try:
                tree = _git(root, 'write-tree', env=private).strip()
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
    for name, previous in inventory.items():
        _verify_inventory(roots[name], previous)
    if entries:
        _stage_records(workspace, entries, index=recovery_index,
                       verify_under=tuple(mappings.values()) if verify else ())
    if recovery_index is not None:
        return len(entries)
    if not entries:
        # Looked and found nothing to take (every record over the cap, say):
        # that settles this interval too, or each call would look and log again.
        captured_marker(home, tag).touch()
        return 0
    _git(workspace, 'update-index', '-z', '--skip-worktree', '--stdin',
         input_text=''.join(f'{target}\0' for _, _, target in entries), durable=verify)
    # A checkout from before capture may still hold an older copy. The home is
    # the authority now; left in place, a later release would commit it back.
    root = Path(os.path.realpath(workspace))
    for _, _, target in entries:
        stale = workspace / target
        if Path(os.path.realpath(stale.parent)) == root / Path(target).parent and stale.is_file():
            stale.unlink()
    captured_marker(home, tag).touch()
    return len(entries)


def _record_paths(sources: list) -> tuple[str, ...]:
    return tuple(sorted({CAPTURED_ROOT.rstrip("/")} |
                        {relative for source in sources if source is not None
                         for relative in source[1].values()}))


def _head(workspace: Path) -> str:
    head = _run_git(workspace, "rev-parse", "--verify", "--quiet", "HEAD")
    if head.returncode == 1:
        return ""
    head.check_returncode()
    return head.stdout.strip()


def _checkout_records(workspace: Path, paths: tuple[str, ...], *, write: bool) -> dict:
    # Scan only topmost roots. A missing root is normal for skip-worktree
    # records. An unreadable or redirected root is an incomplete inventory.
    records = {}
    for relative in paths:
        root = workspace / relative
        if any(parent.is_symlink() for parent in root.parents if parent.is_relative_to(workspace)):
            raise IncompleteEvidence(f"native record path crosses a symlink: {relative}")
        if any(relative.startswith(other + "/") for other in paths):
            continue
        files = _inventory(root, optional=True)
        records.update((f"{relative}/{path}", entry)
                       for path, entry in _record_blobs(workspace, root, files, write=write).items())
        _verify_inventory(root, files, optional=True)
    return records


def _checkout_snapshots(workspace: Path, marker: Path, sources: list, *, write: bool) -> tuple[str, list]:
    if not stat.S_ISREG((marker.parent / "index").lstat().st_mode):
        raise IncompleteEvidence("worktree index is unavailable")
    paths = _record_paths(sources)
    head = _head(workspace)
    committed = {}
    if head:
        for entry in filter(None, _git(workspace, "ls-tree", "-r", "-z", head, "--", *paths).split("\0")):
            meta, path = entry.split("\t", 1)
            mode, _, blob = meta.split()
            committed[path] = (mode, blob)
    stages: list[dict] = [{}, {}, {}, {}]
    for entry in filter(None, _git(workspace, "ls-files", "--stage", "-z", "--", *paths).split("\0")):
        meta, path = entry.split("\t", 1)
        mode, blob, stage = meta.split()
        if (mode, blob) != committed.get(path):
            if mode not in {"100644", "100755"} or not int(blob, 16):
                raise IncompleteEvidence(f"unsupported index entry for native records: {path}")
            stages[int(stage)][path] = (mode, blob)
    disk = _checkout_records(workspace, paths, write=write)
    disk = {path: entry for path, entry in disk.items() if committed.get(path) != entry}
    return head, [*stages, disk]


def _pin_records(workspace: Path, marker: Path, sources: list, *, recover_homes: bool) -> None:
    # Registration names remain stable after a Git-managed move or repair.
    ref = _RECOVERED_REFS + hashlib.sha256(marker.parent.name.encode()).hexdigest()
    previous = _run_git(workspace, "rev-parse", "--quiet", "--verify", ref)
    if previous.returncode != 1:
        previous.check_returncode()
    old_tip = previous.stdout.strip()
    tip = old_tip
    actor = dict(GIT_AUTHOR_NAME="Steward", GIT_AUTHOR_EMAIL="steward@localhost",
                 GIT_COMMITTER_NAME="Steward", GIT_COMMITTER_EMAIL="steward@localhost")
    head, snapshots = _checkout_snapshots(workspace, marker, sources, write=True)
    # HEAD can also hold a scratch-only commit containing native records.
    unique = head and _git(workspace, "rev-list", "-1", head, "--not", "--branches", "--tags",
                           "--remotes", "--", *_record_paths(sources)).strip()
    head_parent = head if unique else ""

    def append(index: Path, message: str) -> None:
        nonlocal tip, head_parent
        tree = _git(workspace, "write-tree", env={"GIT_INDEX_FILE": str(index)}, durable=True).strip()
        parents = dict.fromkeys(parent for parent in (tip, head_parent) if parent)
        tip = _git(workspace, "commit-tree", tree, *(arg for parent in parents for arg in ("-p", parent)),
                   "-m", message, env=actor, durable=True).strip()
        head_parent = ""

    if not (any(snapshots) or head_parent or (recover_homes and sources)):
        return
    with tempfile.TemporaryDirectory(dir=marker.parent, prefix="steward-recovery-") as temporary:
        index = Path(temporary) / "index"
        for snapshot in snapshots:
            if not snapshot:
                continue
            index.unlink(missing_ok=True)
            _stage_records(workspace, [(mode, blob, path) for path, (mode, blob) in snapshot.items()],
                           index=index, verify_under=_record_paths(sources))
            append(index, "steward: retain checkout native records")
        for home, mappings in sources if recover_homes else ():
            index.unlink(missing_ok=True)
            if not capture(Path(home), mappings, workspace, recovery_index=index, verify=True):
                raise IncompleteEvidence("native evidence source is empty")
            append(index, "steward: recover native home records")
        if head_parent:
            if not tip:
                tip = head_parent
            elif head_parent != tip:
                _git(workspace, "read-tree", "--empty", env={"GIT_INDEX_FILE": str(index)})
                append(index, "steward: retain native record history")
        if tip != old_tip:
            _git(workspace, "update-ref", ref, tip, old_tip or "0" * len(tip), durable=True)


def _recover_scratch(workspace: Path, marker: Path, sources: list) -> None:
    if None in sources:
        raise IncompleteEvidence("legacy native evidence has no recorded source home")
    _pin_records(workspace, marker, sources, recover_homes=True)
    if sources:
        _clear(workspace, marker)


def _inspect_hold(workspace: Path, marker: Path, sources: list) -> dict:
    head, snapshots = _checkout_snapshots(workspace, marker, sources, write=False)
    legacy = workspace / _LEGACY_MARKER
    legacy_blob = (_git(workspace, "hash-object", "--no-filters", "--", str(legacy)).strip()
                   if legacy.exists() else None)
    head_marker = _git(workspace, "ls-tree", head, "--", _LEGACY_MARKER) if head else ""
    inventory = {
        "checkout": str(workspace.resolve()),
        "registration": str(marker.parent),
        "head": head,
        "sources": sources,
        "legacy_in_head": bool(head_marker),
        "legacy_blob": legacy_blob,
        "status": _git(workspace, "status", "--porcelain", "--untracked-files=all").splitlines(),
        "records": dict(zip(("index", "merge_base", "ours", "theirs", "checkout"), snapshots, strict=True)),
    }
    inventory["inspection"] = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    return inventory


def _resolve_hold(workspace: Path, marker: Path, sources: list, inspection: str | None) -> None:
    if None not in sources:
        raise IncompleteEvidence("only a hold with an unknown source can be resolved by inspection")
    inventory = _inspect_hold(workspace, marker, sources)
    if inventory["inspection"] != inspection:
        raise IncompleteEvidence("the native custody inventory must be inspected again")
    legacy = workspace / _LEGACY_MARKER
    if legacy.stat().st_size:
        head_marker = _git(workspace, "ls-tree", inventory["head"], "--", _LEGACY_MARKER).split()
        if len(head_marker) < 3 or head_marker[2] != inventory["legacy_blob"]:
            raise IncompleteEvidence("retain the changed legacy marker separately before resolving")
    _pin_records(workspace, marker, sources, recover_homes=False)
    remaining = [source for source in sources if source is not None]
    if remaining:
        _save_custody(marker, remaining)
    else:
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


def run_evidence(broker, operation, workspace, *, cwd=None, home=None, records=None, force=True,
                 inspection=None, timeout=300):
    """Run capture and custody operations with the same identity as the provider."""
    from steward_harness.runtime.contracts import NativeStorageDeferred, RuntimeExecutionError

    result = broker.run(
        [broker.python_executable, "-I", "-c", _SCRIPT], cwd=cwd or workspace, timeout=timeout,
        input_text=json.dumps([operation, str(home) if home else None, records or {},
                               str(workspace) if workspace else None,
                               {"force": force, "inspection": inspection, "budget": timeout - 2}]),
    )
    if result.returncode == 75 and operation == "check":
        raise NativeStorageDeferred(result.stderr.strip()[-500:])
    if result.returncode:
        errors = result.stderr.strip().splitlines()
        detail = errors[-1][-500:] if errors else f"capture process exited {result.returncode}"
        code = f"exit-{result.returncode}"
        if errors:
            try:
                failure = json.loads(errors[-1])
                code, detail = failure["code"], failure["detail"][-500:]
            except (ValueError, TypeError, KeyError):
                pass
        error = RuntimeExecutionError("Native evidence preservation failed; originals retained: " + detail)
        error.code = code
        raise error
    return result.stdout.strip()


def evidence_pending(broker, workspace: Path, *, timeout=300) -> bool:
    verdict = run_evidence(broker, "pending", workspace, timeout=timeout)
    if verdict not in {"clear", "pending"}:
        raise RuntimeError("native evidence custody check gave no verdict")
    return verdict == "pending"


def _deadline(_signal, _frame):
    raise TimeoutError("native evidence operation exceeded its deadline")


def _main() -> None:
    operation, home, records, workspace, *options = json.load(sys.stdin)
    policy = options[0] if options else {}
    if policy.get("budget", 0) > 0:
        signal.signal(signal.SIGALRM, _deadline)
        signal.setitimer(signal.ITIMER_REAL, policy["budget"])
    if operation == 'check':
        try:
            check_headroom([Path(home), *map(Path, records.values())])
        except RuntimeError as error:
            print(error, file=sys.stderr)
            sys.exit(75)  # EX_TEMPFAIL: admission deferred, nothing started.
    elif operation in {'pending', 'begin', 'capture', 'recover', 'inspect', 'resolve'}:
        checkout = Path(workspace)
        with _custody(checkout) as (marker, sources):
            source = [home, records]
            if operation == 'pending':
                print("pending" if sources else "clear")
            elif operation == 'inspect':
                print(json.dumps(_inspect_hold(checkout, marker, sources), indent=2))
            elif operation == 'resolve':
                _resolve_hold(checkout, marker, sources, policy.get("inspection"))
            elif operation == 'begin':
                if not _valid_source(source):
                    raise ValueError("invalid native evidence source")
                if None in sources:
                    raise RuntimeError("legacy native evidence requires inspection before writing")
                if source not in sources:
                    _hold(Path(workspace), marker, [*sources, source])
            elif operation == 'recover':
                _recover_scratch(Path(workspace), marker, sources)
            else:
                if None in sources:
                    raise IncompleteEvidence("legacy native evidence requires inspection before capturing")
                held = source in sources
                scratch = held and checkout.name.startswith("integration-")
                if scratch:
                    # The capture can replace a record already on disk or in
                    # the index. Keep that version before staging the home.
                    _pin_records(checkout, marker, sources, recover_homes=False)
                captured = capture(Path(home), records, checkout, force=policy.get('force', True), verify=held)
                if held and captured >= 0:
                    if scratch:
                        # The preceding build can remove clear scratch at
                        # startup, even before its staged records are accepted.
                        _pin_records(checkout, marker, sources, recover_homes=False)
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
    try:
        _main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        code = type(error).__name__
        if isinstance(error, OSError) and error.errno is not None:
            code = f"errno-{error.errno}"
        if isinstance(error, subprocess.CalledProcessError):
            code = f"exit-{error.returncode}"
        print(json.dumps({"code": code, "detail": str(error)}), file=sys.stderr)
        sys.exit(1)
else:
    _SCRIPT = Path(__file__).read_text()
