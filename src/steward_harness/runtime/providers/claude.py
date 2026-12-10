"""Persistent Claude CLI stream runtime; GLM is the same CLI routed to z.ai."""

from __future__ import annotations

from steward_harness.runtime.task_call_mcp import server_config
from steward_harness.runtime.text_only import verify_text_request, reject_claude_tools

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from threading import RLock
from typing import Any, cast
from uuid import uuid4

from steward_harness.config.schema import ProviderConfig
from steward_harness.runtime.contracts import (
    SESSION_WORKSPACE_CAPABILITIES,
    Availability,
    MissingProviderSession,
    NativeInputClosed,
    ProviderFamily,
    RuntimeExecutionError,
    RuntimeInput,
    RuntimeInputResult,
    RuntimeRequest,
    RuntimeResult,
    RuntimeUnavailable,
    TokenMeter,
    validated_uuid,
)
from steward_harness.runtime.native_evidence import record_mappings
from steward_harness.runtime.native_workspace import native_workspace
from steward_harness.runtime.process import ProcessController, ProcessInput

# A finite mitigation, not disabled cleanup. Claude 2.1.281 rejects zero.
NATIVE_RETENTION_DAYS = 365000
_MAX_RESPONSE_CHARS = 64_000
_MAX_ACTIVITY_CHARS = 120
_SANDBOX_SETTINGS = json.dumps(
    {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            # Claude Code 2.1.218-220's socket-filter helper fails while
            # creating its nested userns on Ubuntu 26.04. Keep bwrap and the
            # network proxy, but bypass that helper until upstream #81799 is fixed.
            "network": {"allowAllUnixSockets": True},
        }
    },
    separators=(",", ":"),
)
_READ_ONLY_TOOLS = (
    "Read",
    "Grep",
    "Glob",
    "WebSearch",
    "WebFetch",
    "Bash(git diff:*)",
    "Bash(git status:*)",
    "Bash(git log:*)",
    "Bash(git show:*)",
    "Bash(ls:*)",
    "Bash(cat:*)",
    "Bash(rg:*)",
    "Bash(grep:*)",
    "Bash(sed:*)",
    "Bash(head:*)",
    "Bash(tail:*)",
    "Bash(wc:*)",
    "Bash(find:*)",
)
_WORKSPACE_TOOLS = (
    "Read",
    "Write",
    "Edit",
    "Grep",
    "Glob",
    "WebSearch",
    "WebFetch",
    "Bash",
)
# Explicit routing replaces every ambient Anthropic endpoint identity and any
# cloud-provider selector; the configured pair is the only one the child sees.
_ANTHROPIC_SELECTORS = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def _result_summary(event: Mapping[str, Any]) -> str:
    """The result event's own account, compact enough for an error message."""
    parts = []
    for key in ("subtype", "is_error", "num_turns", "duration_ms", "duration_api_ms", "stop_reason"):
        if key in event:
            parts.append(f"{key}={event[key]!r}")
    errors = event.get("errors")
    if isinstance(errors, list) and errors:
        parts.append("errors=" + "; ".join(str(e) for e in errors)[:300])
    result = event.get("result")
    if isinstance(result, str):
        parts.append(f"result={result[:300]!r}")
    return ", ".join(parts) or "an empty result event"


def _declines_turn(provider: str, message: str) -> bool:
    """Whether Claude is declining this turn rather than failing at it.

    An expired sign-in or exhausted quota says nothing about the work: another
    configured provider can take it now. It arrives as an ordinary turn error,
    so wording separates it from a real failure — and that reading belongs
    here, in the adapter that owns the wire format, not in the lifecycle,
    which must never learn a provider's name.

    Kept deliberately narrow: these must not match a model discussing
    authentication in its own reply text, which is one of the two paths that
    reaches here. If one slips through anyway the turn is retried elsewhere,
    and if nobody can take it the lifecycle still reports every provider's own
    words rather than one provider's raw message.
    """
    text = message.strip().casefold()
    if (
        provider.casefold() == "glm"
        and text.startswith("api error: request rejected (429)")
        and "[1308]" in text
        and "usage limit reached" in text
    ):
        return True
    return any(
        marker in text
        for marker in (
            # "Failed to authenticate: OAuth session expired and could not be
            # refreshed" — the text a downstream instance lost every turn to.
            "failed to authenticate",
            "oauth session expired",
            "invalid_refresh_token",
            "token_expired",
            "log out and sign in",
            "you've hit your session limit",
            "you've hit your usage limit",
            # "API Error: 529 overloaded_error" — the Anthropic capacity refusal.
            "api error: 529",
            "overloaded_error",
        )
    )


#: The model Claude Code names on assistant messages it writes itself.
SYNTHETIC_MODEL = "<synthetic>"


class _ClaudeLifecycle:
    """Validates the strict Claude stream-json lifecycle for one persistent turn."""

    def __init__(
        self,
        expected_session_id: str | None,
        provider: str,
        *,
        sensitive_event_value: str | None = None,
        on_progress: Callable[[str], None] = lambda _activity: None,
        allow_empty_output: bool = False,
    ) -> None:
        self._expected_session_id = expected_session_id
        self.provider = provider
        self._sensitive_event_value = sensitive_event_value
        self._on_progress = on_progress
        self._allow_empty_output = allow_empty_output
        self.failure: RuntimeExecutionError | RuntimeUnavailable | None = None
        self.session_id: str | None = None
        self.effective_model: str | None = None
        self._output: str | None = None
        self._completed = False
        self._acted = False

    def decode(self, line: str) -> dict[str, Any]:
        if (
            self._sensitive_event_value is not None
            and self._sensitive_event_value in line
        ):
            raise RuntimeExecutionError(
                f"{self.provider} emitted unsafe credential content",
                session_id=self.session_id,
            )
        try:
            raw_event: object = json.loads(line)
        except (json.JSONDecodeError, TypeError) as error:
            raise RuntimeExecutionError(
                f"{self.provider} emitted a malformed event stream"
            ) from error

        if not isinstance(raw_event, dict):
            raise RuntimeExecutionError(f"{self.provider} emitted a malformed event stream")
        event = cast(dict[str, Any], raw_event)
        event_type = event.get("type")
        if not isinstance(event_type, str):
            raise RuntimeExecutionError(f"{self.provider} emitted a malformed event stream")
        return event

    def consume_event(self, event: dict[str, Any], *, supersede: bool = True) -> str | None:
        """Validate one event; a successful result becomes the output.

        Without `supersede` a result is validated but keeps the earlier
        output: the session answered a controller receipt after its work.
        """
        event_type = event["type"]
        if event_type == "system" and event.get("subtype") in ("task_notification", "dev_intent"):
            # Background-agent and development-intent notices are informational,
            # not session initialization or turn completion. Claude can emit
            # them before init or during a turn without a session identity.
            return None
        if self.session_id is None:
            return self._accept_init(event)

        session_id = self._event_session_id(event)
        if session_id != self.session_id:
            raise RuntimeExecutionError(
                f"{self.provider} emitted a different persistent session identity",
                session_id=self.session_id,
            )
        if event_type == "error":
            error = event.get("error") or {}
            raise self._error(error.get("message", "reported an error turn"))
        if event_type == "assistant":
            content = event.get("message", {}).get("content")
            self._acted = self._acted or any(
                isinstance(block, dict) and block.get("type") == "tool_use"
                for block in (content if isinstance(content, list) else ())
            )
            self._report_activity(event)
        if event_type == "assistant" and event.get("parent_tool_use_id") is None:
            code = event.get("error")
            message = "\n".join(
                block["text"] for block in event.get("message", {}).get("content", [])
                if block.get("type") == "text"
            )
            self.failure = self._error(message) if code else None
        if event_type != "result":
            return None
        if (failure := self.result_failure(event)) is not None:
            raise failure
        self.failure = None
        if event.get("terminal_reason") != "completed":
            raise RuntimeExecutionError(
                f"{self.provider} did not finish its native command",
                session_id=self.session_id,
            )
        result = event.get("result")
        if not isinstance(result, str) or (
                supersede and not result.strip() and not self._allow_empty_output):
            raise RuntimeExecutionError(
                f"{self.provider} completed without an agent response",
                session_id=self.session_id,
            )
        if supersede or self._output is None:
            self._output = result.strip()[-_MAX_RESPONSE_CHARS:]
        self._completed = True
        return None

    def finish(self) -> tuple[str, str, str]:
        if self.failure is not None:
            raise self.failure
        if (
            self.session_id is None
            or self.effective_model is None
            or self._output is None
            or not self._completed
        ):
            raise RuntimeExecutionError(
                f"{self.provider} stream ended before a successful terminal result",
                session_id=self.session_id,
            )
        return self._output, self.session_id, self.effective_model

    def _report_activity(self, event: Mapping[str, Any]) -> None:
        """Narrate this turn's tool activity without touching lifecycle state.

        Progress is advisory. A consumer that raises must not turn a healthy
        turn into a failed one, so callback errors are dropped here rather
        than escaping into stream validation.
        """
        content = event.get("message", {}).get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = block.get("name")
            if not isinstance(name, str) or not name:
                continue
            arguments = block.get("input")
            detail = ""
            if isinstance(arguments, Mapping):
                for key in ("file_path", "pattern", "query", "url", "command"):
                    value = arguments.get(key)
                    if isinstance(value, str) and value.strip():
                        detail = value.strip()
                        break
            try:
                self._on_progress(f"{name} {detail}".strip()[:_MAX_ACTIVITY_CHARS])
            except Exception:
                continue

    def result_failure(self, event: Mapping[str, Any]) -> RuntimeExecutionError | RuntimeUnavailable | None:
        """The provider's own account of a failed turn, or None for a success."""
        if event.get("subtype") == "success" and event.get("is_error") is not True:
            return None
        return self.failure or self._error(
            "\n".join(event.get("errors") or []) or event.get("result")
            or "reported a failed turn",
        )

    def _error(self, message: str) -> RuntimeExecutionError | RuntimeUnavailable:
        """Build the turn-ending error, or the refusal that tries someone else.

        Every message the provider reports about its own turn funnels through
        here, so this is the one place that can tell "this cannot be done" from
        "not by me". A dead sign-in is the latter: the prompt is fine, the next
        configured provider can take it now, and a login fixes this one later.
        Once a tool has run, the turn has effects in its checkout: it resumes
        here or fails, and is never replayed from scratch by someone else.
        """
        text = f"{self.provider}: {message}"[:_MAX_RESPONSE_CHARS]
        if _declines_turn(self.provider, message) and not self._acted:
            return RuntimeUnavailable(text)
        return RuntimeExecutionError(text, session_id=self.session_id)

    def _accept_init(self, event: Mapping[str, Any]) -> str:
        if event.get("type") != "system" or event.get("subtype") != "init":
            raise RuntimeExecutionError(f"{self.provider} stream did not start with system init")
        session_id = self._event_session_id(event)
        self.session_id = session_id
        model = event.get("model")
        if not isinstance(model, str) or not model:
            raise RuntimeExecutionError(
                f"{self.provider} init omitted its effective model",
                session_id=session_id,
            )
        if self._expected_session_id is not None and session_id != self._expected_session_id:
            raise RuntimeExecutionError(
                f"{self.provider} resumed a different persistent session identity",
                session_id=session_id,
            )
        self.effective_model = model
        return session_id

    def _event_session_id(self, event: Mapping[str, Any]) -> str:
        candidate = event.get("session_id")
        validated = validated_uuid(candidate) if isinstance(candidate, str) else None
        if validated is None:
            raise RuntimeExecutionError(
                f"{self.provider} emitted an invalid persistent session identity"
            )
        return validated


class ClaudeInputStream:
    """One candidate writer, closed after every offered command and its result."""

    def __init__(self, request: RuntimeRequest, lifecycle: _ClaudeLifecycle, *, attest: bool = False):
        self.request = request
        self.lifecycle = lifecycle
        self.writer: ProcessInput | None = None
        self.commands: dict[str, str | None] = {}
        self.sources: set[str] = set()
        self.acknowledged: set[str] = set()
        self.started: set[str] = set()
        self.completed: set[str] = set()
        self.turn_root: str | None = None
        self.expected_results: set[str] = set()
        self.results: set[str] = set()
        self.session_id: str | None = None
        self.closed = False
        self.interrupt_id: str | None = None
        # A native background task (agent or command) finished since the last
        # result. Its notification can open a native turn of its own after the
        # offered commands resolved, and that turn ends in its own result.
        self.notified = False
        # Commands that carried a controller receipt. A native turn answering
        # one is the session acknowledging a notice, not the execution's word.
        self.receipts: set[str] = set()
        self.meter = TokenMeter(request.token_budget)
        # The message each (sub)agent is streaming: a usage delta names no message.
        self.streaming: dict[object, object] = {}
        self.text_model: str | None = None
        # Only Anthropic's own endpoint is held to the answering model; the
        # adapter says so from its family, never from a display name.
        self.attest = attest and request.text_only
        self.synthetic = False
        self.lock = RLock()

    def connect(self, writer: ProcessInput) -> None:
        self.writer = writer
        self._write(self.request.prompt, None)

    def stop(self) -> None:
        """Ask the native stream to interrupt; acknowledgement is not completion."""
        with self.lock:
            if self.closed or self.interrupt_id is not None:
                return
            self.interrupt_id = str(uuid4())
            self.writer.write(json.dumps({
                "type": "control_request", "request_id": self.interrupt_id,
                "request": {"subtype": "interrupt"},
            }) + "\n")

    def _write(self, text: str, source: str | None) -> str:
        command = str(uuid4())
        self.writer.write(json.dumps({
            "type": "user", "uuid": command, "session_id": "",
            "parent_tool_use_id": None,
            "message": {"role": "user", "content": text},
        }) + "\n")
        self.commands[command] = source
        return command

    def send(self, source: RuntimeInput) -> None:
        with self.lock:
            if source.source_id in self.sources:
                raise RuntimeExecutionError("native input source was already offered", session_id=self.session_id)
            # A stopped run finished its input buffer, so the write below
            # raises on its own. There is nothing to ask a predicate about.
            if self.closed or self.interrupt_id is not None:
                self.request.on_input_result(RuntimeInputResult(source.source_id, "rejected"))
                raise NativeInputClosed("native command queue is no longer accepting input", session_id=self.session_id)
            try:
                command = self._write(source.attributed_text, source.source_id)
            except RuntimeExecutionError:
                # ProcessInput.write is atomic: failure queued no bytes.
                self.request.on_input_result(RuntimeInputResult(source.source_id, "rejected"))
                raise
            self.sources.add(source.source_id)
            if source.receipt:
                self.receipts.add(command)

    def _attest(self, event: dict) -> None:
        """Record the model that answered; a missing or changed one fails the call.

        Claude Code writes its own notices, such as reaching the output-token
        maximum or an API error, as assistant messages from `<synthetic>`.
        They are not an answer and name no model.
        """
        message = event.get("message")
        if not isinstance(message, dict):
            raise RuntimeExecutionError("Text-only assistant event has no message object")
        model = message.get("model")
        if model == SYNTHETIC_MODEL:
            self.synthetic = True
            return
        if not isinstance(model, str) or not model or (self.text_model is not None and model != self.text_model):
            raise RuntimeExecutionError("Text-only answer omitted or changed actual model")
        self.text_model = model

    def answered_model(self) -> str:
        """The attested model of a finished text-only answer."""
        if self.text_model is None:
            raise RuntimeExecutionError(
                "Text-only answer was only a Claude Code notice (<synthetic>), "
                "such as reaching the output-token limit" if self.synthetic
                else "Text-only answer has no actual model")
        return self.text_model

    def consume(self, line: str) -> None:
        # The common parser checks credential content, JSON shape and session
        # identity. Native queue events can precede system/init, so hold their
        # identity separately until the ordinary lifecycle establishes it.
        event = self.lifecycle.decode(line)
        if event.get("type") == "keep_alive":
            # A liveness heartbeat carries no lifecycle; see _keep_alive.
            self._keep_alive(event)
            return
        if self.request.text_only:
            reject_claude_tools(event)
            if event.get("type") == "assistant" and self.attest:
                self._attest(event)
            if event.get("type") == "result" and isinstance(event.get("result"), str) and len(event["result"]) > _MAX_RESPONSE_CHARS:
                raise RuntimeExecutionError("Text-only output exceeded limit")
        with self.lock:
            if event.get("type") == "stream_event":
                self._meter(event)
                return
            if event.get("type") == "control_response":
                response = event.get("response", {})
                if (not isinstance(response, dict) or self.interrupt_id is None
                        or response.get("request_id") != self.interrupt_id
                        or response.get("subtype") != "success"):
                    raise RuntimeExecutionError("native interrupt was not acknowledged", session_id=self.session_id)
                return
            if event.get("type") == "command_lifecycle":
                self._command_event(event)
            else:
                if event.get("type") == "system" and event.get("subtype") == "task_notification":
                    self.notified = True
                if event.get("type") == "result" and self.interrupt_id is None:
                    # A failed turn's own words are its cause. Checked first,
                    # a missing command identity would hide them, and with
                    # them a refusal that should hand the turn to a fallback.
                    if (failure := self.lifecycle.result_failure(event)) is not None:
                        raise failure
                    if not self.started:
                        # Nothing ran: the CLI answered before any queued command
                        # started. Report what it answered. A version that lacks
                        # the native command queue is one cause; a turn the CLI
                        # ended on its own (context handling, an early exit) is
                        # another, and the operator can only tell them apart from
                        # the result's own words.
                        raise RuntimeExecutionError(
                            f"{self.lifecycle.provider} emitted a result before any command started "
                            f"(no command_lifecycle events): {_result_summary(event)}. Either this "
                            "Claude Code predates the native command queue, or the turn ended without "
                            "running; check the CLI version and the result above",
                            session_id=self.session_id,
                        )
                if event.get("type") == "result":
                    # user_message_uuid is optional timing metadata (it can be
                    # absent after native agent work). The serial lifecycle's
                    # current fresh command owns the result before completing.
                    command = event.get("user_message_uuid", self.turn_root)
                    # Background work the native parent started can finish
                    # after its turn, and the native queue runs the notice as a
                    # turn of its own. That is this execution going on, and its
                    # result is the latest word, not a stray.
                    answers_receipt = False
                    if self._continuation(event):
                        # Only the continuation spends its notice; an ordinary
                        # result racing ahead of it leaves the notice pending.
                        self.notified = False
                    else:
                        if (not isinstance(command, str) or command not in self.expected_results
                                or command in self.results):
                            raise RuntimeExecutionError("native result has no offered command identity", session_id=self.session_id)
                        if self.started - self.completed - {command}:
                            raise RuntimeExecutionError("native returned before active commands completed", session_id=self.session_id)
                        self.results.add(command)
                        answers_receipt = command in self.receipts
                if self.interrupt_id is not None and event.get("type") == "result":
                    # Interrupted results are terminal evidence, never a usable
                    # reply. Drain command completion before closing transport.
                    self._session(event.get("session_id"))
                    started = None
                elif event.get("type") == "result" and answers_receipt:
                    started = self.lifecycle.consume_event(event, supersede=False)
                else:
                    started = self.lifecycle.consume_event(event)
                if started is not None:
                    self._session(started)
                    self.request.on_session_started(started)
                    if self.request.on_input_ready is not None:
                        self.request.on_input_ready(self.send)
            # A folded command completes before its consuming turn's result;
            # the command that began that turn completes after the result.
            # Both must be present. A queued correction may own a later result.
            if (self.completed.issuperset(self.commands)
                    and (self.interrupt_id is not None
                         or (self.expected_results and self.results == self.expected_results))):
                self.closed = True
                self.writer.close()

    def _keep_alive(self, event: dict[str, Any]) -> None:
        """Accept Claude Code's liveness heartbeat; it carries no lifecycle.

        After a turn the CLI keeps running while background commands, a queued
        notice or a scheduled wakeup are pending, and about every 30 seconds it
        writes `{"type":"keep_alive"}` so its reader knows it is alive. The
        frame has no payload and names no session: one such frame ended a
        28-minute turn as an invalid session identity, moments after its
        final result. The CLI's own stream schema says receivers must ignore
        it, so it is dropped here, before the lifecycle sees it. It is no
        notice of finished work either: only a `task_notification` may open a
        continuation. A frame that does name a session must name this one.
        """
        with self.lock:
            for field in ("session_id", "sessionId"):
                if field in event:
                    identity = event[field]
                    if (not isinstance(identity, str) or validated_uuid(identity) is None
                            or self.session_id is None or identity != self.session_id):
                        raise RuntimeExecutionError(
                            "native heartbeat changed session identity", session_id=self.session_id)

    def _meter(self, event: dict[str, Any]) -> None:
        """Count a partial message's output; it carries no lifecycle.

        Only `message_delta` reports a message's final output, thinking
        included; the complete `assistant` event repeats its starting usage.
        """
        identity = event.get("session_id")
        if self.lifecycle.session_id is not None and identity != self.lifecycle.session_id:
            raise RuntimeExecutionError("native stream changed session identity", session_id=self.session_id)
        native = event.get("event")
        if not isinstance(native, dict):
            raise RuntimeExecutionError("native stream reported a malformed partial message", session_id=self.session_id)
        agent = event.get("parent_tool_use_id")
        if native.get("type") == "message_start":
            message = native.get("message")
            self.streaming[agent] = message.get("id") if isinstance(message, dict) else None
        elif native.get("type") == "message_delta":
            usage = native.get("usage")
            if isinstance(usage, dict):
                self.meter.report((agent, self.streaming.get(agent)), usage.get("output_tokens"))

    def _continuation(self, event: dict[str, Any]) -> bool:
        """Whether a result belongs to a native turn a background notice opened.

        Only once every offered command has its result and completed, and only
        after a native task notification: the result then names no command
        at all, or one the controller never saw. A repeated result for an
        offered command is still refused.
        """
        named = event.get("user_message_uuid")
        return (self.notified and bool(self.expected_results)
                and self.results == self.expected_results
                and not self.started - self.completed
                and (named is None or (isinstance(named, str) and named not in self.commands)))

    def _session(self, identity: object) -> None:
        if (not isinstance(identity, str) or validated_uuid(identity) is None
                or (self.session_id is not None and identity != self.session_id)
                or (self.request.provider_session_id is not None and identity != self.request.provider_session_id)):
            raise RuntimeExecutionError("native command stream changed session identity", session_id=self.session_id)
        self.session_id = identity

    def _command_event(self, event: dict[str, Any]) -> None:
        self._session(event.get("session_id"))
        command, state = event.get("command_uuid"), event.get("state")
        if not isinstance(command, str) or not isinstance(state, str):
            raise RuntimeExecutionError("native command stream reported malformed identity/state", session_id=self.session_id)
        if command not in self.commands:
            if self.request.text_only:
                raise RuntimeExecutionError("Unowned command in text-only inference")
            if state not in {"queued", "started"} or validated_uuid(command) is None:
                raise RuntimeExecutionError("native command stream reported unowned work", session_id=self.session_id)
            # Native notifications/agents can enqueue their own work. Track its
            # quiescence in this session, without inventing a controller source.
            self.commands[command] = None
        if state not in {"queued", "started", "completed", "cancelled", "discarded"}:
            raise RuntimeExecutionError("native command stream reported an invalid state", session_id=self.session_id)
        if command in self.completed or (state == "completed" and command not in self.started):
            raise RuntimeExecutionError("native command stream reported an invalid transition", session_id=self.session_id)
        if ((state == "queued" and command in self.acknowledged)
                or (state == "started" and command in self.started)):
            raise RuntimeExecutionError("native command stream repeated a resolved transition", session_id=self.session_id)
        if state == "completed" and command in self.expected_results and command not in self.results:
            raise RuntimeExecutionError("native root completed before its result", session_id=self.session_id)
        source = self.commands[command]
        if state in {"queued", "started", "completed"} and command not in self.acknowledged:
            self.acknowledged.add(command)
            if source is not None:
                self.request.on_input_result(RuntimeInputResult(source, "accepted"))
        if state == "completed":
            self.completed.add(command)
        if state == "started":
            self.started.add(command)
            if self.turn_root is None or self.turn_root in self.completed:
                self.turn_root = command
                self.expected_results.add(command)
        if state in {"cancelled", "discarded"}:
            if source is not None and command not in self.acknowledged:
                self.acknowledged.add(command)
                self.request.on_input_result(RuntimeInputResult(source, "rejected"))
            if self.interrupt_id is not None:
                self.completed.add(command)
            else:
                raise RuntimeExecutionError("native command did not complete", session_id=self.session_id)

    def disconnect(self) -> None:
        with self.lock:
            self.closed = True
            for command, source in self.commands.items():
                if source is not None and command not in self.acknowledged:
                    self.acknowledged.add(command)
                    self.request.on_input_result(RuntimeInputResult(source, "unresolved"))

    def finish(self) -> None:
        if (not self.expected_results or self.results != self.expected_results
                or not self.completed.issuperset(self.commands)):
            raise RuntimeExecutionError("native stream ended before correlated command completion", session_id=self.session_id)


class ClaudeRuntime:
    """Run or resume a persistent turn via Claude CLI stream-json.

    One adapter instance serves one provider family: Anthropic's own endpoint
    when unrouted, or any Anthropic-compatible endpoint (z.ai for GLM) when a
    base URL and credential file are configured.
    """

    capabilities = replace(SESSION_WORKSPACE_CAPABILITIES, ongoing_input=True, text_only=True)

    def __init__(
        self,
        executable: Path = Path("/usr/local/bin/claude"),
        *,
        controller: ProcessController,
        native_home: Path,
        credential_home: Path | None = None,
        base_url: str | None = None,
        credential_path: Path | None = None,
        family: ProviderFamily = "claude",
    ) -> None:
        if (base_url is None) != (credential_path is None):
            raise ValueError(
                "Explicit Anthropic-compatible routing needs both base URL and credential path"
            )
        if not native_home.is_absolute():
            raise ValueError(f"{family} native home must be absolute")
        self.executable = executable
        self._controller = controller
        self.native_home = native_home
        self.credential_home = credential_home or native_home
        self.base_url = base_url
        self.credential_path = credential_path
        self.family: ProviderFamily = family
        self.display_name = "Claude" if family == "claude" else family.upper()

    def available(self) -> Availability:
        if not self._controller.broker.can_execute(self.executable):
            return Availability(False, f"{self.display_name} CLI is not executable at {self.executable}")
        if self.credential_path is not None:
            try:
                self._read_credential(self.credential_path)
            except (OSError, ValueError):
                return Availability(
                    False,
                    f"{self.display_name} credential is unavailable at {self.credential_path}",
                )
        return Availability(True)

    def execute(self, request: RuntimeRequest) -> RuntimeResult:
        if request.text_only:
            request = verify_text_request(self._controller.broker, self.executable, self.family, request)
        if not self._controller.broker.is_directory(self.native_home):
            raise RuntimeExecutionError(
                f"Provision the steward's {self.display_name} native home before execution"
            )
        session_id = None
        if request.provider_session_id is not None:
            session_id = validated_uuid(request.provider_session_id)
            if session_id is None:
                raise ValueError(f"Invalid persisted {self.display_name} session ID")
        with native_workspace(
            self._controller.broker, request, self.native_home,
            mappings=record_mappings(self.family),
            credential_home=self.credential_home,
            resume_pattern=f"artefacts/{self.family}/projects/*/{{session}}.jsonl",
        ) as workspace:
            request = workspace.remaining_request(request)
            if request.text_only:
                request = replace(request, cwd=workspace.home / "work")
            environment = self.environment({} if request.text_only else None)
            environment["CLAUDE_CONFIG_DIR"] = str(workspace.home)
            environment["CLAUDE_CODE_TMPDIR"] = str(workspace.home / ".steward-tmp")
            if self.credential_path is not None:
                # Explicit router credentials must not fall back to a native
                # first-party OAuth store, even on anonymous seed-home calls.
                environment["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = str(workspace.home / ".steward-routed-auth")
            if request.native_owner is not None:
                # Each retained home already isolates owner/provider/generation.
                # A fixed valid name avoids accumulating cwd-derived projects.
                environment["CLAUDE_CODE_PROJECT_DIR_NAME"] = "steward"
            return self._execute(request, session_id, environment, resume=workspace.resume)

    def _stream(self, request, session_id, token=None) -> ClaudeInputStream:
        """The input stream and lifecycle one call reads its output through."""
        lifecycle = _ClaudeLifecycle(
            session_id,
            self.display_name,
            sensitive_event_value=token,
            on_progress=request.on_progress,
            allow_empty_output=request.allow_empty_output,
        )
        return ClaudeInputStream(request, lifecycle, attest=self.family == "claude")

    def _fenced(self, request: RuntimeRequest, environment: Mapping[str, str] | None = None) -> bool:
        """Whether this read-only run gets an operating-system read-only mount.

        The fence re-opens the provider's credential store, because a token
        refresh that cannot be saved can invalidate the stored one. A store
        that contains the native home would re-open every launch home, its
        settings and hooks with it, so such a run keeps the provider sandbox
        and its tool grants; separate the store with `native_credential_homes`.
        """
        if request.sandbox_mode == "workspace-write" or not self._controller.broker.fences_read_only:
            return False
        if environment is None:
            return True
        store = Path(environment.get("CLAUDE_SECURESTORAGE_CONFIG_DIR", "/")).resolve()
        home = Path(environment.get("CLAUDE_CONFIG_DIR", "/")).resolve()
        return store != home and store not in home.parents

    def _execute(self, request, session_id, environment, *, resume=None):
        fenced = self._fenced(request, environment)
        command = self._command(request, resume or session_id,
                                native_tmp=environment.get("CLAUDE_CODE_TMPDIR"), fenced=fenced)
        if _native_memory(request):
            environment["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "0"
        # Any configured router token must never survive into recorded events.
        stream = self._stream(request, session_id, environment.get("ANTHROPIC_AUTH_TOKEN"))
        lifecycle = stream.lifecycle
        try:
            output = self._controller.run(
                command,
                cwd=request.cwd,
                storage_paths=(Path(environment["CLAUDE_CONFIG_DIR"]), request.cwd),
                # Nothing the account owns is writable to a read-only run
                # except the provider's own home and scratch.
                read_only=(Path("/"),) if fenced else (),
                writable=(*(Path(environment[name]) for name in (
                    "CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_TMPDIR")
                    if environment.get(name)),
                    # The child's TMPDIR is the execution tmpdir, not ours.
                    Path(self._controller.broker.config.tmpdir)) if fenced else (),
                env=environment,
                timeout_seconds=request.timeout_seconds,
                on_stdout_line=stream.consume,
                on_input_ready=stream.connect,
                on_started=request.on_started,
                on_process_started=request.on_process_started,
                on_stop=stream.stop,
                over_budget=stream.meter.exhausted if request.token_budget else None,
                # Partial messages are only requested to meter; nothing reads
                # the retained stream, and they would crowd its limit.
                retain_stdout=request.token_budget is None,
            )
        except RuntimeExecutionError as error:
            if error.session_id is None:
                error.session_id = lifecycle.session_id
            raise
        finally:
            stream.disconnect()

        if output.returncode != 0:
            if lifecycle.failure is not None:
                raise lifecycle.failure
            if (
                session_id is not None
                and lifecycle.session_id is None
                and _missing_saved_conversation(output.stderr, session_id)
            ):
                raise MissingProviderSession(
                    f"Saved {self.display_name} session is unavailable"
                )
            raise RuntimeExecutionError(
                f"{self.display_name} exited {output.returncode} without a usable reply",
                session_id=lifecycle.session_id,
            )
        stream.finish()
        reply, confirmed_session_id, effective_model = lifecycle.finish()
        if request.text_only and self.family == "claude":
            # Init reports the requested selection; the assistant message reports
            # the model which actually answered (including native fallback).
            effective_model = stream.answered_model()
        return RuntimeResult(
            output=reply,
            resolved=request.resolved,
            effective_model=effective_model,
            provider_session_id=confirmed_session_id,
        )

    def inventory(self, declared: frozenset[str]) -> tuple[list[str], list[tuple[str, str]]]:
        """What this provider's home and account would add that no execution is offered.

        Nothing registered there can keep a launch from its declared servers,
        so the second part, what blocks the provider, is always empty.
        """
        broker = self._controller.broker
        result = broker.run([broker.python_executable, "-I", "-c", _WITHHELD, str(self.native_home)],
                            cwd="/", timeout=30)
        if result.returncode:
            raise RuntimeExecutionError(f"{self.display_name} home could not be inspected")
        found = json.loads(result.stdout)
        return ([*(f"tool server {name} ({self.display_name} home)" for name in found["servers"]
                   if name not in declared),
                 *(f"account connector {name}" for name in found["connectors"]),
                 *(f"account skill {name}" for name in found["skills"])], [])

    def environment(self, inherited: Mapping[str, str] | None = None) -> dict[str, str]:
        environment = dict(os.environ if inherited is None else inherited)
        for name in ("OPENAI_API_KEY", "ZAI_AUTH_TOKEN", "CODEX_HOME", "CLAUDE_CODE_PROJECT_DIR_NAME"):
            environment.pop(name, None)
        environment["CLAUDE_CONFIG_DIR"] = str(self.native_home)
        # Keep credential persistence and the native refresh lock in one private
        # authority even when runtime state moves into an owner-specific home.
        environment["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = str(self.credential_home)
        if self.base_url is not None:
            try:
                token = self._read_credential(self.credential_path)
            except (OSError, ValueError) as error:
                raise RuntimeUnavailable(
                    f"{self.display_name} credential is unavailable"
                ) from error
            for name in tuple(environment):
                if name.startswith("ANTHROPIC_") or name in _ANTHROPIC_SELECTORS:
                    environment.pop(name)
            environment["ANTHROPIC_BASE_URL"] = self.base_url
            environment["ANTHROPIC_AUTH_TOKEN"] = token
        environment["IS_SANDBOX"] = "1"
        # Connectors of the logged-in account are not this steward's tools.
        environment["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
        # Only a writable request with explicit native configuration enables
        # memory; its command maps the files into that request's Git worktree.
        environment["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        return environment

    def _command(self, request: RuntimeRequest, session_id: str | None,
                 *, native_tmp: str | None = None, fenced: bool = False) -> list[str]:
        settings = json.loads(_SANDBOX_SETTINGS)
        if native_tmp is not None:
            settings["env"] = {"CLAUDE_CODE_TMPDIR": native_tmp}
        # A dropped OS identity is the boundary. Asking the provider to police
        # itself on top of an enforced boundary buys nothing and costs reasoning.
        # A read-only run whose working directory the operating system mounts
        # read-only is bounded the same way: any command, no command list.
        unrestricted = self._controller.broker.enabled and (
            request.sandbox_mode == "workspace-write" or fenced)
        if unrestricted:
            settings["sandbox"] = {"enabled": False}
        settings.update(
            # Native transcripts are provenance. Zero is invalid in the installed
            # CLI. This extends its sweep window, including symlink targets and
            # other aged home files; managed policy can override it. Inspected
            # retirement is still pending, so these retained homes can grow.
            cleanupPeriodDays=NATIVE_RETENTION_DAYS,
            autoMemoryEnabled=_native_memory(request),
            autoMemoryDirectory=str((request.record_checkout or request.cwd).resolve() / "memories" / self.family),
        )
        command = [
            str(self.executable),
            "--output-format",
            "stream-json",
            "--verbose",
            "--settings",
            json.dumps(settings, separators=(",", ":")),
            "--permission-mode",
            "bypassPermissions" if unrestricted else (
                "acceptEdits" if request.sandbox_mode == "workspace-write" else "dontAsk"),
            *([] if unrestricted else ["--allowed-tools",
                *(_WORKSPACE_TOOLS if request.sandbox_mode == "workspace-write" else _READ_ONLY_TOOLS),
                *(["mcp__steward_tasks__task"] if request.task_call_socket else []),
                # Declaring a server for this run is what permits its tools.
                *("mcp__" + server.name for server in request.tool_servers),
                *(["Agent"] if request.sandbox_mode == "workspace-write" else [])]),
            "--model",
            request.resolved.model,
            # No effort resolved means the provider picks its own. This family
            # also serves `glm` against a third-party gateway, which is not
            # obliged to accept Claude's effort vocabulary.
            *(
                ("--effort", request.resolved.reasoning_effort)
                if request.resolved.reasoning_effort is not None
                else ()
            ),
        ]
        if request.text_only:
            # Explicit CLI settings suppress settings/plugin hooks while keeping OAuth.
            settings.update(disableAllHooks=True, autoMemoryEnabled=False)
            if request.token_budget is not None and self.family == "claude":
                # Bound the provider request as well as the local stream meter.
                # Other families on this adapter keep their endpoint's own default.
                settings.setdefault("env", {})["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(request.token_budget)
            command = [str(self.executable), "--output-format", "stream-json", "--verbose",
                "--settings", json.dumps(settings), "--setting-sources", "",
                "--tools", "", "--disable-slash-commands", "--strict-mcp-config",
                "--mcp-config", '{"mcpServers":{}}', "--no-session-persistence",
                "--no-chrome", "--permission-mode", "dontAsk", "--model", request.resolved.model,
                *(["--effort", request.resolved.reasoning_effort] if request.resolved.reasoning_effort else [])]
        else:
            # The run's tool servers are exactly the harness's and the ones the
            # instance declared for it. Without this the CLI also loads what the
            # native home, the working repository and plugins configure.
            servers = {server.name: server.launch() for server in request.tool_servers}
            if request.task_call_socket:
                servers["steward_tasks"] = server_config(request.task_call_socket, request.task_call_operations)
            command.extend(("--strict-mcp-config", "--mcp-config",
                            json.dumps({"mcpServers": servers}, separators=(",", ":"),
                                       ensure_ascii=False)))
        for root in request.writable_roots:
            command.extend(("--add-dir", str(root)))
        if session_id is not None:
            command.extend(("--resume", session_id))
        command.extend(("-p", "--input-format", "stream-json", "--replay-user-messages"))
        if request.token_budget is not None:
            # The only native source of a message's final output count.
            command.append("--include-partial-messages")
        return command

    @staticmethod
    def _read_credential(path: Path) -> str:
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"configured credential is empty at {path}")
        return token


def _native_memory(request: RuntimeRequest) -> bool:
    """Whether this run receives and may write the provider's memory directory.

    Only a run that writes its workspace can keep the notes, and a run whose
    work is set by a procedure neither needs another run's nor leaves its own.
    """
    return request.sandbox_mode == "workspace-write" and request.native_memory


# The seed home's registrations and account traces, read as the execution user.
_WITHHELD = r'''
import json, pathlib, sys
home = pathlib.Path(sys.argv[1])
try:
    state = json.loads((home / '.claude.json').read_text())
except (OSError, ValueError):
    state = {}
servers = state.get('mcpServers')
connectors = state.get('claudeAiMcpEverConnected')
bucket = home / 'skills' / 'synced'
print(json.dumps({
    'servers': sorted(servers) if isinstance(servers, dict) else [],
    'connectors': sorted(str(name) for name in connectors) if isinstance(connectors, list) else [],
    'skills': sorted({path.parent.name for path in bucket.glob('*/*/SKILL.md')}) if bucket.is_dir() else [],
}))
'''


def _missing_saved_conversation(stderr: str, requested_session_id: str) -> bool:
    expected = f"No conversation found with session ID: {requested_session_id}"
    return stderr in (expected, f"{expected}\n", f"{expected}\r\n")


def build_claude(
    provider: ProviderConfig, controller: ProcessController, homes: Mapping[str, Path],
) -> ClaudeRuntime:
    """Claude Code against Anthropic, or a configured Anthropic-compatible gateway."""
    return ClaudeRuntime(
        Path(provider.claude_executable),
        controller=controller,
        native_home=homes["claude"],
        credential_home=Path(provider.native_credential_homes.get("claude", homes["claude"])),
        base_url=provider.claude_anthropic_base_url,
        credential_path=(
            Path(provider.claude_credential_path)
            if provider.claude_credential_path is not None else None
        ),
    )


def build_glm(
    provider: ProviderConfig, controller: ProcessController, homes: Mapping[str, Path],
) -> ClaudeRuntime:
    """The same CLI routed to z.ai with its own home and credential."""
    return ClaudeRuntime(
        Path(provider.claude_executable),
        controller=controller,
        native_home=homes["glm"],
        credential_home=Path(provider.native_credential_homes.get("glm", homes["glm"])),
        base_url=provider.glm_anthropic_base_url,
        credential_path=Path(provider.glm_credential_path),
        family="glm",
    )
