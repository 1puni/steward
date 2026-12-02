"""Live conversation calls; accepted task Git commits own mutation receipts."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
import os
import socket
import struct
import sys
import tempfile
import shutil
from pathlib import Path
from socketserver import UnixStreamServer
import uuid
import time
from http.server import BaseHTTPRequestHandler
from threading import Thread

from steward_harness.references import References
from steward_harness.state import ConversationId, TaskAction, TaskId, TaskSpec, TaskOriginKind, TaskStatus
from steward_harness.task_store import OfferRejected

logger = logging.getLogger(__name__)


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def rhythm_submissions(name):
    """The source prefix of every task a rhythm submitted, from either kind of run."""
    return "controller:task-call:" + _digest(f"rhythm:{name}:submit") + ":"


def notify_directive(owner):
    """How a run whose reply is only recorded reaches the owner the controller configured.

    The owner is a conversation id, ``<transport>:<key>``, which says where a
    notification lands. A run with none is told so instead of being handed a
    call that can only be refused.
    """
    if not owner:
        return ("Final replies from automatic runs are recorded only. This run has no configured\n"
                "owner, so nothing it writes is sent: keep findings in the final reply.")
    return f"""Final replies from automatic runs are recorded only. This run's owner is the
conversation {owner}. To notify it, call the native steward_tasks task tool with
operation="notify", key and text. Use a distinct key per message; retry an
identical request with the same key after a lost receipt. A receipt confirms
durable queuing, not transport completion; replaying the key reports the message's
current delivery status (queued, deferred, delivered or rejected). You may call
during execution. Without a working tool, keep findings in the final reply; they
will not be sent. Most runs should notify no one."""



#: Operations that admit, resume or redirect execution. Looking (list, show),
#: telling (notify, telegram) and withdrawing (cancel) are not among them.
STEERING = frozenset({"submit", "answer", "retry", "note"})
AUTOMATIC_STEERING_REFUSED = ("a controller observation cannot admit or resume work; only an "
                              "operator input, or a rhythm configured to drive tasks, may")


def delivery_status(state, receipt):
    """One word for where a queued notification stands."""
    if receipt.get("done"):
        return "rejected" if receipt.get("rejected") else "delivered"
    # Its owner's last delivery attempt did not succeed.
    return "deferred" if state.attempts.last(f"deliver:{receipt.get('owner')}") else "queued"


def queue_notification(state, *, owner, source, key, text, require_current=lambda: None):
    """The existing delivery receipt is the durable send intent and replay identity.

    Callers serialize acceptance and supply controller-resolved owner/source.
    Transport may still duplicate a send after losing its delivery receipt.
    """
    if not owner:
        raise ValueError("this run has no notification owner")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
        raise ValueError("key must be 1-128 ASCII letters, digits, or _ . : -")
    if not isinstance(text, str) or not text.strip() or len(text) > 12000:
        raise ValueError("notification text must contain 1-12000 characters")
    identity = "notify:" + _digest(json.dumps([str(owner), source, key]))
    receipt = state.result_receipt(identity)
    replayed = bool(receipt)
    if receipt:
        if receipt["result_text"] != text:
            raise ValueError("notification key already used with different text")
    else:
        require_current()
        receipt = {
            "owner": str(owner), "task_id": None, "source_key": identity,
            "notification_source": source, "key": key,
            "result_text": text, "reply": text, "done": False,
            "recorded_at": time.time(),
        }
        state.save_result_receipt(receipt)
    return {"operation": "notify", "accepted": True, "receipt": identity, "owner": str(owner),
            "source_id": source, "replayed": replayed, "status": delivery_status(state, receipt)}


class TaskCalls:
    """Authority is captured by the controller, never supplied by the caller."""

    def __init__(self, state, turn_id, *, cancel=lambda _execution: False, notify_owner=None,
                 telegram_admin=None, drive_tasks=False, reply_delivered=False, references=None):
        self.state = state
        # Offered only when something can resolve for this run.
        self.references = references if references is not None and references.resolves else None
        self.telegram_admin = telegram_admin
        self.cancel = cancel
        self.turn_id = str(turn_id)
        with state.connect() as connection:
            row = connection.execute("SELECT * FROM turns WHERE turn_id=? AND state='running'",
                                     (str(turn_id),)).fetchone()
        if row is None:
            raise ValueError("task calls require a running conversation")
        self.owner = ConversationId(row["conversation_id"])
        self.notify_owner = notify_owner if self.owner.kind == "rhythm" else str(self.owner)
        # One voice per run: a run whose final reply is delivered has no second
        # channel to its owner. Only a run whose reply is recorded may notify,
        # and only an owner it has: a rhythm configured with none is not
        # offered a call that could only be refused.
        self.notifies = not reply_delivered and bool(self.notify_owner)
        self.drive_tasks = drive_tasks and self.owner.kind == "rhythm" and bool(self.notify_owner)
        self.task_owner = ConversationId(self.notify_owner) if self.owner.kind == "rhythm" and self.notify_owner else self.owner
        self.operator_id = row["operator_id"]
        self.generation = state.lineage(self.owner).generation

    def _owned(self, task_id, operator_id=None):
        operator_id = self.operator_id if operator_id is None else operator_id
        try:
            task = self.state.tasks.get(TaskId(task_id))
        except (LookupError, PermissionError):
            raise ValueError("this conversation does not own that task") from None
        if not self._owns(task, operator_id):
            raise ValueError("this conversation does not own that task")
        return task

    def _owns(self, task, operator_id):
        owner = self.notify_owner if self.owner.kind == "rhythm" else str(self.owner)
        return task.owner == owner or (
            task.owner is None and self.owner.kind != "rhythm" and not operator_id.startswith("harness:"))

    @property
    def operations(self):
        """Exactly the operations `__call__` accepts for this run."""
        rhythm = self.owner.kind == "rhythm"
        # A run the controller started by observing its own task result may
        # look and tell, never admit or resume work. On 2026-11-14 a topic's
        # model answered 67 such observations in a row and the task ran every
        # 90 s until its prompt hit the request cap; the same loop ran in
        # every organisation. A live operator input arriving during the run
        # still authorizes steering through its own source_id.
        automatic = self.operator_id.startswith("harness:")
        steer = (not rhythm and not automatic) or self.drive_tasks
        inspect = not rhythm or bool(self.notify_owner)
        offered = {"telegram": self.owner.kind == "telegram" and self.telegram_admin is not None,
                   "notify": self.notifies, "submit": steer, "list": inspect, "show": inspect,
                   "cite": self.references is not None,
                   "answer": steer, "retry": steer, "note": steer, "cancel": not rhythm}
        return tuple(operation for operation, offered in offered.items() if offered)

    @staticmethod
    def _summary(task):
        return dict(task_id=str(task.task_id), repository=task.repository,
                    title=task.title, status=task.status.value, revision=task.revision,
                    reason=task.reason)

    def __call__(self, request):
        result = self._accepted(request)
        # A published-history lookup reads the controller's Git mirrors, which
        # can be slow. It runs here, after the task-store lease is released:
        # every other task-store user waits at most five seconds for that lease.
        return result() if callable(result) else result

    def _accepted(self, request):
        """The operation's result, or a read to make once the lease is released."""
        if not isinstance(request, dict):
            raise ValueError("request must be an object")
        operation = request.get("operation")
        fields = {
            "telegram": {"operation", "action", "key", "text"},
            "notify": {"operation", "key", "text"},
            "submit": {"operation", "key", "repository", "title", "brief"},
            "list": {"operation"}, "show": {"operation", "task_id"},
            "cite": {"operation", "reference"},
            **{kind: {"operation", "key", "task_id", "text"}
               for kind in ("answer", "retry", "note", "cancel")},
        }
        if not self.notifies:
            fields.pop("notify")
        if self.references is None:
            fields.pop("cite")
        # A commit may name the configured repository that owns it.
        optional = {"source_id", "repository"} if operation == "cite" else {"source_id"}
        if not isinstance(operation, str) or operation not in fields or set(request) - optional != fields[operation]:
            raise ValueError("unknown operation or incorrect fields")
        if not all(isinstance(value, str) for value in request.values()):
            raise ValueError("fields must be strings")
        if self.owner.kind == "rhythm" and operation not in {"notify", "list", "show", "cite"}:
            if not self.drive_tasks or operation not in {"submit", "answer", "retry", "note"}:
                raise ValueError("rhythms may only notify or inspect their owner's tasks unless drive_tasks enables submit/answer/retry/note")
        if self.owner.kind == "rhythm" and operation in {"list", "show"} and not self.notify_owner:
            raise ValueError("this rhythm has no task inspection owner")
        tasks = self.state.tasks
        # Observations validate against a SQLite snapshot; slow Git reads must
        # not reserve the writer needed by unrelated provider session binds.
        with self.state.connect(write=operation not in {"list", "show", "cite"}) as connection, tasks.lease:
            context_id = request.get("source_id", self.turn_id)
            context = connection.execute("SELECT * FROM turns WHERE turn_id=? AND conversation_id=?",
                                         (context_id, str(self.owner))).fetchone()
            if context is None or (context["execution_turn_id"] is not None
                                   and context["input_disposition"] != "accepted"):
                raise ValueError("source must be a controller-accepted input to this conversation")
            operator_id = context["operator_id"]

            root = connection.execute("SELECT * FROM turns WHERE turn_id=?", (self.turn_id,)).fetchone()
            lineage = self.state._lineage_in(connection, str(self.owner))
            if (root is None or root["state"] != "running" or lineage is None
                    or (root["generation"] is None and lineage.generation != self.generation)
                    or (root["generation"] is not None and
                        (root["generation"] != lineage.generation or root["provider"] != lineage.provider
                         or root["provider_session_id"] != lineage.provider_session_id))):
                raise ValueError("task capability no longer belongs to the active execution")

            def require_current_source():
                if context_id != self.turn_id and context["execution_turn_id"] != self.turn_id:
                    raise ValueError("source is not an input to this execution; only exact accepted retries may use old sources")
                if "source_id" not in request and connection.execute(
                        "SELECT 1 FROM turns WHERE execution_turn_id=? LIMIT 1", (self.turn_id,)).fetchone():
                    raise ValueError("mixed-input execution requires an explicit source_id")

            if operation == "telegram":
                require_current_source()
                if self.owner.kind != "telegram" or self.telegram_admin is None:
                    raise ValueError("Telegram administration is unavailable to this run")
                return self.telegram_admin(str(self.owner), request)
            if operation == "notify":
                return queue_notification(self.state, owner=self.notify_owner,
                                          source=context_id, key=request["key"], text=request["text"],
                                          require_current=require_current_source)
            if operation in {"list", "show", "cite"}:
                require_current_source()
            if operation == "cite":
                reference = request["reference"]
                if References.names_evidence(reference):
                    # Authorized above; the read itself needs no task-store state.
                    return functools.partial(self.references.evidence, reference, request.get("repository"))
                if "repository" in request:
                    raise ValueError("repository names where a commit is; a task needs none")
                if self.owner.kind == "rhythm" and not self.notify_owner:
                    raise ValueError("this rhythm has no task inspection owner")
                try:
                    task_id = tasks.resolve(reference)
                except (LookupError, ValueError):
                    # Unknown, malformed and another owner's are one refusal.
                    raise ValueError("this conversation does not own that task") from None
                return self.references.task(self._owned(str(task_id), operator_id))
            if operation == "list":
                # One snapshot: reading each task alone listed every ref and
                # probed every task lock once per task, a minute for 700 tasks
                # with the task lease held throughout.
                found = tasks.readable(lambda task: self._owns(task, operator_id))
                newest = sorted(found, key=lambda task: task.updated_at, reverse=True)[:200]
                return {"operation": operation, "tasks": [self._summary(task) for task in newest],
                        "truncated": len(found) > 200}
            if operation == "show":
                task = self._owned(request["task_id"], operator_id)
                return {"operation": operation, **self._summary(task),
                        "brief": tasks.read(task.task_id)[2], "findings": task.findings}
            key = request["key"]
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
                raise ValueError("key must be 1-128 ASCII letters, digits, or _ . : -")
            # Stable across executions of the same conversation, distinct per intent.
            scope = "submit" if operation == "submit" else request["task_id"]
            identity = "controller:task-call:" + _digest(str(self.owner) + ":" + scope) + ":" + _digest(key) + ":"
            task_id = (TaskId("task-" + uuid.uuid5(uuid.NAMESPACE_URL, identity).hex)
                       if operation == "submit" else TaskId(request["task_id"]))
            fingerprint = identity + _digest(json.dumps(request, sort_keys=True, ensure_ascii=True))
            source = fingerprint + ":" + context_id
            if operation == "submit":
                if request["repository"] not in (tasks.repositories or ()):
                    raise ValueError("repository work is not authorized")
            else:
                task = self._owned(request["task_id"], operator_id)
                if self.owner.kind == "rhythm" and operation == "retry" and task.status is TaskStatus.CANCELLED:
                    raise ValueError("a rhythm cannot resume cancelled work")
            # Search only accepted task first-parent histories: native work cannot
            # forge a controller receipt. No receipt database or second registry.
            try:
                revision, definition, _ = tasks.read(task_id)
            except LookupError:
                history = ""
            else:
                self._owned(str(task_id), operator_id)
                history = tasks.git("log", "--first-parent", "--fixed-strings",
                                    "--grep=Steward-Source: " + identity,
                                    "--format=%H %(trailers:key=Steward-Source,valueonly)",
                                    *tasks._history(revision, definition))
            for line in history.splitlines():
                revision, _, prior = line.partition(" ")
                if prior.startswith(identity):
                    if prior.rsplit(":", 1)[0] != fingerprint:
                        raise ValueError("operation key already used with a different request")
                    if operation == "submit":
                        lineage = self.state._lineage_in(connection, str(self.owner))
                        self.state._open_in(connection, str(ConversationId.for_task(task_id)),
                                            provider=lineage.provider, profile=lineage.profile)
                    if operation == "cancel" and tasks.cancelled(task_id):
                        self.cancel(str(ConversationId.for_task(task_id)))
                    return dict(operation=operation, key=key, task_id=str(task_id),
                                revision=revision, accepted=True, replayed=True)
            if operation in STEERING and operator_id.startswith("harness:") and not self.drive_tasks:
                raise ValueError(AUTOMATIC_STEERING_REFUSED)
            require_current_source()
            if operation == "submit":
                lineage = self.state._lineage_in(connection, str(self.owner))
                self.state._insert_task(connection, TaskSpec(repository=request["repository"],
                    title=request["title"], brief=request["brief"]), task_id=task_id,
                    source=source, kind=TaskOriginKind.CONVERSATION, origin_ref=None,
                    conversation_id=self.task_owner, provider=lineage.provider, profile=lineage.profile)
            else:
                task_id = TaskId(request["task_id"])
                _, rejection = self.state._apply_task_action(
                    self.task_owner, operator_id,
                    TaskAction(task_id, operation, request["text"]), source=source,
                    automated_steering=self.drive_tasks)
                if rejection:
                    raise ValueError(rejection)
            if operation == "cancel":
                self.cancel(str(ConversationId.for_task(task_id)))
            return dict(operation=operation, key=key, task_id=str(task_id),
                        revision=tasks.read(task_id)[0], accepted=True, replayed=False)


class TaskCallServer:
    """A revocable execution capability for the native MCP stdio bridge."""

    def __init__(self, calls):
        self._invocation = None
        self._notifies = calls.notifies
        self.operations = calls.operations
        def authorized(connection):
            if self._invocation is None:
                return False
            # Linux's kernel supplies the connecting PID, never the caller JSON.
            if hasattr(socket, "SO_PEERCRED"):
                pid, _uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            elif sys.platform == "darwin":
                # Darwin sys/un.h: SOL_LOCAL=0, LOCAL_PEERPID=2. Python does
                # not expose these constants on every supported interpreter.
                pid = struct.unpack("i", connection.getsockopt(0, 2, 4))[0]
            else:
                return False
            session, unit = self._invocation
            try:
                if unit is not None:
                    return f"0::/system.slice/{unit}" in Path(f"/proc/{pid}/cgroup").read_text().splitlines()
                return os.getsid(pid) == session
            except (OSError, ProcessLookupError):
                return False

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass  # No request logging from native task calls.

            def do_POST(self):
                if self.path != "/task" or not authorized(self.connection):
                    self.reply(403, {"accepted": False, "error": "task tool does not belong to this native invocation"})
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 1_600_000:
                        raise ValueError("request must contain 1-1600000 bytes")
                    request = json.loads(self.rfile.read(size))
                    result = calls(request)
                    status = 200
                except (ValueError, LookupError, PermissionError) as error:
                    result, status = {"accepted": False, "error": str(error)}, 400
                except Exception as error:
                    # The commit may already exist. Never label an ambiguous
                    # failure as a rejection; exact retry finds the Git receipt.
                    logger.warning("task call outcome unknown: %s: %s", type(error).__name__, error)
                    result, status = {"accepted": None, "error": "operation outcome unknown; retry the exact request"}, 503
                self.reply(status, result)

            def reply(self, status, result):
                body = json.dumps(result).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # Accepted Git survives a lost reply.

            def setup(self):
                super().setup()
                self.connection.settimeout(5)

        # Executions run as transient units under PID 1 (runtime.ownership),
        # outside this service's mount namespace, so a PrivateTmp /tmp here is
        # not theirs. /run is the host's, as for their invocation scratch.
        host = os.geteuid() == 0 and Path("/run/systemd/system").is_dir()
        self.directory = tempfile.mkdtemp(prefix="steward-task-", dir="/run" if host else "/tmp")
        os.chmod(self.directory, 0o755)
        self.path = str(Path(self.directory) / "call.sock")
        self.server = UnixStreamServer(self.path, Handler)
        os.chmod(self.path, 0o666)  # Peer invocation checks, not shared-UID secrecy.
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        self.thread.start()

    def bind(self, pid: int, unit: str | None):
        """Only a controller process-launch callback selects this invocation."""
        self._invocation = (os.getsid(pid), unit)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        shutil.rmtree(self.directory)

    @property
    def prompt(self):
        """Describe exactly `operations`: what the run cannot call is not mentioned."""
        offered = self.operations
        steer = "submit" in offered
        steering = [name for name in ("answer", "retry", "note", "cancel") if name in offered]
        arguments = [line for name, line in (
            ("telegram", "- telegram: operation, action (info/set_photo/set_description), key, text\n"
                         "  (configured chat only; text is a description, absolute photo path, or empty for info;\n"
                         "   cosmetic changes must be enabled by the controller and requested by the operator)"),
            ("submit", "- submit: operation, key, repository, title, brief"),
            ("show", "- show: operation, task_id"),
            ("list", "- list: operation"),
        ) if name in offered]
        if steering:
            arguments.append("- " + ", ".join(steering) + ": operation, key, task_id, text")
        effects = {"answer": "answer resumes waiting work", "retry": "retry resumes blocked/cancelled work",
                   "note": "note supplies context", "cancel": "cancel withdraws work"}
        paragraphs = ["## Live task operations\n"
                      "Use the native steward_tasks task tool during this execution. Arguments:\n"
                      + "\n".join(arguments)]
        if not steer:
            paragraphs.append("This run was started by the controller, not by an operator input: it may inspect\n"
                              "and cancel tasks. It cannot admit or resume work.")
        paragraphs.append(
            "All fields are strings. Include source_id naming the controller-provided input\n"
            "that authorizes the operation: the initial Turn id or a live incoming source_id.\n"
            "The controller resolves its speaker and requires accepted delivery; sender claims\n"
            "are not authority. Omission means the initial input only in an unmixed execution.\n"
            "With multiple inputs, source_id is required. A new call cannot use an old source;\n"
            "only an exact already-accepted retry may do so. Use only configured repositories\n"
            "and authorized work.\n"
            "Use a distinct descriptive key for each independent intent (1-128 letters, digits,\n"
            "_ . : -). Keep the SAME key and EXACT request on retries, including after a lost\n"
            "receipt or execution restart.")
        if steer:
            paragraphs.append(
                "Submission keys belong to this conversation across executions; steering keys are "
                "scoped to the target task within this conversation.\n"
                "Call submit repeatedly for independent work without waiting for completion or a\n"
                "new operator message. Each accepted response names its durable task_id and Git\n"
                "revision immediately. A failed/unknown call is not evidence of admission: retry\n"
                "the same request.")
        paragraphs.append("; ".join(["Show/list inspect your tasks", *(effects[name] for name in steering)]) + ".")
        if steer:
            paragraphs.append(
                "Accepted operations survive this conversation's failure, cancellation and world\n"
                "acceptance failure. Parent cancellation does not cancel admitted tasks."
                # A rhythm's results go to its owner, which its own prompt says.
                + ("" if self._notifies else
                   " Results return to this conversation through the normal result delivery path."))
        paragraphs.append("The tool capability expires when execution ends. Use the newly supplied tool after restart.")
        return "\n".join(paragraphs) + "\n"


class TaskExecutionCalls:
    """Task-scoped calls; the native invocation supplies no owner or authority."""

    def __init__(self, state, task_id, repositories, *, telegram_admin=None, drive_tasks=False,
                 references=None):
        from steward_harness.task_query import OwnershipCalls
        self.state = state
        self.task_id = task_id
        self.telegram_admin = telegram_admin
        task = state.tasks.get(task_id)
        self.owner = task.owner
        self.understanding = not task.procedure
        self.baseline = task.revision
        # A task's result is its report. Only a rhythm's task, whose finished
        # result is recorded rather than sent, speaks to its owner by notify,
        # when its rhythm has one.
        recorded = bool(task.procedure and task.procedure.event.startswith("rhythm:"))
        self.notifies = recorded and bool(self.owner)
        # The controller's config decides; the rhythm, not this run, owns the keys.
        self.rhythm = task.procedure.event.split(":")[1] if recorded else None
        self.drive_tasks = bool(drive_tasks and self.rhythm and self.owner)
        # A person reads an ordinary task's findings, and what a rhythm's run
        # notifies its owner or publishes from its worktree. A review's
        # findings are read by its gate, and a read-only rhythm run with no
        # owner writes nothing anyone reads.
        read = not task.procedure or (recorded and (bool(self.owner) or not task.read_only))
        self.references = references if read and references is not None and references.resolves else None
        self.repository = task.repository
        self.repositories = set(repositories)
        # Only a repository review has a verdict for anything to read.
        self.judges = task.read_only and task.procedure.workdir is None
        self.query = OwnershipCalls(state.tasks, task_id, repositories)
        self.start_writer()

    @property
    def operations(self):
        """Exactly the operations `__call__` accepts for this execution."""
        offered = {"query": True, "close": True, "understanding": self.understanding,
                   "notify": self.notifies, "submit": self.drive_tasks, "verdict": self.judges,
                   "cite": self.references is not None,
                   "telegram": self.telegram_admin is not None and bool(self.owner)
                   and ConversationId(self.owner).kind == "telegram"}
        return tuple(operation for operation, offered in offered.items() if offered)

    def start_writer(self, *, baseline=None):
        """A replacement native invocation cannot inherit pending closure intent."""
        if baseline is not None:
            self.baseline = baseline
        self.execution = uuid.uuid4().hex
        self.intent = None
        self.conflicted = False
        self.revision = None
        self.verdict = None
        self.verdict_conflicted = False

    def closure(self, findings):
        """Resolve only after the native writer and its descendants are torn down.

        Call only after successful cognition: adapters validate correlated native
        completion and containment. Process exit or a lost execution is not success.
        Explicit ask/continue remains necessary until native questions and ongoing
        work have a controller mapping. Final prose never selects disposition.
        """
        from dataclasses import replace
        from steward_harness.landing.checkpoint import TickClosure
        if self.conflicted:
            raise ValueError("conflicting close operations")
        decision = self.intent[1] if self.intent else TickClosure(
            "steward: complete native task execution", "idle")
        verdict = None if self.verdict is None or self.verdict_conflicted else self.verdict[1]
        return replace(decision, findings=findings or "", verdict=verdict)

    def _verdict(self, request):
        if not self.judges:
            raise ValueError("only a read-only repository review records a verdict")
        if (set(request) != {"operation", "key", "verdict"}
                or not all(isinstance(value, str) for value in request.values())
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request["key"])
                or request["verdict"] not in {"pass", "fail"}):
            raise ValueError("verdict requires key and verdict=pass or verdict=fail")
        if self.verdict_conflicted:
            raise ValueError("verdicts conflicted; this review fails")
        if self.verdict is not None and self.verdict[0] != request:
            # Two answers are no answer, and no answer is a failed review.
            self.verdict_conflicted = True
            raise ValueError("conflicting verdicts; this review fails")
        replayed = self.verdict is not None
        self.verdict = (dict(request), request["verdict"])
        return {"operation": "verdict", "pending": True, "accepted": False,
                "task_id": str(self.task_id), "execution": self.execution,
                "key": request["key"], "verdict": request["verdict"], "replayed": replayed,
                "message": "Verdict recorded for this execution only. It counts once the native turn completes and its evidence commits."}

    def _understanding(self, request):
        required = {"operation", "key", "body", "base"}
        if (not self.understanding or set(request) != required
                or not all(isinstance(value, str) for value in request.values())):
            raise ValueError("ordinary task understanding requires key, body and base")
        key, body = request["key"], request["body"]
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
            raise ValueError("invalid understanding key")
        if not body.strip() or len(body.encode("utf-8")) > 256 * 1024:
            raise ValueError("account body must contain 1-262144 UTF-8 bytes")
        if re.match(r"---\n.*?\n---(?:\n|$)", body.lstrip(), re.S):
            raise ValueError("task authority is not offerable; supply body without frontmatter")
        identity = hashlib.sha1(json.dumps(["understanding", str(self.task_id), key]).encode()).hexdigest()
        tasks = self.state.tasks
        try:
            revision, created = tasks.accept_understanding(
                self.task_id, identity, request["base"], body)
        except OfferRejected as error:
            result = dict(operation="understanding", key=key, accepted=False, error=str(error))
            if error.revision:
                result.update(base=error.revision, account=tasks.read(self.task_id, error.revision)[2],
                              changes=error.changes)
            return result
        # Replay recovers only this request's accepted revision, never a newer
        # task tip whose account or inputs this writer has not reconciled.
        if created or tasks.git("rev-parse", revision + "^1") == self.baseline:
            self.baseline = revision
        return dict(operation="understanding", key=key, task_id=str(self.task_id),
                    accepted=True, replayed=not created, revision=revision, base=revision)

    def _close(self, request):
        from steward_harness.landing.checkpoint import TickClosure
        if self.conflicted:
            raise ValueError("close intent is conflicted; work will be retained without publication")
        if self.intent is not None and self.intent[0] != request:
            self.conflicted = True
            raise ValueError("conflicting close intents; no disposition will be accepted")
        required = {"operation", "key", "subject", "disposition"}
        if (not required <= set(request) or set(request) - required - {"question"}
                or not all(isinstance(value, str) for value in request.values())):
            raise ValueError("close requires key, subject, disposition and an optional question")
        subject, disposition, question = (request["subject"], request["disposition"], request.get("question"))
        if (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request["key"])
                or not subject.strip() or len(subject) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in subject)
                or disposition not in {"continue", "idle", "ask"}
                or (disposition == "ask" and (not question or not question.strip() or len(question) > 1000))
                or (disposition != "ask" and question is not None)):
            raise ValueError("invalid close intent: bounded subject and explicit disposition; only ask takes a question")
        replayed = self.intent is not None
        if not replayed:
            self.revision = self.state.tasks.read(self.task_id)[0]
            self.intent = (dict(request), TickClosure(subject, disposition, question))
        return {"operation": "close", "pending": True, "accepted": False,
                "task_id": str(self.task_id), "execution": self.execution,
                "task_revision": self.revision, "key": request["key"], "replayed": replayed,
                "message": "Intent recorded for this execution only. Acceptance requires writer teardown and a settled checkpoint."}

    def _submit(self, request):
        """A driving rhythm's run admits work for its owner, once per key per rhythm.

        A later run naming the same key gets the admitted task back, whatever its
        wording: the key names the defect, and runs of one rhythm repeat themselves.
        """
        if not self.drive_tasks:
            raise ValueError("this run may submit only when its rhythm drives tasks")
        if (set(request) != {"operation", "key", "repository", "title", "brief"}
                or not all(isinstance(value, str) for value in request.values())):
            raise ValueError("submit requires operation, key, repository, title, brief")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request["key"]):
            raise ValueError("key must be 1-128 ASCII letters, digits, or _ . : -")
        tasks = self.state.tasks
        if request["repository"] not in self.repositories:
            raise ValueError("repository work is not authorized")
        source = rhythm_submissions(self.rhythm) + _digest(request["key"])
        task_id = TaskId("task-" + uuid.uuid5(uuid.NAMESPACE_URL, source).hex)
        with self.state.connect(write=True) as connection, tasks.lease:
            if tasks.cancelled(self.task_id):
                raise ValueError("task was cancelled")
            lineage = self.state._lineage_in(connection, str(ConversationId.for_task(self.task_id)))
            admission = self.state._insert_task(connection, TaskSpec(repository=request["repository"],
                title=request["title"], brief=request["brief"]), task_id=task_id,
                source=source, parent=f"{self.task_id}@{self.baseline}",
                kind=TaskOriginKind.CONVERSATION, origin_ref=None,
                conversation_id=ConversationId(self.owner), provider=lineage.provider, profile=lineage.profile)
        return dict(operation="submit", key=request["key"], task_id=str(task_id),
                    revision=tasks.read(task_id)[0], accepted=True, replayed=not admission.created)

    def _cite(self, request):
        """Tasks and published commits of this execution's configured repositories.

        A task resolves whatever its owner or status, finished and cancelled
        ones included. That is wider than `query`, which lists unfinished tasks
        only; the repository boundary is the same. A turn belongs to the
        world, which a task execution does not otherwise read, so it is refused.
        """
        if (self.references is None or not {"operation", "reference"} <= set(request)
                or set(request) - {"operation", "reference", "repository"}
                or not all(isinstance(value, str) for value in request.values())):
            raise ValueError("cite requires reference, and may name a commit's repository")
        reference = request["reference"]
        if References.names_turn(reference):
            raise ValueError("a task execution cites tasks and commits of its configured "
                             "repositories, not world turns; keep the exact turn id")
        if References.names_evidence(reference):
            repository = request.get("repository", self.repository)
            if repository not in self.repositories:
                raise ValueError("Repository is outside configured read authority.")
            return self.references.evidence(reference, repository)
        if "repository" in request:
            raise ValueError("repository names where a commit is; a task needs none")
        try:
            task = self.state.tasks.get(self.state.tasks.resolve(reference))
            visible = task.repository in self.repositories
        except (LookupError, PermissionError, ValueError):
            visible = False
        if not visible:
            # Unknown, malformed, unreadable and out of scope are one refusal.
            raise ValueError("no task in this execution's configured repositories has that id")
        return self.references.task(task)

    def __call__(self, request):
        if isinstance(request, dict) and request.get("operation") == "cite":
            return self._cite(request)
        if isinstance(request, dict) and request.get("operation") == "submit":
            return self._submit(request)
        if isinstance(request, dict) and request.get("operation") == "understanding":
            return self._understanding(request)
        if isinstance(request, dict) and request.get("operation") == "telegram":
            if (set(request) != {"operation", "action", "key", "text"}
                    or not all(isinstance(value, str) for value in request.values())):
                raise ValueError("telegram requires operation, action, key, text")
            if (self.telegram_admin is None or not self.owner
                    or ConversationId(self.owner).kind != "telegram"
                    or self.state.tasks.cancelled(self.task_id)):
                raise ValueError("Telegram administration is unavailable to this run")
            return self.telegram_admin(str(self.task_id), request)
        if isinstance(request, dict) and request.get("operation") == "close":
            with self.state.tasks.lease:
                if self.state.tasks.cancelled(self.task_id):
                    raise ValueError("task was cancelled")
                try:
                    return self._close(request)
                except ValueError:
                    # An invalid explicit wait must not become implicit success.
                    self.conflicted = True
                    raise
        if isinstance(request, dict) and request.get("operation") == "verdict":
            with self.state.tasks.lease:
                if self.state.tasks.cancelled(self.task_id):
                    raise ValueError("task was cancelled")
                return self._verdict(request)
        if not isinstance(request, dict) or request.get("operation") != "notify":
            return self.query(request)
        if not self.notifies:
            raise ValueError("this rhythm's run has no notification owner" if self.rhythm else
                             "this task's result is its report to its owner; it cannot notify")
        if set(request) != {"operation", "key", "text"}:
            raise ValueError("notify requires operation, key, text")
        with self.state.connect(write=True), self.state.tasks.lease:
            if self.state.tasks.cancelled(self.task_id):
                raise ValueError("task was cancelled")
            return queue_notification(self.state, owner=self.owner,
                                      source=str(self.task_id), key=request["key"], text=request["text"])
