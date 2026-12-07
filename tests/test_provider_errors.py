"""Native terminal failures preserve diagnostics, session identity and ownership."""

import json
import sys
from dataclasses import replace

import pytest

from steward_harness.runtime.contracts import (
    RuntimeExecutionError,
    RuntimeUnavailable,
    resolve_model,
)
from steward_harness.runtime.providers.claude import ClaudeRuntime, _ClaudeLifecycle
from steward_harness.cognition import Cognition
from test_cognition import FakeAdapter, _request as cognition_request
from test_runtime_lifecycle import _SESSION, _controller, _init, _request, _result


def lifecycle(provider="Claude"):
    parser = _ClaudeLifecycle(None, provider)
    parser.consume_event(json.loads(_init()))
    return parser


def assistant(message, error=None, **extra):
    return {
        "type": "assistant",
        "session_id": _SESSION,
        "error": error,
        "message": {"content": [{"type": "text", "text": message}]},
        **extra,
    }


def failed(**extra):
    return {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "session_id": _SESSION,
        **extra,
    }


def test_terminal_failure_retains_root_assistant_error():
    parser = lifecycle()
    message = "API failure with provider detail"
    parser.consume_event(assistant(message, "authentication_failed"))
    with pytest.raises(RuntimeExecutionError) as caught:
        parser.consume_event(failed())
    assert str(caught.value) == "Claude: " + message
    assert caught.value.session_id == _SESSION


def test_terminal_failure_retains_diagnostic_without_assistant_error():
    parser = lifecycle()
    with pytest.raises(RuntimeExecutionError) as caught:
        parser.consume_event(
            failed(api_error_status=429, errors=["native API failure"])
        )
    assert str(caught.value) == "Claude: native API failure"
    assert caught.value.session_id == _SESSION


def test_glm_diagnostic_is_retained_without_parsing_business_payload():
    message = "API Error: 429 {broken}"
    parser = lifecycle("GLM")
    parser.consume_event(assistant(message, "rate_limit"))
    with pytest.raises(RuntimeExecutionError) as caught:
        parser.consume_event(failed())
    assert str(caught.value) == "GLM: " + message
    assert caught.value.session_id == _SESSION


def test_native_limit_telemetry_does_not_override_success():
    parser = lifecycle()
    parser.consume_event(
        {
            "type": "rate_limit_event",
            "session_id": _SESSION,
            "rate_limit_info": {"status": "rejected"},
        }
    )
    # Accounting metadata belongs to native records, not result acceptance.
    parser.consume_event({**json.loads(_result()), "usage": "opaque native telemetry"})
    assert parser.finish()[0] == "did the thing"


def test_native_recovery_clears_earlier_error_and_child_errors_are_not_parent_failure():
    parser = lifecycle()
    parser.consume_event(assistant("usage exhausted", "rate_limit"))
    parser.consume_event(assistant("native retry recovered"))
    parser.consume_event(
        assistant("child limit", "rate_limit", parent_tool_use_id="child-tool")
    )
    with pytest.raises(RuntimeExecutionError) as caught:
        parser.consume_event(failed(errors=["later unrelated failure"]))
    assert type(caught.value) is RuntimeExecutionError
    assert "later unrelated failure" in str(caught.value)


def test_model_prose_cannot_replace_native_failure_diagnostic():
    parser = lifecycle("GLM")
    parser.consume_event(assistant('API Error: 429 {"error":{"code":"1302"}}'))
    with pytest.raises(RuntimeExecutionError) as caught:
        parser.consume_event(failed(errors=["maximum turns reached"]))
    assert str(caught.value) == "GLM: maximum turns reached"


def test_process_boundary_preserves_native_error_and_releases_execution(tmp_path):
    controller = _controller()
    parser = lifecycle()
    parser.consume_event(assistant("native usage limit", "rate_limit"))
    script = "import json; print(" + repr(json.dumps(failed())) + ", flush=True)"
    request = _request(tmp_path)
    with pytest.raises(RuntimeExecutionError, match="native usage limit"):
        controller.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env={},
            timeout_seconds=5,
            on_stdout_line=lambda line: parser.consume_event(parser.decode(line)),
        )
    # The same ID can run again only after the original process and owner are gone.
    output = controller.run(
        [sys.executable, "-c", "pass"],
        cwd=tmp_path,
        env={},
        timeout_seconds=5,
        on_stdout_line=lambda line: None,
    )
    assert output.returncode == 0


@pytest.mark.parametrize("provider", ["claude", "glm"])
@pytest.mark.parametrize("terminal", ["result", "process_exit"])
def test_runtime_reports_native_failure_through_real_process(
    tmp_path, provider, terminal
):
    executable = tmp_path / "provider"
    detail = (
        'API Error: 429 {"error":{"code":"1308","message":"Usage exhausted"}}'
        if provider == "glm"
        else "You've hit your session limit · resets 4pm (UTC)"
    )
    events = [_init(), json.dumps(assistant(detail, "rate_limit"))]
    if terminal == "result":
        events.append(json.dumps(failed()))
    executable.write_text(
        "#!"
        + sys.executable
        + "\nimport json,sys\n"
        + "command=json.loads(sys.stdin.readline())['uuid']\n"
        + f"print(json.dumps({{'type':'command_lifecycle','session_id':{_SESSION!r},"
        + "'command_uuid':command,'state':'started'}),flush=True)\nprint("
        + repr("\n".join(events))
        + ", flush=True)\nraise SystemExit(1)\n"
    )
    executable.chmod(0o755)
    token = tmp_path / "credential"
    token.write_text("private-test-credential")
    runtime = (
        ClaudeRuntime(executable, controller=_controller(), native_home=tmp_path, family="glm",
                      base_url="https://api.z.ai/api/anthropic", credential_path=token)
        if provider == "glm"
        else ClaudeRuntime(executable, controller=_controller(), native_home=tmp_path)
    )
    expected = RuntimeExecutionError if provider == "glm" else RuntimeUnavailable
    with pytest.raises(expected) as caught:
        runtime.execute(
            replace(_request(tmp_path), resolved=resolve_model(provider, "balanced"))
        )
    assert detail in str(caught.value)
    if provider == "glm":
        assert caught.value.session_id == _SESSION


@pytest.mark.parametrize("acted", [False, True])
@pytest.mark.parametrize(("provider", "fallback", "detail", "diagnostic"), [
    pytest.param("claude", "glm", "You've hit your session limit · resets 4pm (UTC)",
                 "session limit", id="claude"),
    pytest.param("glm", "claude", "API Error: Request rejected (429) · [1308][Usage limit reached for 5 hour. "
                 "Your limit will reset at 2026-12-08 03:24:46]", "Usage limit reached", id="glm"),
])
def test_quota_refusal_reaches_fallback_only_before_tools_run(
    tmp_path, acted, provider, fallback, detail, diagnostic,
):
    events = [_init()]
    if acted:
        events.append(json.dumps({
            "type": "assistant", "session_id": _SESSION,
            "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {}}]},
        }))
    events.extend([
        json.dumps(assistant(detail, "rate_limit")),
        json.dumps(failed()),
    ])
    executable = tmp_path / "provider"
    executable.write_text(
        "#!" + sys.executable + "\nimport sys\nsys.stdin.readline()\nprint("
        + repr("\n".join(events)) + ", flush=True)\n"
    )
    executable.chmod(0o755)
    runtime = ClaudeRuntime(executable, controller=_controller(), native_home=tmp_path, family=provider)
    next_adapter = FakeAdapter(fallback)
    cognition = Cognition({provider: runtime, fallback: next_adapter})
    request = cognition_request(tmp_path, provider_order=(provider, fallback))
    if acted:
        with pytest.raises(RuntimeExecutionError, match=diagnostic) as caught:
            cognition.run(request)
        assert caught.value.session_id == _SESSION
        assert not next_adapter.requests
    else:
        result = cognition.run(request)
        assert result.resolved.provider == fallback
        assert len(next_adapter.requests) == 1
        assert next_adapter.requests[0].provider_session_id is None
        assert next_adapter.requests[0].prompt == request.prompt


@pytest.mark.parametrize("message", [
    "Failed to authenticate: OAuth session expired and could not be refreshed",
    "You've hit your session limit · resets 4pm (UTC)",
    "You've hit your usage limit",
    "API Error: 529 overloaded_error",
])
def test_an_expired_sign_in_or_quota_is_a_refusal_not_a_failed_turn(message):
    """A native refusal before tool use must reach the configured fallback."""
    parser = lifecycle()
    with pytest.raises(RuntimeUnavailable) as caught:
        parser.consume_event(failed(errors=[message]))
    assert str(caught.value) == "Claude: " + message
    assert not isinstance(caught.value, RuntimeExecutionError)


def test_an_expired_sign_in_reported_by_the_assistant_is_also_a_refusal():
    """The same fact arrives on the other path that builds a turn error."""
    parser = lifecycle()
    message = "Failed to authenticate: OAuth session expired and could not be refreshed"
    parser.consume_event(assistant(message, "authentication_failed"))
    with pytest.raises(RuntimeUnavailable):
        parser.consume_event(failed())


def test_a_refusal_after_a_tool_ran_fails_here_instead_of_replaying():
    """A tool has already changed the checkout, so another provider must not
    start the prompt over on top of it. The turn fails with its session kept."""
    parser = lifecycle()
    parser.consume_event({
        "type": "assistant", "session_id": _SESSION, "error": None,
        "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {}}]},
    })
    message = "Failed to authenticate: OAuth session expired and could not be refreshed"
    with pytest.raises(RuntimeExecutionError) as caught:
        parser.consume_event(failed(errors=[message]))
    assert not isinstance(caught.value, RuntimeUnavailable)
    assert caught.value.session_id == _SESSION


def test_an_ordinary_provider_failure_still_fails_the_turn():
    """Declining must stay narrow, or a real defect silently becomes a retry."""
    parser = lifecycle()
    with pytest.raises(RuntimeExecutionError) as caught:
        parser.consume_event(failed(errors=["native API failure"]))
    assert not isinstance(caught.value, RuntimeUnavailable)
    assert caught.value.session_id == _SESSION
