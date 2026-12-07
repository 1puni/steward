"""Native records reach Git from the home that owns them, never from a copy.

Executed by the execution broker. A retained owner home holds its provider's
records as ordinary files. After each invocation they are staged into the
writable checkout's index at their world paths, so the turn's commit carries
them, Git deltas them, and every push replicates them. The checkout never has
to materialize `artefacts/` or a `steward-held` path; see `held_paths`.
"""
from __future__ import annotations

from collections.abc import Callable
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

# Stop admitting native writers before generation growth exhausts disk.
# This is admission backpressure, not a quota on an already-running provider.
EVIDENCE_PENDING = ".steward-native-evidence-pending"

#: Provider-written records under this world path live in owner homes and are
#: captured into Git; world checkouts leave the path out.
CAPTURED_ROOT = "artefacts/"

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
    return [path for path in listed if path.startswith(CAPTURED_ROOT) or path in held]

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


def _git(workspace: Path, *args: str, input_text: str | None = None,
         env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ['git', *args], cwd=workspace, input=input_text, capture_output=True, text=True,
        timeout=240, check=False, env={**os.environ, **_GIT_ENV, **(env or {})},
    )
    if result.returncode:
        raise RuntimeError(f'native record capture: git {args[0]} failed: {result.stderr.strip()[-500:]}')
    return result.stdout


def _exclude_pending_marker(workspace: Path) -> None:
    scope = workspace
    entry = EVIDENCE_PENDING.encode()
    try:
        inside, location = _git(workspace, 'rev-parse', '--is-inside-work-tree',
                                '--path-format=absolute', '--git-path', 'info/exclude').split('\n', 1)
        if inside != 'true':
            raise RuntimeError('not inside a Git working tree')
        scope = exclude = Path(location.removesuffix('\n'))
        try:
            descriptor = os.open(exclude, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            contents, mode = b'', 0o644
        else:
            with os.fdopen(descriptor, 'rb') as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode):
                    raise OSError('Git exclude is not a regular file')
                contents = stream.read()
            if entry in contents.splitlines():
                return
            if not mode & 0o222 or not os.access(exclude, os.W_OK):
                raise PermissionError('Git exclude is read-only')
        exclude.parent.mkdir(exist_ok=True)
        # Concurrent registrations of this single rule produce the same bytes.
        stream = tempfile.NamedTemporaryFile(dir=exclude.parent, delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                os.fchmod(stream.fileno(), stat.S_IMODE(mode))
                stream.write(contents)
                if contents and not contents.endswith(b'\n'):
                    stream.write(b'\n')
                stream.write(entry + b'\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, exclude)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps([str(scope), str(error)]))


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


def capture(home: Path, mappings: dict[str, str], workspace: Path, *, force: bool = True) -> int:
    """Stage every record under home/<name> at <relative>/... in `workspace`'s index.

    Each mapping keeps a private Git index in the home, so Git's stat cache
    hashes only what changed since the last capture into this repository.
    Entries are marked skip-worktree: the checkout does not hold these files,
    and a later `git add --all` must not read their absence as deletion. Files
    the provider removed stay in Git; capture only adds and updates. Returns
    -1 when the policy (see `due`) says not now.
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
    if not entries:
        # Looked and found nothing to take (every record over the cap, say):
        # that settles this interval too, or each call would look and log again.
        captured_marker(home, tag).touch()
        return 0
    _git(workspace, 'update-index', '--add', '-z', '--index-info', input_text=''.join(
        f'{mode} {blob}\t{target}\0' for mode, blob, target in entries))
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


if __name__ == '__main__':
    operation, home, records, workspace, *rest = json.load(sys.stdin)
    policy = rest[0] if rest else {}
    if operation == 'check':
        try:
            check_headroom([Path(home), *map(Path, records.values())])
        except RuntimeError as error:
            print(error, file=sys.stderr)
            sys.exit(75)  # EX_TEMPFAIL: admission deferred, nothing started.
        if workspace:
            _exclude_pending_marker(Path(workspace))
            marker = Path(workspace) / EVIDENCE_PENDING
            descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
            os.fsync(descriptor)
            os.close(descriptor)
    elif operation == 'capture':
        # The marker fences the checkout until its records are in the index.
        if workspace:
            capture(Path(home), records, Path(workspace), force=policy.get('force', True))
            (Path(workspace) / EVIDENCE_PENDING).unlink(missing_ok=True)
    elif operation == 'release':
        leave_to_git(Path(workspace))
    else:
        raise ValueError('unknown native evidence operation')
