"""Claude/GLM stream lifecycle: init gating, background-agent notices, results."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_stream_fixtures import (
    EVENTS as CAPTURED_EVENTS,
    ROOT_COMMAND as CAPTURED_ROOT_COMMAND,
    SESSION_ID as CAPTURED_SESSION,
    STATUS as CAPTURED_STATUS,
    WAKEUP_COMMAND,
)
from steward_harness.config.schema import UntrustedExecutionConfig
from steward_harness.runtime.contracts import (
    RuntimeExecutionError,
    RuntimeRequest,
    RuntimeUnavailable,
    SandboxMode,
    resolve_model,
)
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.runtime.process import ProcessController
from steward_harness.runtime.providers.claude import ClaudeInputStream, ClaudeRuntime, _ClaudeLifecycle
from steward_harness.runtime.providers.codex_app_server import CodexAppServerRuntime

_ZAI = "https://api.z.ai/api/anthropic"

_SESSION = "11111111-1111-1111-1111-111111111111"


def _controller() -> ProcessController:
    return ProcessController(UntrustedExecutionBroker(UntrustedExecutionConfig()))


def test_process_cancel_terminates_provider_process_group(tmp_path: Path) -> None:
    controller = _controller()
    child_pids: list[int] = []
    errors: list[RuntimeExecutionError] = []
    ready = threading.Event()
    stoppers: list = []
    script = (
        "import subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "print(p.pid,flush=True); time.sleep(60)"
    )

    def run() -> None:
        try:
            controller.run(
                [sys.executable, "-c", script],
                cwd=tmp_path,
                env=os.environ,
                timeout_seconds=30,
                on_stdout_line=lambda line: (child_pids.append(int(line)), ready.set()),
                on_started=stoppers.append,
            )
        except RuntimeExecutionError as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(5), "provider child did not start"
    stoppers[0]()
    thread.join(5)

    assert not thread.is_alive()
    assert errors and "cancelled" in str(errors[0])
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(child_pids[0], 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("provider child survived process-group cancellation")


def _lifecycle() -> _ClaudeLifecycle:
    return _ClaudeLifecycle(None, "GLM")


def _line(event: dict) -> str:
    return json.dumps(event)


def _init() -> str:
    return _line(
        {"type": "system", "subtype": "init", "session_id": _SESSION, "model": "glm-5.3"}
    )


def _task_notification() -> str:
    # As emitted for a background agent: no session_id anywhere in the event.
    return _line(
        {
            "type": "system",
            "subtype": "task_notification",
            "task_id": "ac85f6ea14c0dcce2",
            "status": "stopped",
            "output_file": "/tmp/x/tasks/ac85f6ea14c0dcce2.output",
            "summary": "No completion record was found for background agent.",
        }
    )


def _result() -> str:
    return _line(
        {
            "type": "result",
            "subtype": "success",
            "terminal_reason": "completed",
            "session_id": _SESSION,
            "result": "did the thing",
            "usage": {"input_tokens": 1},
        }
    )


def test_notification_before_init_is_tolerated() -> None:
    """A resumed session reports orphaned background agents before init."""
    lifecycle = _lifecycle()
    lifecycle.consume_event(json.loads(_task_notification()))
    lifecycle.consume_event(json.loads(_init()))
    lifecycle.consume_event(json.loads(_result()))
    assert lifecycle.finish() == ("did the thing", _SESSION, "glm-5.3")


def _dev_intent() -> dict:
    # Synthetic envelope from Claude Code 2.1.281's project scanner.
    return {"type": "system", "subtype": "dev_intent",
            "kind": "android_app", "trigger": "project_scan"}


@pytest.mark.parametrize("provider", ["Claude", "GLM"])
@pytest.mark.parametrize("resumed", [False, True])
def test_dev_intent_is_informational_throughout_turn(provider, resumed):
    lifecycle = _ClaudeLifecycle(_SESSION if resumed else None, provider)
    assert lifecycle.consume_event(_dev_intent()) is None
    assert lifecycle.session_id is None and lifecycle.effective_model is None
    assert lifecycle.consume_event(json.loads(_init())) == _SESSION
    lifecycle.consume_event(_dev_intent())
    lifecycle.consume_event(json.loads(_result()))
    lifecycle.consume_event(_dev_intent())
    assert lifecycle.finish() == ("did the thing", _SESSION, "glm-5.3")


@pytest.mark.parametrize("initialized", [False, True])
def test_dev_intent_cannot_complete_a_turn(initialized):
    lifecycle = _lifecycle()
    if initialized:
        lifecycle.consume_event(json.loads(_init()))
    lifecycle.consume_event(_dev_intent())
    with pytest.raises(RuntimeExecutionError, match="before a successful terminal result"):
        lifecycle.finish()


@pytest.mark.parametrize("event, match", [
    ({"type": "system", "subtype": "unknown"}, "did not start with system init"),
    ({"type": "assistant", "subtype": "dev_intent"}, "did not start with system init"),
    ({"type": "error", "error": {"message": "synthetic error"}}, "did not start with system init"),
    (json.loads(_result()), "did not start with system init"),
    ({"type": "system", "subtype": "init", "session_id": "bad", "model": "model"},
     "invalid persistent session identity"),
    ({"type": "system", "subtype": "init", "session_id": _SESSION}, "omitted its effective model"),
])
def test_dev_intent_preserves_initialization_gate(event, match):
    lifecycle = _lifecycle()
    lifecycle.consume_event(_dev_intent())
    with pytest.raises(RuntimeExecutionError, match=match):
        lifecycle.consume_event(event)


def test_dev_intent_preserves_resume_identity():
    lifecycle = _ClaudeLifecycle("22222222-2222-4222-8222-222222222222", "Claude")
    lifecycle.consume_event(_dev_intent())
    with pytest.raises(RuntimeExecutionError, match="resumed a different"):
        lifecycle.consume_event(json.loads(_init()))


@pytest.mark.parametrize("event, match", [
    ({"type": "error", "session_id": _SESSION, "error": {"message": "synthetic failure"}},
     "synthetic failure"),
    ({**json.loads(_result()), "is_error": True, "result": "synthetic failure"}, "synthetic failure"),
    ({**json.loads(_result()), "terminal_reason": "interrupted"}, "did not finish"),
    ({**json.loads(_result()), "session_id": "22222222-2222-4222-8222-222222222222"},
     "different persistent session identity"),
    ({**json.loads(_result()), "session_id": None}, "invalid persistent session identity"),
])
def test_dev_intent_preserves_turn_failures(event, match):
    lifecycle = _lifecycle()
    lifecycle.consume_event(_dev_intent())
    lifecycle.consume_event(json.loads(_init()))
    lifecycle.consume_event(_dev_intent())
    with pytest.raises(RuntimeExecutionError, match=match):
        lifecycle.consume_event(event)


@pytest.mark.parametrize("line", ['{"type":"system","subtype":"dev_intent"', '[]', '{"subtype":"dev_intent"}'])
def test_malformed_dev_intent_stream_is_rejected(line):
    with pytest.raises(RuntimeExecutionError, match="malformed event stream"):
        _lifecycle().decode(line)


def test_notification_mid_turn_is_tolerated() -> None:
    """A background agent finishing mid-turn reports after init, without a session id."""
    lifecycle = _lifecycle()
    lifecycle.consume_event(json.loads(_init()))
    lifecycle.consume_event(json.loads(_task_notification()))
    lifecycle.consume_event(json.loads(_result()))
    assert lifecycle.finish()[0] == "did the thing"


def test_non_init_first_event_still_rejected() -> None:
    from steward_harness.runtime.contracts import RuntimeExecutionError

    lifecycle = _lifecycle()
    with pytest.raises(RuntimeExecutionError, match="did not start with system init"):
        lifecycle.consume_event({"type": "assistant", "session_id": _SESSION})


def test_late_native_task_notice_does_not_replace_terminal_result():
    lifecycle = _lifecycle()
    lifecycle.consume_event(json.loads(_init()))
    lifecycle.consume_event(json.loads(_result()))
    lifecycle.consume_event(json.loads(_task_notification()))
    assert lifecycle.finish()[0] == "did the thing"


class _Wire:
    """The adapter's stdin end of the native command queue."""

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.closed = False

    def write(self, text: str) -> None:
        assert not self.closed
        self.messages.append(json.loads(text))

    def close(self) -> None:
        self.closed = True


def _post_turn_wait(tmp_path: Path) -> tuple[ClaudeInputStream, _Wire, str, list[str]]:
    """The adapter as the captured turn began: its offered prompt is the root command.

    Claude Code 2.1.337 wrote the retained stdout (tests/claude_stream_fixtures.py)
    for a turn that ended with a background command and a scheduled wakeup still
    pending. The adapter chose the root command's UUID then, and chooses another
    now, so that one identity is substituted; everything else is as captured.
    """
    started: list[str] = []
    request = RuntimeRequest(
        execution_id="post-turn-wait", resolved=resolve_model("glm", "fast"),
        provider_session_id=None, prompt="work", cwd=tmp_path, timeout_seconds=300,
        sandbox_mode="workspace-write", on_session_started=started.append,
    )
    stream = ClaudeInputStream(request, _ClaudeLifecycle(None, "GLM"))
    wire = _Wire()
    stream.connect(wire)
    root = wire.messages[-1]["uuid"]
    return stream, wire, root, started


def _captured(root: str, events=CAPTURED_EVENTS) -> list[str]:
    return [line.replace(CAPTURED_ROOT_COMMAND, root) for line in events]


def test_captured_post_turn_wait_completes_with_the_last_native_result(tmp_path: Path) -> None:
    stream, wire, root, started = _post_turn_wait(tmp_path)
    assert sum(1 for line in CAPTURED_EVENTS if '"keep_alive"' in line) >= 1
    for line in _captured(root):
        stream.consume(line)
    stream.finish()
    assert wire.closed
    # The background command's notice and the wakeup each opened a native turn
    # after the heartbeat; the last of them is the execution's word.
    assert stream.lifecycle.finish() == (CAPTURED_STATUS, CAPTURED_SESSION, "claude-sonnet-4-6")
    assert started == [CAPTURED_SESSION], "a heartbeat or a later init started another session"
    assert stream.results == stream.completed == {root, WAKEUP_COMMAND}


def test_captured_heartbeat_after_the_result_keeps_that_result(tmp_path: Path) -> None:
    # The same turn, cut where the real one was: the result, its completion,
    # and the first heartbeat, which ended the turn as an invalid identity.
    events = CAPTURED_EVENTS[: [i for i, line in enumerate(CAPTURED_EVENTS) if '"keep_alive"' in line][0] + 1]
    stream, wire, root, _ = _post_turn_wait(tmp_path)
    for line in _captured(root, events):
        stream.consume(line)
    stream.finish()
    assert wire.closed and stream.lifecycle.finish() == (
        CAPTURED_STATUS, CAPTURED_SESSION, "claude-sonnet-4-6")


def test_heartbeat_alone_completes_no_turn(tmp_path: Path) -> None:
    stream, wire, root, _ = _post_turn_wait(tmp_path)
    for line in _captured(root, CAPTURED_EVENTS[:3]):  # queued, started, init
        stream.consume(line)
    for _ in range(3):
        stream.consume('{"type":"keep_alive"}')
    assert not wire.closed and not stream.results and not stream.completed
    assert stream.expected_results == {root}, "the root command's own expectation, nothing from the heartbeat"
    with pytest.raises(RuntimeExecutionError, match="before correlated command completion"):
        stream.finish()
    with pytest.raises(RuntimeExecutionError, match="before a successful terminal result"):
        stream.lifecycle.finish()


@pytest.mark.parametrize("heartbeat", [
    '{"type":"keep_alive"}',
    '{"type":"keep_alive","sessionId":"%s"}' % _SESSION,
])
def test_lifecycle_itself_still_demands_identity_on_every_event(heartbeat):
    # The stream drops the heartbeat before the lifecycle sees it. The lifecycle
    # keeps no exemption of its own: a camelCase identity is none to it.
    lifecycle = _lifecycle()
    with pytest.raises(RuntimeExecutionError, match="did not start with system init"):
        lifecycle.consume_event(json.loads(heartbeat))
    lifecycle.consume_event(json.loads(_init()))
    with pytest.raises(RuntimeExecutionError, match="invalid persistent session identity"):
        lifecycle.consume_event(json.loads(heartbeat))


def _request(
    tmp_path: Path, sandbox_mode: SandboxMode = "read-only"
) -> RuntimeRequest:
    return RuntimeRequest(
        execution_id="turn-1",
        resolved=resolve_model("claude", "balanced"),
        provider_session_id=None,
        prompt="inspect the repository",
        cwd=tmp_path,
        timeout_seconds=30,
        sandbox_mode=sandbox_mode,
    )


def test_claude_command_enforces_native_sandbox_and_scoped_tools(
    tmp_path: Path,
) -> None:
    runtime = ClaudeRuntime(controller=_controller(), native_home=tmp_path)
    read_only = runtime._command(_request(tmp_path), None)
    writable = runtime._command(_request(tmp_path, "workspace-write"), None)

    assert "--dangerously-skip-permissions" not in read_only
    settings = json.loads(read_only[read_only.index("--settings") + 1])
    assert settings["sandbox"] == {
        "enabled": True,
        "failIfUnavailable": True,
        "allowUnsandboxedCommands": False,
        "network": {"allowAllUnixSockets": True},
    }
    assert read_only[read_only.index("--permission-mode") + 1] == "dontAsk"
    assert "Write" not in read_only
    assert "Bash(git status:*)" in read_only
    assert writable[writable.index("--permission-mode") + 1] == "acceptEdits"
    assert "Write" in writable
    assert "Bash" in writable
    for command in (read_only, writable):
        assert command[-4:] == ["-p", "--input-format", "stream-json", "--replay-user-messages"]
        assert _request(tmp_path).prompt not in command


def test_fenced_read_only_run_is_bounded_by_the_operating_system(tmp_path: Path, monkeypatch) -> None:
    """Where the OS mounts the working directory read-only, no command list is needed."""
    monkeypatch.setattr(UntrustedExecutionBroker, "fences_read_only", property(lambda self: True))
    controller = ProcessController(UntrustedExecutionBroker(
        UntrustedExecutionConfig(user="steward", group="steward",
                                 home="/var/lib/steward-agent")))
    runtime = ClaudeRuntime(controller=controller, native_home=tmp_path)
    read_only = runtime._command(_request(tmp_path), None, fenced=True)

    assert read_only[read_only.index("--permission-mode") + 1] == "bypassPermissions"
    assert "--allowed-tools" not in read_only
    assert json.loads(read_only[read_only.index("--settings") + 1])["sandbox"] == {"enabled": False}
    assert not runtime._fenced(_request(tmp_path, "workspace-write"))
    launch = tmp_path / "home" / ".steward-owner-x"
    separate = {"CLAUDE_CONFIG_DIR": str(launch), "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(tmp_path / "creds")}
    routed = {**separate, "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(launch / ".steward-routed-auth")}
    containing = {**separate, "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(tmp_path / "home")}
    assert runtime._fenced(_request(tmp_path), separate)
    assert runtime._fenced(_request(tmp_path), routed)
    # Re-opening a store that contains the native home would re-open every launch home.
    assert not runtime._fenced(_request(tmp_path), containing)


def test_fenced_run_reopens_only_provider_dirs_and_the_execution_tmpdir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(UntrustedExecutionBroker, "fences_read_only", property(lambda self: True))
    controller = ProcessController(UntrustedExecutionBroker(UntrustedExecutionConfig(
        user="steward", group="steward", home="/var/lib/steward-agent", tmpdir="/var/tmp/agent")))
    runtime = ClaudeRuntime(controller=controller, native_home=tmp_path)
    seen = {}

    def run(command, **kwargs):
        seen.update(kwargs)
        raise RuntimeExecutionError("stop here")

    monkeypatch.setattr(controller, "run", run)
    launch = tmp_path / "launch"
    environment = {"CLAUDE_CONFIG_DIR": str(launch), "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(launch / "auth"),
                   "CLAUDE_CODE_TMPDIR": str(launch / "tmp"), "TMPDIR": "/controller/tmp"}
    with pytest.raises(RuntimeExecutionError):
        runtime._execute(_request(tmp_path), None, environment)

    assert seen["read_only"] == (Path("/"),)
    assert set(seen["writable"]) == {launch, launch / "auth", launch / "tmp", Path("/var/tmp/agent")}


def test_unfenced_host_refuses_a_read_only_mount_rather_than_running_unbounded(tmp_path: Path) -> None:
    from steward_harness.runtime.execution import ExecutionBoundaryUnavailable

    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    assert not broker.fences_read_only
    with pytest.raises(ExecutionBoundaryUnavailable):
        broker.popen([sys.executable, "-c", "pass"], cwd=tmp_path, env={}, read_only=(tmp_path,))


def test_read_only_run_hides_conventional_declared_and_linked_credentials(tmp_path: Path) -> None:
    home, provisioned = tmp_path / "home", tmp_path / "github-auth" / "org"
    provisioned.mkdir(parents=True)
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "gh").symlink_to(provisioned)
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig(
        read_only_hidden=(str(tmp_path / "github-auth"),)))

    hidden = broker._read_only_hidden(home)

    assert home / ".config" / "gh" in hidden and provisioned in hidden
    assert tmp_path / "github-auth" in hidden and home / ".ssh" in hidden


def test_read_only_hidden_must_be_absolute() -> None:
    with pytest.raises(ValueError):
        UntrustedExecutionConfig(read_only_hidden=("relative",))


def test_only_fenced_units_get_private_tmp_and_no_new_privileges(monkeypatch, tmp_path) -> None:
    from steward_harness.runtime import ownership

    captured = []
    monkeypatch.setattr(ownership, "prerequisites", lambda: None)
    monkeypatch.setattr(ownership, "process_identity", lambda pid: "start")
    monkeypatch.setattr(ownership, "OwnedProcess", lambda argv, **kw: captured.append(argv))
    monkeypatch.setattr(ownership.tempfile, "mkdtemp", lambda **kw: str(tmp_path / f"s{len(captured)}"))
    for index in range(2):
        (tmp_path / f"s{index}").mkdir()
    ownership.popen(["true"], tmp_path, {}, uid=1, gid=1, groups=[0, 4, 1])
    ownership.popen(["true"], tmp_path, {}, uid=1, gid=1, read_only=[Path("/")])
    plain, fenced = captured
    # The launcher gets the controller's resolved list, never group 0.
    assert json.loads((tmp_path / "s0" / "invocation.json").read_text())["groups"] == [1, 4]
    assert "NoNewPrivileges=yes" not in plain and "PrivateTmp=yes" not in plain
    assert "NoNewPrivileges=yes" in fenced and "PrivateTmp=yes" in fenced and "ReadOnlyPaths=/" in fenced


def test_invocation_unit_mounts_the_fence() -> None:
    from steward_harness.runtime.ownership import _mount_properties

    assert _mount_properties([Path("/srv/org")], [Path("/srv/org/.native")], [Path("/home/a/.ssh")]) == [
        "-p", "ReadOnlyPaths=/srv/org", "-p", "ReadWritePaths=-/srv/org/.native",
        "-p", "InaccessiblePaths=-/home/a/.ssh"]
    for bad in (Path("relative"), Path("/with space")):
        with pytest.raises(ValueError):
            _mount_properties([bad], [], [])


def test_dropped_identity_grants_unrestricted_workspace(tmp_path: Path) -> None:
    """A dropped OS identity is what makes unrestricted workspace execution safe.

    This used to require a container specifically, which made unrestricted
    execution a reason to run Docker rather than a consequence of having a
    boundary at all.
    """
    controller = ProcessController(UntrustedExecutionBroker(
        UntrustedExecutionConfig(user="steward", group="steward",
                                 home="/var/lib/steward-agent")))
    runtime = ClaudeRuntime(controller=controller, native_home=tmp_path)
    writable = runtime._command(_request(tmp_path, "workspace-write"), None)

    assert writable[writable.index("--permission-mode") + 1] == "bypassPermissions"
    settings = json.loads(writable[writable.index("--settings") + 1])
    assert settings["sandbox"] == {"enabled": False}
    # Read-only turns are unaffected: the boundary is not a reason to widen them.
    read_only = runtime._command(_request(tmp_path), None)
    assert read_only[read_only.index("--permission-mode") + 1] == "dontAsk"


def test_absent_boundary_keeps_the_provider_asking(tmp_path: Path) -> None:
    runtime = ClaudeRuntime(controller=_controller(), native_home=tmp_path)
    writable = runtime._command(_request(tmp_path, "workspace-write"), None)
    assert writable[writable.index("--permission-mode") + 1] == "acceptEdits"


@pytest.mark.parametrize("writable", [False, True])
def test_native_memory_enablement_reaches_provider_environment(tmp_path, monkeypatch, writable):
    runtime = ClaudeRuntime(controller=_controller(), native_home=tmp_path)
    captured = {}

    def capture(command, *, env, **kwargs):
        captured.update(env)
        raise RuntimeError("captured launch")

    monkeypatch.setattr(runtime._controller, "run", capture)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "1")
    request = _request(tmp_path, "workspace-write" if writable else "read-only")
    with pytest.raises(RuntimeError, match="captured launch"):
        runtime.execute(request)
    assert captured["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == ("0" if writable else "1")


def test_provider_children_receive_only_their_provider_credentials(
    tmp_path: Path, monkeypatch,
) -> None:
    inherited = {
        "ANTHROPIC_API_KEY": "anthropic",
        "GEMINI_API_KEY": "gemini",
        "GOOGLE_API_KEY": "google",
        "OPENAI_API_KEY": "openai",
        "ZAI_AUTH_TOKEN": "zai-ambient",
    }
    glm_token = tmp_path / "zai-token"
    glm_token.write_text("zai-file", encoding="utf-8")
    monkeypatch.setenv("ZAI_AUTH_TOKEN", "unrelated-controller-token")

    claude = ClaudeRuntime(controller=_controller(), native_home=tmp_path).environment(inherited)
    codex = CodexAppServerRuntime(controller=_controller(), native_home=tmp_path).environment(inherited)
    glm_runtime = ClaudeRuntime(
        Path(sys.executable), controller=_controller(), native_home=tmp_path,
        family="glm", base_url=_ZAI, credential_path=glm_token,
    )
    assert glm_runtime.available().available
    glm = glm_runtime.environment(inherited)

    assert claude["ANTHROPIC_API_KEY"] == "anthropic"
    assert "OPENAI_API_KEY" not in claude
    assert codex["OPENAI_API_KEY"] == "openai"
    assert "ANTHROPIC_API_KEY" not in codex
    assert glm["ANTHROPIC_AUTH_TOKEN"] == "zai-file"
    assert glm["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert "ANTHROPIC_API_KEY" not in glm
    assert "OPENAI_API_KEY" not in glm
    assert "ZAI_AUTH_TOKEN" not in glm

    glm_token.unlink()
    assert not glm_runtime.available().available
    with pytest.raises(RuntimeUnavailable, match="GLM credential is unavailable"):
        glm_runtime.environment(inherited)


def test_claude_explicit_routing_replaces_ambient_endpoint_identity(tmp_path: Path) -> None:
    inherited = {
        "ANTHROPIC_API_KEY": "ambient-key",
        "ANTHROPIC_BASE_URL": "https://ambient.invalid",
        "ANTHROPIC_AUTH_TOKEN": "ambient-token",
        "ZAI_AUTH_TOKEN": "zai-ambient",
    }
    router_token = tmp_path / "router-token"
    router_token.write_text("ci_live_router", encoding="utf-8")
    runtime = ClaudeRuntime(
        Path(sys.executable),
        controller=_controller(),
        native_home=tmp_path,
        base_url="https://gateway.example.com",
        credential_path=router_token,
    )
    assert runtime.available().available
    environment = runtime.environment(inherited)
    assert environment["ANTHROPIC_BASE_URL"] == "https://gateway.example.com"
    assert environment["ANTHROPIC_AUTH_TOKEN"] == "ci_live_router"
    assert "ANTHROPIC_API_KEY" not in environment
    assert "ZAI_AUTH_TOKEN" not in environment

    router_token.unlink()
    assert not runtime.available().available
    with pytest.raises(RuntimeUnavailable, match="Claude credential is unavailable"):
        runtime.environment(inherited)


def test_claude_explicit_routing_needs_base_url_and_credential_together(tmp_path: Path) -> None:
    token = tmp_path / "router-token"
    token.write_text("ci_live_router", encoding="utf-8")
    with pytest.raises(ValueError, match="both base URL and credential path"):
        ClaudeRuntime(
            Path(sys.executable),
            controller=_controller(),
            native_home=tmp_path,
            base_url="https://gateway.example.com",
        )
    with pytest.raises(ValueError, match="both base URL and credential path"):
        ClaudeRuntime(
            Path(sys.executable),
            controller=_controller(),
            native_home=tmp_path,
            credential_path=token,
        )


def test_glm_base_url_is_configurable_and_defaults_to_zai(tmp_path: Path) -> None:
    token = tmp_path / "zai-token"
    token.write_text("zai-file", encoding="utf-8")
    default = ClaudeRuntime(
        Path(sys.executable), controller=_controller(), native_home=tmp_path,
        family="glm", base_url=_ZAI, credential_path=token,
    )
    assert default.environment()["ANTHROPIC_BASE_URL"] == _ZAI
    routed = ClaudeRuntime(
        Path(sys.executable), controller=_controller(), native_home=tmp_path,
        family="glm", base_url="https://gateway.example.com", credential_path=token,
    )
    assert routed.environment()["ANTHROPIC_BASE_URL"] == "https://gateway.example.com"
    assert routed.environment()["ANTHROPIC_AUTH_TOKEN"] == "zai-file"


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_provider_adapter_does_not_hide_session_persistence_defects(tmp_path, provider):
    resolved = resolve_model(provider, "balanced")

    def fail(session):
        raise ValueError("broken persistence invariant")

    executable = tmp_path / "provider"
    if provider == "codex":
        script = (
            "import json,sys\n"
            "if sys.argv[1:3]==['mcp','list']: print('[]'); sys.exit(0)\n"
            "for line in sys.stdin:\n"
            " event=json.loads(line)\n"
            " if event.get('method')=='initialize': result={}\n"
            f" elif event.get('method')=='thread/start': result={{'thread':{{'id':{_SESSION!r}}}}}\n"
            " else: continue\n"
            " print(json.dumps({'id':event['id'],'result':result}),flush=True)\n"
        )
    else:
        event = {"type": "system", "subtype": "init", "session_id": _SESSION, "model": resolved.model}
        script = "import time\nprint(" + repr(json.dumps(event)) + ",flush=True)\ntime.sleep(60)\n"
    executable.write_text(f"#!{sys.executable}\n" + script)
    executable.chmod(0o755)
    runtime = (CodexAppServerRuntime if provider == "codex" else ClaudeRuntime)(
        executable, controller=_controller(), native_home=tmp_path,
    )
    request = RuntimeRequest(
        execution_id="persistence", resolved=resolved, provider_session_id=None,
        prompt="Inspect current evidence.", cwd=tmp_path, timeout_seconds=5,
        sandbox_mode="read-only", on_session_started=fail,
    )
    with pytest.raises(ValueError, match="broken persistence invariant"):
        runtime.execute(request)


@pytest.mark.parametrize("reason", ["cancel", "timeout"])
@pytest.mark.parametrize("cooperates", [True, False])
def test_codex_native_interrupt_reaches_process_and_bounds_cleanup(tmp_path, monkeypatch, reason, cooperates):
    """Exercise adapter wiring over real pipes, including a refusing provider."""
    from textwrap import dedent
    from steward_harness.runtime.process import ProcessTimeout

    if not cooperates:
        monkeypatch.setattr("steward_harness.runtime.process._COOPERATIVE_GRACE_SECONDS", .2)
        monkeypatch.setattr("steward_harness.runtime.process._TERMINATION_GRACE_SECONDS", .2)
    transcript, checkpoint = tmp_path / "requests.jsonl", tmp_path / "checkpoint"
    executable = tmp_path / "codex"
    executable.write_text(f"#!{sys.executable}\n" + dedent(f'''
        import json, pathlib, signal, sys
        if sys.argv[1:3] == ['mcp', 'list']: print('[]'); sys.exit(0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for line in sys.stdin:
            event = json.loads(line)
            with open({str(transcript)!r}, 'a') as log:
                log.write(line)
            method = event.get('method')
            if method == 'initialize':
                result = {{}}
            elif method == 'thread/start':
                result = {{'thread': {{'id': {_SESSION!r}}}}}
            elif method == 'turn/start':
                result = {{'turn': {{'id': 'working'}}}}
            elif method == 'turn/interrupt':
                assert event['params'] == {{'threadId': {_SESSION!r}, 'turnId': 'working'}}
                if not {cooperates!r}:
                    continue
                pathlib.Path({str(checkpoint)!r}).write_text('final native write')
                print(json.dumps({{'id': event['id'], 'result': {{}}}}), flush=True)
                print(json.dumps({{'method': 'turn/completed', 'params': {{
                    'threadId': {_SESSION!r}, 'turn': {{'id': 'working', 'status': 'interrupted'}}
                }}}}), flush=True)
                continue
            elif method == 'thread/backgroundTerminals/clean':
                result = {{}}
            else:
                continue
            print(json.dumps({{'id': event['id'], 'result': result}}), flush=True)
    '''))
    executable.chmod(0o755)
    stoppers = []
    runtime = CodexAppServerRuntime(executable, controller=_controller(), native_home=tmp_path)
    request = RuntimeRequest(
        execution_id="interrupted", resolved=resolve_model("codex", "fast"),
        provider_session_id=None, prompt="do work", cwd=tmp_path,
        timeout_seconds=1 if reason == "timeout" else 30,
        on_started=stoppers.append,
        on_input_ready=lambda _send: stoppers[0]() if reason == "cancel" else None,
    )
    started = time.monotonic()
    with pytest.raises(RuntimeExecutionError, match="cancelled" if reason == "cancel" else "timed out") as raised:
        runtime.execute(request)
    assert time.monotonic() - started < 5, "interruption retained the original 30s deadline"
    assert raised.value.session_id == _SESSION
    assert isinstance(raised.value, ProcessTimeout) == (reason == "timeout")
    methods = [json.loads(line).get("method") for line in transcript.read_text().splitlines()]
    assert methods.count("turn/interrupt") == 1
    assert ("thread/backgroundTerminals/clean" in methods) == cooperates
    assert checkpoint.exists() == cooperates
    if cooperates:
        assert checkpoint.read_text() == "final native write"


@pytest.mark.parametrize("family", ["claude", "glm"])
def test_retained_claude_project_namespace_is_fixed_inside_each_owner_home(tmp_path, monkeypatch, family):
    from dataclasses import replace

    seed = tmp_path / 'seed'
    seed.mkdir()
    runtime = ClaudeRuntime(controller=_controller(), native_home=seed, family=family)
    launches = []

    def capture(command, *, env, **kwargs):
        launches.append(dict(env))
        temporary = Path(env['CLAUDE_CONFIG_DIR']) / '.steward-tmp'
        assert env['CLAUDE_CODE_TMPDIR'] == str(temporary)
        settings = json.loads(command[command.index('--settings') + 1])
        assert settings['env']['CLAUDE_CODE_TMPDIR'] == str(temporary)
        assert temporary.is_dir() and not temporary.is_symlink()
        raise RuntimeError('captured launch')

    monkeypatch.setattr(runtime._controller, 'run', capture)
    monkeypatch.setenv('CLAUDE_CODE_PROJECT_DIR_NAME', 'ambient-unrelated-project')
    monkeypatch.setenv('CLAUDE_SECURESTORAGE_CONFIG_DIR', '/unrelated/private/authority')
    for owner in ('one', 'one', 'two', None):
        request = replace(_request(tmp_path), native_owner=owner, resolved=resolve_model(family, 'fast'))
        with pytest.raises(RuntimeError, match='captured launch'):
            runtime.execute(request)
    assert [env.get('CLAUDE_CODE_PROJECT_DIR_NAME') for env in launches] == ['steward'] * 3 + [None]
    assert launches[0]['CLAUDE_CONFIG_DIR'] == launches[1]['CLAUDE_CONFIG_DIR']
    assert launches[0]['CLAUDE_CONFIG_DIR'] != launches[2]['CLAUDE_CONFIG_DIR']
    assert launches[3]['CLAUDE_CONFIG_DIR'] == str(seed)
    assert all(env['CLAUDE_SECURESTORAGE_CONFIG_DIR'] == str(seed) for env in launches)


@pytest.mark.parametrize('family', ['claude', 'glm'])
@pytest.mark.parametrize('access', ['read-only', 'workspace-write'])
def test_native_transcript_retention_is_explicit_and_keeps_persistence(tmp_path, family, access):
    runtime = ClaudeRuntime(controller=_controller(), native_home=tmp_path, family=family)
    command = runtime._command(_request(tmp_path, access), None)
    settings = json.loads(command[command.index('--settings') + 1])
    assert settings['cleanupPeriodDays'] == 365000
    assert '--no-session-persistence' not in command


@pytest.mark.parametrize('family', ['claude', 'glm'])
@pytest.mark.parametrize('owner', [None, 'owner'])
def test_routed_provider_does_not_use_seed_oauth_store(tmp_path, monkeypatch, family, owner):
    from dataclasses import replace

    seed = tmp_path / 'seed'
    seed.mkdir()
    token = tmp_path / 'router-token'
    token.write_text('router-credential')
    runtime = ClaudeRuntime(controller=_controller(), native_home=seed, family=family,
                            base_url='https://router.invalid', credential_path=token)
    captured = {}
    def capture(command, *, env, **kwargs):
        captured.update(env)
        raise RuntimeError('captured launch')
    monkeypatch.setattr(runtime._controller, 'run', capture)
    with pytest.raises(RuntimeError, match='captured launch'):
        runtime.execute(replace(_request(tmp_path), native_owner=owner))
    assert captured['ANTHROPIC_AUTH_TOKEN'] == 'router-credential'
    assert captured['CLAUDE_SECURESTORAGE_CONFIG_DIR'] == str(Path(captured['CLAUDE_CONFIG_DIR']) / '.steward-routed-auth')
    assert captured['CLAUDE_SECURESTORAGE_CONFIG_DIR'] != str(seed)
