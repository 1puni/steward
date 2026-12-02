"""A session is equipped by the harness, the instance and its workspace only."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from steward_harness.cognition import Cognition, CognitionRequest
from steward_harness.config.schema import ProviderConfig, StewardConfig, UntrustedExecutionConfig
from steward_harness.conversations import ConversationService
from steward_harness.runtime.contracts import (
    ResolvedModel, RuntimeExecutionError, RuntimeRequest, RuntimeResult, ToolServer, resolve_model,
)
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.runtime.providers import build_runtimes
from steward_harness.runtime.providers.codex_app_server import tool_server_arguments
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


def runtimes(tmp_path: Path):
    homes = {name: str(tmp_path / name) for name in ("codex", "claude", "glm")}
    for path in homes.values():
        Path(path).mkdir()
    token = tmp_path / "token"
    token.write_text("router-token")
    return build_runtimes(ProviderConfig(native_homes=homes, glm_credential_path=str(token)),
                          UntrustedExecutionBroker(UntrustedExecutionConfig()))


def option(command: list[str], name: str) -> list[str]:
    """Every value given to a repeatable native option."""
    return [command[index + 1] for index, argument in enumerate(command) if argument == name]


@pytest.mark.parametrize("provider", ["claude", "glm"])
@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
def test_claude_launch_loads_exactly_the_harness_and_declared_servers(tmp_path, provider, sandbox) -> None:
    runtime = runtimes(tmp_path)[provider]
    command = runtime._command(request(
        tmp_path, provider, sandbox_mode=sandbox, task_call_socket="/run/tasks.sock",
        task_call_operations=("notify",), tool_servers=(BROWSER, BROKER)), None)
    assert command.count("--strict-mcp-config") == 1
    config, = option(command, "--mcp-config")
    servers = json.loads(config)["mcpServers"]
    assert set(servers) == {"steward_tasks", "browser", "broker"}
    assert servers["browser"] == {"command": BROWSER.command, "args": list(BROWSER.args)}
    assert servers["broker"] == {"command": BROKER.command, "args": []}
    allowed = command[command.index("--allowed-tools") + 1:command.index("--model")]
    assert {"mcp__steward_tasks__task", "mcp__browser", "mcp__broker"} <= set(allowed)
    # Connectors of the logged-in account are switched off for every launch.
    assert runtime.environment({})["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"


@pytest.mark.parametrize("provider", ["claude", "glm"])
def test_claude_launch_without_declarations_loads_no_other_server(tmp_path, provider) -> None:
    runtime = runtimes(tmp_path)[provider]
    bare = runtime._command(request(tmp_path, provider), None)
    assert "--strict-mcp-config" in bare
    assert option(bare, "--mcp-config") == ['{"mcpServers":{}}']
    assert not [argument for argument in bare if argument.startswith("mcp__")]
    tasks = runtime._command(request(tmp_path, provider, task_call_socket="/run/tasks.sock"), None)
    assert set(json.loads(option(tasks, "--mcp-config")[0])["mcpServers"]) == {"steward_tasks"}
    assert [argument for argument in tasks if argument.startswith("mcp__")] == ["mcp__steward_tasks__task"]


def overrides(arguments: list[str]) -> dict[str, object]:
    assert arguments[0::2] == ["-c"] * (len(arguments) // 2)
    return {key: json.loads(value) for key, _, value in
            (argument.partition("=") for argument in arguments[1::2])}


def test_codex_launch_switches_off_account_additions_and_undeclared_servers(tmp_path) -> None:
    settings = overrides(tool_server_arguments(
        request(tmp_path, "codex", tool_servers=(BROKER,)), ("broker", "browser", "steward_tasks")))
    assert settings == {
        "features.apps": False, "features.plugins": False, "features.remote_plugin": False,
        "features.tool_suggest": False, "features.skill_mcp_dependency_install": False,
        # Configured in the native home but not declared for this run.
        "mcp_servers.browser.enabled": False,
        "mcp_servers.broker.command": BROKER.command, "mcp_servers.broker.args": [],
        "mcp_servers.broker.enabled": True, "mcp_servers.broker.startup_timeout_sec": 45,
    }
    declared = overrides(tool_server_arguments(request(tmp_path, "codex", tool_servers=(BROWSER,)), ()))
    assert declared["mcp_servers.browser.args"] == list(BROWSER.args)
    assert declared["mcp_servers.browser.tool_timeout_sec"] == 60
    assert "mcp_servers.browser.startup_timeout_sec" not in declared
    bare = overrides(tool_server_arguments(request(tmp_path, "codex"), ("browser", "broker")))
    assert {key: value for key, value in bare.items() if key.startswith("mcp_servers.")} == {
        "mcp_servers.browser.enabled": False, "mcp_servers.broker.enabled": False}


def test_codex_reads_configured_servers_from_its_home_and_the_workspace(tmp_path) -> None:
    runtime = runtimes(tmp_path)["codex"]
    home, workspace = tmp_path / "codex", tmp_path / "workspace"
    (workspace / ".codex").mkdir(parents=True)
    run = request(workspace, "codex")
    assert runtime._configured_servers(home, run) == ()
    (home / "config.toml").write_text(
        'model = "m"\n[mcp_servers.browser]\ncommand = "/bin/browser"\n'
        '[mcp_servers.broker]\ncommand = "/bin/broker"\nargs = ["x"]\n')
    (workspace / ".codex/config.toml").write_text('[mcp_servers.project-tool]\ncommand = "/bin/p"\n')
    assert runtime._configured_servers(home, run) == ("broker", "browser", "project-tool")


@pytest.mark.parametrize("config", ["[mcp_servers\n", '[mcp_servers."a b"]\ncommand = "/bin/x"\n',
                                    'mcp_servers = "none"\n'])
def test_codex_does_not_start_when_it_cannot_scope_configured_servers(tmp_path, config) -> None:
    runtime = runtimes(tmp_path)["codex"]
    (tmp_path / "codex/config.toml").write_text(config)
    with pytest.raises(RuntimeExecutionError, match="cannot scope"):
        runtime._configured_servers(tmp_path / "codex", request(tmp_path, "codex"))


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
