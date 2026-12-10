#!/usr/bin/env python3
"""Check that the Claude adapter survives a turn that ends with work still pending.

Claude Code keeps running after a turn while background commands, a queued
notice or a scheduled wakeup are pending, and writes a liveness heartbeat
(`{"type":"keep_alive"}`, no session identity) on stdout meanwhile. One such
frame ended a 28-minute GLM turn as "emitted an invalid persistent session
identity" a moment after its final result.

It drives the shipped `ClaudeRuntime`, with the command the adapter builds,
against a synthetic local API. The turn starts one background Bash command,
schedules one wakeup, and ends with a status text; the final answer is held
back so the session is older than the heartbeat's gate when the turn ends. No
provider credentials, paid inference or existing private homes are used.

    uv run python experiments/native_sessions/claude_keepalive_probe.py [claude-executable] [--retain PATH]

The assertions are the contract of `ClaudeInputStream`: the heartbeat is
informational, so the execution finishes with the last native result and the
session it started with. The probe also fails if the CLI writes any other
event without a session identity, because the adapter refuses that. `--retain`
writes the captured stdout, one event per line, for the regression fixture.
Re-run it after a Claude Code upgrade; it takes about a minute.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from steward_harness.runtime.contracts import RuntimeRequest, resolve_model, validated_uuid
from steward_harness.runtime.execution import UntrustedExecutionBroker, UntrustedExecutionConfig
from steward_harness.runtime.process import ProcessController
from steward_harness.runtime.providers.claude import ClaudeInputStream, ClaudeRuntime

STATUS = "Fixture status: implemented and committed; the clean full-suite run is pending."
#: Held back past the heartbeat's 30-second gate, so it arrives with the result.
FINAL_ANSWER_SECONDS = 35
#: The background command ends before the wakeup fires, so both paths are seen.
BACKGROUND_SECONDS = 45
WAKEUP_SECONDS = 60


def _api(background: int, wakeup: int, final_delay: float) -> ThreadingHTTPServer:
    held: list[bool] = []
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "messages" not in request:
                payload = json.dumps({"input_tokens": 1}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            answered = sum(
                1 for message in request["messages"]
                for block in (message["content"] if isinstance(message.get("content"), list) else [])
                if isinstance(block, dict) and block.get("type") == "tool_result")
            if answered == 0:
                blocks = [{"type": "tool_use", "id": "toolu_bg01", "name": "Bash", "input": {
                    "command": f"sleep {background}", "description": "long background fixture",
                    "run_in_background": True, "timeout": 120_000}}]
            elif answered == 1:
                blocks = [{"type": "tool_use", "id": "toolu_wk01", "name": "ScheduleWakeup", "input": {
                    "delaySeconds": wakeup, "prompt": "fixture wakeup", "reason": "fixture"}}]
            else:
                blocks = [{"type": "text", "text": STATUS}]
            events = [("message_start", {"type": "message_start", "message": {
                "id": f"msg_{answered}", "type": "message", "role": "assistant", "content": [],
                "model": request.get("model", "probe"), "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0}}})]
            for index, block in enumerate(blocks):
                if block["type"] == "tool_use":
                    # A streamed call carries its input as partial JSON, not in the start event.
                    events.append(("content_block_start", {"type": "content_block_start", "index": index,
                                                           "content_block": {"type": "tool_use", "id": block["id"],
                                                                             "name": block["name"], "input": {}}}))
                    events.append(("content_block_delta", {
                        "type": "content_block_delta", "index": index,
                        "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}}))
                else:
                    events.append(("content_block_start", {"type": "content_block_start", "index": index,
                                                           "content_block": {"type": "text", "text": ""}}))
                    events.append(("content_block_delta", {"type": "content_block_delta", "index": index,
                                                           "delta": {"type": "text_delta", "text": block["text"]}}))
                events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
            events += [("message_delta", {"type": "message_delta", "delta": {
                "stop_reason": "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn",
                "stop_sequence": None}, "usage": {"output_tokens": 1}}),
                ("message_stop", {"type": "message_stop"})]
            payload = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()
            if blocks[0]["type"] == "text" and not held:
                # Only the turn's own last answer is held; a continuation answers at once.
                held.append(True)
                time.sleep(final_delay)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("executable", nargs="?", default="claude")
    parser.add_argument("--retain", type=Path, help="write the captured stdout events, one per line")
    arguments = parser.parse_args()
    version = subprocess.run([arguments.executable, "--version"], capture_output=True, text=True).stdout.strip()
    print(f"{arguments.executable}: {version}")

    captured: list[dict] = []
    consume = ClaudeInputStream.consume

    def recording(self: ClaudeInputStream, line: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            event = {}
        captured.append(event)
        consume(self, line)

    ClaudeInputStream.consume = recording  # type: ignore[method-assign]
    server = _api(BACKGROUND_SECONDS, WAKEUP_SECONDS, FINAL_ANSWER_SECONDS)
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="steward-keepalive-probe-") as temporary:
            root = Path(temporary)
            work, home = root / "work", root / "native-home"
            work.mkdir()
            home.mkdir(mode=0o700)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True, capture_output=True)
            runtime = ClaudeRuntime(
                controller=ProcessController(UntrustedExecutionBroker(UntrustedExecutionConfig())),
                native_home=home, executable=Path(arguments.executable))
            request = RuntimeRequest(
                execution_id="probe", resolved=resolve_model("claude", "balanced"),
                provider_session_id=None, prompt="Run the supplied synthetic fixture.",
                cwd=work, timeout_seconds=300, sandbox_mode="workspace-write", native_memory=False)
            environment = ClaudeRuntime.environment

            def local(self: ClaudeRuntime, inherited=None):
                # The adapter's own environment, pointed at the synthetic API. Nothing
                # ambient is inherited: no real endpoint or credential can be reached.
                inherited = dict(
                    {"PATH": os.environ["PATH"], "HOME": str(home), "LANG": "C.UTF-8",
                     "ANTHROPIC_API_KEY": "synthetic-fixture-only",
                     "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
                    ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}")
                return environment(self, inherited)

            ClaudeRuntime.environment = local  # type: ignore[method-assign]
            try:
                result = runtime.execute(request)
            finally:
                ClaudeRuntime.environment = environment  # type: ignore[method-assign]
    finally:
        ClaudeInputStream.consume = consume  # type: ignore[method-assign]
        server.shutdown()
    elapsed = time.monotonic() - started

    unnamed = sorted({event.get("type", "?") for event in captured if not event.get("session_id")})
    beats = sum(1 for event in captured if event.get("type") == "keep_alive")
    results = [event for event in captured if event.get("type") == "result"]
    # A finished background task opens a native turn of its own; a wakeup opens a command.
    notices = [result.get("origin", {}).get("kind") for result in results if result.get("origin")]
    wakeups = [event for event in captured
               if event.get("type") == "command_lifecycle" and event.get("wakeup_source") == "loop_wakeup"]
    print(f"{len(captured)} events in {elapsed:.1f}s: {beats} keep_alive, {len(results)} results")
    print(f"events without a session identity: {unnamed}")
    print(f"results opened by a task notification: {len(notices)}; wakeup commands: {len(wakeups)}")
    print(f"final output: {result.output!r}")
    if arguments.retain:
        arguments.retain.write_text("".join(json.dumps(event) + "\n" for event in captured), encoding="utf-8")
        print(f"retained {len(captured)} events at {arguments.retain}")

    # The heartbeat is what this probe is for; a CLI that never waits writes none.
    assert beats >= 1, "the CLI wrote no keep_alive; the turn did not end with work pending"
    assert unnamed == ["keep_alive"], f"the adapter would refuse these events: {unnamed}"
    assert validated_uuid(result.provider_session_id), "the execution lost its session identity"
    assert all(event["session_id"] == result.provider_session_id for event in captured if event.get("session_id"))
    assert notices == ["task-notification"] and len(wakeups) == 1 and len(results) == 3, (
        f"results {len(results)}, opened by notices {notices}, wakeup commands {len(wakeups)}")
    assert result.output == STATUS, "the last native result is not the execution's word"
    print("keep-alive probe passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
