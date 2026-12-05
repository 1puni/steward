"""Native records reach Git from their home through the index; no private copies."""
import os
import shutil
import subprocess
import time

import pytest

from steward_harness.runtime import native_evidence


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def world(tmp_path):
    path = tmp_path / 'world'
    path.mkdir()
    _git(path, 'init', '-q')
    return path


def test_capture_stages_records_at_world_paths_without_materializing_them(tmp_path, world):
    home = tmp_path / 'home'
    (home / 'projects/steward/session').mkdir(parents=True)
    (home / 'projects/steward/session.jsonl').write_bytes(b'tool events\n')
    (home / 'projects/steward/session/child.jsonl').write_bytes(b'child result\n')
    (home / 'projects/link').symlink_to(tmp_path)
    (home / 'state.sqlite').write_bytes(b'not a mapped record')
    count = native_evidence.capture(home, {'projects': 'artefacts/claude/projects'}, world)
    assert count == 2
    assert _git(world, 'ls-files', '-v').splitlines() == [
        'S artefacts/claude/projects/steward/session.jsonl',
        'S artefacts/claude/projects/steward/session/child.jsonl',
    ]
    assert _git(world, 'show', ':artefacts/claude/projects/steward/session/child.jsonl') == 'child result\n'
    assert not (world / 'artefacts').exists()
    # A record the provider later deletes stays in Git; capture only adds.
    (home / 'projects/steward/session/child.jsonl').unlink()
    (home / 'projects/steward/session.jsonl').write_bytes(b'tool events\nmore\n')
    native_evidence.capture(home, {'projects': 'artefacts/claude/projects'}, world)
    assert _git(world, 'show', ':artefacts/claude/projects/steward/session.jsonl') == 'tool events\nmore\n'
    assert 'artefacts/claude/projects/steward/session/child.jsonl' in _git(world, 'ls-files')
    _git(world, 'add', '--all')
    assert _git(world, 'diff', '--cached', '--diff-filter=D', '--name-only') == ''


def test_capture_rebuilds_private_index_after_unaccepted_objects_are_pruned(tmp_path, world):
    home = tmp_path / 'home'
    (home / 'sessions').mkdir(parents=True)
    (home / 'sessions/turn').write_text('still in the owner home')
    mappings = {'sessions': 'artefacts/codex/sessions'}
    assert native_evidence.capture(home, mappings, world) == 1
    _git(world, 'read-tree', '--empty')  # The superseded checkout no longer protects its objects.
    _git(world, 'prune', '--expire=now')
    assert native_evidence.capture(home, mappings, world) == 1
    assert _git(world, 'show', ':artefacts/codex/sessions/turn') == 'still in the owner home'


def test_capture_of_an_absent_mapping_is_a_no_op(tmp_path, world):
    assert native_evidence.capture(tmp_path / 'missing', {'sessions': 'artefacts/codex/sessions'}, world) == 0
    assert _git(world, 'ls-files') == ''


def test_failed_capture_raises_and_leaves_sources(tmp_path, world):
    home = tmp_path / 'home'
    (home / 'sessions').mkdir(parents=True)
    (home / 'sessions/rollout.jsonl').write_text('original')
    (world / '.git/index.lock').write_text('another writer')
    with pytest.raises(RuntimeError, match='native record capture'):
        native_evidence.capture(home, {'sessions': 'artefacts/codex/sessions'}, world)
    assert (home / 'sessions/rollout.jsonl').read_text() == 'original'


def test_low_storage_refuses_new_native_work(tmp_path, monkeypatch):
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(native_evidence.shutil, 'disk_usage', lambda _: type(usage)(usage.total, usage.total - 1, 1))
    with pytest.raises(RuntimeError, match='storage reserve reached'):
        native_evidence.check_headroom([tmp_path])


def test_release_leaves_clean_records_to_git_and_keeps_local_changes(tmp_path, world):
    for path, text in [('artefacts/codex/a.jsonl', 'a'), ('artefacts/codex/b.jsonl', 'b'),
                       ('artefacts/codex/c.jsonl', 'c'), ('docs/kept.md', 'kept')]:
        (world / path).parent.mkdir(parents=True, exist_ok=True)
        (world / path).write_text(text)
    _git(world, 'add', '--all')
    _git(world, '-c', 'user.name=F', '-c', 'user.email=f@x', 'commit', '-qm', 'records')
    (world / 'artefacts/codex/b.jsonl').write_text('b, not yet committed')
    (world / 'artefacts/codex/c.jsonl').unlink()
    (world / 'artefacts/codex/new.json').write_text('untracked')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'x.jsonl').write_text('not the checkout\'s')
    assert native_evidence.leave_to_git(world) == 1
    assert not (world / 'artefacts/codex/a.jsonl').exists()
    assert (world / 'artefacts/codex/b.jsonl').read_text() == 'b, not yet committed'
    assert (world / 'artefacts/codex/new.json').exists()
    assert (world / 'docs/kept.md').read_text() == 'kept'
    flags = dict(line.split(' ', 1)[::-1] for line in _git(world, 'ls-files', '-v').splitlines())
    assert flags == {'artefacts/codex/a.jsonl': 'S', 'artefacts/codex/b.jsonl': 'H',
                     'artefacts/codex/c.jsonl': 'S', 'docs/kept.md': 'H'}
    _git(world, 'add', '--all')
    assert _git(world, 'diff', '--cached', '--name-status').splitlines() == [
        'M\tartefacts/codex/b.jsonl', 'A\tartefacts/codex/new.json']
    # Run again after commit: everything committed leaves the checkout.
    _git(world, '-c', 'user.name=F', '-c', 'user.email=f@x', 'commit', '-qm', 'turn')
    native_evidence.leave_to_git(world)
    assert not (world / 'artefacts').exists()
    assert _git(world, 'status', '--porcelain') == ''


def test_capture_removes_an_older_checkout_copy_of_a_home_record(tmp_path, world):
    home = tmp_path / 'home'
    (home / 'sessions').mkdir(parents=True)
    (home / 'sessions/rollout.jsonl').write_text('old\nnew\n')
    stale = world / 'artefacts/codex/sessions/rollout.jsonl'
    stale.parent.mkdir(parents=True)
    stale.write_text('old\n')
    native_evidence.capture(home, {'sessions': 'artefacts/codex/sessions'}, world)
    assert not stale.exists()
    native_evidence.leave_to_git(world)
    _git(world, 'add', '--all')
    assert _git(world, 'show', ':artefacts/codex/sessions/rollout.jsonl') == 'old\nnew\n'


def test_capture_keeps_a_private_index_per_repository(tmp_path, world):
    home = tmp_path / 'home'
    (home / 'sessions').mkdir(parents=True)
    (home / 'sessions/a.jsonl').write_text('a')
    other = tmp_path / 'other'
    other.mkdir()
    _git(other, 'init', '-q')
    native_evidence.capture(home, {'sessions': 'artefacts/codex/sessions'}, world)
    native_evidence.capture(home, {'sessions': 'artefacts/codex/sessions'}, other)
    assert len(list(home.glob('.steward-index-*-sessions'))) == 2
    for repository in (world, other):
        assert _git(repository, 'show', ':artefacts/codex/sessions/a.jsonl') == 'a'
    # A lock left by a killed capture does not wedge the next one.
    index = next(home.glob('.steward-index-*-sessions'))
    (index.parent / (index.name + '.lock')).write_text('')
    (home / 'sessions/a.jsonl').write_text('a2')
    native_evidence.capture(home, {'sessions': 'artefacts/codex/sessions'}, world)
    assert _git(world, 'show', ':artefacts/codex/sessions/a.jsonl') == 'a2'


def test_the_reserve_defers_admission_with_a_distinct_status(tmp_path):
    import json
    import sys
    from pathlib import Path

    script = Path(native_evidence.__file__).read_text()
    refused = subprocess.run(
        [sys.executable, '-I', '-c', script.replace('MIN_FREE_FRACTION = 0.05', 'MIN_FREE_FRACTION = 1.0').replace('MAX_RESERVE_BYTES = 10 * 1024 ** 3', 'MAX_RESERVE_BYTES = 1024 ** 6')],
        input=json.dumps(['check', str(tmp_path), {}, None]), capture_output=True, text=True)
    assert refused.returncode == 75 and 'storage reserve reached' in refused.stderr


def test_the_reserve_has_a_ceiling_on_large_disks(tmp_path, monkeypatch):
    usage = shutil.disk_usage(tmp_path)
    tera = 1024 ** 4
    monkeypatch.setattr(native_evidence.shutil, 'disk_usage',
                        lambda _: type(usage)(2 * tera, 2 * tera - 80 * 1024 ** 3, 80 * 1024 ** 3))
    native_evidence.check_headroom([tmp_path])  # 80 GB free of 2 TB admits work.
    monkeypatch.setattr(native_evidence.shutil, 'disk_usage',
                        lambda _: type(usage)(2 * tera, 2 * tera - 9 * 1024 ** 3, 9 * 1024 ** 3))
    with pytest.raises(RuntimeError, match='storage reserve reached'):
        native_evidence.check_headroom([tmp_path])


def test_capture_runs_once_at_start_then_waits_for_the_interval_or_force(tmp_path, world):
    home = tmp_path / 'home'
    (home / 'sessions').mkdir(parents=True)
    (home / 'sessions' / 'rollout.jsonl').write_text('{"turn": 1}\n')
    mapping = {'sessions': 'artefacts/codex/sessions'}
    # A session's first invocation always reaches Git.
    assert native_evidence.capture(home, mapping, world, force=False) == 1
    [marker] = home.glob(native_evidence.CAPTURED_MARKER + '-*')
    # The next invocation inside the interval does not, however much the transcript grew.
    (home / 'sessions' / 'rollout.jsonl').write_text('{"turn": 1}\n{"turn": 2}\n')
    assert native_evidence.capture(home, mapping, world, force=False) == -1
    assert _git(world, 'show', ':artefacts/codex/sessions/rollout.jsonl') == '{"turn": 1}\n'
    # The caller that knows the session ended captures regardless.
    assert native_evidence.capture(home, mapping, world, force=True) == 1
    assert _git(world, 'show', ':artefacts/codex/sessions/rollout.jsonl') == '{"turn": 1}\n{"turn": 2}\n'
    # Once the interval has passed, a running session reaches Git again.
    (home / 'sessions' / 'rollout.jsonl').write_text('{"turn": 1}\n{"turn": 2}\n{"turn": 3}\n')
    old = time.time() - 2 * native_evidence.CAPTURE_INTERVAL
    os.utime(marker, (old, old))
    assert native_evidence.capture(home, mapping, world, force=False) == 1


def test_capture_leaves_records_over_the_cap_in_the_home(tmp_path, world, monkeypatch):
    monkeypatch.setattr(native_evidence, 'MAX_RECORD_BYTES', 16)
    home = tmp_path / 'home'
    (home / 'projects/steward').mkdir(parents=True)
    (home / 'projects/steward/small.jsonl').write_bytes(b'ok\n')
    (home / 'projects/steward/huge.jsonl').write_bytes(b'x' * 64)
    assert native_evidence.capture(home, {'projects': 'artefacts/claude/projects'}, world) == 1
    assert _git(world, 'ls-files').splitlines() == ['artefacts/claude/projects/steward/small.jsonl']
    assert (home / 'projects/steward/huge.jsonl').read_bytes() == b'x' * 64


def test_capture_settles_when_every_record_is_over_the_cap(tmp_path, world, monkeypatch, caplog):
    """Nothing capturable is still a finished look: it waits for the interval, and logs once."""
    monkeypatch.setattr(native_evidence, 'MAX_RECORD_BYTES', 16)
    home = tmp_path / 'home'
    (home / 'projects/steward').mkdir(parents=True)
    (home / 'projects/steward/huge.jsonl').write_bytes(b'x' * 64)
    mapping = {'projects': 'artefacts/claude/projects'}
    with caplog.at_level('WARNING', logger=native_evidence.__name__):
        assert native_evidence.capture(home, mapping, world, force=False) == 0
        assert native_evidence.capture(home, mapping, world, force=False) == -1
    assert len([record for record in caplog.records if 'retention cap' in record.message]) == 1


@pytest.mark.parametrize('replace_record', [False, True])
def test_capture_checks_the_staged_blob_when_a_record_rotates(tmp_path, world, monkeypatch, replace_record):
    monkeypatch.setattr(native_evidence, 'MAX_RECORD_BYTES', 16)
    home = tmp_path / 'home'
    records = home / 'sessions'
    records.mkdir(parents=True)
    record = records / 'rotating.jsonl'
    record.write_bytes(b'x' * 64)
    (records / 'small.jsonl').write_bytes(b'ok')
    git = native_evidence._git

    def rotate_after_staging(workspace, *args, **kwargs):
        output = git(workspace, *args, **kwargs)
        if workspace == records and args[0] == 'add':
            record.unlink()
            if replace_record:
                record.write_bytes(b'new')
        return output

    monkeypatch.setattr(native_evidence, '_git', rotate_after_staging)
    assert native_evidence.capture(home, {'sessions': 'artefacts/sessions'}, world) == 1
    assert _git(world, 'ls-files').splitlines() == ['artefacts/sessions/small.jsonl']
