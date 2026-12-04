"""A session is equipped by the harness, the instance and its workspace only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from steward_harness.cognition import Cognition, CognitionRequest
from steward_harness.config.schema import ProviderConfig, StewardConfig, UntrustedExecutionConfig
from steward_harness.conversations import ConversationService
from steward_harness.runtime.contracts import (
    ResolvedModel, RuntimeMisconfigured, RuntimeRequest, RuntimeResult, RuntimeUnavailable, ToolServer,
    resolve_model,
)
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.runtime.native_workspace import native_workspace
from steward_harness.runtime.providers import build_runtimes
from steward_harness.runtime.process import ProcessController
from steward_harness.runtime.providers.codex_app_server import CodexAppServerRuntime, tool_server_arguments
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
        Path(path).mkdir(exist_ok=True)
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


def test_codex_launch_switches_off_account_additions_and_configured_servers(tmp_path) -> None:
    settings = overrides(tool_server_arguments(
        request(tmp_path, "codex", tool_servers=(BROKER,)),
        (("browser", {"command": "/bin/browser"}), ("web", {"url": "https://tools.example/mcp"}),
         ("opaque", {}), ("steward_tasks", {"command": "python3"}))))
    assert settings == {
        "features.apps": False, "features.plugins": False, "features.remote_plugin": False,
        "features.tool_suggest": False, "features.skill_mcp_dependency_install": False,
        # Resolved by Codex from its own configuration, declared by nobody. Each
        # override carries the listed transport, so it stays a valid entry in a
        # reload that does not see the file the server came from.
        "mcp_servers.browser.command": "/bin/browser", "mcp_servers.browser.enabled": False,
        "mcp_servers.web.url": "https://tools.example/mcp", "mcp_servers.web.enabled": False,
        "mcp_servers.opaque.enabled": False,
        "mcp_servers.broker.command": BROKER.command, "mcp_servers.broker.args": [],
        "mcp_servers.broker.enabled": True, "mcp_servers.broker.startup_timeout_sec": 45,
    }
    declared = overrides(tool_server_arguments(request(tmp_path, "codex", tool_servers=(BROWSER,)), ()))
    assert declared["mcp_servers.browser.args"] == list(BROWSER.args)
    assert declared["mcp_servers.browser.tool_timeout_sec"] == 60
    assert "mcp_servers.browser.startup_timeout_sec" not in declared
    assert not [key for key in overrides(tool_server_arguments(request(tmp_path, "codex"), ()))
                if key.startswith("mcp_servers.")]


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_declared_arguments_reach_the_provider_as_written(tmp_path, provider) -> None:
    server = ToolServer("notes", "/usr/local/bin/notes-mcp", ("--katalog", "/srv/anteckningar/åäö"))
    run = request(tmp_path, provider, tool_servers=(server,))
    if provider == "codex":
        arguments = tool_server_arguments(run, ())
        assert 'mcp_servers.notes.args=["--katalog", "/srv/anteckningar/åäö"]' in arguments
    else:
        config, = option(runtimes(tmp_path)[provider]._command(run, None), "--mcp-config")
        assert "/srv/anteckningar/åäö" in config
        assert json.loads(config)["mcpServers"]["notes"]["args"] == list(server.args)


def fake_codex(tmp_path: Path, listing: object, *, status: int = 0) -> Path:
    """A `codex` that answers `mcp list --json` the way the native CLI does."""
    executable = tmp_path / "fake-codex"
    executable.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "assert sys.argv[1:] == ['mcp', 'list', '--json'], sys.argv\n"
        f"print(json.dumps({{'home': os.environ['CODEX_HOME'], 'cwd': os.getcwd()}}), file=sys.stderr)\n"
        f"print({json.dumps(listing)!r} if isinstance({listing!r}, str) else json.dumps({listing!r}))\n"
        f"sys.exit({status})\n")
    executable.chmod(0o755)
    return executable


def listed_server(name: str, *, enabled: bool = True, url: str | None = None) -> dict:
    """One entry of `codex mcp list --json`, as Codex 0.160.1 and 0.172.0 print it."""
    transport = ({"type": "stdio", "command": "/bin/" + name, "args": [], "env": None, "env_vars": [],
                  "cwd": None} if url is None else
                 {"type": "streamable_http", "url": url, "bearer_token_env_var": None, "http_headers": None,
                  "env_http_headers": None, "http_headers_helper": None})
    return {"name": name, "enabled": enabled, "disabled_reason": None, "transport": transport,
            "startup_timeout_sec": None, "tool_timeout_sec": 60.0, "auth_status": "unsupported"}


def codex_runtime(tmp_path: Path, listing: object, **fake) -> CodexAppServerRuntime:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    return CodexAppServerRuntime(
        fake_codex(tmp_path, listing, **fake), native_home=home,
        controller=ProcessController(UntrustedExecutionBroker(UntrustedExecutionConfig())))


def test_codex_is_asked_which_servers_it_resolves_for_the_launch(tmp_path) -> None:
    runtime = codex_runtime(tmp_path, [
        listed_server("browser"), listed_server("project-tool"), listed_server("retired", enabled=False),
        listed_server("web", url="https://tools.example/mcp"), listed_server("steward_tasks")])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    launch_home = tmp_path / "launch-home"
    launch_home.mkdir()
    # Only what Codex reports enabled is switched off: a file the harness could
    # read but Codex does not load (an untrusted workspace's) is never named.
    assert runtime._configured_servers(
        launch_home, request(workspace, "codex"), runtime.environment({})) == (
            ("browser", {"command": "/bin/browser"}), ("project-tool", {"command": "/bin/project-tool"}),
            ("web", {"url": "https://tools.example/mcp"}))


def test_codex_lists_with_the_launch_home_and_working_directory(tmp_path) -> None:
    runtime = codex_runtime(tmp_path, [])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    listed = runtime._controller.run(
        [str(runtime.executable), "mcp", "list", "--json"], cwd=workspace,
        env={**runtime.environment({}), "CODEX_HOME": str(tmp_path / "launch-home")}, timeout_seconds=10)
    assert json.loads(listed.stderr) == {"home": str(tmp_path / "launch-home"),
                                         "cwd": str(workspace.resolve())}


@pytest.mark.parametrize("listing,fake,cause,message", [
    ([listed_server("broker")], {}, "tool-server-collision:broker",
     "'broker' is declared by the instance and also configured in .*"
     "codex-home/config.toml or .*/.codex/config.toml"),
    ([listed_server("broker", enabled=False)], {}, "tool-server-collision:broker",
     "'broker' is declared by the instance and also"),
    ([listed_server("a.b")], {}, "tool-server-name:a.b",
     "'a.b' in .*codex-home/config.toml or .*has a name no Codex override"),
    ("not json", {}, "tool-server-listing", "could not list the tool servers"),
    ([], {"status": 1}, "tool-server-listing", "could not list the tool servers"),
    ({"servers": []}, {}, "tool-server-listing", "could not list the tool servers"),
])
def test_codex_declines_a_run_it_cannot_give_exactly_its_declared_servers(
        tmp_path, listing, fake, cause, message) -> None:
    runtime = codex_runtime(tmp_path, listing, **fake)
    # Declining lets the next configured provider take the run; the cause is
    # one that lasts until an operator changes configuration.
    with pytest.raises(RuntimeMisconfigured, match=message) as declined:
        runtime._configured_servers(
            runtime.native_home, request(tmp_path, "codex", tool_servers=(BROKER,)), runtime.environment({}))
    assert isinstance(declined.value, RuntimeUnavailable) and declined.value.cause == cause


class Declining:
    family = "codex"

    def __init__(self, error):
        self.error = error
        from steward_harness.runtime.contracts import SESSION_WORKSPACE_CAPABILITIES
        self.capabilities = SESSION_WORKSPACE_CAPABILITIES

    def available(self):
        from steward_harness.runtime.contracts import Availability
        return Availability(True)

    def execute(self, request):
        raise self.error


def test_a_decline_is_never_silent_when_a_fallback_takes_the_run(tmp_path, caplog) -> None:
    told = []
    fallback = RecordingAdapter()
    fallback.family = "claude"

    def run(error):
        cognition = Cognition({"codex": Declining(error), "claude": fallback},
                              on_misconfigured=lambda *report: told.append(report))
        with caplog.at_level("WARNING", logger="steward_harness.cognition"):
            return cognition.run(CognitionRequest(
                execution_id="rhythm-turn", profile="fast", prompt="work", cwd=tmp_path, timeout_seconds=10,
                provider_order=("codex", "claude")))

    # Something that passes by itself: logged, and nobody is paged.
    assert run(RuntimeUnavailable("usage limit reached")).resolved.provider == "claude"
    assert caplog.records[-1].getMessage() == "codex declined rhythm-turn: usage limit reached"
    assert told == []
    # Something that lasts until configuration changes: also handed on, by cause.
    assert run(RuntimeMisconfigured("server 'broker' is configured twice",
                                    cause="tool-server-collision:broker")).resolved.provider == "claude"
    assert caplog.records[-1].getMessage() == "codex declined rhythm-turn: server 'broker' is configured twice"
    assert told == [("codex", "tool-server-collision:broker", "server 'broker' is configured twice")]


def test_a_failing_operator_report_does_not_cost_the_run(tmp_path) -> None:
    def broken(*_):
        raise OSError("state unavailable")

    fallback = RecordingAdapter()
    fallback.family = "claude"
    cognition = Cognition({"codex": Declining(RuntimeMisconfigured("x", cause="c")), "claude": fallback},
                          on_misconfigured=broken)
    assert cognition.run(CognitionRequest(
        execution_id="e", profile="fast", prompt="work", cwd=tmp_path, timeout_seconds=10,
        provider_order=("codex", "claude"))).output == "done"


def test_the_operator_is_told_once_per_cause_through_the_report_ledger(tmp_path) -> None:
    from steward_harness.attempts import Attempts
    state = StateDatabase(tmp_path / "state.db")
    report = Attempts(state).report
    first = report("provider-configuration:codex:tool-server-collision:broker", "declining")
    again = report("provider-configuration:codex:tool-server-collision:broker", "declining")
    other = report("provider-configuration:codex:tool-server-name:a.b", "declining")
    assert (first, again, other) == (True, False, True)


# CI installs the CLI, so there its absence fails instead of skipping.
@pytest.mark.skipif(shutil.which("codex") is None and not os.environ.get("CI"),
                    reason="needs the native Codex CLI")
def test_the_native_codex_accepts_the_composed_arguments(tmp_path) -> None:
    """Contract with the installed CLI: no model call, a private home, no network beyond loopback."""
    home, workspace, elsewhere = tmp_path / "codex-home", tmp_path / "workspace", tmp_path / "elsewhere"
    (workspace / ".codex").mkdir(parents=True)
    home.mkdir()
    elsewhere.mkdir()
    untrusted = tmp_path / "untrusted"
    (untrusted / ".codex").mkdir(parents=True)
    for repository in (workspace, untrusted):
        subprocess.run(["git", "init", "-q", str(repository)], check=True)
    # A home entry in TOML that Python's parser rejects, an HTTP server, and a
    # workspace Codex is told to trust. A second workspace it does not trust
    # carries a server Codex never loads.
    (home / "config.toml").write_text(
        '[mcp_servers.home-tool]\ncommand = "/bin/true"\nenv = {\n  A = "1",\n}\n'
        '[mcp_servers.web-tool]\nurl = "http://127.0.0.1:9/mcp"\n'
        f'[projects.{json.dumps(str(workspace.resolve()))}]\ntrust_level = "trusted"\n')
    (workspace / ".codex/config.toml").write_text('[mcp_servers.project-tool]\ncommand = "/bin/true"\n')
    (untrusted / ".codex/config.toml").write_text('[mcp_servers.untrusted-tool]\ncommand = "/bin/true"\n')
    runtime = CodexAppServerRuntime(
        Path(shutil.which("codex")), native_home=home,
        controller=ProcessController(UntrustedExecutionBroker(UntrustedExecutionConfig())))
    environment = runtime.environment({"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    from steward_harness.runtime.task_call_mcp import codex_arguments

    def composed(cwd):
        run = request(cwd, "codex", tool_servers=(BROWSER,), native_memory=False,
                      task_call_socket="/run/tasks.sock", task_call_operations=("notify",))
        configured = runtime._configured_servers(home, run, environment)
        return configured, [*tool_server_arguments(run, configured),
                            *codex_arguments(run.task_call_socket, run.task_call_operations)]

    def native(cwd):
        return dict(cwd=cwd, env={**environment, "CODEX_HOME": str(home)},
                    capture_output=True, text=True, timeout=60)

    configured, arguments = composed(untrusted)
    assert dict(configured) == {"home-tool": {"command": "/bin/true"},
                                "web-tool": {"url": "http://127.0.0.1:9/mcp"}}
    configured, arguments = composed(workspace)
    assert dict(configured) == {"home-tool": {"command": "/bin/true"},
                                "web-tool": {"url": "http://127.0.0.1:9/mcp"},
                                "project-tool": {"command": "/bin/true"}}
    # The same configuration load an app-server launch performs: where the
    # workspace's file is seen, and where a reload does not see it.
    for cwd in (workspace, elsewhere):
        resolved = subprocess.run([str(runtime.executable), *arguments, "mcp", "list", "--json"], **native(cwd))
        assert resolved.returncode == 0, resolved.stderr
        assert {server["name"]: server["enabled"] for server in json.loads(resolved.stdout)} == {
            "home-tool": False, "web-tool": False, "project-tool": False,
            "browser": True, "steward_tasks": True}
        # Input stays open until the answer arrives: a closed pipe lets the
        # server leave before it has replied.
        server = subprocess.Popen(
            [str(runtime.executable), "app-server", "--stdio", "-c", "sqlite_home=" + json.dumps(str(home)),
             *arguments], cwd=cwd, env={**environment, "CODEX_HOME": str(home)}, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            server.stdin.write(json.dumps({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "contract", "version": "0"}}}) + "\n")
            server.stdin.flush()
            answered = threading.Thread(target=lambda: replies.append(server.stdout.readline()), daemon=True)
            replies: list[str] = []
            answered.start()
            answered.join(60)
            assert replies and "result" in json.loads(replies[0]), server.poll()
        finally:
            server.kill()
            server.communicate()


def test_deepseek_launch_patch_adds_one_client_per_declared_server(tmp_path) -> None:
    from steward_harness.runtime.providers.deepseek import tool_server_patches
    assert tool_server_patches(request(tmp_path, "deepseek")) == []
    browser, broker = tool_server_patches(request(tmp_path, "deepseek", tool_servers=(BROWSER, BROKER)))
    client, = browser["insert"]
    assert client["id"] == "tool-server-browser" and client["name"] == "@deepseek-ai/dsh-mcp-client"
    assert client["config"] == {
        "serverName": "browser", "transport": "stdio", "command": BROWSER.command,
        "args": list(BROWSER.args), "failOnStartupError": False, "reconnect": {"enabled": False},
        "toolCallTimeoutMs": 60_000}
    # The client has no startup timeout to set; only the per-call one is passed.
    assert broker["insert"][0]["config"]["serverName"] == "broker"
    assert not [key for key in broker["insert"][0]["config"] if "imeout" in key]
    # The server keeps its declared name; the patch entry's id is hyphenated.
    notes, = tool_server_patches(request(
        tmp_path, "deepseek", tool_servers=(ToolServer("team_notes_2", "/bin/notes"),)))
    assert notes["insert"][0]["id"] == "tool-server-team-notes-2"
    assert notes["insert"][0]["config"]["serverName"] == "team_notes_2"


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


def test_startup_names_what_provider_homes_and_accounts_hold_that_no_run_is_offered(tmp_path, caplog) -> None:
    from steward_harness.daemon import report_withheld_equipment
    claude = runtimes(tmp_path)["claude"]
    home = tmp_path / "claude"
    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {"broker": {"command": "/bin/broker"}, "browser": {"command": "/bin/browser"}},
        "claudeAiMcpEverConnected": ["claude.ai Mail"]}))
    (home / "skills/synced/bucket/office").mkdir(parents=True)
    (home / "skills/synced/bucket/office/SKILL.md").write_text("account skill")
    codex = codex_runtime(tmp_path, [listed_server("browser"), listed_server("broker"),
                                     listed_server("a.b"), listed_server("retired", enabled=False)])
    assert claude.inventory(frozenset({"broker"})) == ([
        "tool server browser (Claude home)", "account connector claude.ai Mail", "account skill office"], [])
    withheld, blocking = codex.inventory(frozenset({"broker"}))
    assert withheld[0] == "tool server browser (Codex configuration)"
    # Knowable before any run: a declared name Codex also configures, and a
    # name no override can address.
    assert [cause for cause, _ in blocking] == ["tool-server-collision:broker", "tool-server-name:a.b"]
    assert "codex-home/config.toml" in blocking[0][1]

    class Broken:
        def inventory(self, declared):
            raise OSError("home unreadable")

    told = []
    with caplog.at_level("WARNING", logger="steward_harness.daemon"):
        report_withheld_equipment({"claude": claude, "codex": codex, "glm": Broken(), "other": object()},
                                  frozenset({"broker"}), lambda *report: told.append(report))
    claude_line, codex_line, broken_line = [record.getMessage() for record in caplog.records]
    assert claude_line.startswith("claude executions are not offered: tool server browser (Claude home); "
                                  "account connector claude.ai Mail; account skill office.")
    assert "tool server browser (Codex configuration); " in codex_line and "account feature apps" in codex_line
    assert "tool server broker" not in claude_line + codex_line and "retired" not in codex_line
    # Inspection informs an operator; it never decides whether the steward starts.
    assert broken_line == "could not inspect what glm executions are not offered: home unreadable"
    assert [(provider, cause) for provider, cause, _ in told] == [
        ("codex", "tool-server-collision:broker"), ("codex", "tool-server-name:a.b")]


def test_startup_does_not_wait_for_the_inventory(tmp_path) -> None:
    """A provider slow to say what it holds delays neither startup nor health."""
    from steward_harness.daemon import StewardDaemon
    workdir = tmp_path / "work"
    workdir.mkdir()
    config = StewardConfig.model_validate({
        "identity": {"name": "Steward", "slug": "test"},
        "provider": {"state_db": str(tmp_path / "state.db"), "workdir": str(workdir)}})
    asked, release = threading.Event(), threading.Event()

    class Slow(RecordingAdapter):
        def inventory(self, declared):
            asked.set()
            assert release.wait(30)
            return [], [("tool-server-collision:broker", "configured twice")]

    daemon = StewardDaemon(config, tmp_path / "steward.yaml", adapters={"codex": Slow()})
    key = "hold:provider-configuration:codex:tool-server-collision:broker:"
    with daemon._daemon_lease():
        daemon._start_owned()
        try:
            # Startup has returned while the provider is still being asked.
            assert asked.wait(10) and not release.is_set()
            state = StateDatabase(tmp_path / "state.db")
            day = int(time.time() // 86_400)
            assert not state.result_receipt(key + str(day))
            release.set()
            deadline = time.monotonic() + 10
            while not (state.result_receipt(key + str(day)) or state.result_receipt(key + str(day + 1))):
                assert time.monotonic() < deadline, "the operator was not told what blocks the provider"
                time.sleep(.02)
            told = state.result_receipt(key + str(day)) or state.result_receipt(key + str(day + 1))
            assert "codex is declining runs" in told["reply"] and "configured twice" in told["reply"]
        finally:
            release.set()
            daemon.stop()


# Provider memory: a scheduled or procedure run neither receives nor writes it.

def memory_settings(tmp_path, provider, **overrides) -> tuple[bool, str]:
    runtime = runtimes(tmp_path)[provider]
    run = request(tmp_path, provider, **overrides)
    settings = json.loads(option(runtime._command(run, None), "--settings")[0])

    class Stop(Exception):
        pass

    class Controller:
        broker = runtime._controller.broker

        def run(self, command, *, env, **_):
            raise Stop(env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"])

    runtime._controller = Controller()
    with pytest.raises(Stop) as launched:
        runtime._execute(run, None, runtime.environment({}))
    return settings["autoMemoryEnabled"], str(launched.value)


@pytest.mark.parametrize("provider", ["claude", "glm"])
def test_claude_memory_takes_part_only_in_writable_runs_that_keep_notes(tmp_path, provider) -> None:
    writable = dict(sandbox_mode="workspace-write")
    # A conversation or an ordinary task.
    assert memory_settings(tmp_path, provider, **writable) == (True, "0")
    # A rhythm turn or a procedure run.
    assert memory_settings(tmp_path, provider, native_memory=False, **writable) == (False, "1")
    assert memory_settings(tmp_path, provider) == (False, "1")


def test_codex_memory_stays_off_for_a_run_that_keeps_no_notes(tmp_path) -> None:
    from steward_harness.runtime.native_evidence import record_mappings
    assert "features.memories" not in overrides(tool_server_arguments(request(tmp_path, "codex"), ()))
    assert overrides(tool_server_arguments(
        request(tmp_path, "codex", native_memory=False), ()))["features.memories"] is False
    # Codex is given no memory directory in the world: its feature is off by default.
    assert "memories" not in record_mappings("codex")
    assert not [path for path in record_mappings("codex").values() if path.startswith("memories")]


def test_only_conversations_take_provider_memory(tmp_path) -> None:
    cognition = FakeCognition()
    service = ConversationService(
        StateDatabase(tmp_path / "state.db"), cognition,  # type: ignore[arg-type]
        provider_order=("codex",), profile="balanced", workspace=tmp_path, timeout_seconds=30)
    turn = dict(operator_id="operator", text="work")
    service.run_turn(transport="telegram", transport_key="chat", source_event_key="one", **turn)
    service.run_turn(transport="desk", transport_key="1", source_event_key="two", **turn)
    service.run_turn(transport="rhythm", transport_key="sleep", source_event_key="three", **turn)
    assert [request.native_memory for request in cognition.requests] == [True, True, False]
    adapter = RecordingAdapter()
    Cognition({"codex": adapter}).run(CognitionRequest(
        execution_id="e", profile="fast", prompt="work", cwd=tmp_path, timeout_seconds=10,
        provider_order=("codex",), native_memory=False))
    assert adapter.requests[0].native_memory is False


# Skills: the overlay each launch home receives.

@pytest.fixture
def seeded(tmp_path):
    home = tmp_path / "home"
    (home / "skills/instance-skill").mkdir(parents=True)
    (home / "skills/instance-skill/SKILL.md").write_text("instance")
    bucket = home / "skills/synced/account-bucket/office"
    bucket.mkdir(parents=True)
    (bucket / "SKILL.md").write_text("from the provider account")
    world = checkout(tmp_path / "world", {"consolidate": "world skill", "commit": "world commit"})
    return UntrustedExecutionBroker(UntrustedExecutionConfig()), home, world


def checkout(root: Path, skills: dict[str, str]) -> Path:
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, text in skills.items():
        (root / ".agents/skills" / name).mkdir(parents=True)
        (root / ".agents/skills" / name / "SKILL.md").write_text(text)
    return root


def launch(seeded, provider, *, cwd=None, owner="telegram:owner"):
    broker, home, world = seeded
    run = request(cwd or world, provider, sandbox_mode="workspace-write", native_owner=owner)
    records = "sessions" if provider == "codex" else "projects"
    return native_workspace(broker, run, home, mappings={records: f"artefacts/{provider}/{records}"},
                            resume_pattern=f"artefacts/{provider}/{records}/**/{{session}}.jsonl")


def listed(native) -> dict[str, str]:
    return {entry.name: (entry / "SKILL.md").read_text()
            for entry in (native.home / "skills").iterdir() if (entry / "SKILL.md").is_file()}


BUNDLED = {path.parent.name: path.read_text() for path in
           (Path(__file__).resolve().parents[1] / "src/steward_harness/skills").glob("*/SKILL.md")}


@pytest.mark.parametrize("provider", ["claude", "glm", "deepseek"])
def test_a_provider_that_does_not_find_workspace_skills_is_given_them(seeded, provider) -> None:
    _, _, world = seeded
    with launch(seeded, provider) as native:
        skills = listed(native)
        # The harness's and the instance's, plus the workspace's own; a
        # workspace skill never takes a harness or instance name.
        assert skills == {**BUNDLED, "instance-skill": "instance", "consolidate": "world skill"}
        assert (native.home / "skills/consolidate").resolve() == world / ".agents/skills/consolidate"
        # Only Claude Code keeps an account bucket under this name.
        assert (native.home / "skills/synced").exists() == (provider == "deepseek")
    assert (world / ".agents/skills/commit/SKILL.md").read_text() == "world commit"


def test_codex_finds_workspace_skills_itself_and_is_given_no_links(seeded) -> None:
    with launch(seeded, "codex") as native:
        assert listed(native) == {**BUNDLED, "instance-skill": "instance"}
        # Codex has no account bucket in its skills directory; nothing is withheld by name.
        assert (native.home / "skills/synced").is_symlink()


@pytest.mark.parametrize("provider", ["claude", "glm"])
def test_every_provider_can_load_the_same_harness_instance_and_workspace_skills(seeded, provider) -> None:
    _, _, world = seeded
    with launch(seeded, "codex") as codex, launch(seeded, provider) as other:
        natively_found = {entry.name: (entry / "SKILL.md").read_text()
                          for entry in (world / ".agents/skills").iterdir()}
        home = lambda native: {name: text for name, text in listed(native).items() if name != "synced"}
        # Codex lists its home and the workspace; a shared name appears in both.
        assert set(home(codex)) | set(natively_found) == set(home(other))


def test_an_owner_home_follows_the_checkout_each_launch_runs_in(seeded, tmp_path) -> None:
    _, _, world = seeded
    with launch(seeded, "claude") as first:
        assert (first.home / "skills/consolidate").resolve() == world / ".agents/skills/consolidate"
    later = checkout(tmp_path / "later", {"outward": "another checkout"})
    with launch(seeded, "claude", cwd=later) as second:
        assert second.home == first.home
        assert listed(second) == {**BUNDLED, "instance-skill": "instance", "outward": "another checkout"}
        assert not (second.home / "skills/consolidate").is_symlink()
    bare = checkout(tmp_path / "bare", {})
    with launch(seeded, "claude", cwd=bare) as third:
        assert listed(third) == {**BUNDLED, "instance-skill": "instance"}


def test_an_instance_skill_added_later_takes_its_name_back_from_the_workspace(seeded) -> None:
    _, home, world = seeded
    with launch(seeded, "claude") as first:
        assert listed(first)["consolidate"] == "world skill"
    (home / "skills/consolidate").mkdir()
    (home / "skills/consolidate/SKILL.md").write_text("instance consolidate")
    with launch(seeded, "claude") as second:
        assert second.home == first.home
        assert listed(second)["consolidate"] == "instance consolidate"
    assert (world / ".agents/skills/consolidate/SKILL.md").read_text() == "world skill"


def test_an_owner_home_that_linked_the_account_bucket_lets_go_of_it(seeded) -> None:
    _, home, _ = seeded
    with launch(seeded, "claude") as native:
        pass
    # What every home prepared before this change holds.
    (native.home / "skills/synced").symlink_to(home / "skills/synced", target_is_directory=True)
    with launch(seeded, "claude") as again:
        assert again.home == native.home
        assert not (again.home / "skills/synced").exists()
    assert (home / "skills/synced/account-bucket/office/SKILL.md").read_text() == "from the provider account"


def test_workspace_skill_links_never_leave_the_workspace(seeded, tmp_path) -> None:
    _, _, world = seeded
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text("elsewhere")
    (world / ".agents/skills/linked").symlink_to(outside, target_is_directory=True)
    (world / ".agents/skills/.hidden").mkdir()
    (world / ".agents/skills/.hidden/SKILL.md").write_text("hidden")
    (world / ".agents/skills/empty").mkdir()
    with launch(seeded, "claude") as native:
        assert set(listed(native)) == {*BUNDLED, "instance-skill", "consolidate"}
