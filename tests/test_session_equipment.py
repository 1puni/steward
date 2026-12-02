"""A session is equipped by the harness, the instance and its workspace only."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from steward_harness.cognition import Cognition, CognitionRequest
from steward_harness.config.schema import StewardConfig
from steward_harness.conversations import ConversationService
from steward_harness.runtime.contracts import (
    ResolvedModel, RuntimeRequest, RuntimeResult, ToolServer, resolve_model,
)
from steward_harness.state import StateDatabase

BROWSER = ToolServer("browser", "/usr/local/bin/browser-mcp", ("--profile", "/srv/browser"),
                     tool_timeout_seconds=60)
BROKER = ToolServer("broker", "/usr/local/bin/broker-mcp", startup_timeout_seconds=45)


def configured(**tool_servers) -> StewardConfig:
    procedure = {"instructions": "/srv/procedures/p.md", "provider": "codex", "model": {"model": "m"}}
    return StewardConfig.model_validate({
        "identity": {"name": "t", "slug": "t"},
        "procedures": {"finance": procedure, "sleep": procedure},
        "tool_servers": tool_servers,
    })


def test_an_execution_is_offered_only_the_servers_declared_for_it() -> None:
    config = configured(
        browser={"command": BROWSER.command, "args": list(BROWSER.args), "tool_timeout_seconds": 60,
                 "conversations": True, "tasks": True},
        broker={"command": BROKER.command, "startup_timeout_seconds": 45,
                "conversations": True, "procedures": ["finance"]},
    )
    assert config.tool_servers_for(kind="conversations") == (BROWSER, BROKER)
    assert config.tool_servers_for(kind="tasks") == (BROWSER,)
    assert config.tool_servers_for(procedure="finance") == (BROKER,)
    # A procedure's run is never given what conversations or plain tasks are.
    assert config.tool_servers_for(procedure="sleep") == ()
    assert config.tool_servers_for(procedure="sleep", kind="tasks") == ()
    assert config.tool_servers_for(procedure=None, kind="tasks") == (BROWSER,)


def test_a_declared_server_is_offered_to_nobody_by_default() -> None:
    config = configured(browser={"command": BROWSER.command})
    assert config.tool_servers_for(kind="conversations") == ()
    assert config.tool_servers_for(kind="tasks") == ()
    assert config.tool_servers_for(procedure="finance") == ()
    assert configured().tool_servers_for(kind="conversations") == ()


@pytest.mark.parametrize("name,server,message", [
    ("steward_tasks", {"command": "/bin/server"}, "invalid tool server name"),
    ("Bad-Name", {"command": "/bin/server"}, "invalid tool server name"),
    ("browser", {"command": "server"}, "bounded absolute path"),
    ("browser", {"command": "/bin/server", "procedures": ["absent"]}, "unknown procedure"),
    ("browser", {"command": "/bin/server", "procedures": ["sleep", "sleep"]}, "must be unique"),
    ("browser", {"command": "/bin/server", "environment": {"TOKEN": "x"}}, "Extra inputs"),
])
def test_tool_server_declarations_are_validated(name, server, message) -> None:
    with pytest.raises(ValidationError, match=message):
        configured(**{name: server})


def request(tmp_path: Path, provider: str, **overrides) -> RuntimeRequest:
    return replace(RuntimeRequest(
        execution_id="native", resolved=resolve_model(provider, "fast"),
        provider_session_id=None, prompt="work", cwd=tmp_path, timeout_seconds=10,
    ), **overrides)


def test_text_only_inference_takes_no_tool_servers(tmp_path) -> None:
    with pytest.raises(ValueError, match="tool-free"):
        request(tmp_path, "claude", text_only=True, tool_servers=(BROWSER,))
    with pytest.raises(ValueError, match="declared once"):
        request(tmp_path, "claude", tool_servers=(BROWSER, BROWSER))


class RecordingAdapter:
    family = "codex"

    def __init__(self):
        self.requests = []
        from steward_harness.runtime.contracts import SESSION_WORKSPACE_CAPABILITIES
        self.capabilities = SESSION_WORKSPACE_CAPABILITIES

    def available(self):
        from steward_harness.runtime.contracts import Availability
        return Availability(True)

    def execute(self, request):
        self.requests.append(request)
        return RuntimeResult(output="done", resolved=request.resolved,
                             effective_model=request.resolved.model, provider_session_id="session")


def test_cognition_hands_the_declared_servers_to_the_provider(tmp_path) -> None:
    adapter = RecordingAdapter()
    Cognition({"codex": adapter}).run(CognitionRequest(
        execution_id="e", profile="fast", prompt="work", cwd=tmp_path, timeout_seconds=10,
        provider_order=("codex",), tool_servers=(BROKER,)))
    assert adapter.requests[0].tool_servers == (BROKER,)


class FakeCognition:
    def __init__(self):
        self.requests = []

    def run(self, request, *, execution_id=None):
        request = request() if callable(request) else request
        self.requests.append(request)
        return RuntimeResult(output="ok", resolved=ResolvedModel("codex", "balanced", "m", None),
                             effective_model="m", provider_session_id=None)


def test_conversations_and_rhythms_are_offered_their_own_servers(tmp_path) -> None:
    cognition = FakeCognition()
    service = ConversationService(
        StateDatabase(tmp_path / "state.db"), cognition,  # type: ignore[arg-type]
        provider_order=("codex",), profile="balanced", workspace=tmp_path, timeout_seconds=30,
        tool_servers=(BROWSER,))
    turn = dict(operator_id="operator", text="work")
    service.run_turn(transport="telegram", transport_key="chat", source_event_key="one", **turn)
    service.run_turn(transport="rhythm", transport_key="sleep", source_event_key="two", **turn)
    service.run_turn(transport="rhythm", transport_key="finance", source_event_key="three",
                     tool_servers=(BROKER,), **turn)
    assert [request.tool_servers for request in cognition.requests] == [(BROWSER,), (), (BROKER,)]
