"""Shell-to-controller task calls retain their own Git authority and receipts."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from steward_harness.conversations import ConversationService
from steward_harness.runtime.providers import BUILTIN_RUNTIMES
from steward_harness.attempts import Attempt
from steward_harness.state import ConversationId, StateDatabase, TaskId, TaskSpec
from steward_harness.task_calls import TaskCalls
from test_conversations import _reply, _service, _turn


def call(url, **request):
    # Same native shell interface advertised in the actual conversation prompt.
    result = subprocess.run(['curl', '--silent', '--show-error', '--noproxy', '*',
                             '--unix-socket', url, '-H', 'Content-Type: application/json', '--data-binary', '@-', 'http://localhost/task'],
                            input=json.dumps(request), text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


def submission(key='first', **extra):
    return dict(operation='submit', key=key, repository='app', title='A task', brief='Do the work', **extra)



class CallingCognition:
    def __init__(self, callback):
        self.callback = callback

    def cancel(self, _execution):
        return True

    def run(self, request, **_kwargs):
        request = request()
        request.on_process_started(os.getpid(), None)
        self.callback(request)
        return _reply('Submitted and inspected.')


def test_two_calls_before_completion_and_parent_failure(tmp_path):
    receipts = []
    def during(request):
        url = request.task_call_socket
        for key in ('first', 'second'):
            receipt = call(url, **submission(key))
            assert receipt['accepted'] is True
            receipts.append(receipt)
            assert service._state.get_turn(request.execution_id).state == 'running'
        assert receipts[0]['task_id'] != receipts[1]['task_id']
        assert len(call(url, operation='list')['tasks']) == 2
        task_id = receipts[0]['task_id']
        assert call(url, operation='show', task_id=task_id)['brief'] == 'Do the work'
        assert call(url, operation='note', key='context', task_id=task_id, text='Extra')['accepted']
        assert call(url, **submission())['replayed']
        assert call(url, **(submission() | {'brief': 'changed'}))['accepted'] is False
        assert call(url, **(submission('no') | {'repository': 'private'}))['accepted'] is False
        assert call(url, operation='cancel', key='stop', task_id=task_id, text='Stop')['accepted']
        assert call(url, operation='retry', key='resume', task_id=task_id, text='Resume')['accepted']
        denied = subprocess.run(['curl', '--silent', '--noproxy', '*', '--unix-socket', url,
                                 '-o', '/dev/null', '-w', '%{http_code}', '--data', '{}',
                                 'http://localhost/task'], start_new_session=True,
                                capture_output=True, text=True, check=True)
        assert denied.stdout == '403'  # Another native invocation cannot borrow the path.
        raise RuntimeError('parent failed')
    service = _service(tmp_path, CallingCognition(during))
    with pytest.raises(RuntimeError, match='parent failed'):
        _turn(service, 'first')
    assert len(service._state.tasks.all()) == 2
    # A fresh process/state object and a later execution recover the same receipt.
    fresh = StateDatabase(tmp_path / 'state.db')
    fresh.tasks.repositories = {'app'}
    def retry(request):
        receipt = call(request.task_call_socket, **submission())
        assert receipt == receipts[0] | {'replayed': True}
    service._state = fresh
    service._cognition = CallingCognition(retry)
    _turn(service, 'second')
    assert len(fresh.tasks.all()) == 2


def test_ownership_and_receipt_after_lost_reply(tmp_path, monkeypatch):
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    owner = state.open_conversation(ConversationId('telegram:owner'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'operator', 'work')
    calls = TaskCalls(state, turn.turn_id)
    original = state.tasks.create
    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('crash after update-ref')
    monkeypatch.setattr(state.tasks, 'create', lost)
    with pytest.raises(RuntimeError):
        calls(submission())
    monkeypatch.setattr(state.tasks, 'create', original)
    receipt = calls(submission())
    assert receipt['accepted'] and receipt['replayed']
    assert len(state.tasks.all()) == 1
    assert state.get_conversation(ConversationId.for_task(receipt['task_id'])).provider == 'codex'
    other, _ = state.tasks.create(TaskSpec('app', 'Other', 'Other brief'), owner='telegram:other')
    with pytest.raises(ValueError, match='does not own'):
        calls(dict(operation='show', task_id=str(other)))
    with pytest.raises(ValueError, match='does not own'):
        calls(dict(operation='cancel', key='no', task_id=str(other), text='Stop'))
    assert len(calls(dict(operation='list'))['tasks']) == 1


@pytest.mark.parametrize('family,cancel_parent', [
    *((family, False) for family in sorted(BUILTIN_RUNTIMES)), ('codex', True)])
def test_native_provider_launch_to_mcp_to_controller(tmp_path, family, cancel_parent):
    """Real native adapters/pipes and MCP child; only provider reasoning is scripted.

    Every built-in family launches the bridge from the configuration its own
    adapter wrote, so an adapter that builds that configuration wrongly, or a
    new family this fixture cannot yet script, fails here.
    """
    import sys
    from steward_harness.cognition import Cognition
    from steward_harness.runtime.providers.claude import ClaudeRuntime
    from steward_harness.runtime.providers.codex_app_server import CodexAppServerRuntime
    from test_runtime_lifecycle import _controller
    executable = tmp_path / 'provider'
    script = r'''
import json, os, subprocess, sys
from pathlib import Path
family = FAMILY
if sys.argv[1:3] == ['mcp', 'list']: print('[]'); sys.exit(0)
session = '11111111-1111-4111-8111-111111111111'
def emit(value):
    print(json.dumps(value), flush=True)
if family == 'deepseek':
    if '--version' in sys.argv:
        print('0.2.0-rc.2')
        sys.exit()
    patch = json.loads(Path(sys.argv[sys.argv.index('--patch') + 1]).read_text())
    [plugin] = [row for item in patch for row in item.get('insert', ())]
    config = plugin['config']
elif family == 'codex':
    config = {}
    for index, arg in enumerate(sys.argv):
        if arg == '-c' and sys.argv[index + 1].startswith('mcp_servers.steward_tasks.'):
            key, value = sys.argv[index + 1].split('=', 1)
            config[key.rsplit('.', 1)[1]] = json.loads(value)
else:
    config = json.loads(sys.argv[sys.argv.index('--mcp-config') + 1])['mcpServers']['steward_tasks']
    emit({'type': 'system', 'subtype': 'init', 'session_id': session, 'model': 'fixture'})
def work():
    child = subprocess.Popen([config['command'], *config['args']], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    def rpc(method, params):
        child.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}) + '\n')
        child.stdin.flush()
        return json.loads(child.stdout.readline())['result']
    assert rpc('initialize', {'protocolVersion': '2024-11-05'})['capabilities'] == {'tools': {}}
    assert rpc('tools/list', {})['tools'][0]['name'] == 'task'
    def call(arguments):
        return json.loads(rpc('tools/call', {'name': 'task', 'arguments': arguments})['content'][0]['text'])
    receipts = []
    for key in ['one', 'two']:
        receipts.append(call({'operation': 'submit', 'key': key, 'repository': 'app', 'title': key, 'brief': 'Do it'}))
        assert receipts[-1]['accepted']
    assert receipts[0]['task_id'] != receipts[1]['task_id']
    assert len(call({'operation': 'list'})['tasks']) == 2
    assert call({'operation': 'note', 'key': 'note', 'task_id': receipts[0]['task_id'], 'text': 'Context'})['accepted']
    child.stdin.close()
    assert child.wait(timeout=5) == 0
    return json.dumps(receipts)
if family == 'deepseek':
    emit({'type': 'session', 'sessionId': 'session-' + session, 'cwd': os.getcwd()})
    emit({'type': 'status', 'phase': 'turn_start', 'turn': 0})
    sys.stdin.read()
    output = work()
    emit({'type': 'status', 'phase': 'turn_end', 'turn': 0, 'reason': {'kind': 'completed'}})
    emit({'type': 'final', 'text': output})
    sys.exit()
for line in sys.stdin:
    event = json.loads(line)
    if family == 'codex':
        method = event.get('method')
        if method == 'initialize':
            result = {}
        elif method in ['thread/start', 'thread/resume']:
            result = {'thread': {'id': session}, 'model': 'fixture'}
        elif method == 'turn/start':
            emit({'id': event['id'], 'result': {'turn': {'id': 'parent'}}})
            output = work()  # Both durable receipts arrive before parent completion.
            if CANCEL_PARENT:
                Path(READY_FILE).write_text(output)
                continue
            emit({'method': 'item/completed', 'params': {'threadId': session, 'turnId': 'parent', 'item': {'type': 'agentMessage', 'text': output}}})
            emit({'method': 'turn/completed', 'params': {'threadId': session, 'turn': {'id': 'parent', 'status': 'completed'}}})
            continue
        elif method == 'turn/interrupt':
            emit({'id': event['id'], 'result': {}})
            emit({'method': 'turn/completed', 'params': {'threadId': session, 'turn': {'id': 'parent', 'status': 'interrupted'}}})
            continue
        elif method == 'thread/backgroundTerminals/clean':
            result = {}
        else:
            continue
        emit({'id': event['id'], 'result': result})
    elif event.get('type') == 'user':
        emit({'type': 'command_lifecycle', 'session_id': session, 'command_uuid': event['uuid'], 'state': 'started'})
        output = work()
        emit({'type': 'result', 'subtype': 'success', 'terminal_reason': 'completed', 'session_id': session, 'result': output})
        emit({'type': 'command_lifecycle', 'session_id': session, 'command_uuid': event['uuid'], 'state': 'completed'})
        break
'''.replace('FAMILY', repr(family)).replace('CANCEL_PARENT', repr(cancel_parent)).replace('READY_FILE', repr(str(tmp_path / 'ready')))
    executable.write_text(f'#!{sys.executable}\n' + script)
    executable.chmod(0o755)
    home = tmp_path / 'home'
    home.mkdir()
    if family == 'codex':
        adapter = CodexAppServerRuntime(executable, controller=_controller(), native_home=home)
    elif family == 'deepseek':
        from steward_harness.runtime.providers.deepseek import DeepSeekRuntime
        (home / '.credentials.yaml').write_text('DEEPSEEK_API_KEY: private-fixture')
        (home / '.credentials.yaml').chmod(0o600)
        adapter = DeepSeekRuntime(executable, controller=_controller(), native_home=home)
    else:
        adapter = ClaudeRuntime(executable, controller=_controller(), native_home=home, family=family)
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    service = ConversationService(state, Cognition({family: adapter}), provider_order=(family,),
                                  profile='balanced', workspace=tmp_path, timeout_seconds=15)
    if cancel_parent:
        import time
        from concurrent.futures import ThreadPoolExecutor
        from steward_harness.runtime.contracts import RuntimeExecutionError
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_turn, service, 'native')
            deadline = time.monotonic() + 10
            while not (tmp_path / 'ready').exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert (tmp_path / 'ready').exists()
            owner = service.conversation_for('telegram', 'chat:topic').conversation_id
            turn = state.turn_for_source(owner, 'native')
            assert state.get_turn(turn.turn_id).state == 'running'
            assert service.cancel(turn.turn_id)
            with pytest.raises(RuntimeExecutionError):
                future.result(timeout=10)
        assert len(state.tasks.all()) == 2
        assert all(task.status.value == 'queued' for task in state.tasks.all())
        return
    result = _turn(service, 'native')
    receipts = json.loads(result.reply_text)
    assert len(state.tasks.all()) == len(receipts) == 2
    assert all(task.owner == str(result.conversation_id) for task in state.tasks.all())


def test_steering_crash_retry_and_cancel_signal_are_idempotent(tmp_path, monkeypatch):
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    owner = state.open_conversation(ConversationId('telegram:owner'), provider='claude', profile='deep')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'operator', 'work')
    signals = []
    calls = TaskCalls(state, turn.turn_id, cancel=signals.append)
    admitted = calls(submission())
    task_id = TaskId(admitted['task_id'])
    lineage = state.get_conversation(ConversationId.for_task(task_id))
    assert (lineage.provider, lineage.profile) == ('claude', 'deep')
    note = dict(operation='note', key='evidence', task_id=str(task_id), text='Evidence')
    original = state.tasks.input
    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('lost steering receipt')
    monkeypatch.setattr(state.tasks, 'input', lost)
    with pytest.raises(RuntimeError):
        calls(note)
    monkeypatch.setattr(state.tasks, 'input', original)
    assert calls(note)['replayed']
    assert len(state.tasks.get(task_id).pending) == 1
    with pytest.raises(ValueError, match='different request'):
        calls(note | {'operation': 'cancel'})
    cancel = dict(operation='cancel', key='stop', task_id=str(task_id), text='Stop')
    assert calls(cancel)['accepted']
    assert signals == [str(ConversationId.for_task(task_id))]
    assert calls(cancel)['replayed']
    calls(dict(operation='retry', key='resume', task_id=str(task_id), text='Resume'))
    count = len(signals)
    assert calls(cancel)['replayed']
    assert len(signals) == count  # Replaying an old withdrawal cannot stop a later retry.


def test_followthrough_stub_uses_native_task_tool(tmp_path, monkeypatch):
    from pathlib import Path
    from steward_harness.cognition import Cognition
    from steward_harness.config.schema import UntrustedExecutionConfig
    from steward_harness.runtime.execution import UntrustedExecutionBroker
    from steward_harness.runtime.process import ProcessController
    from steward_harness.runtime.providers.claude import ClaudeRuntime

    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps(dict(steps=[dict(reply='Submitted', task_calls=[submission('one'), submission('two')])])))
    monkeypatch.setenv('STUB_PLAN', str(plan))
    config = UntrustedExecutionConfig()
    config = config.model_copy(update={'inherited_environment': (*config.inherited_environment, 'STUB_PLAN')})
    broker = UntrustedExecutionBroker(config)
    home = tmp_path / 'home'
    home.mkdir()
    executable = Path(__file__).parents[1] / 'testenv' / 'claude_stub.py'
    adapter = ClaudeRuntime(executable, controller=ProcessController(broker), native_home=home)
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    service = ConversationService(state, Cognition({'claude': adapter}), provider_order=('claude',),
                                  profile='fast', workspace=tmp_path, timeout_seconds=15)
    result = _turn(service, 'stub')
    assert len(state.tasks.all()) == 2
    assert result.reply_text.count('Task admitted:') == 2


@pytest.mark.parametrize('first,later,accepted', [
    ('harness:task-result', 'operator', True),
])
def test_live_source_authority_does_not_follow_first_speaker(tmp_path, first, later, accepted):
    from steward_harness.runtime.contracts import RuntimeInputResult
    from steward_harness.state import ConversationBusy
    from test_conversations import _waiting_rhythm_task, close_task_slice

    receipts = []
    def during(request):
        request.on_session_started('codex', 'session')
        sources = []
        def receive(source):
            sources.append(source.source_id)
            request.on_input_result(RuntimeInputResult(source.source_id, 'accepted'))
        request.on_input_ready(receive)
        with pytest.raises(ConversationBusy):
            _turn(service, 'later', 'Answer the waiting task', operator_id=later)
        action = dict(operation='answer', key='answer', task_id=str(task), text='Package index')
        assert call(request.task_call_socket, **action)['accepted'] is False
        receipt = call(request.task_call_socket, **action, source_id=sources[0])
        assert receipt['accepted'] is accepted
        receipts.append(receipt)
        if accepted:
            assert call(request.task_call_socket, **action, source_id=sources[0])['replayed']
            # An accepted operation's identity includes its source, not just its text.
            changed = call(request.task_call_socket, **action, source_id=request.execution_id)
            assert changed['accepted'] is False
    service = _service(tmp_path, CallingCognition(during))
    task = _waiting_rhythm_task(service)
    _turn(service, 'root', operator_id=first)
    assert service._state.tasks.get(task).status.value == ('queued' if accepted else 'waiting')


@pytest.mark.parametrize('disposition', ['unresolved', 'rejected'])
def test_unaccepted_live_sources_cannot_grant_authority(tmp_path, disposition):
    from steward_harness.runtime.contracts import RuntimeInputResult
    from steward_harness.state import ConversationBusy
    def during(request):
        request.on_session_started('codex', 'session')
        sources = []
        def receive(source):
            sources.append(source.source_id)
            request.on_input_result(RuntimeInputResult(source.source_id, disposition))
        request.on_input_ready(receive)
        with pytest.raises(ConversationBusy):
            _turn(service, 'later', operator_id='operator')
        receipt = call(request.task_call_socket, **submission(source_id=sources[0]))
        assert receipt['accepted'] is False
        assert 'controller-accepted' in receipt['error']
        assert call(request.task_call_socket, **submission(source_id='turn_fake'))['accepted'] is False
    service = _service(tmp_path, CallingCognition(during))
    _turn(service, 'root', operator_id='harness:task-result')
    assert not service._state.tasks.all()


@pytest.mark.parametrize("operation", ["submit", "notify"])
def test_source_receipt_replays_after_restart_but_cannot_authorize_new_work(tmp_path, operation):
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    owner = state.open_conversation(ConversationId('telegram:owner'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'first', 'operator', 'work')
    calls = TaskCalls(state, turn.turn_id)
    request = (submission(source_id=str(turn.turn_id)) if operation == "submit" else
               dict(operation="notify", key="notice", text="A message", source_id=str(turn.turn_id)))
    receipt = calls(request)
    state.interrupt_turn(turn.turn_id, 'lost parent')
    with pytest.raises(ValueError, match='active execution'):
        calls(submission('late', source_id=str(turn.turn_id)))
    second, _ = state.start_turn(owner.conversation_id, 'second', 'operator', 'retry')
    calls = TaskCalls(state, second.turn_id)
    assert calls(request) == receipt | {'replayed': True}
    with pytest.raises(ValueError, match='not an input'):
        calls(request | {'key': 'new'})
    state.clear_conversation(owner.conversation_id)
    with pytest.raises(ValueError, match='active execution'):
        calls(submission('after-clear', source_id=str(second.turn_id)))
    assert len(state.tasks.all()) == int(operation == "submit")


def test_offered_operations_are_exactly_what_the_run_may_call(tmp_path):
    """A Telegram conversation whose reply is sent is not advertised notify."""
    state = StateDatabase(tmp_path / 'state.db')
    chat = state.open_conversation(ConversationId('telegram:5'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(chat.conversation_id, 'call', 'operator', 'Hello')
    admin = lambda scope, request: {'accepted': True}
    assert TaskCalls(state, turn.turn_id, reply_delivered=True).operations == (
        'submit', 'list', 'show', 'answer', 'retry', 'note', 'cancel')
    assert TaskCalls(state, turn.turn_id, telegram_admin=admin, reply_delivered=True).operations[0] == 'telegram'
    assert TaskCalls(state, turn.turn_id).operations[0] == 'notify'
    rhythm = state.open_conversation(ConversationId('rhythm:nightly'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(rhythm.conversation_id, 'event', 'harness:rhythm', 'Run')
    # No owner, no one to notify: nothing is offered, described or accepted.
    alone = TaskCalls(state, turn.turn_id)
    assert alone.operations == ()
    with pytest.raises(ValueError, match='unknown operation'):
        alone(dict(operation='notify', key='notice', text='Anyone?'))
    assert TaskCalls(state, turn.turn_id, notify_owner='telegram:5').operations == ('notify', 'list', 'show')
    assert TaskCalls(state, turn.turn_id, notify_owner='telegram:5', drive_tasks=True).operations == (
        'notify', 'submit', 'list', 'show', 'answer', 'retry', 'note')


@pytest.mark.parametrize('count', [0, 1, 3])
def test_notifications_are_independent_calls_and_final_reply_is_not_a_send(tmp_path, count):
    """A run whose final reply is recorded speaks only through its notifications."""
    state = StateDatabase(tmp_path / 'state.db')
    owner = state.open_conversation(ConversationId('telegram:owner'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'harness:task-result', 'assess')
    calls = TaskCalls(state, turn.turn_id)
    receipts = []
    for n in range(count):
        receipt = calls(dict(operation='notify', key=f'message-{n}', text=f'Notice {n}'))
        assert receipt['accepted'] and not receipt['replayed']
        receipts.append(receipt)
        assert calls(dict(operation='notify', key=f'message-{n}', text=f'Notice {n}'))['replayed']
    pending = state.pending_result_receipts()
    assert len(pending) == count
    assert {r['reply'] for r in pending} == {f'Notice {n}' for n in range(count)}
    assert {r['source_key'] for r in pending} == {r['receipt'] for r in receipts}


@pytest.mark.parametrize('outcome, status', [
    ({}, 'queued'),
    ({}, 'deferred'),
    ({'done': True}, 'delivered'),
    ({'done': True, 'rejected': 'topic closed'}, 'rejected'),
])
def test_notify_replay_reports_where_the_queued_message_stands(tmp_path, outcome, status):
    """The replay of a key is the caller's later read of its own delivery receipt."""
    state = StateDatabase(tmp_path / 'state.db')
    owner = state.open_conversation(ConversationId('telegram:owner'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'harness:task-result', 'assess')
    calls = TaskCalls(state, turn.turn_id)
    first = calls(dict(operation='notify', key='book', text='Book closed'))
    assert first['status'] == 'queued'
    state.save_result_receipt(state.result_receipt(first['receipt']) | outcome)
    if status == 'deferred':
        state.attempts.settle(Attempt('deliver:telegram:owner'), 'unreachable', 'Telegram timed out')
    replay = calls(dict(operation='notify', key='book', text='Book closed'))
    assert (replay['replayed'], replay['status']) == (True, status)


def test_an_operator_turn_has_one_voice_its_reply(tmp_path):
    """Its final reply is sent, so it is offered no second channel to the operator."""
    refused = []
    def during(request):
        result = subprocess.run(['curl', '--silent', '--noproxy', '*', '--unix-socket', request.task_call_socket,
                                 '-H', 'Content-Type: application/json', '--data-binary', '@-',
                                 'http://localhost/task'],
                                input=json.dumps(dict(operation='notify', key='progress', text='Working on it')),
                                text=True, capture_output=True)
        refused.append(result.stdout)
        assert '- notify:' not in request.prompt
    service = _service(tmp_path, CallingCognition(during))
    result = _turn(service, 'notify')
    assert 'unknown operation' in refused[0]
    assert service._state.pending_result_receipts() == []
    assert result.transport_reply == 'Submitted and inspected.'


def test_notification_survives_crash_before_receipt_and_exact_replay(tmp_path, monkeypatch):
    state = StateDatabase(tmp_path / 'state.db')
    owner = state.open_conversation(ConversationId('telegram:owner'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'operator', 'work')
    calls = TaskCalls(state, turn.turn_id)
    original = state.save_result_receipt
    def crash(receipt):
        original(receipt)
        raise OSError('lost response after durable intent')
    monkeypatch.setattr(state, 'save_result_receipt', crash)
    request = dict(operation='notify', key='notice', text='A decision is needed.')
    with pytest.raises(OSError):
        calls(request)
    fresh = StateDatabase(state.path)
    recovered = TaskCalls(fresh, turn.turn_id)(request)
    assert recovered['accepted'] and recovered['replayed']
    assert len(fresh.pending_result_receipts()) == 1
    with pytest.raises(ValueError, match='different text'):
        TaskCalls(fresh, turn.turn_id)(request | {'text': 'Changed intent'})


def test_rhythm_notification_is_bound_to_configured_owner_and_cannot_mutate_tasks(tmp_path):
    state = StateDatabase(tmp_path / 'state.db')
    owner = state.open_conversation(ConversationId('rhythm:sleep'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'rhythm:sleep:1', 'harness:rhythm', 'work')
    calls = TaskCalls(state, turn.turn_id, notify_owner='telegram:world')
    receipt = calls(dict(operation='notify', key='notice', text='Sleep needs help.'))
    assert receipt['owner'] == 'telegram:world' and receipt['source_id'] == str(turn.turn_id)
    with pytest.raises(ValueError, match='only notify'):
        calls(submission())
    with pytest.raises(ValueError, match='incorrect fields'):
        calls(dict(operation='notify', key='notice', text='Sleep needs help.', owner='telegram:elsewhere'))


@pytest.mark.parametrize('operation', ['list', 'show'])
def test_task_reads_do_not_block_provider_binding(tmp_path, monkeypatch, operation):
    """A slow accepted-task Git read must not own SQLite's writer slot."""
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event
    from time import monotonic
    from steward_harness.kernel import Dispatch

    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    owner = state.open_conversation(ConversationId('telegram:owner'),
                                    provider='codex', profile='balanced')
    other = state.open_conversation(ConversationId('telegram:other'),
                                    provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'operator', 'work')
    calls = TaskCalls(state, turn.turn_id)
    receipt = calls(submission())
    entered, release = Event(), Event()
    original = state.tasks.refs if operation == 'list' else state.tasks.read

    def slow_read(*args, **kwargs):
        entered.set()
        assert release.wait(15), 'test did not release Git reader'
        return original(*args, **kwargs)

    monkeypatch.setattr(state.tasks, 'refs' if operation == 'list' else 'read', slow_read)
    request = {'operation': operation}
    if operation == 'show':
        request['task_id'] = receipt['task_id']
    dispatch = Dispatch(1, state.attempts)
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(calls, request)
        try:
            assert entered.wait(5)
            started = monotonic()
            dispatch.submit(Attempt('bind'), lambda: state.bind_conversation_provider(
                other.conversation_id, 'codex', 'independent-session',
                expected_generation=other.generation))
            # Wait for the worker, then exercise the daemon's fault boundary.
            _, job = dispatch._inflight['bind']
            assert wait([job], timeout=7).done
            elapsed = monotonic() - started
            print(f'{operation}: provider bind worker finished after {elapsed:.3f}s with Git blocked')
            dispatch.reap()
            assert not reading.done()
            assert state.lineage(other.conversation_id).provider_session_id == 'independent-session'
        finally:
            release.set()
            dispatch.stop()
        result = reading.result(timeout=5)
        assert result['operation'] == operation


@pytest.mark.parametrize('operation', ['list', 'show'])
@pytest.mark.parametrize('invalidate', ['interrupt', 'rotate'])
def test_task_reads_reject_expired_execution(tmp_path, operation, invalidate):
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    owner = state.open_conversation(ConversationId('telegram:owner'),
                                    provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'operator', 'work')
    calls = TaskCalls(state, turn.turn_id)
    receipt = calls(submission())
    request = {'operation': operation}
    if operation == 'show':
        request['task_id'] = receipt['task_id']
    with pytest.raises(ValueError, match='controller-accepted'):
        calls(request | {'source_id': 'unknown'})
    if invalidate == 'interrupt':
        state.interrupt_turn(turn.turn_id, 'execution ended')
    else:
        state.bind_conversation_provider(owner.conversation_id, 'claude', 'replacement')
    with pytest.raises(ValueError, match='active execution'):
        calls(request)


def test_telegram_capability_uses_bound_conversation(tmp_path):
    seen = []
    def during(request):
        receipt = call(request.task_call_socket, operation='telegram', action='info', key='inspect', text='')
        assert receipt['accepted']
    service = _service(tmp_path, CallingCognition(during))
    service._telegram_admin = lambda scope, request: seen.append((scope, request)) or {'accepted': True}
    _turn(service, 'cosmetics')
    assert seen[0][0] == 'telegram:chat:topic'


def test_rhythm_can_inspect_only_its_notification_owners_tasks(tmp_path):
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    mine, _ = state.tasks.create(TaskSpec('app', 'Owned work', 'Read me'), owner='telegram:0')
    other, _ = state.tasks.create(TaskSpec('app', 'Other work', 'Private'), owner='telegram:99')
    owner = state.open_conversation(ConversationId('rhythm:review'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'review:1', 'harness:rhythm', 'review')
    calls = TaskCalls(state, turn.turn_id, notify_owner='telegram:0')
    assert [r['task_id'] for r in calls({'operation': 'list'})['tasks']] == [str(mine)]
    assert calls({'operation': 'show', 'task_id': str(mine)})['brief'] == 'Read me'
    with pytest.raises(ValueError, match='does not own'):
        calls({'operation': 'show', 'task_id': str(other)})
    with pytest.raises(ValueError, match='only notify'):
        calls(dict(operation='answer', key='no', task_id=str(mine), text='Continue'))


def test_an_ownerless_rhythm_is_given_no_tool_and_told_nothing_is_sent(tmp_path):
    """Its prompt said nothing it writes is sent while its tool still described notify."""
    seen, receipts = [], []

    def during(request):
        seen.append(request)
        if request.task_call_socket:
            receipts.append(call(request.task_call_socket, operation='notify', key='k', text='Hello'))
    from steward_harness.git_transport import ControllerGitTransport
    from steward_harness.references import References
    service = _service(tmp_path, CallingCognition(during))
    # The daemon hands every service a reference reader; this instance has a
    # configured repository, so the reader can resolve something.
    service._references = References(repositories={'app': ControllerGitTransport(
        tmp_path / 'controller.db', 'app', 'https://github.com/example/app.git', 'main')})
    # Configured to drive tasks, it still has no owner to drive them for.
    service.run_turn(transport='rhythm', transport_key='quiet', source_event_key='tick',
                     operator_id='harness:rhythm', text='Run', drive_tasks=True)
    service.run_turn(transport='rhythm', transport_key='owned', source_event_key='tick',
                     operator_id='harness:rhythm', text='Run', notify_owner='telegram:5')
    alone, owned = seen
    assert alone.task_call_socket is None and alone.task_call_operations == ()
    assert 'no configured\nowner' in alone.prompt and 'steward_tasks' not in alone.prompt
    assert owned.task_call_operations == ('notify', 'list', 'show', 'cite')
    assert 'operation="cite"' in owned.prompt
    assert 'notify (key, text)' in _tool_description(owned.task_call_operations)
    assert [receipt['owner'] for receipt in receipts] == ['telegram:5']


def test_ownerless_rhythm_cannot_read_unowned_tasks(tmp_path):
    state = StateDatabase(tmp_path / 'state.db')
    owner = state.open_conversation(ConversationId('rhythm:quiet'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'quiet:1', 'harness:rhythm', 'quiet')
    with pytest.raises(ValueError, match='no task inspection owner'):
        TaskCalls(state, turn.turn_id)({'operation': 'list'})


def test_driving_rhythm_admits_to_topic_and_replays_across_runs(tmp_path):
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    owner = state.open_conversation(ConversationId('rhythm:drive'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'drive:1', 'harness:rhythm', 'work')
    calls = TaskCalls(state, turn.turn_id, notify_owner='telegram:0', drive_tasks=True)
    receipt = calls(submission())
    task_id = TaskId(receipt['task_id'])
    assert state.tasks.get(task_id).owner == 'telegram:0'
    state.tasks.create(TaskSpec('app', 'Waiting', 'Needs evidence'), task_id=TaskId('task-waiting'),
                       owner='telegram:0')
    from test_conversations import close_task_slice
    close_task_slice(state, TaskId('task-waiting'), 'ask', detail='Evidence?')
    answer = dict(operation='answer', key='evidence', task_id='task-waiting', text='Verified evidence')
    assert calls(answer)['accepted']
    assert calls(answer)['replayed']
    state.tasks.create(TaskSpec('app', 'Blocked', 'Needs repair'), task_id=TaskId('task-blocked'),
                       owner='telegram:0', hold='blocked', reason='Unavailable')
    assert calls(dict(operation='retry', key='repair', task_id='task-blocked', text='Now available'))['accepted']
    assert calls(dict(operation='note', key='detail', task_id=str(task_id), text='Relevant context'))['accepted']
    assert state.tasks.get(TaskId('task-waiting')).status.value == 'queued'
    # New invocation has a new source, but stable intent produces no duplicate task.
    state.interrupt_turn(turn.turn_id, 'Parent interrupted after accepted calls')
    later, _ = state.start_turn(owner.conversation_id, 'drive:2', 'harness:rhythm', 'work')
    again = TaskCalls(state, later.turn_id, notify_owner='telegram:0', drive_tasks=True)
    assert again(submission()) == receipt | {'replayed': True}
    assert len(again({'operation': 'list'})['tasks']) == 3
    with pytest.raises(ValueError, match='different request'):
        again(submission() | {'brief': 'Changed'})


def test_driving_rhythm_cannot_cross_authority_or_undo_cancellation(tmp_path):
    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app'}
    owner = state.open_conversation(ConversationId('rhythm:drive'), provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'drive:1', 'harness:rhythm', 'work')
    calls = TaskCalls(state, turn.turn_id, notify_owner='telegram:0', drive_tasks=True)
    for name, task_owner in [('other', 'telegram:24'), ('unowned', None)]:
        task_id, _ = state.tasks.create(TaskSpec('app', name, 'Work'), owner=task_owner)
        with pytest.raises(ValueError, match='does not own'):
            calls(dict(operation='answer', key=name, task_id=str(task_id), text='Proceed'))
    with pytest.raises(ValueError, match='not authorized'):
        calls(submission() | {'repository': 'private'})
    task_id, _ = state.tasks.create(TaskSpec('app', 'Cancelled', 'Work'), owner='telegram:0')
    state.tasks.cancel(task_id, 'Operator stopped', source='operator:stop')
    with pytest.raises(ValueError, match='cancelled'):
        calls(dict(operation='retry', key='resume', task_id=str(task_id), text='Proceed'))
    with pytest.raises(ValueError, match='only notify'):
        calls(dict(operation='cancel', key='stop', task_id=str(task_id), text='Stop'))
    with pytest.raises(ValueError, match='only notify'):
        TaskCalls(state, turn.turn_id, drive_tasks=True)(submission())


def test_bridge_names_the_failure_when_the_socket_is_unreachable():
    # A provider outside the controller's mount namespace sees no socket at all.
    import uuid
    from steward_harness.runtime.task_call_mcp import CLIENT
    request = dict(jsonrpc='2.0', id=1, method='tools/call',
                   params=dict(name='task', arguments=dict(operation='list')))
    missing = f'/tmp/steward-missing-{uuid.uuid4().hex[:8]}/call.sock'  # AF_UNIX paths are short
    result = subprocess.run(['python3', '-c', CLIENT, missing, 'list'],
                            input=json.dumps(request) + '\n', text=True, capture_output=True, check=True)
    reply = json.loads(result.stdout)['result']
    assert reply['isError']
    assert 'No such file or directory' in reply['content'][0]['text']


def test_no_harness_text_names_the_retired_reply_markers():
    """Nothing parses TASK_PROPOSAL or TASK_ACTION, so nothing tells a model about them."""
    import steward_harness
    package = Path(steward_harness.__file__).parent
    for source in (*package.rglob('*.py'), *package.rglob('*.md')):
        text = source.read_text()
        assert 'TASK_PROPOSAL' not in text and 'TASK_ACTION' not in text, source


def test_the_bundled_reflection_skill_names_no_rhythm_of_its_own():
    """The harness ships no rhythm; the instance's procedure names the pass."""
    import steward_harness
    skill = (Path(steward_harness.__file__).parent / 'skills/steward-reflection/SKILL.md').read_text()
    for heading in ('## light', '## sleep', '## rem'):
        assert heading not in skill
    assert 'light, sleep or REM' not in skill
    assert 'delivers your findings to the operator' not in skill


def _tool_description(operations):
    from steward_harness.runtime.task_call_mcp import CLIENT
    listing = subprocess.run(
        ['python3', '-c', CLIENT, '/nonexistent/call.sock', ','.join(operations)],
        input=json.dumps(dict(jsonrpc='2.0', id=1, method='tools/list')) + '\n',
        text=True, capture_output=True, check=True)
    [tool] = json.loads(listing.stdout)['result']['tools']
    assert tool['inputSchema']['properties']['operation']['enum'] == [
        name for name in ('submit', 'list', 'show', 'cite', 'answer', 'retry', 'note', 'cancel', 'query',
                          'notify', 'close', 'verdict', 'telegram', 'understanding') if name in operations]
    return tool['description']


def test_the_native_tool_describes_only_the_operations_its_run_was_offered():
    """One description served every kind of run and opened with Telegram sends."""
    rhythm = _tool_description(('notify', 'list', 'show'))
    task = _tool_description(('query', 'close', 'understanding'))
    review = _tool_description(('query', 'close', 'notify', 'verdict'))
    desk = _tool_description(('submit', 'list', 'show', 'answer', 'retry', 'note', 'cancel'))
    telegram = _tool_description(('telegram', *('submit', 'list', 'show', 'answer', 'retry', 'note', 'cancel')))
    for description in (rhythm, task, review, desk):
        assert 'telegram' not in description.lower()
    assert 'telegram (action, key, text)' in telegram and 'action=info' in telegram
    # What a send takes is the Telegram turn's own prompt text, stated once there.
    for description in (rhythm, task, review, desk, telegram):
        assert 'send_image' not in description and 'delivery_roots' not in description
        assert description.startswith('Operate on Steward tasks')
        assert 'same key' in description
    assert 'notify (key, text)' in rhythm and 'submit' not in rhythm and 'close' not in rhythm
    assert 'understanding (key, body, base)' in task and 'verdict' not in task and 'notify' not in task
    assert 'verdict (key, verdict=pass or fail)' in review and 'understanding' not in review
    assert 'submit (key, repository, title, brief)' in desk and 'query' not in desk


def test_observation_rooted_run_can_look_and_tell_but_not_steer(tmp_path):
    """A controller observation of a task result authorizes no new or resumed work.

    From 2026-11-12 the same loop ran in every organisation: a task stopped to
    ask, the controller observed the result into the owning topic, the topic's
    model answered through the live task tool, and the task ran again, every
    90 s, until its prompt hit the runtime cap and took the controller down.
    """
    from test_conversations import close_task_slice
    submitted = []

    def admit(request):
        submitted.append(call(request.task_call_socket, **submission())['task_id'])
    service = _service(tmp_path, CallingCognition(admit))
    _turn(service, 'ask', operator_id='operator')
    task = TaskId(submitted[0])
    close_task_slice(service._state, task, 'ask', detail='Which index?')
    assert service._state.tasks.get(task).status.value == 'waiting'

    offered = []

    def observe(request):
        offered.append(set(request.task_call_operations))
        url = request.task_call_socket
        for action in (dict(operation='answer', key='a', task_id=str(task), text='Package index'),
                       dict(operation='retry', key='r', task_id=str(task), text='Again'),
                       dict(operation='note', key='n', task_id=str(task), text='Context'),
                       submission('follow-up')):
            receipt = call(url, **action)
            assert receipt['accepted'] is False, action['operation']
            assert 'controller observation' in receipt['error']
        assert call(url, operation='show', task_id=str(task))['status'] == 'waiting'
        assert len(call(url, operation='list')['tasks']) == 1
    service._cognition = CallingCognition(observe)
    _turn(service, 'result', 'Harness task result', operator_id='harness:task-result')
    assert not offered[0] & {'submit', 'answer', 'retry', 'note'}
    assert {'list', 'show', 'cancel'} <= offered[0]
    assert service._state.tasks.get(task).status.value == 'waiting'
    assert len(service._state.tasks.all()) == 1

    def answer(request):
        receipt = call(request.task_call_socket, operation='answer', key='a', task_id=str(task),
                       text='Package index')
        assert receipt['accepted'] is True
    service._cognition = CallingCognition(answer)
    _turn(service, 'operator-answer', 'Package index', operator_id='operator')
    assert service._state.tasks.get(task).status.value == 'queued'


@pytest.mark.parametrize("operator_id, steers", [("operator", True), ("harness:task-result", False)])
def test_the_tool_description_offers_only_what_the_run_may_do(tmp_path, operator_id, steers):
    """An observation run is refused steering, so its prompt does not offer it."""
    prompts = []
    service = _service(tmp_path, CallingCognition(lambda request: prompts.append(request.prompt)))
    _turn(service, 'root', operator_id=operator_id)
    described = prompts[0].split('## Live task operations')[1]
    assert ('- submit:' in described) is steers
    assert ('- answer, retry, note, cancel:' in described) is steers
    assert ('- cancel: operation' in described) is not steers
    assert ('started by the controller' in described) is not steers
    assert '- show:' in described and '- list:' in described
    # Nothing the run cannot call is described, even to say it is refused.
    for refused in ('submit', 'answer resumes', 'retry resumes', 'note supplies'):
        assert (refused in described) is steers
    assert 'cancel withdraws work' in described
    # Without a Telegram capability there is no Telegram operation to list.
    assert 'telegram' not in described.lower() and '- notify' not in described


def test_only_a_telegram_turn_with_the_capability_is_shown_the_telegram_operation(tmp_path):
    prompts = []
    service = _service(tmp_path, CallingCognition(lambda request: prompts.append(
        (request.prompt, request.task_call_operations))))
    service._telegram_admin = lambda scope, request: {}
    _turn(service, 'telegram-root')
    service.run_turn(transport='desk', transport_key='desk', source_event_key='desk-root',
                     operator_id='operator', text='Please help')
    (telegram, telegram_operations), (desk, desk_operations) = prompts
    assert '- telegram: operation, action' in telegram and 'telegram' in telegram_operations
    assert 'telegram' not in desk.lower() and 'telegram' not in desk_operations


def test_listing_reads_the_store_once_however_many_tasks_it_holds(tmp_path, monkeypatch):
    """A listing is one snapshot, not one ref listing and one lock scan per task.

    With about 700 tasks and 500 task locks the per-task loop ran a minute
    with the task lease held, so the tool timed out and task intake deferred.
    """
    import steward_harness.task_store as task_store
    from steward_harness.task_lock import task_lock

    state = StateDatabase(tmp_path / 'state.db')
    state.tasks.repositories = {'app', 'gone'}
    owner = state.open_conversation(ConversationId('telegram:owner'),
                                    provider='codex', profile='balanced')
    turn, _ = state.start_turn(owner.conversation_id, 'event', 'operator', 'work')
    calls = TaskCalls(state, turn.turn_id)
    mine = [calls(submission(f'k{n}') | {'title': f'Task {n}'})['task_id'] for n in range(6)]
    state.tasks.create(TaskSpec('app', 'Theirs', 'Private'), owner='telegram:other')
    state.tasks.create(TaskSpec('gone', 'Unauthorized', 'Elsewhere'), owner='telegram:owner')
    state.tasks.repositories = {'app'}
    state.tasks.locks_root.mkdir(exist_ok=True)
    for task_id in mine:
        (state.tasks.locks_root / f'{task_id}.lock').touch()

    calls({'operation': 'list'})  # every record is now known by its revision
    git_calls, scans = [], []
    git, scan = state.tasks.git, task_store.locked_tasks
    monkeypatch.setattr(state.tasks, 'git', lambda *a, **k: git_calls.append(a[0]) or git(*a, **k))
    monkeypatch.setattr(task_store, 'locked_tasks',
                        lambda *a, **k: scans.append(a[1:]) or scan(*a, **k))
    observe, observed = state.tasks._observe, []
    monkeypatch.setattr(state.tasks, '_observe',
                        lambda records: observed.append(len(records)) or observe(records))
    with task_lock(state.tasks.locks_root, mine[0]):
        listed = calls({'operation': 'list'})
    assert observed == [len(mine)]  # another owner's task is never observed
    assert sorted(row['task_id'] for row in listed['tasks']) == sorted(mine)
    assert {row['task_id']: row['status'] for row in listed['tasks']}[mine[0]] == 'running'
    assert git_calls == ['for-each-ref']
    assert scans == [(None,)]

    scans.clear()
    assert state.tasks.get(TaskId(mine[1])).status.value == 'queued'
    assert scans == [([TaskId(mine[1])],)]  # one task probes one lock
    with task_lock(state.tasks.locks_root, mine[1]):
        assert state.tasks.get(TaskId(mine[1])).status.value == 'running'
