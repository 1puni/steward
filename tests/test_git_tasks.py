"""Operator journeys over real Git, with a scripted native provider."""
from dataclasses import replace
from pathlib import Path

import pytest

from task_tool_fixtures import TaskCognition as Cognition
from steward_harness.config.schema import RepositoryConfig, UntrustedExecutionConfig
from steward_harness.git_transport import ControllerGitTransport
from steward_harness.repository_reconciler import RepositoryReconciler
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.state import ConversationId, StateDatabase, TaskId, TaskSpec, TaskStatus
from steward_harness.task_runner import TaskRunner
from steward_harness.task_store import GitTaskStore
from test_task_no_changes import InvestigationAdapter
from test_task_runner_kernel import _git, _repository


def harness(root, bare, clone, adapter, **fallback_adapters):
    root.mkdir(exist_ok=True)
    state = StateDatabase(root / "state.db")
    state.tasks.default_provider = "claude"
    repository = RepositoryConfig(path=str(clone), remote_url=str(bare))
    transport = ControllerGitTransport(root / "state.db", "app", str(bare), "main", allow_local=True)
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    runner = TaskRunner(state=state, repositories={"app": repository}, transports={"app": transport},
                        broker=broker, worktrees_root=root / "worktrees", cognition=Cognition({"claude": adapter, **fallback_adapters}),
                        provider_fallbacks=(), timeout_seconds=30)
    reconciler = RepositoryReconciler(state=state, repositories=runner.repositories,
                                     transports=runner.transports, broker=broker,
                                     worktrees_root=runner.worktrees_root)
    return state, runner, state.tasks, reconciler


def git_only_task(tmp_path, remote):
    author = tmp_path / "task-author"
    _git("init", "-b", "main", str(author), cwd=tmp_path)
    _git("config", "user.name", "Operator", cwd=author)
    _git("config", "user.email", "operator@example.invalid", cwd=author)
    task_id = TaskId("task-" + "a" * 32)
    (author / "task.md").write_text("---\nversion: 1\nrepository: app\ntitle: Inspect consumer\nowner: telegram:17\n---\n\nFind the consumer and explain the result.\n")
    _git("add", "task.md", cwd=author)
    _git("commit", "-m", "Operator request", cwd=author)
    _git("push", str(remote), f"HEAD:refs/heads/tasks/{task_id}", cwd=author)
    return task_id


def test_git_only_intake_fresh_execution_and_result_routing(tmp_path):
    bare, clone = _repository(tmp_path)
    task_remote = tmp_path / "tasks.git"
    _git("init", "--bare", str(task_remote), cwd=tmp_path)
    task_id = git_only_task(tmp_path, task_remote)
    adapter = InvestigationAdapter()
    state, runner, statuses, reconciler = harness(tmp_path / "fresh", bare, clone, adapter)
    state.tasks.remote = str(task_remote)
    state.tasks.sync()
    assert state.lineage(ConversationId.for_task(task_id)) is None
    with state.connect() as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name IN ('tasks','task_state')").fetchall() == []
    assert state.tasks.queued() == (task_id,)
    runner.prepare(task_id)
    assert "Find the consumer" in adapter.requests[0].prompt
    assert reconciler.publish_repository("app") == task_id
    assert state.tasks.get(task_id).status is TaskStatus.DONE
    # The pushed candidate is on the remote; its import ref did its job.
    assert reconciler.transports["app"]._run("for-each-ref", "refs/steward/candidates/") == ""
    owner = state.pending_task_result_conversations()[0]
    assert str(owner) == "telegram:17"
    result = state.pending_task_result_for(owner)
    assert result and "Landed SHA:" in result[1] and "Evidence: src/feed.py." in result[1]
    # A second harness has no old lineage, SQL task, worktree, or agent task ref.
    state.tasks.sync()
    clone2 = tmp_path / "repo2"
    _git("clone", str(bare), str(clone2), cwd=tmp_path)
    other, _, fresh_statuses, _ = harness(tmp_path / "second", bare, clone2, InvestigationAdapter())
    other.tasks.remote = str(task_remote)
    other.tasks.sync()
    fresh_statuses.transports["app"].fetch()
    assert not other.tasks.queued()
    assert other.tasks.get(task_id).status is TaskStatus.DONE
    assert other.lineage(ConversationId.for_task(task_id)) is None


def test_answer_retry_cancel_and_pending_input_survive_native_sessions(tmp_path):
    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter("ask")
    state, runner, statuses, _ = harness(tmp_path / "state", bare, clone, adapter)
    task_id, _ = state.tasks.create(TaskSpec("app", "Inspect", "Durable request"))
    runner.prepare(task_id)
    assert state.tasks.get(task_id).status is TaskStatus.WAITING
    state.tasks.answer(task_id, "Use the indexed consumer.")
    assert state.tasks.queued() == (task_id,)
    assert tuple((k, t) for _, k, t, _ in state.tasks.get(task_id).pending) == (("answer", "Use the indexed consumer."),)
    state.tasks.cancel(task_id, "Change of scope")
    assert state.tasks.cancelled(task_id)
    assert state.tasks.queued() == ()
    state.tasks.retry(task_id, "Keep the earlier answer.")
    adapter.disposition = "idle"
    with state.connect(write=True) as connection:
        connection.execute("DELETE FROM conversations")
    runner.prepare(task_id)
    assert not tuple((k, t) for _, k, t, _ in state.tasks.get(task_id).pending)
    assert "Use the indexed consumer" in adapter.requests[-1].prompt
    # A fresh session is given every accepted input, consumed ones included.
    assert "Keep the earlier answer" in adapter.requests[-1].prompt
    assert state.tasks.get(task_id).brief == "Durable request"
    assert not state.tasks.cancelled(task_id)


def test_concurrent_operator_note_is_retained_for_the_next_slice(tmp_path):
    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter()
    state, runner, statuses, _ = harness(tmp_path / "state", bare, clone, adapter)
    task_id, _ = state.tasks.create(TaskSpec("app", "Revise plan", "Old plan: change the parser."))
    execute = adapter.execute
    def edit(request):
        state.tasks.note(task_id, "Also retain this late observation.")
        return execute(request)
    adapter.execute = edit
    runner.prepare(task_id)
    task = state.tasks.get(task_id)
    assert task.brief == "Old plan: change the parser."
    assert task.repository == "app"
    assert state.tasks.read(task_id)[1].owner is None
    assert state.tasks.queued() == (task_id,)
    assert tuple((k, t) for _, k, t, _ in state.tasks.get(task_id).pending)[0][1] == "Also retain this late observation."


def test_rebased_push_crash_before_retip_recovers_exact_candidate(tmp_path, monkeypatch):
    bare, clone = _repository(tmp_path)
    state, runner, statuses, reconciler = harness(tmp_path / "state", bare, clone, InvestigationAdapter())
    task_id, _ = state.tasks.create(TaskSpec("app", "Inspect", "Find the consumer."))
    runner.prepare(task_id)
    work = state.tasks.get(task_id).work_sha
    (clone / "other.txt").write_text("concurrent main change")
    _git("add", "other.txt", cwd=clone)
    _git("commit", "-m", "move main", cwd=clone)
    _git("push", "origin", "main", cwd=clone)
    import steward_harness.repository_reconciler as reconciler_module
    original = reconciler_module.publish
    def crash(*args):
        original(*args)
        raise RuntimeError("crash after remote push")
    monkeypatch.setattr(reconciler_module, "publish", crash)
    with pytest.raises(RuntimeError, match="crash after remote push"):
        reconciler.publish_repository("app")
    monkeypatch.setattr(reconciler_module, "publish", original)
    # Nothing was recorded after the push; the landing commit names its work.
    candidate = state.tasks.get(task_id).landed
    assert candidate is not None and candidate != work
    assert _git("rev-parse", f"tasks/{task_id}", cwd=clone) == work
    assert _git("rev-parse", "main", cwd=bare) == candidate
    assert state.tasks.get(task_id).status is TaskStatus.DONE
    # A subsequent poll must not create a second commit or push.
    reconciler.publish_repository("app")
    assert _git("rev-parse", "main", cwd=bare) == candidate


def test_task_status_and_decisions_do_not_open_sql(tmp_path, monkeypatch):
    """Task state is Git; only the provider session a slice ran on is SQL."""
    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter("ask")
    state, runner, statuses, _ = harness(tmp_path / "state", bare, clone, adapter)
    task_id, _ = state.tasks.create(TaskSpec("app", "Inspect", "Standalone Git request"))
    runner.prepare(task_id)
    def sql_forbidden(*args, **kwargs):
        raise AssertionError("task operation opened SQL")
    monkeypatch.setattr(state, "connect", sql_forbidden)
    assert state.tasks.get(task_id).status is TaskStatus.WAITING
    state.tasks.note(task_id, "Retain context")
    state.tasks.answer(task_id, "Use the source")
    state.tasks.cancel(task_id, "Stop now")
    state.tasks.retry(task_id, "Continue safely")
    assert state.tasks.queued() == (task_id,)
    assert [kind for _, kind, _, _ in state.tasks.get(task_id).pending] == ["note", "answer", "retry"]


def test_product_work_ref_cannot_admit_or_publish_task(tmp_path):
    bare, clone = _repository(tmp_path)
    state, _, _, reconciler = harness(tmp_path / "state", bare, clone, InvestigationAdapter())
    base = _git("rev-parse", "main", cwd=bare)
    _git("checkout", "-b", "steward", cwd=clone)
    (clone / "unaccepted.txt").write_text("not an accepted request")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "unaccepted idle work\n\nDisposition: idle", cwd=clone)
    _git("branch", "tasks/agent-invented-task", cwd=clone)
    assert not state.tasks.queued()
    assert state.tasks.all() == []
    assert reconciler.publish_repository("app") is None
    assert _git("rev-parse", "main", cwd=bare) == base


def test_a_saved_session_that_proves_missing_still_sees_consumed_corrections(tmp_path):
    """Every slice prompt carries every accepted input, not only the pending ones."""
    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter("ask")
    state, runner, _, _ = harness(tmp_path / "state", bare, clone, adapter)
    task_id, _ = state.tasks.create(TaskSpec("app", "Inspect", "Durable request"))
    runner.prepare(task_id)
    state.tasks.answer(task_id, "Scope correction: only the indexed consumer.")
    runner.prepare(task_id)
    assert state.tasks.get(task_id).pending == ()
    # A saved session exists now, yet the provider may start fresh.
    state.bind_conversation_provider(state.tasks.get(task_id).session_id, "claude", "saved")
    state.tasks.answer(task_id, "Also check the cache.")
    runner.prepare(task_id)
    assert len(adapter.requests) == 3
    assert "Scope correction: only the indexed consumer." in adapter.requests[-1].prompt
    assert "Also check the cache." in adapter.requests[-1].prompt


def test_control_bytes_in_accepted_text_cannot_break_the_task_record(tmp_path):
    store = GitTaskStore(tmp_path / "tasks.git")
    task, _ = store.create(TaskSpec("app", "Inspect", "The complete request"))
    store.note(task, "before\x01after\x00end")
    other, _ = store.create(TaskSpec("app", "Other", "Another request"))
    assert [text for _, _, text, _ in store.get(task).pending] == ["before\x01after\ufffdend"]
    assert {t.task_id for t in store.all()} == {task, other}


def test_a_running_first_slice_cannot_be_retargeted(tmp_path):
    from steward_harness.task_lock import task_lock
    store = GitTaskStore(tmp_path / "tasks.git")
    task, _ = store.create(TaskSpec("app", "Inspect", "The complete request"))
    with task_lock(store.locks_root, task):
        with pytest.raises(RuntimeError, match="unstarted"):
            store.retarget(task, "other")
    assert store.retarget(task, "other").repository == "other"


def test_work_merged_without_a_landing_commit_is_done_not_repaired(tmp_path):
    """An operator merge (or a landing from before the trailer) still lands the work."""
    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter()
    state, runner, _, reconciler = harness(tmp_path / "state", bare, clone, adapter)
    task_id, _ = state.tasks.create(TaskSpec("app", "Inspect", "Find the consumer."))
    runner.prepare(task_id)
    work = state.tasks.get(task_id).work_sha
    _git("push", "-q", str(bare), f"{work}:refs/heads/main", cwd=clone)
    assert reconciler.publish_repository("app") is None
    task = state.tasks.get(task_id)
    assert task.status is TaskStatus.DONE and task.landed == work
    assert state.tasks.queued() == () and len(adapter.requests) == 1


def test_retained_checkout_sees_new_source_and_completion_without_losing_work(tmp_path):
    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter("continue", edit_first=True)
    state, runner, _, reconciler = harness(tmp_path / "state", bare, clone, adapter)
    task_id, _ = state.tasks.create(TaskSpec("app", "Checklist", "Old checklist: implement completion.txt."))
    runner.prepare(task_id)
    work = state.tasks.get(task_id).work_sha
    worktree = runner.worktrees_root / str(task_id)
    (worktree / "local-only.txt").write_text("unfinished evidence")
    (clone / "completion.txt").write_text("completed by the owner")
    _git("add", "completion.txt", cwd=clone)
    _git("commit", "-m", "owner completes checklist", cwd=clone)
    _git("push", "origin", "main", cwd=clone)
    accepted_source = _git("rev-parse", "main", cwd=bare)
    correction = "Operator completion: completion.txt is done; do not repeat the old checklist."
    state.tasks.note(task_id, correction)
    execute = adapter.execute

    def inspect(request):
        cwd = Path(request.cwd)
        assert _git("rev-parse", "HEAD", cwd=cwd) == work
        assert (cwd / "result.txt").read_text() == "completed\n"
        assert (cwd / "local-only.txt").read_text() == "unfinished evidence"
        assert _git("rev-parse", "refs/remotes/origin/main", cwd=cwd) == accepted_source
        assert _git("show", "refs/remotes/origin/main:completion.txt", cwd=cwd) == "completed by the owner"
        assert correction in request.prompt
        assert not (cwd / "completion.txt").exists()
        return execute(request)

    adapter.execute = inspect
    adapter.disposition = "idle"
    runner.prepare(task_id)
    assert len(adapter.requests) == 2
    assert reconciler.publish_repository("app") == task_id
    assert _git("show", "main:completion.txt", cwd=bare) == "completed by the owner"
    assert _git("show", "main:result.txt", cwd=bare) == "completed"


@pytest.mark.parametrize("action", ["cancel", "note"])
def test_new_authority_after_gates_prevents_publication_at_unchanged_source(tmp_path, monkeypatch, action):
    import sys
    from steward_harness.config.schema import CommandSpec
    from steward_harness.landing.merger import PromotionEngine, Tested

    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter(edit_first=True)
    state, runner, _, reconciler = harness(tmp_path / "state", bare, clone, adapter)
    task_id, _ = state.tasks.create(TaskSpec("app", "Finish", "Create result.txt."))
    runner.prepare(task_id)
    source = _git("rev-parse", "main", cwd=bare)
    accepted_task = state.tasks.get(task_id).revision
    receipt = tmp_path / "tested-sha"
    gate = CommandSpec(argv=(sys.executable, "-c",
        "from pathlib import Path; import subprocess; "
        f"Path({str(receipt)!r}).write_text(subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True))"))
    reconciler.repositories["app"] = runner.repositories["app"].model_copy(update={"gates": (gate,)})
    tested = []
    prepare = PromotionEngine.prepare

    def steer_after_gates(engine, *args, **kwargs):
        result = prepare(engine, *args, **kwargs)
        assert isinstance(result, Tested)
        assert receipt.read_text().strip() == result.tested_sha
        tested.append(result.tested_sha)
        getattr(state.tasks, action)(task_id, "Owner completed this elsewhere; stop this publication.")
        assert state.tasks.get(task_id).revision != accepted_task
        return result

    monkeypatch.setattr(PromotionEngine, "prepare", steer_after_gates)
    assert reconciler.publish_repository("app") is None
    assert len(tested) == 1
    assert _git("rev-parse", "main", cwd=bare) == source
    assert state.tasks.get(task_id).landed is None
    assert state.tasks.get(task_id).status is (TaskStatus.CANCELLED if action == "cancel" else TaskStatus.QUEUED)
    if action == "cancel":
        runner.prepare(task_id)
        assert len(adapter.requests) == 1


def test_refused_task_publication_leaves_other_candidates_eligible(tmp_path, monkeypatch):
    bare, clone = _repository(tmp_path)
    adapter = InvestigationAdapter()
    state, runner, _, reconciler = harness(tmp_path / "state", bare, clone, adapter)
    first, _ = state.tasks.create(TaskSpec("app", "First", "Write one file", priority=1))
    second, _ = state.tasks.create(TaskSpec("app", "Second", "Write another file"))
    execute = adapter.execute

    def edit(request):
        name = "first.txt" if str(first) in request.prompt else "second.txt"
        (Path(request.cwd) / name).write_text(name)
        return execute(request)

    adapter.execute = edit
    runner.prepare(first)
    runner.prepare(second)
    transport = runner.transports["app"]
    with monkeypatch.context() as patch:
        patch.setattr(transport, "push_candidate", lambda *_: False)
        assert reconciler.publish_repository("app") is None
    assert state.attempts.last(f"publish:{first}").outcome == "refused"
    assert reconciler.publish_repository("app") == second
    # The second publication moved the remote, so the first has a new base.
    assert reconciler.publish_repository("app") == first
    assert state.attempts.last(f"publish:{first}") is None


def test_repository_transport_failure_reaches_the_dispatch_ledger(tmp_path, monkeypatch):
    from steward_harness.git_transport import GitTransportError
    from steward_harness.kernel import StewardKernel

    bare, clone = _repository(tmp_path)
    state, runner, _, reconciler = harness(tmp_path / "state", bare, clone, InvestigationAdapter())
    kernel = StewardKernel(state, reconciler, runner)

    from threading import Event

    called = Event()

    def offline(_name):
        called.set()
        raise GitTransportError("network unavailable")

    monkeypatch.setattr(reconciler, "publish_repository", offline)
    attempt, work = next(kernel.owners())
    kernel.dispatch.submit(attempt, work)
    assert called.wait(timeout=5)
    kernel.dispatch.stop()
    kernel.dispatch.reap()
    assert state.attempts.last("repository:app").outcome == "unreachable"


def test_remote_movement_after_gates_requires_new_integrated_gate_receipt(tmp_path, monkeypatch):
    import sys
    from steward_harness.config.schema import CommandSpec

    bare, clone = _repository(tmp_path)
    state, runner, _, reconciler = harness(tmp_path / "state", bare, clone, InvestigationAdapter(edit_first=True))
    task_id, _ = state.tasks.create(TaskSpec("app", "Finish", "Create result.txt."))
    runner.prepare(task_id)
    work = state.tasks.get(task_id).work_sha
    receipts = tmp_path / "gate-receipts"
    gate = CommandSpec(argv=(sys.executable, "-c",
        "from pathlib import Path; import subprocess; "
        "assert Path('result.txt').read_text().strip() == 'completed'; "
        "assert Path('base.txt').read_text() in ('before gates', 'after gates'); "
        f"f = Path({str(receipts)!r}).open('a'); "
        "f.write(subprocess.check_output(['git', 'rev-parse', 'HEAD', 'HEAD^'], text=True)); f.close()"))
    reconciler.repositories["app"] = runner.repositories["app"].model_copy(update={"gates": (gate,)})

    def move_source(content):
        (clone / "base.txt").write_text(content)
        _git("add", "base.txt", cwd=clone)
        _git("commit", "-m", content, cwd=clone)
        _git("push", "origin", "main", cwd=clone)
        return _git("rev-parse", "HEAD", cwd=clone)

    before = move_source("before gates")
    transport = runner.transports["app"]
    push = transport.push_candidate
    attempts = []
    moved = []

    def race(candidate, base):
        assert receipts.read_text().splitlines()[-2:] == [candidate, base]
        if not attempts:
            moved.append(move_source("after gates"))
        attempts.append((candidate, base))
        return push(candidate, base)

    monkeypatch.setattr(transport, "push_candidate", race)
    assert reconciler.publish_repository("app") is None
    assert "revalidated" in reconciler.last_outcome["app"]
    assert attempts[0][1] == before
    assert _git("rev-parse", "main", cwd=bare) == moved[0]
    assert state.tasks.get(task_id).landed is None
    assert state.tasks.get(task_id).publishable
    assert reconciler.publish_repository("app") == task_id
    first, second = attempts
    assert first[0] != second[0] and second[0] != work
    assert second[1] == moved[0]
    assert receipts.read_text().splitlines() == [*first, *second]
    assert state.tasks.get(task_id).landed == second[0] == _git("rev-parse", "main", cwd=bare)
    assert _git("show", "main:base.txt", cwd=bare) == "after gates"
    assert _git("rev-parse", f"tasks/{task_id}", cwd=clone) == work


@pytest.mark.parametrize("advance", [False, True])
def test_gates_verify_committed_media_byte_exact_in_the_landing_worktree(tmp_path, advance):
    """A gate worktree holds committed media; only records stay in Git."""
    import sys
    from steward_harness.config.schema import CommandSpec

    bare, clone = _repository(tmp_path)
    (clone / "brand").mkdir()
    (clone / "brand" / "logo-horizontal.png").write_bytes(b"\x89PNG\r\n\x1a\nrelease logo\n")
    (clone / "artefacts" / "codex" / "sessions").mkdir(parents=True)
    (clone / "artefacts" / "codex" / "sessions" / "rollout.jsonl").write_text("{}\n")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "release media and records", cwd=clone)
    _git("push", "origin", "main", cwd=clone)
    state, runner, _, reconciler = harness(tmp_path / "state", bare, clone,
                                           InvestigationAdapter(edit_first=True))
    task_id, _ = state.tasks.create(TaskSpec("app", "Finish", "Create result.txt."))
    runner.prepare(task_id)
    if advance:
        (clone / "artefacts" / "codex" / "sessions" / "later.jsonl").write_text("new base record\n")
        _git("add", ".", cwd=clone)
        _git("commit", "-m", "another session landed", cwd=clone)
        _git("push", "origin", "main", cwd=clone)
    gate = CommandSpec(argv=(sys.executable, "-c",
        "from pathlib import Path; import subprocess; "
        "held = subprocess.check_output(['git', 'show', 'HEAD:brand/logo-horizontal.png']); "
        "assert Path('brand/logo-horizontal.png').read_bytes() == held; "
        "assert not Path('artefacts').exists(), list(Path('artefacts').rglob('*'))"))
    reconciler.repositories["app"] = runner.repositories["app"].model_copy(update={"gates": (gate,)})

    assert reconciler.publish_repository("app") == task_id, reconciler.last_outcome
    assert _git("show", "main:result.txt", cwd=bare).strip() == "completed"
    assert _git("show", "main:artefacts/codex/sessions/rollout.jsonl", cwd=bare).strip() == "{}"
    if advance:
        assert _git("show", "main:artefacts/codex/sessions/later.jsonl", cwd=bare).strip() == "new base record"


def test_sync_publishes_the_rest_when_one_branch_is_refused(tmp_path):
    """One refused branch stays local and is named; every other decision publishes.

    On 2026-11-16 a 186 MB record the remote would not take, pushed
    `--atomic` with 680 other branches, kept all of them local for ten days.
    """
    from state_fixtures import admit_task
    bare, clone = _repository(tmp_path)
    task_remote = tmp_path / "tasks.git"
    _git("init", "--bare", str(task_remote), cwd=tmp_path)
    state, _, _, _ = harness(tmp_path / "h", bare, clone, InvestigationAdapter())
    state.tasks.remote = str(task_remote)
    first = admit_task(state, TaskSpec("app", "First", "One")).task_id
    second = admit_task(state, TaskSpec("app", "Second", "Two")).task_id
    # A stale ref lock stands in for whatever the remote refuses a branch for.
    lock = task_remote / "refs" / "heads" / "tasks" / f"{second}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    state.tasks.sync()
    published = _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    assert str(first) in published and str(second) not in published
    [hold] = state.attempts.held()
    assert hold.owner == f"push:refs/heads/tasks/{second}"
    lock.unlink()
    state.attempts.release(hold.owner)  # As `/retry` does, or its daily probe.
    state.tasks.sync()
    assert state.attempts.held() == []
    assert str(second) in _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    state.tasks.sync()  # Nothing unpublished: no push, no error.


def _pushes(store, monkeypatch):
    """Record every push this store attempts from here on."""
    pushed, git = [], store.git
    def recording(*args, **kwargs):
        if args[0] == "push":
            pushed.append(args)
        return git(*args, **kwargs)
    monkeypatch.setattr(store, "git", recording)
    return pushed


def test_sync_republishes_what_a_replaced_remote_no_longer_has(tmp_path):
    """The published set is what the remote holds now, not what it once took."""
    import shutil
    from state_fixtures import admit_task
    bare, clone = _repository(tmp_path)
    task_remote = tmp_path / "tasks.git"
    _git("init", "--bare", str(task_remote), cwd=tmp_path)
    state, _, _, _ = harness(tmp_path / "h", bare, clone, InvestigationAdapter())
    state.tasks.remote = str(task_remote)
    first = admit_task(state, TaskSpec("app", "First", "One")).task_id
    second = admit_task(state, TaskSpec("app", "Second", "Two")).task_id
    state.tasks.sync()
    # One branch deleted remotely: it comes back, and custody never left.
    _git("update-ref", "-d", f"refs/heads/tasks/{second}", cwd=task_remote)
    state.tasks.sync()
    assert str(second) in _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    # The whole remote replaced with an empty repository: everything arrives.
    shutil.rmtree(task_remote)
    _git("init", "--bare", str(task_remote), cwd=tmp_path)
    state.tasks.sync()
    published = _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    assert str(first) in published and str(second) in published


def test_a_refused_branch_is_pushed_once_and_reported_once_until_it_changes(tmp_path, monkeypatch):
    """A refused (ref, sha) is attempted once and said once, across syncs and restarts.

    Sync runs every poll under the task lease. In November 2026 a 186 MB record
    the remote refused was pushed twice per sync, on every poll and after each
    of 1500 restarts; re-pushing it would upload it continuously.
    """
    from state_fixtures import admit_task, reports
    from steward_harness.state import StateDatabase
    bare, clone = _repository(tmp_path)
    task_remote = tmp_path / "tasks.git"
    _git("init", "--bare", str(task_remote), cwd=tmp_path)
    state, _, _, _ = harness(tmp_path / "h", bare, clone, InvestigationAdapter())
    state.tasks.remote = str(task_remote)
    first = admit_task(state, TaskSpec("app", "First", "One")).task_id
    second = admit_task(state, TaskSpec("app", "Second", "Two")).task_id
    lock = task_remote / "refs" / "heads" / "tasks" / f"{second}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    state.tasks.sync()
    pushed = _pushes(state.tasks, monkeypatch)
    for _ in range(3):
        state.tasks.sync()
    # A restart keeps the hold: the record is beside the state, not in memory.
    restarted = StateDatabase(state.path)
    restarted.tasks.remote = str(task_remote)
    again = _pushes(restarted.tasks, monkeypatch)
    for _ in range(2):
        restarted.tasks.sync()
    assert pushed == [] and again == []
    [text] = reports(state)
    assert f"Held push:refs/heads/tasks/{second}" in text and "task Git push failed" in text
    # Other decisions still publish past it, without it.
    third = admit_task(state, TaskSpec("app", "Third", "Three")).task_id
    state.tasks.sync()
    assert len(pushed) == 1 and str(second) not in " ".join(pushed[0])
    assert str(third) in _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    # A new sha is a new question for the remote, with no operator action.
    lock.unlink()
    pushed.clear()
    state.tasks.hold(second, "cancelled", "withdrawn")
    state.tasks.sync()
    assert len(pushed) == 1 and state.attempts.held() == []
    assert str(second) in _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    assert str(first) in _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    assert len(reports(state)) == 1


def test_a_push_that_times_out_is_a_failed_sync_not_a_crash(tmp_path, monkeypatch):
    """`TimeoutExpired` is neither RuntimeError nor OSError; no caller of sync caught it."""
    import subprocess
    from state_fixtures import admit_task
    import steward_harness.task_store as task_store
    bare, clone = _repository(tmp_path)
    task_remote = tmp_path / "tasks.git"
    _git("init", "--bare", str(task_remote), cwd=tmp_path)
    state, _, _, _ = harness(tmp_path / "h", bare, clone, InvestigationAdapter())
    state.tasks.remote = str(task_remote)
    slow = admit_task(state, TaskSpec("app", "Slow", "One")).task_id
    quick = admit_task(state, TaskSpec("app", "Quick", "Two")).task_id
    run = task_store.run_contained
    def slow_push(argv, **kwargs):
        if "push" in argv and any(str(slow) in arg for arg in argv):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return run(argv, **kwargs)
    monkeypatch.setattr(task_store, "run_contained", slow_push)
    # The slow branch is held and set aside; nothing escapes as TimeoutExpired.
    for _ in range(2):
        state.tasks.sync()
    last = state.attempts.last(f"push:refs/heads/tasks/{slow}")
    assert last.outcome == "unreachable" and "timed out after 120 s" in last.detail
    assert str(quick) in _git("ls-remote", str(task_remote), "refs/heads/tasks/*", cwd=tmp_path)
    # A fetch that times out is an OSError, which every caller of sync handles.
    def slow_fetch(argv, **kwargs):
        if "fetch" in argv:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return run(argv, **kwargs)
    monkeypatch.setattr(task_store, "run_contained", slow_fetch)
    with pytest.raises(OSError, match="task Git fetch timed out"):
        state.tasks.sync()


def test_a_timed_out_git_takes_its_children_with_it(tmp_path):
    """The fetch that was killed left `index-pack` writing 2.4 GB after the caller gave up."""
    import os
    import subprocess
    import time
    import steward_harness.task_store as task_store
    pid_file = tmp_path / "child"
    with pytest.raises(subprocess.TimeoutExpired):
        task_store.run_contained(["/bin/sh", "-c", f"sleep 60 & echo $! > {pid_file}; wait"],
                        env=dict(os.environ), input_text=None, timeout=1)
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the timed-out command's child is still running")


def test_a_retention_clears_partial_packs_nobody_is_writing(tmp_path, monkeypatch):
    """Ten killed transfers kept ten partial copies of the same 2.4 GB: Git keeps them two weeks."""
    import os
    import time
    from types import SimpleNamespace
    bare, clone = _repository(tmp_path)
    state, _, _, _ = harness(tmp_path / "h", bare, clone, InvestigationAdapter())
    store = state.tasks
    packs = store.path / "objects" / "pack"
    packs.mkdir(parents=True, exist_ok=True)
    abandoned, live = packs / "tmp_pack_abandoned", packs / "tmp_pack_live"
    abandoned.write_bytes(b"half a transfer")
    live.write_bytes(b"someone is writing this")
    os.utime(abandoned, (time.time() - 7200,) * 2)
    asked = {}
    monkeypatch.setattr(store, "git", lambda *args, **kwargs: asked.update(kwargs))
    broker = SimpleNamespace(git_service=lambda service: f"git-{service}")
    store.retain_work(SimpleNamespace(path=clone), broker, "0" * 40)
    assert sorted(path.name for path in packs.glob("tmp_pack_*")) == ["tmp_pack_live"]
    # A transfer is not held to the limit of a ref update.
    assert asked["timeout"] > 120


def test_a_retention_waiting_for_another_spends_the_same_deadline(tmp_path, monkeypatch):
    """At shutdown every interrupted task retains at once; queued behind each other they outlast the drain."""
    from types import SimpleNamespace
    import steward_harness.task_store as task_store
    bare, clone = _repository(tmp_path)
    state, _, _, _ = harness(tmp_path / "h", bare, clone, InvestigationAdapter())
    store = state.tasks
    monkeypatch.setattr(task_store, "RETAIN_TIMEOUT_SECONDS", 0.2)
    asked = []
    monkeypatch.setattr(store, "git", lambda *args, **kwargs: asked.append(kwargs["timeout"]))
    broker = SimpleNamespace(git_service=lambda service: f"git-{service}")
    store._retaining.acquire()
    try:
        with pytest.raises(TimeoutError, match="waited"):
            store.retain_work(SimpleNamespace(path=clone), broker, "0" * 40)
    finally:
        store._retaining.release()
    assert asked == []
    store.retain_work(SimpleNamespace(path=clone), broker, "0" * 40)
    assert asked and asked[0] <= 1.0
