"""Native MCP stdio bridge; no authority or task state lives in the child."""

# Only the standard library: the provider identity need not import the controller
# installation, read its config, or open its state. Native CLIs launch this child
# outside their shell-tool sandbox, under the existing untrusted OS identity.
CLIENT = r'''
import http.client, json, socket, sys, urllib.request, urllib.error
class Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(sys.argv[1])
class Handler(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(Connection, request)
url = 'http://localhost/task'
OPERATIONS = ['submit', 'list', 'show', 'cite', 'answer', 'retry', 'note', 'cancel', 'query', 'notify', 'close', 'verdict', 'telegram', 'understanding']
# One sentence per operation, joined for the operations this run was offered:
# a run reads nothing about an operation it cannot call. What an action sends,
# and where, belongs to the prompt of the run that may send it.
DESCRIBED = {
    'telegram': 'telegram (action, key, text) acts in the configured Telegram chat; action=info with empty text returns the chat and the actions enabled; text is the description for set_description, or an absolute PNG/JPEG path beneath a delivery root for set_photo.',
    'notify': 'notify (key, text) durably queues a message to this run\'s owner; its final reply is recorded, not sent.',
    'submit': 'submit (key, repository, title, brief) admits a task in a configured repository.',
    'list': 'list returns the owner\'s tasks.',
    'show': 'show (task_id) returns one task with its brief and findings.',
    'cite': 'cite (reference; repository only for a commit in another configured repository) returns how to write a task id, turn id or commit hash for a person: its title or subject as Markdown, linked where a published destination is known.',
    'answer': 'answer (key, task_id, text) resumes waiting work.',
    'retry': 'retry (key, task_id, text) resumes blocked or cancelled work.',
    'note': 'note (key, task_id, text) adds context to a task.',
    'cancel': 'cancel (key, task_id, text) withdraws a task.',
    'query': 'query (repository, text) returns current accepted task ownership matching title words.',
    'understanding': 'understanding (key, body, base) saves this task\'s account immediately; base comes from the task prompt or the preceding account response.',
    'close': 'close (key, subject, disposition; question only for ask) records an explicit ask or continue, accepted only after successful native completion and writer teardown; successful completion itself needs no close call.',
    'verdict': 'verdict (key, verdict=pass or fail) records this review\'s verdict; final prose is never read as one.',
}
offered = set(sys.argv[2].split(','))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Handler())
for line in sys.stdin:
    message = {}
    try:
        message = json.loads(line)
        if 'id' not in message:
            continue
        method = message.get('method')
        if method == 'initialize':
            result = {'protocolVersion': message['params']['protocolVersion'],
                      'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'steward-tasks', 'version': '1'}}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            result = {'tools': [{'name': 'task',
                'description': ' '.join(['Operate on Steward tasks with the operations this run is authorized for.',
                    *(DESCRIBED[op] for op in OPERATIONS if op in offered),
                    'Mutations require a stable, distinct key per intent; retry an identical request with the same key. Accepted receipts survive parent failure.']),
                'inputSchema': {'type': 'object', 'required': ['operation'],
                    'properties': {'operation': {'type': 'string', 'enum': [op for op in OPERATIONS if op in offered]},
                        **{k: {'type': 'string'} for k in ['action', 'source_id', 'key', 'repository', 'title', 'brief', 'task_id', 'text', 'subject', 'question', 'body', 'base', 'reference']},
                        'disposition': {'type': 'string', 'enum': ['continue', 'idle', 'ask']},
                        'verdict': {'type': 'string', 'enum': ['pass', 'fail']}},
                    'additionalProperties': False}}]}
        elif method == 'tools/call' and message.get('params', {}).get('name') == 'task':
            data = json.dumps(message['params'].get('arguments', {})).encode()
            try:
                response = opener.open(urllib.request.Request(url, data=data,
                    headers={'Content-Type': 'application/json'}), timeout=120)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                receipt = json.loads(response.read())
            result = {'content': [{'type': 'text', 'text': json.dumps(receipt)}],
                      'isError': (receipt.get('accepted') is False and not receipt.get('pending')) or 'error' in receipt}
        else:
            print(json.dumps({'jsonrpc': '2.0', 'id': message['id'],
                'error': {'code': -32601, 'message': 'Unknown method or tool'}}), flush=True)
            continue
    except Exception as error:
        result = {'content': [{'type': 'text', 'text': f'Task call outcome unknown ({type(error).__name__}: {error}); retry the exact request with the same key using the current execution tool.'}], 'isError': True}
    print(json.dumps({'jsonrpc': '2.0', 'id': message.get('id'), 'result': result}), flush=True)
'''


def server_config(socket_path: str, operations: tuple[str, ...]) -> dict:
    """The child advertises only `operations`; the controller still judges each call."""
    return {"command": "python3", "args": ["-c", CLIENT, socket_path, ",".join(operations)]}


def codex_arguments(socket_path: str | None, operations: tuple[str, ...]) -> list[str]:
    import json
    if socket_path is None:
        return []
    return [argument for key, value in server_config(socket_path, operations).items()
            for argument in ("-c", f"mcp_servers.steward_tasks.{key}={json.dumps(value)}")]
