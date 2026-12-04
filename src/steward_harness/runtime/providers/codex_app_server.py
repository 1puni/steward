"""Native Codex App Server turns over broker-owned stdio."""

from __future__ import annotations

from steward_harness.runtime.task_call_mcp import codex_arguments

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from dataclasses import replace
from steward_harness.runtime.text_only import verify_text_request
from threading import RLock

from steward_harness.config.schema import ProviderConfig
from steward_harness.runtime.contracts import (
    Availability,
    MissingProviderSession,
    NativeInputClosed,
    ProviderCapabilities,
    ProviderFamily,
    RuntimeExecutionError,
    RuntimeInput,
    RuntimeInputResult,
    RuntimeMisconfigured,
    RuntimeRequest,
    RuntimeResult,
    RuntimeUnavailable,
    TokenMeter,
    validated_uuid,
)
from steward_harness.runtime.process import ProcessController, ProcessInput
from steward_harness.runtime.native_evidence import record_mappings
from steward_harness.runtime.native_workspace import native_workspace


# What the logged-in account adds to a session by itself: its connectors, its
# plugins with their skills and servers, and offers to install more.
_ACCOUNT_FEATURES = ("apps", "plugins", "remote_plugin", "tool_suggest",
                     "skill_mcp_dependency_install")

# Codex merges `-c` overrides into its configuration tables, so no override can
# empty `mcp_servers`: each server Codex itself resolves is switched off by name.
# Only Codex is asked which those are. It alone knows which files it reads, which
# workspaces it trusts and what its TOML dialect accepts, and an override naming a
# server it never loaded is a configuration error that stops the launch.
_ADDRESSABLE = re.compile(r"[A-Za-z0-9_-]+")


def _setting(value: object) -> str:
    """A TOML value for `-c`: JSON's strings, arrays, numbers and booleans are TOML's."""
    return json.dumps(value, ensure_ascii=False)


def tool_server_arguments(request: RuntimeRequest,
                          configured: tuple[tuple[str, Mapping[str, object]], ...]) -> list[str]:
    """Overrides that leave a session the harness's and the declared servers only.

    `configured` holds the enabled servers Codex resolved from its own
    configuration for this home and workspace, each with the transport it
    listed; none of them is declared.
    """
    settings: dict[str, object] = {f"features.{name}": False for name in _ACCOUNT_FEATURES}
    if not request.native_memory:
        settings["features.memories"] = False
    for name, transport in configured:
        if name != "steward_tasks":
            # Codex reloads configuration in places that do not see the file a
            # server came from, such as a trusted workspace's. An override that
            # only disabled it would then name a server with no transport and
            # fail that reload, so the override carries the transport itself.
            settings.update({f"mcp_servers.{name}.{key}": value for key, value in transport.items()})
            settings[f"mcp_servers.{name}.enabled"] = False
    for server in request.tool_servers:
        prefix = f"mcp_servers.{server.name}."
        settings.update({prefix + key: value for key, value in server.launch().items()})
        settings[prefix + "enabled"] = True
        if server.startup_timeout_seconds is not None:
            settings[prefix + "startup_timeout_sec"] = server.startup_timeout_seconds
        if server.tool_timeout_seconds is not None:
            settings[prefix + "tool_timeout_sec"] = server.tool_timeout_seconds
    return [argument for key, value in settings.items()
            for argument in ("-c", f"{key}={_setting(value)}")]


def _transport(server: Mapping[str, object]) -> dict[str, object]:
    """The one key that makes a server entry a valid transport by itself."""
    transport = server.get("transport")
    if isinstance(transport, dict):
        for key in ("command", "url"):
            if isinstance(transport.get(key), str):
                return {key: transport[key]}
    return {}


def _misconfigured(servers: list[dict], declared: frozenset[str] | set[str], files: str) -> list[tuple[str, str]]:
    """Configured servers that keep Codex from giving a run exactly its declared ones."""
    found = []
    for server in servers:
        name = server["name"]
        if name in declared:
            # Codex would merge the two key by key: a `url` or `env` of the
            # file's entry would reach, or break, the declared command.
            found.append((f"tool-server-collision:{name}",
                          f"Tool server {name!r} is declared by the instance and also configured in "
                          f"{files}; remove it from the Codex configuration"))
        elif _ADDRESSABLE.fullmatch(name) is None:
            found.append((f"tool-server-name:{name}",
                          f"Tool server {name!r} in {files} has a name no Codex override can address, "
                          "so it cannot be withheld; rename or remove it"))
    return found


def _declines_turn(message: str) -> bool:
    """Whether Codex is declining this turn rather than failing at it.

    Two different facts arrive by the same route. A usage limit is not a defect
    in the work: the same prompt succeeds when the window resets, and succeeds
    *now* on any other provider. Nor is a dead sign-in — an expired or revoked
    refresh token says nothing about the turn, and the operator's next login
    fixes it without the prompt changing. Both mean "not by me", so both must
    reach the next configured provider instead of ending the turn.

    Codex reports each as an ordinary turn error, so its wording is the only
    thing separating "this cannot be done" from "not by me" — which is why the
    reading belongs here, in the adapter that owns the wire format, and not in
    the lifecycle, which must never learn a provider's name.

    The credential markers are the ones `c2bdd38` established against the CLI
    provider this adapter replaced, kept deliberately narrow: a bare "refresh
    token" would also match a model discussing OAuth in its own reply.
    """
    text = message.casefold()
    if "usage limit" in text:
        return True
    return any(
        marker in text
        for marker in (
            "invalid_refresh_token",
            "token_expired",
            # "Your access token could not be refreshed because your refresh
            # token was revoked / was already used. Please log out and sign in."
            "access token could not be refreshed",
            "log out and sign in",
            # "Selected model is at capacity. Please try a different model."
            # with codexErrorInfo "server_overloaded".
            "model is at capacity",
            "please try a different model",
            "server_overloaded",
        )
    )


_RELOCATE_THREAD = r'''
import glob, sqlite3, sys
home, thread, path = sys.argv[1:]
for database in glob.glob(home + "/state_*.sqlite"):
    with sqlite3.connect(database, timeout=30) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='threads'").fetchone():
            connection.execute("UPDATE threads SET rollout_path=? WHERE id=? AND rollout_path!=?",
                               (path, thread, path))
'''


class CodexAppServerRuntime:
    """Map native lifecycle and steering; the provider owns tools and children."""

    family: ProviderFamily = "codex"
    capabilities = ProviderCapabilities(images=True, ongoing_input=True, text_only=True)

    def __init__(
        self, executable: Path = Path("/usr/bin/codex"), *,
        controller: ProcessController, native_home: Path, credential_home: Path | None = None,
    ):
        self.executable = executable
        self._controller = controller
        if not native_home.is_absolute():
            raise ValueError("Codex native home must be absolute")
        self.native_home = native_home
        self.credential_home = credential_home or native_home

    def available(self) -> Availability:
        if not self._controller.broker.can_execute(self.executable):
            return Availability(False, f"Codex CLI is not executable at {self.executable}")
        return Availability(True)

    def _relocate_thread(self, home, thread_id: str, rollout: str) -> None:
        """Point Codex's record of a thread at the rollout this home now holds.

        A home whose sessions once linked into a world checkout recorded the
        linked path; that copy is gone, and Codex refuses a resume whose path
        disagrees with its record. The home's file is the same rollout.
        """
        result = self._controller.broker.run(
            [self._controller.broker.python_executable, "-I", "-c", _RELOCATE_THREAD,
             str(home), thread_id, rollout], cwd="/", timeout=60)
        if result.returncode:
            raise RuntimeExecutionError(
                "Codex thread record could not be relocated: " + result.stderr.strip()[-300:],
                session_id=thread_id,
            )

    def _resolved_servers(self, home: Path, cwd: Path, environment: Mapping[str, str],
                          timeout_seconds: int) -> list[dict]:
        """What `codex mcp list` reports for this home and working directory."""
        where = f"Codex home {home} and workspace {cwd}"
        try:
            listed = self._controller.run(
                [str(self.executable), "mcp", "list", "--json"], cwd=cwd,
                env={**environment, "CODEX_HOME": str(home)}, timeout_seconds=timeout_seconds,
                storage_paths=(home,))
        except RuntimeExecutionError as error:
            raise RuntimeMisconfigured(
                f"Codex could not list the tool servers of {where}: {error}",
                cause="tool-server-listing") from error
        try:
            servers = json.loads(listed.stdout) if listed.returncode == 0 else None
        except ValueError:
            servers = None
        if not isinstance(servers, list) or any(
                not isinstance(server, dict) or not isinstance(server.get("name"), str) for server in servers):
            raise RuntimeMisconfigured(
                f"Codex could not list the tool servers of {where}: "
                + (listed.stderr.strip()[-300:] or "unreadable listing"), cause="tool-server-listing")
        return servers

    def _configured_servers(self, home: Path, request: RuntimeRequest, environment: Mapping[str, str],
                            ) -> tuple[tuple[str, dict[str, object]], ...]:
        """Enabled servers Codex's own configuration adds to this run, to switch off.

        A run that cannot be given exactly its declared servers is not started
        on Codex; the next configured provider takes it.
        """
        servers = self._resolved_servers(home, request.cwd, environment,
                                         min(30, request.timeout_seconds or 30))
        files = f"{home / 'config.toml'} or {request.cwd / '.codex' / 'config.toml'}"
        for cause, message in _misconfigured(servers, {server.name for server in request.tool_servers}, files):
            raise RuntimeMisconfigured(message, cause=cause)
        return tuple(sorted((server["name"], _transport(server)) for server in servers
                            if server.get("enabled", True) and server["name"] != "steward_tasks"))

    def inventory(self, declared: frozenset[str]) -> tuple[list[str], list[tuple[str, str]]]:
        """What this home and account hold that no execution is offered, and what blocks Codex.

        Read for the seed home alone: a workspace's own configuration is seen
        when a run starts there.
        """
        servers = self._resolved_servers(self.native_home, self.native_home, self.environment(), 30)
        return ([*(f"tool server {server['name']} (Codex configuration)" for server in servers
                   if server["name"] not in declared and server.get("enabled", True)),
                 *(f"account feature {name}" for name in _ACCOUNT_FEATURES)],
                _misconfigured(servers, declared, str(self.native_home / "config.toml")))

    def execute(self, request: RuntimeRequest) -> RuntimeResult:
        if request.text_only:
            request = verify_text_request(self._controller.broker, self.executable, self.family, request)
        if (
            request.provider_session_id is not None
            and validated_uuid(request.provider_session_id) is None
        ):
            raise ValueError("Invalid persisted Codex session ID")
        if not self._controller.broker.is_directory(self.native_home):
            raise RuntimeExecutionError(
                "Provision the steward's Codex native home before execution"
            )
        with native_workspace(
            self._controller.broker, request, self.native_home,
            mappings=record_mappings("codex"),
            credential_home=self.credential_home,
            resume_pattern="artefacts/codex/sessions/**/rollout-*{session}.jsonl",
        ) as workspace:
            request = workspace.remaining_request(request)
            if request.provider_session_id and workspace.resume and workspace.home != self.native_home:
                self._relocate_thread(workspace.home, request.provider_session_id, workspace.resume)
            if request.text_only:
                request = replace(request, cwd=workspace.home / "work")
            turn = _AppServerTurn(request, resume_path=workspace.resume,
                unrestricted=self._controller.broker.enabled
                and request.sandbox_mode == "workspace-write")
            environment = self.environment({} if request.text_only else None)
            environment["CODEX_HOME"] = str(workspace.home)
            try:
                output = self._controller.run(
                    [str(self.executable), "app-server", "--stdio", "-c",
                     "sqlite_home=" + json.dumps(str(workspace.home)),
                     *(["--strict-config"] if request.text_only else [
                         *tool_server_arguments(
                             request, self._configured_servers(workspace.home, request, environment)),
                         *codex_arguments(request.task_call_socket, request.task_call_operations)])],
                    cwd=request.cwd,
                    storage_paths=(workspace.home, request.cwd),
                    env=environment,
                    timeout_seconds=request.timeout_seconds,
                    on_stdout_line=turn.consume,
                    on_input_ready=turn.connect,
                    on_started=request.on_started,
                    on_process_started=request.on_process_started,
                    on_stop=turn.stop,
                    over_budget=turn.meter.exhausted if request.token_budget else None,
                )
                if output.returncode != 0:
                    raise turn.failure or RuntimeExecutionError(
                        "Codex App Server exited without a usable reply",
                        session_id=turn.thread_id,
                    )
                return turn.finish()
            except RuntimeExecutionError as error:
                if error.session_id is None:
                    error.session_id = turn.thread_id
                raise
            finally:
                turn.disconnect()

    def environment(self, inherited: Mapping[str, str] | None = None) -> dict[str, str]:
        environment = dict(os.environ if inherited is None else inherited)
        for name in tuple(environment):
            if name.startswith("ANTHROPIC_") or name in {"ZAI_AUTH_TOKEN", "CLAUDE_CONFIG_DIR"}:
                environment.pop(name)
        environment["CODEX_HOME"] = str(self.native_home)
        return environment


class _AppServerTurn:
    """One correlated native turn and its outstanding input acknowledgements."""

    def __init__(self, request: RuntimeRequest, *, resume_path: str | None = None,
                 unrestricted: bool = False):
        self.unrestricted = unrestricted
        self.request = request
        self.resume_path = resume_path
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.writer: ProcessInput | None = None
        self.counter = 0
        self.pending: dict[int, tuple[str, str | None]] = {}
        self.sources: set[str] = set()
        self.children: set[str] = set()
        self.child_threads: set[str] = set()
        self.output: str | None = None
        self.model = request.resolved.model
        self.completed = False
        self.acted = False
        self.stopping = False
        self.failure: RuntimeExecutionError | RuntimeUnavailable | None = None
        self.closed = False
        self.meter = TokenMeter(request.token_budget)
        # A resumed thread's totals include earlier turns; count from here.
        self.usage_base: dict[str, int] = {}
        self.lock = RLock()

    def connect(self, writer: ProcessInput) -> None:
        self.writer = writer
        self.send(
            "initialize",
            {
                "clientInfo": {"name": "steward_harness", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            },
        )

    def stop(self) -> None:
        """Request native interruption; terminal handling drains known terminals."""
        with self.lock:
            self.stopping = True
            if self.closed or self.completed or self.failure is not None:
                return
            if self.turn_id is not None:
                self.send("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id})
            elif not any(method == "turn/start" for method, _ in self.pending.values()):
                # No native turn was launched. Don't advance a pending handshake.
                self.closed = True
                self.writer.close()

    def send(self, method: str, params: dict, source: str | None = None) -> None:
        with self.lock:
            self.counter += 1
            self.writer.write(
                json.dumps({"id": self.counter, "method": method, "params": params})
                + "\n"
            )
            self.pending[self.counter] = (method, source)

    def steer(self, message: RuntimeInput) -> None:
        with self.lock:
            if message.source_id in self.sources:
                raise RuntimeExecutionError(
                    "native input source was already offered", session_id=self.thread_id
                )
            if self.closed or self.completed or self.stopping or self.failure is not None or self.turn_id is None:
                self.request.on_input_result(RuntimeInputResult(message.source_id, "rejected"))
                raise NativeInputClosed(
                    "native turn is no longer accepting input",
                    session_id=self.thread_id,
                )
            self.send(
                "turn/steer",
                {
                    "threadId": self.thread_id,
                    "expectedTurnId": self.turn_id,
                    "clientUserMessageId": message.source_id,
                    "input": [{"type": "text", "text": message.attributed_text}],
                },
                message.source_id,
            )
            self.sources.add(message.source_id)

    def consume(self, line: str) -> None:
        try:
            event = json.loads(line)
        except (ValueError, TypeError) as error:
            raise RuntimeExecutionError(
                "Codex emitted malformed JSON", session_id=self.thread_id
            ) from error
        if not isinstance(event, dict):
            raise RuntimeExecutionError(
                "Codex emitted an invalid event", session_id=self.thread_id
            )
        with self.lock:
            if self.closed:
                if "id" in event and self.pending.get(event["id"], (None,))[0] == "turn/steer":
                    self.response(event)
                return
            if "id" in event and "method" in event:
                if self.request.text_only:
                    raise RuntimeExecutionError("Server tool request in text-only inference")
                # Approval grants stay outside cognition. Never approve a
                # provider request just to keep its transport moving.
                self.writer.write(
                    json.dumps(
                        {
                            "id": event["id"],
                            "error": {
                                "code": -32601,
                                "message": "No additional authority granted by this execution",
                            },
                        }
                    )
                    + "\n"
                )
                return
            if "id" in event:
                self.response(event)
                return
            params = event.get("params", {})
            if event.get("method") == "thread/tokenUsage/updated":
                self._meter(params)
                return
            method = event.get("method")
            item = params.get("item", {})
            if (self.request.text_only and method in {"item/started", "item/completed"}
                    and item.get("type") not in {"userMessage", "agentMessage", "reasoning"}):
                raise RuntimeExecutionError("Tool activity in text-only inference")
            if params.get("threadId") != self.thread_id:
                return
            if item.get("type") == "subAgentActivity":
                child = item["agentThreadId"]
                if item["kind"] == "started":
                    self.children.add(child)
                    self.child_threads.add(child)
                elif item["kind"] == "completed":
                    self.children.discard(child)
            if method in ("item/started", "item/completed") and item.get("type") not in (
                None, "userMessage", "agentMessage", "reasoning",
            ):
                self.acted = True
            if method == "turn/completed" and params["turn"]["id"] == self.turn_id:
                terminal = params["turn"]
                if terminal["status"] != "completed":
                    error = terminal.get("error") or {}
                    message = (
                        error.get("message") or "Codex native turn did not complete"
                    )
                    # After a command or edit the checkout holds this turn's
                    # effects: it resumes here or fails, never replays elsewhere.
                    self.failure = (
                        RuntimeUnavailable(message)
                        if _declines_turn(message) and not self.acted
                        else RuntimeExecutionError(message, session_id=self.thread_id)
                    )
                elif self.children:
                    self.failure = RuntimeExecutionError(
                        "Codex returned with unfinished native children",
                        session_id=self.thread_id,
                    )
                else:
                    self.completed = True
                # A terminal turn can leave native shell sessions running.
                # Ask their native owner to stop them before closing transport.
                for thread in sorted({self.thread_id, *self.child_threads}):
                    self.send("thread/backgroundTerminals/clean", {"threadId": thread})
            if (
                method == "item/completed"
                and params.get("turnId") == self.turn_id
                and item.get("type") == "agentMessage"
                and item.get("phase") in (None, "final_answer")
            ):
                if not isinstance(item.get("text"), str):
                    raise RuntimeExecutionError(
                        "Codex emitted invalid agent message text", session_id=self.thread_id,
                    )
                if self.request.text_only and len(item["text"]) > 64_000:
                    raise RuntimeExecutionError("Text-only output exceeded limit")
                self.output = item["text"].strip()[-64_000:]
            elif method == "item/completed" and item.get("type") not in (
                None, "agentMessage", "subAgentActivity",
            ):
                self._report_activity(item)

    def _report_activity(self, item: Mapping[str, object]) -> None:
        """Narrate one completed native item; advisory only, never fatal.

        Only completions are reported. This transport's start events carry no
        shape this adapter verifies, and a progress line is not worth guessing
        at one. A consumer that raises is ignored rather than failing the turn.
        """
        kind = item.get("type")
        if not isinstance(kind, str) or not kind:
            return
        detail = ""
        for key in ("command", "path", "query", "url", "name"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                detail = value.strip()
                break
        try:
            self.request.on_progress(f"{kind} {detail}".strip()[:120])
        except Exception:
            return

    def _meter(self, params: dict) -> None:
        """Count this execution's output across its thread and native children."""
        thread = params.get("threadId")
        # Unbudgeted runs never depend on the usage protocol's shape.
        if self.meter.budget is None or thread is None or (thread != self.thread_id and thread not in self.child_threads):
            return
        usage = params.get("tokenUsage")
        total = usage.get("total") if isinstance(usage, dict) else None
        last = usage.get("last") if isinstance(usage, dict) else None
        if not isinstance(total, dict) or type(total.get("outputTokens")) is not int:
            raise RuntimeExecutionError("Codex reported malformed token usage", session_id=self.thread_id)
        if thread not in self.usage_base:
            before = last.get("outputTokens") if isinstance(last, dict) else 0
            self.usage_base[thread] = total["outputTokens"] - (before if type(before) is int else 0)
        self.meter.report(thread, total["outputTokens"] - self.usage_base[thread])

    def response(self, event: dict) -> None:
        pending = self.pending.get(event["id"])
        if pending is None:
            raise RuntimeExecutionError(
                "Codex returned an uncorrelated response", session_id=self.thread_id
            )
        method, source = pending
        if method == "turn/steer":
            if "error" not in event and (
                not isinstance(event.get("result"), dict)
                or event["result"].get("turnId") != self.turn_id
            ):
                raise RuntimeExecutionError(
                    "Codex returned an invalid steering acknowledgement",
                    session_id=self.thread_id,
                )
            del self.pending[event["id"]]
            self.request.on_input_result(
                RuntimeInputResult(
                    source, "rejected" if "error" in event else "accepted"
                )
            )
            return
        del self.pending[event["id"]]
        if "error" in event:
            message = str(event["error"].get("message", ""))
            if (
                method == "thread/resume"
                and "no rollout found for thread id" in message
            ):
                raise MissingProviderSession("Saved Codex session is unavailable")
            if _declines_turn(message):
                raise RuntimeUnavailable(f"Codex {method} refused: {message}")
            raise RuntimeExecutionError(
                f"Codex {method} failed: {message}", session_id=self.thread_id
            )
        result = event["result"]
        if method == "initialize":
            self.writer.write(
                json.dumps({"method": "initialized", "params": {}}) + "\n"
            )
            params = {
                "cwd": str(self.request.cwd),
                "model": self.request.resolved.model,
                # Let Codex review MCP and sandbox approval requests itself.
                # Any request still delegated to this client remains denied in
                # consume(), so the harness never expands provider authority.
                "approvalPolicy": "never" if self.unrestricted else "on-request",
                "approvalsReviewer": "auto_review",
                "sandbox": "danger-full-access" if self.unrestricted else self.request.sandbox_mode,
            }
            # No effort resolved means Codex keeps whatever its own
            # configuration says, so the override is not sent at all.
            if self.request.resolved.reasoning_effort is not None:
                params["config"] = {
                    "model_reasoning_effort": self.request.resolved.reasoning_effort
                }
            if self.request.text_only:
                params.update(ephemeral=True, approvalPolicy="never", approvalsReviewer="user")
            if self.request.provider_session_id is not None:
                params["threadId"] = self.request.provider_session_id
                if self.resume_path and self.resume_path != self.request.provider_session_id:
                    params["path"] = self.resume_path
            self.send(
                "thread/resume" if self.request.provider_session_id else "thread/start",
                params,
            )
        elif method in {"thread/start", "thread/resume"}:
            thread_id = result["thread"]["id"]
            if validated_uuid(thread_id) is None or (
                self.request.provider_session_id is not None
                and thread_id != self.request.provider_session_id
            ):
                raise RuntimeExecutionError(
                    "Codex returned a different or invalid thread identity"
                )
            self.thread_id = thread_id
            self.model = result.get("model", self.request.resolved.model)
            self.request.on_session_started(thread_id)
            sandbox = {"type": "readOnly"}
            if self.unrestricted:
                sandbox = {"type": "dangerFullAccess"}
            elif self.request.sandbox_mode == "workspace-write":
                sandbox = {
                    "type": "workspaceWrite",
                    "networkAccess": True,
                    "writableRoots": [
                        str(self.request.cwd),
                        *map(str, self.request.writable_roots),
                    ],
                }
            self.send(
                "turn/start",
                {
                    "threadId": thread_id,
                    "sandboxPolicy": sandbox,
                    "input": [
                        {"type": "text", "text": self.request.prompt},
                        *[
                            {"type": "localImage", "path": str(path)}
                            for path in self.request.images
                        ],
                    ],
                },
            )
        elif method == "turn/start":
            self.turn_id = result["turn"]["id"]
            if self.stopping:
                self.stop()
            elif self.request.on_input_ready is not None:
                self.request.on_input_ready(self.steer)
        elif method == "thread/backgroundTerminals/clean":
            if result != {}:
                raise RuntimeExecutionError(
                    "Codex returned an invalid terminal cleanup acknowledgement",
                    session_id=self.thread_id,
                )
            if not any(method == "thread/backgroundTerminals/clean" for method, _ in self.pending.values()):
                self.closed = True
                self.writer.close()

    def disconnect(self) -> None:
        with self.lock:
            self.closed = True
            unresolved = [
                source
                for method, source in self.pending.values()
                if method == "turn/steer"
            ]
            self.pending.clear()
        for source in unresolved:
            self.request.on_input_result(RuntimeInputResult(source, "unresolved"))

    def finish(self) -> RuntimeResult:
        if self.failure is not None:
            raise self.failure
        if (self.stopping or not self.closed or not self.completed or self.thread_id is None
                or (not self.output and not self.request.allow_empty_output)):
            raise RuntimeExecutionError(
                "Codex stream ended before the requested turn completed",
                session_id=self.thread_id,
            )
        return RuntimeResult(
            output=self.output or "",
            resolved=self.request.resolved,
            effective_model=self.model,
            provider_session_id=self.thread_id,
        )


def build_codex(
    provider: ProviderConfig, controller: ProcessController, homes: Mapping[str, Path],
) -> CodexAppServerRuntime:
    """Codex App Server in its own native home."""
    return CodexAppServerRuntime(
        Path(provider.codex_executable),
        controller=controller,
        native_home=homes["codex"],
        credential_home=Path(provider.native_credential_homes.get("codex", homes["codex"])),
    )
