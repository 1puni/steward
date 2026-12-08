"""Real systemd acceptance: success, cancellation and controller death own trees.

Run under a root systemd service on a disposable Linux host. This deliberately
skips on ordinary laptops; root Linux without a systemd manager fails explicitly.
"""
from __future__ import annotations

import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import time

import pytest

from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.runtime.ownership import prerequisites


@pytest.fixture
def broker(tmp_path):
    if sys.platform != 'linux' or os.geteuid() != 0:
        pytest.skip('requires root Linux systemd ownership acceptance')
    prerequisites()  # Fail, not skip, when a claimed Linux acceptance lacks ownership.
    account = pwd.getpwnam('nobody')
    os.chmod(tmp_path, 0o777)
    for path in tmp_path.parents:
        if path == Path('/tmp'):
            break
        os.chmod(path, path.stat().st_mode | 0o111)
    return UntrustedExecutionBroker(UntrustedExecutionConfig(user=account.pw_name)), tmp_path


def _wait(path):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            value = path.read_text()
        except FileNotFoundError:
            value = ''
        if value:
            return int(value)
        time.sleep(.05)
    raise AssertionError(f'{path} was not written')


def _gone(pid):
    try:
        status = Path(f'/proc/{pid}/stat').read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    return status.rsplit(')', 1)[1].split()[0] == 'Z'


@pytest.mark.parametrize('cancel', ['success', 'cancel', 'wrapper-death'])
def test_owned_descendant_cannot_escape_and_peer_survives(broker, cancel):
    execution, root = broker
    peer = execution.popen_command([sys.executable, '-c', 'import time; time.sleep(100)'], cwd='/')
    child_file = root / 'child'
    code = '''import os, signal, sys, time
pid = os.fork()
if pid == 0:
    os.setsid()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(sys.argv[1], 'w').write(str(os.getpid()))
    for fd in (0, 1, 2):
        os.close(fd)
    time.sleep(100)
else:
    while not os.path.exists(sys.argv[1]):
        time.sleep(.01)
    if sys.argv[2] != 'success':
        time.sleep(100)
'''
    process = execution.popen_command([sys.executable, '-c', code, str(child_file), str(cancel)], cwd='/', stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        child = _wait(child_file)
        if cancel == 'cancel':
            execution.signal_process(process, signal.SIGTERM)
        elif cancel == 'wrapper-death':
            os.kill(process.pid, signal.SIGKILL)
        process.communicate(timeout=15)
        assert _gone(child), 'escaped child survived invocation completion'
        assert peer.poll() is None, 'another invocation was killed'
    finally:
        execution.signal_process(process, signal.SIGTERM)
        execution.signal_process(peer, signal.SIGTERM)
        peer.wait(timeout=15)


@pytest.mark.parametrize("controller_mode", ["service", "standalone"])
def test_controller_death_cleans_owned_descendants(broker, controller_mode):
    execution, root = broker
    import uuid
    owner = 'steward-test-owner-' + uuid.uuid4().hex + '.service'
    child_file = root / 'orphan'
    child_code = """import os,time
if os.fork() == 0:
    os.setsid()
    open(%r, 'w').write(str(os.getpid()))
time.sleep(100)
""" % str(child_file)
    controller_code = '''import sys,time
from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness.runtime.execution import UntrustedExecutionBroker
broker = UntrustedExecutionBroker(UntrustedExecutionConfig(user='nobody'))
broker.popen_command([sys.executable, '-c', sys.argv[1]], cwd='/')
time.sleep(100)
'''
    peer = execution.popen_command([sys.executable, '-c', 'import time; time.sleep(100)'], cwd='/')
    command = [sys.executable, '-c', controller_code, child_code]
    if controller_mode == 'service':
        command = ['systemd-run', '--quiet', '--wait', '--pipe', '--collect', '--unit=' + owner,
                   '-p', 'Environment=PYTHONPATH=' + os.environ.get('PYTHONPATH', ''), *command]
    controller = subprocess.Popen(command)
    try:
        child = _wait(child_file)
        if controller_mode == 'service':
            subprocess.run(['systemctl', 'kill', '--kill-whom=main', '--signal=KILL', owner], check=True)
        else:
            controller.kill()
        controller.wait(timeout=15)
        deadline = time.monotonic() + 10
        while not _gone(child):
            assert time.monotonic() < deadline, 'child survived controller death'
            time.sleep(.05)
        assert peer.poll() is None
    finally:
        if controller_mode == 'service':
            subprocess.run(['systemctl', 'stop', owner], capture_output=True)
        elif controller.poll() is None:
            controller.kill()
            controller.wait(timeout=15)
        execution.signal_process(peer, signal.SIGTERM)
        peer.wait(timeout=15)


@pytest.mark.parametrize("controller_pid", [-1, os.getpid()], ids=["missing", "expired"])
def test_standalone_launcher_rejects_expired_controller_before_execution(tmp_path, controller_pid):
    import json
    from steward_harness.runtime import ownership_launcher
    scratch = tmp_path / 'private'
    scratch.mkdir()
    payload = scratch / 'invocation.json'
    marker = tmp_path / 'must-not-run'
    payload.write_text(json.dumps(dict(
        argv=[sys.executable, '-c', 'from pathlib import Path; Path(%r).touch()' % str(marker)],
        cwd=str(tmp_path), env={}, uid=os.getuid(), gid=os.getgid(),
        controller_pid=controller_pid, controller_start='expired',
    )))
    result = subprocess.run([sys.executable, '-I', '-S', ownership_launcher.__file__, str(payload)],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert 'ModuleNotFoundError' not in result.stderr
    assert not marker.exists()
    assert not scratch.exists()


def test_owned_launch_preserves_literal_provider_environment_and_takes_account_groups(broker):
    import json
    execution, root = broker
    credential = 'literal $HOME %n "quote"\nnext line'
    process = execution.popen(
        [sys.executable, '-c', 'import json,os; print(json.dumps([os.getuid(), os.getgroups(), os.getcwd(), os.environ.get("ANTHROPIC_API_KEY"), os.environ.get("CONTROLLER_SECRET")]))'],
        cwd=root, env={'ANTHROPIC_API_KEY': credential, 'CONTROLLER_SECRET': 'must-not-inherit'},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    stdout, stderr = process.communicate(timeout=15)
    assert process.returncode == 0, stderr
    nobody = pwd.getpwnam('nobody')
    groups = sorted(set(os.getgrouplist('nobody', nobody.pw_gid)) - {0})
    assert json.loads(stdout) == [nobody.pw_uid, groups, str(root), credential, None]


@pytest.mark.parametrize('text', [False, True])
def test_owned_communicate_preserves_large_input_with_slow_reader(broker, text):
    """A wrapper liveness check must not abandon partially written stdin."""
    execution, root = broker
    payload = 'abc\n' * 75_000 if text else b'abc\n' * 75_000
    code = '''import sys,time
time.sleep(.3)
data = sys.stdin.buffer.read()
sys.stdout.buffer.write(data[:100000])
sys.stdout.buffer.flush()
time.sleep(.15)
sys.stdout.buffer.write(data[100000:])
'''
    result = execution.run([sys.executable, '-c', code], cwd='/', timeout=5,
                           input_text=payload, text=text)
    assert result.returncode == 0, result.stderr
    assert result.stdout == payload
    assert result.stderr == ('' if text else b'')


def test_owned_communicate_keeps_original_deadline_with_pending_input(broker):
    execution, root = broker
    ready = root / 'reader-ready'
    process = execution.popen_command(
        [sys.executable, '-c', "import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)", str(ready)],
        cwd='/', stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        _wait(ready)
        started = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            process.communicate(b'x' * 300_000, timeout=.3)
        assert raised.value.timeout == .3
        assert time.monotonic() - started < 2, 'wrapper monitoring extended the declared deadline'
    finally:
        execution.signal_process(process, signal.SIGTERM)
        process.communicate(timeout=15)


def test_service_stop_allows_controller_to_drain_native_turn(broker):
    """SIGTERM reaches the controller before its still-live native turn ends."""
    import uuid
    _execution, root = broker
    owner = 'steward-test-drain-' + uuid.uuid4().hex + '.service'
    ready = root / 'ready'
    checkpoint = root / 'checkpoint'
    native_code = '''import os,sys,time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
if sys.stdin.buffer.readline() == b'checkpoint\\n':
    time.sleep(.3)
    Path(sys.argv[2]).write_text('native turn drained')
'''
    controller_code = '''import signal,subprocess,sys,threading,time
from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness.runtime.execution import UntrustedExecutionBroker
stopping = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stopping.set())
broker = UntrustedExecutionBroker(UntrustedExecutionConfig(user='nobody'))
process = broker.popen_command([sys.executable, '-c', *sys.argv[1:]], cwd='/',
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
assert stopping.wait(10)
time.sleep(.2)
out, err = process.communicate(b'checkpoint\\n', timeout=5)
assert process.returncode == 0, err
'''
    controller = subprocess.Popen([
        'systemd-run', '--quiet', '--wait', '--pipe', '--collect', '--unit=' + owner,
        '-p', 'KillMode=mixed', '-p', 'TimeoutStopSec=10s',
        '-p', 'Environment=PYTHONPATH=' + os.environ.get('PYTHONPATH', ''),
        sys.executable, '-c', controller_code, native_code, str(ready), str(checkpoint),
    ])
    try:
        child = _wait(ready)
        subprocess.run(['systemctl', 'stop', owner], check=True, timeout=15)
        assert controller.wait(timeout=5) == 0
        assert checkpoint.read_text() == 'native turn drained'
        assert _gone(child)
    finally:
        subprocess.run(['systemctl', 'stop', owner], capture_output=True, timeout=15)


def test_direct_git_path_query_drops_uid_and_cannot_read_controller_config(broker, monkeypatch):
    from steward_harness.git import run_agent_git
    from steward_harness.runtime import ownership

    execution, root = broker
    repository = root / 'repository'
    assert execution.run(['git', 'init', str(repository)], cwd=root, timeout=10).returncode == 0
    secret = root / 'controller-private-config'
    secret.write_text('[core]\nrepositoryformatversion = 0\n')
    secret.chmod(0o600)
    with (repository / '.git/config').open('a') as config:
        config.write(f'\n[include]\npath = {secret}\n')

    def unexpected_unit(*args, **kwargs):
        raise AssertionError('audited path query must not start a transient unit')

    monkeypatch.setattr(ownership, 'popen', unexpected_unit)
    result = run_agent_git(execution, 'rev-parse', '--show-toplevel', cwd=repository, timeout=3)
    assert result.returncode != 0
    assert 'Permission denied' in result.stderr
    # Read access is the sole failure: the identical path query works when the
    # included config is readable, still without taking the systemd lane.
    secret.chmod(0o644)
    result = run_agent_git(execution, 'rev-parse', '--show-toplevel', cwd=repository, timeout=3)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(repository)


@pytest.mark.parametrize('failure', ['controller-death', 'supervisor-death', 'cancel'])
def test_direct_git_watchdog_is_controller_owned_and_contains_failures(broker, failure):
    execution, root = broker
    repository = root / 'repository'
    assert execution.run(['git', 'init', str(repository)], cwd=root, timeout=10).returncode == 0
    fifo = root / 'blocked-config'
    os.mkfifo(fifo, 0o644)
    with (repository / '.git/config').open('a') as config:
        config.write(f'\n[include]\npath = {fifo}\n')
    code = '''import sys
from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness.runtime.execution import UntrustedExecutionBroker
broker = UntrustedExecutionBroker(UntrustedExecutionConfig(user='nobody'))
broker.run_controller_git(('rev-parse', '--show-toplevel'), cwd=sys.argv[1], timeout=5)
'''
    controller = subprocess.Popen([sys.executable, '-c', code, str(repository)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    descendants = []
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            children = Path(f'/proc/{controller.pid}/task/{controller.pid}/children').read_text().split()
            if children:
                supervisor = int(children[0])
                grandchildren = Path(f'/proc/{supervisor}/task/{supervisor}/children').read_text().split()
                if grandchildren:
                    child = int(grandchildren[0])
                    if Path(f'/proc/{child}/comm').read_text().strip() == 'git':
                        descendants = [supervisor, child]
                        break
            time.sleep(.01)
        assert len(descendants) == 2
        assert Path(f'/proc/{supervisor}').stat().st_uid == 0
        assert Path(f'/proc/{child}').stat().st_uid == pwd.getpwnam('nobody').pw_uid
        account = pwd.getpwnam('nobody')
        status = dict(line.split(':', 1) for line in Path(f'/proc/{child}/status').read_text().splitlines())
        assert status['Uid'].split() == [str(account.pw_uid)] * 4
        assert status['Gid'].split() == [str(account.pw_gid)] * 4
        assert not status['Groups'].strip()
        assert status['NoNewPrivs'].strip() == '1'
        assert int(status['CapEff'], 16) == int(status['CapPrm'], 16) == 0
        # An agent must not be able to disable the orphan watchdog.
        denied = execution.run(['/bin/kill', '-STOP', str(supervisor)], cwd=root, timeout=3)
        assert denied.returncode != 0
        if failure == 'controller-death':
            controller.kill()
        elif failure == 'supervisor-death':
            os.kill(supervisor, signal.SIGKILL)
        else:
            controller.send_signal(signal.SIGINT)
        controller.communicate(timeout=12)
        deadline = time.monotonic() + 7
        while not all(_gone(pid) for pid in descendants):
            assert time.monotonic() < deadline, 'direct Git escaped its deadline'
            time.sleep(.02)
    finally:
        if controller.poll() is None:
            controller.kill()
        if descendants:
            try:
                os.killpg(descendants[0], signal.SIGKILL)
            except ProcessLookupError:
                pass
        controller.communicate(timeout=12)


def test_native_interrupt_addresses_only_owned_main_process(monkeypatch):
    """Native DSH shutdown must precede whole-service termination."""
    import signal
    import subprocess
    from steward_harness.runtime.ownership import OwnedProcess
    process = object.__new__(OwnedProcess)
    process.unit = 'native-probe.service'
    process.returncode = None
    monkeypatch.setattr(OwnedProcess, 'poll', lambda self: None)
    commands = []
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kw: (
        commands.append(argv) or subprocess.CompletedProcess(argv, 0)))
    process.send_signal(signal.SIGINT)
    assert commands == [['systemctl', 'kill', '--kill-whom=main', '--signal=2', process.unit]]
    process.send_signal(signal.SIGTERM)
    assert commands[-1] == ['systemctl', 'stop', '--no-block', process.unit]
    # Avoid Popen's destructor trying to reap this non-launched fixture.
    process.returncode = 0
