"""A run asks the controller how to write a reference for a person, and writes it itself."""

import json
import os
import re
import subprocess
import sys

import pytest

from steward_harness.conversations import ConversationService
from steward_harness.git_transport import ControllerGitTransport
from steward_harness.prompts import READABLE_REFERENCES, build_task_prompt, build_turn_prompt
from steward_harness.references import References
from steward_harness.runtime.task_call_mcp import CLIENT
from steward_harness.state import ConversationId, StateDatabase, TaskSpec
from steward_harness.task_calls import TaskCalls
from test_conversations import _reply
from test_task_calls import CallingCognition

TURN = "turn_" + "a" * 32
APP = "https://t.me/example_bot/tasks"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def task_link(task):
    return f"{APP}?startapp=task_{task.task_id.short.lstrip('#')}"


@pytest.fixture
def published(tmp_path, monkeypatch):
    """A world remote the controller has observed, and one commit it has not seen published."""
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Author")
    git(source, "config", "user.email", "author@example.test")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2020-03-04T10:11:12+02:00")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2021-05-06T07:08:09Z")
    git(source, "commit", "--allow-empty", "-m", f"Preserve the originals\n\nSteward-Turn: {TURN}")
    sha = git(source, "rev-parse", "HEAD")
    world = ControllerGitTransport(tmp_path / "controller.db", "world",
                                   "https://github.com/example/world.git", "main")
    git(world.git_dir, "fetch", str(source), f"HEAD:{world.remote_ref}")
    git(source, "commit", "--allow-empty", "-m", "Local only")
    local = git(source, "rev-parse", "HEAD")
    git(world.git_dir, "fetch", str(source), "HEAD:refs/steward/candidates/unpublished")
    return world, sha, local


def native_tool(request):
    """The bridge a provider launches: its listing, and a call through it."""
    def rpc(method, params):
        result = subprocess.run(
            [sys.executable, "-c", CLIENT, request.task_call_socket, ",".join(request.task_call_operations)],
            input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n",
            capture_output=True, text=True, check=True)
        return json.loads(result.stdout)["result"]
    [tool] = rpc("tools/list", {})["tools"]

    def call(**arguments):
        assert set(arguments) <= set(tool["inputSchema"]["properties"])
        assert arguments["operation"] in tool["inputSchema"]["properties"]["operation"]["enum"]
        result = rpc("tools/call", {"name": "task", "arguments": arguments})
        return json.loads(result["content"][0]["text"]), result["isError"]
    return tool, call


def prompted_call(prompt):
    """The operation and argument names the prompt's own guidance tells the run to use."""
    guidance = prompt[prompt.index(READABLE_REFERENCES):][:len(READABLE_REFERENCES)]
    [operation] = re.findall(r'operation="(\w+)"', guidance)
    assert "reference set to its id" in guidance and "repository" in guidance
    return operation


@pytest.mark.parametrize("transport,key,notify_owner", [
    ("telegram", "chat:topic", None), ("desk", "main", None), ("rhythm", "brief", "telegram:chat:topic")])
def test_a_run_a_person_reads_is_told_the_call_it_is_offered_and_the_call_answers(
        tmp_path, published, transport, key, notify_owner):
    world, sha, local = published
    seen = {}

    def during(request):
        operation = prompted_call(request.prompt)
        tool, call = native_tool(request)
        assert operation in request.task_call_operations and f"{operation} (reference" in tool["description"]
        seen["task"] = call(operation=operation, reference=seen["task_id"])
        seen["short"] = call(operation=operation, reference=seen["short_id"])
        seen["turn"] = call(operation=operation, reference=TURN)
        seen["commit"] = call(operation=operation, reference=sha[:9])
        seen["local"] = call(operation=operation, reference=local)
        seen["other"] = call(operation=operation, reference=seen["other_id"])
        seen["elsewhere"] = call(operation=operation, reference=sha, repository="app")

    state = StateDatabase(tmp_path / "state.db")
    state.tasks.repositories = {"app"}
    service = ConversationService(
        state, CallingCognition(during), provider_order=("codex",), profile="balanced",
        workspace=tmp_path, timeout_seconds=30,
        references=References(world=world, task_link=task_link))
    owner = notify_owner or str(service.conversation_for(transport, key).conversation_id)
    mine, _ = state.tasks.create(TaskSpec("app", "Rebuild the [morning] brief", "Read me"), owner=owner)
    other, _ = state.tasks.create(TaskSpec("app", "Someone else's work", "Private"), owner="telegram:99")
    seen.update(task_id=str(mine), short_id=mine.short, other_id=str(other))
    service.run_turn(transport=transport, transport_key=key, source_event_key="event",
                     operator_id="harness:rhythm" if transport == "rhythm" else "operator",
                     text="Write the brief", notify_owner=notify_owner)

    receipt, failed = seen["task"]
    assert not failed and receipt["title"] == "Rebuild the [morning] brief"
    assert receipt["markdown"] == f"[Rebuild the \\[morning\\] brief]({APP}?startapp=task_{mine.short[1:]})"
    assert seen["short"] == seen["task"]
    receipt, failed = seen["turn"]
    assert not failed and receipt["markdown"] == (
        f"[Preserve the originals · 2020-03-04 10:11 +0200](https://github.com/example/world/commit/{sha})")
    receipt, failed = seen["commit"]
    assert not failed and receipt["commit"] == sha and receipt["url"].endswith(f"/commit/{sha}")
    # Refusals name the reason; the run keeps the exact id, and no link is invented.
    receipt, failed = seen["local"]
    assert failed and "not in the published history of the world" in receipt["error"]
    receipt, failed = seen["other"]
    assert failed and "does not own that task" in receipt["error"]
    receipt, failed = seen["elsewhere"]
    assert failed and "app has no configured published history" in receipt["error"]


def test_a_task_without_a_destination_keeps_its_exact_id_beside_its_title(tmp_path):
    state = StateDatabase(tmp_path / "state.db")
    state.tasks.repositories = {"app"}
    chat = state.open_conversation(ConversationId("desk:main"), provider="codex", profile="balanced")
    turn, _ = state.start_turn(chat.conversation_id, "call", "operator", "Hello")
    mine, _ = state.tasks.create(TaskSpec("app", "Owned work", "Read me"), owner="desk:main")
    app = ControllerGitTransport(tmp_path / "controller.db", "app", "https://github.com/example/app.git", "main")
    calls = TaskCalls(state, turn.turn_id, reply_delivered=True, references=References(repositories={"app": app}))
    assert calls({"operation": "cite", "reference": str(mine)})["markdown"] == f"Owned work (`{mine}`)"
    # With no published world and no repository, nothing could resolve: not offered.
    nothing = TaskCalls(state, turn.turn_id, reply_delivered=True, references=References())
    assert "cite" in calls.operations and "cite" not in nothing.operations
    with pytest.raises(ValueError, match="unknown operation"):
        nothing({"operation": "cite", "reference": str(mine)})
    with pytest.raises(ValueError, match="name the configured repository"):
        calls({"operation": "cite", "reference": "abc1234"})
    with pytest.raises(ValueError, match="the world has no configured published history"):
        calls({"operation": "cite", "reference": TURN})
    with pytest.raises(ValueError, match="a task needs none"):
        calls({"operation": "cite", "reference": str(mine), "repository": "app"})
    # Unknown, malformed and another owner's task are refused in the same words.
    other, _ = state.tasks.create(TaskSpec("app", "Private", "Private"), owner="telegram:99")
    refusals = set()
    for reference in ("#00000000", "task-" + "0" * 32, "Not A Task", str(other), other.short):
        with pytest.raises(ValueError) as refusal:
            calls({"operation": "cite", "reference": reference})
        refusals.add(str(refusal.value))
    assert refusals == {"this conversation does not own that task"}


def test_a_run_is_told_nothing_about_a_call_it_is_not_offered(tmp_path):
    """The guidance names an operation, so it follows the offer and the reader."""
    prompts = []
    state = StateDatabase(tmp_path / "state.db")
    service = ConversationService(
        state, CallingCognition(lambda request: prompts.append((request.prompt, request.task_call_operations))),
        provider_order=("codex",), profile="balanced", workspace=tmp_path, timeout_seconds=30)
    service.run_turn(transport="telegram", transport_key="chat:topic", source_event_key="event",
                     operator_id="operator", text="Hello")
    [(prompt, operations)] = prompts
    assert "cite" not in operations and 'operation="cite"' not in prompt
    # The offer is the one condition: the paragraph follows it for every kind of turn.
    for transport in ("telegram", "desk", "rhythm"):
        assert build_turn_prompt("hi", transport=transport, operations=("notify", "cite")).count(
            READABLE_REFERENCES) == 1
        assert 'operation="cite"' not in build_turn_prompt("hi", transport=transport, operations=("list",))
    assert READABLE_REFERENCES in build_task_prompt("t", "b", "", "app", operations=("query", "cite"))
    assert 'operation="cite"' not in build_task_prompt("t", "b", "", "app", operations=("query", "close"))
    assert len(READABLE_REFERENCES) < 400 and "steward cite" not in READABLE_REFERENCES


def test_a_task_execution_cites_what_its_configured_repositories_hold(tmp_path, published):
    from test_task_calls import call
    from test_task_no_changes import setup_task
    from test_task_runner_kernel import EditingAdapter
    seen = {}

    class Worker(EditingAdapter):
        def execute(self, request):
            request.on_process_started(os.getpid(), None)
            operation = prompted_call(request.prompt)
            assert operation in request.task_call_operations
            seen["task"] = call(request.task_call_socket, operation=operation, reference=str(task_id))
            seen["commit"] = call(request.task_call_socket, operation=operation, reference="abc1234")
            seen["outside"] = call(request.task_call_socket, operation=operation, reference="abc1234",
                                   repository="elsewhere")
            seen["turn"] = call(request.task_call_socket, operation=operation, reference=TURN)
            seen["finished"] = call(request.task_call_socket, operation=operation, reference=str(finished))
            seen["refused"] = {call(request.task_call_socket, operation=operation, reference=reference)["error"]
                               for reference in (str(unreadable), "#00000000", "Not A Task")}
            return super().execute(request)
    state, runner, task_id, _bare = setup_task(tmp_path, Worker())
    # The world is configured and holds the turn; an execution still may not read it.
    world, _sha, _local = published
    runner.references = References(world=world, repositories=runner.transports, task_link=task_link)
    finished, _ = state.tasks.create(TaskSpec("app", "Finished elsewhere", "Done"), owner="telegram:99")
    state.tasks.cancel(finished, "Withdrawn.")
    unreadable, _ = state.tasks.create(TaskSpec("app", "Unreadable", "Private"), owner="telegram:99")
    read = state.tasks.get

    def guarded(wanted):
        # What the store raises for a task naming a repository outside its authority.
        if wanted == unreadable:
            raise PermissionError("store detail that must not reach the caller")
        return read(wanted)
    state.tasks.get = guarded
    runner.prepare(task_id)  # This task, whatever else is queued beside it.
    assert "not world turns" in seen["turn"]["error"] and "Preserve" not in json.dumps(seen["turn"])
    # A finished task of a configured repository is citable, whoever owns it.
    assert seen["finished"]["title"] == "Finished elsewhere"
    assert seen["refused"] == {"no task in this execution's configured repositories has that id"}
    assert seen["task"]["markdown"] == f"[Inspect consumer]({APP}?startapp=task_{task_id.short[1:]})"
    # The fixture's remote is a local path: no published web destination, so no link.
    assert "app is not published on GitHub" in seen["commit"]["error"]
    assert "--web-url" not in seen["commit"]["error"]
    assert "outside configured read authority" in seen["outside"]["error"]


def test_a_slow_history_lookup_holds_no_task_store_lease(tmp_path):
    """The lease's other users wait five seconds at most; a Git read may take longer."""
    from threading import Event, Thread
    reading, release = Event(), Event()

    class SlowReferences(References):
        resolves = True

        def evidence(self, reference, repository=None):
            reading.set()
            assert release.wait(30)
            return {"operation": "cite", "reference": reference}

    state = StateDatabase(tmp_path / "state.db")
    state.tasks.repositories = {"app"}
    chat = state.open_conversation(ConversationId("desk:main"), provider="codex", profile="balanced")
    turn, _ = state.start_turn(chat.conversation_id, "call", "operator", "Hello")
    calls = TaskCalls(state, turn.turn_id, reply_delivered=True, references=SlowReferences())
    answers = []
    lookup = Thread(target=lambda: answers.append(calls({"operation": "cite", "reference": TURN})))
    lookup.start()
    try:
        assert reading.wait(10)
        # Another task-store user gets the lease at once, and a write completes.
        with state.tasks.lease:
            pass
        receipt = calls(dict(operation="submit", key="k", repository="app", title="T", brief="B"))
        assert receipt["accepted"] and not answers
    finally:
        release.set()
        lookup.join(10)
    assert answers == [{"operation": "cite", "reference": TURN}]
    # An unauthorized lookup is refused before any read is started.
    reading.clear()
    state.clear_conversation(chat.conversation_id)
    with pytest.raises(ValueError, match="active execution"):
        calls({"operation": "cite", "reference": TURN})
    assert not reading.is_set()


def test_one_lookup_is_bounded_and_does_not_read_the_whole_history(published, monkeypatch):
    import time
    from steward_harness import references
    from steward_harness.citations import GitCitations
    world, sha, _local = published
    commands = []
    git_read = GitCitations._git
    monkeypatch.setattr(GitCitations, "_git", lambda self, *args: commands.append(args) or git_read(self, *args))
    assert References(world=world).evidence(TURN)["commit"] == sha
    [log] = [args for args in commands if args[0] == "log"]
    assert "--fixed-strings" in log and f"--grep={TURN}" in log
    # Out of time is a refusal with a reason, never a stall or an unknown outcome.
    assert references.CITE_SECONDS < 120 / 2  # well inside the bridge client's wait
    monkeypatch.setattr(references, "CITE_SECONDS", -1.0)
    started = time.monotonic()
    with pytest.raises(ValueError, match="out of time|unavailable"):
        References(world=world).evidence(TURN)
    assert time.monotonic() - started < 5
