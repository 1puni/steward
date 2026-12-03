"""Concurrency follows task isolation and repository publication ownership."""

import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from state_fixtures import admit_task, advance
from steward_harness.repository_reconciler import RepositoryReconciler
from task_tool_fixtures import TaskCognition as Cognition
from steward_harness.config.schema import CommandSpec, RepositoryConfig, UntrustedExecutionConfig
from steward_harness.git_transport import ControllerGitTransport
from steward_harness.attempts import Attempt
from steward_harness.kernel import Dispatch, StewardKernel, repository_lease
from steward_harness.landing import merger as merger_module
from steward_harness.lease import Busy
from steward_harness.landing.merger import PromotionEngine
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.state import StateDatabase, TaskSpec, TaskStatus
from steward_harness.task_runner import TaskRunner
from steward_harness.task_lock import locked_tasks
from test_task_runner_kernel import EditingAdapter, _git, _repository


def until(kernel, condition, timeout=12):
    deadline = time.monotonic() + timeout
    while not condition():
        advance(kernel)
        assert time.monotonic() < deadline, "independent work did not progress"
        threading.Event().wait(0.01)
    kernel.dispatch.reap()


def build(tmp_path, adapter, *, gates=(), workers=4, state=None):
    repositories, transports, remotes = {}, {}, {}
    for name in ("app", "other"):
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        if not (root / "repo").exists():
            remote, clone = _repository(root)
        else:
            remote, clone = root / "origin.git", root / "repo"
        repositories[name] = RepositoryConfig(
            path=str(clone), remote_url=str(remote), gates=gates if name == "app" else (),
        )
        remotes[name] = remote
        transports[name] = ControllerGitTransport(
            tmp_path / "state.db", name, str(remote), "main", allow_local=True,
        )
    state = state or StateDatabase(tmp_path / "state.db")
    broker = UntrustedExecutionBroker(UntrustedExecutionConfig())
    tasks = TaskRunner(
        state=state, repositories=repositories, transports=transports,
        worktrees_root=tmp_path / "worktrees", broker=broker,
        cognition=Cognition({"claude": adapter}),
        provider_fallbacks=(), timeout_seconds=30,
    )
    ambient = RepositoryReconciler(
        state=state, repositories=repositories, transports=transports,
        worktrees_root=tmp_path / "worktrees", broker=broker,
    )
    kernel = StewardKernel(
        state, ambient, tasks,
        dispatch=Dispatch(workers, state.attempts),
    )
    return kernel, remotes


def admit(state, repository="app", title="Work"):
    # Admission is the branch, so it is opened in the clone `build` made for
    # this repository — which sits beside the state database it was given.
    return admit_task(
        state,
        TaskSpec(repository, title, "Write the requested result."),
        provider="claude",
        profile="balanced",

    ).task_id


class DistinctFiles(EditingAdapter):
    def execute(self, request):
        result = super().execute(request)
        (request.cwd / f"{request.cwd.name}.txt").write_text("independent work\n")
        return result


@pytest.mark.parametrize("error_type", [OSError, ValueError])
def test_publication_outage_blocks_its_task_but_a_defect_reaches_the_pass(
    tmp_path, monkeypatch, error_type,
):
    kernel, remotes = build(tmp_path, DistinctFiles(), workers=1)
    state = kernel.state
    task_id = admit(state)
    original = _git("rev-parse", "main", cwd=remotes["app"])
    run_agent_git = merger_module.run_agent_git

    def fail_publication(broker, *args, cwd=None, **kwargs):
        if str(cwd) == str(tmp_path / "app" / "repo") and args[0] == "show-ref":
            raise error_type("publication setup failed")
        return run_agent_git(broker, *args, cwd=cwd, **kwargs)

    monkeypatch.setattr(merger_module, "run_agent_git", fail_publication)
    try:
        if error_type is OSError:
            until(kernel, lambda: kernel.state.tasks.get(task_id).status is TaskStatus.BLOCKED)
            peer = admit(state, "other", "peer after outage")
            until(kernel, lambda: kernel.state.tasks.get(peer).status is TaskStatus.DONE)
            assert _git("show", f"main:{peer}.txt", cwd=remotes["other"]) == "independent work"
        else:
            with pytest.raises(ValueError, match="publication setup failed"):
                until(kernel, lambda: False)
            # A defect leaves the task exactly where it was: still owing a
            # publication, with nothing written down about the attempt.
            assert kernel.state.tasks.get(task_id).status is TaskStatus.RUNNING
            # Still owing a publication, which is now read off the task's own
            # branch rather than from a repository-level filter.
            assert state.tasks.get(task_id).publishable
            # A second tick used to raise again and admit nothing, because a
            # fault set a latch on the pool. There is no latch: the defect is
            # raised once, where the pass runs, and the pass is what leaves.
            # `test_shutdown` asserts that it takes the daemon and the lease.
        assert _git("rev-parse", "main", cwd=remotes["app"]) == original
        assert (tmp_path / "worktrees" / str(task_id)).is_dir()
        assert _git(
            "show",
            f"{state.tasks.get(task_id).branch}:{task_id}.txt",
            cwd=tmp_path / "app" / "repo",
        ) == "independent work"
    finally:
        kernel.stop()




def test_two_tasks_think_together_while_same_repository_publication_progresses(tmp_path):
    """Two tasks of one repository think at once, and its lane keeps moving.

    The repository lane used to be a deployment; publication is what is left of
    it. The property is unchanged: task locks are per task, so holding two of
    them in one repository does not stop that repository owning itself and
    landing a third task's work.
    """
    release = threading.Event()
    entered = set()
    lock = threading.Lock()

    class BlockTwo(DistinctFiles):
        def execute(self, request):
            with lock:
                blocking = len(entered) < 2
                if blocking:
                    entered.add(request.cwd.name)
            if blocking:
                assert release.wait(15)
            return super().execute(request)

    adapter = BlockTwo()
    kernel, remotes = build(tmp_path, adapter)
    state = kernel.state
    tasks = (admit(state, title="first"), admit(state, title="second"))
    try:
        until(kernel, lambda: len(entered) == 2)
        # Both hold their locks; `running` is those locks and nothing else.
        assert locked_tasks(kernel.state.tasks.locks_root) == {str(t) for t in tasks}
        base = _git("rev-parse", "main", cwd=remotes["app"])
        third = admit(state, title="third")
        until(kernel, lambda: kernel.state.tasks.get(third).status is TaskStatus.DONE)
        # The repository lane took its lease, gated and pushed, all while the
        # two blocked tasks were still inside cognition holding their own.
        assert _git("rev-parse", "main", cwd=remotes["app"]) != base
        assert _git("show", f"main:{third}.txt", cwd=remotes["app"]) == "independent work"
        assert not release.is_set()
        assert len(entered) == 2
        until(kernel, lambda: locked_tasks(kernel.state.tasks.locks_root) == {str(t) for t in tasks})
        release.set()
        until(kernel, lambda: all(kernel.state.tasks.get(task).status is TaskStatus.DONE for task in tasks))
        for task in tasks:
            assert _git("show", f"main:{task}.txt", cwd=remotes["app"]) == "independent work"
        assert len(adapter.requests) == 3
    finally:
        release.set()
        kernel.stop()


def test_slow_gate_allows_peer_cognition_and_other_repository_landing(tmp_path):
    marker, release = tmp_path / "gate-started", tmp_path / "release-gate"
    script = tmp_path / "gate.py"
    script.write_text(
        "from pathlib import Path\nimport time\n"
        f"Path({str(marker)!r}).touch()\n"
        f"while not Path({str(release)!r}).exists(): time.sleep(0.01)\n"
    )
    import sys
    adapter = DistinctFiles()
    kernel, remotes = build(tmp_path, adapter, gates=(CommandSpec(argv=[sys.executable, str(script)]),))
    state = kernel.state
    first = admit(state, title="first")
    try:
        until(kernel, marker.exists)
        peer = admit(state, title="peer")
        other = admit(state, "other", "other")
        until(kernel, lambda: kernel.state.tasks.get(other).status is TaskStatus.DONE)
        until(kernel, lambda: kernel.state.tasks.get(peer).status not in (TaskStatus.QUEUED,))
        # The first task holds its repository: its gate is still running, so
        # it owes a publication and reads as in flight.
        assert kernel.state.tasks.get(first).status is TaskStatus.RUNNING
        assert not release.exists()
        release.touch()
        until(kernel, lambda: kernel.state.tasks.get(first).status is TaskStatus.DONE)
        until(kernel, lambda: kernel.state.tasks.get(peer).status is TaskStatus.DONE)
        files = _git("ls-tree", "--name-only", "main", cwd=remotes["app"]).splitlines()
        assert f"{peer}.txt" in files
        assert f"{first}.txt" in files
        assert len(adapter.requests) == 3
    finally:
        release.touch()
        kernel.stop()


def test_restart_recovers_all_checkpoints_without_repeating_cognition(tmp_path):
    adapter = DistinctFiles()
    original, remotes = build(tmp_path, adapter)
    tasks = (admit(original.state), admit(original.state, "other", "other"))
    for task in tasks:
        original.tasks.prepare(task)
    assert all(original.state.tasks.get(t).publishable for t in tasks)
    assert original.state.tasks.queued() == ()
    original.stop()

    class NoCognition(EditingAdapter):
        def execute(self, request):
            pytest.fail("recovery repeated accepted cognition")

    kernel, _ = build(tmp_path, NoCognition(), state=StateDatabase(tmp_path / "state.db"))
    kernel.state.set_paused(True)
    try:
        until(kernel, lambda: all(kernel.state.tasks.get(task).status is TaskStatus.DONE for task in tasks))
        for task, repository in zip(tasks, ("app", "other")):
            assert _git("show", f"main:{task}.txt", cwd=remotes[repository]) == "independent work"
    finally:
        kernel.stop()


def test_pause_prevents_new_task_execution(tmp_path):
    adapter = DistinctFiles()
    kernel, _ = build(tmp_path, adapter)
    task = admit(kernel.state)
    kernel.state.set_paused(True)
    advance(kernel)
    assert not adapter.requests
    kernel.stop()
    assert kernel.state.tasks.get(task).status is TaskStatus.QUEUED
    assert not adapter.requests


def test_saved_checkpoint_waits_for_its_writer_without_stalling_another_repository(tmp_path):
    """Its old name said "without holding repository capacity", and that was
    the two-pool reservation: a task slice used to occupy the task pool while
    the repository pool stood idle beside it. There is one budget now, so a
    slice does hold a slot — `workers=2` buys the peer repository its own — and
    what remains true is the property the test is actually about.

    The peer work used to be a deployment of `other`; it is `other` landing a
    task, which is the same lane keyed on the same owner."""
    saved, release = threading.Event(), threading.Event()
    adapter = DistinctFiles()
    kernel, remotes = build(tmp_path, adapter, workers=2)
    task = admit(kernel.state)

    work = kernel.tasks._work

    def held_work(task, *args):
        result = work(task, *args)
        # Pause after the real checkpoint, while its native writer owns the lock.
        if task.repository == "app":
            saved.set()
            assert release.wait(15)
        return result

    kernel.tasks._work = held_work
    try:
        until(kernel, saved.is_set)
        # The task holds its lock: that, and nothing in SQL, is `running`.
        assert locked_tasks(kernel.state.tasks.locks_root) == {str(task)}
        peer = admit(kernel.state, "other", "peer")
        until(kernel, lambda: kernel.state.tasks.get(peer).status is TaskStatus.DONE)
        assert _git("show", f"main:{peer}.txt", cwd=remotes["other"]) == "independent work"
        assert not release.is_set()
        release.set()
        until(kernel, lambda: kernel.state.tasks.get(task).status is TaskStatus.DONE)
        assert len(adapter.requests) == 2
    finally:
        release.set()
        kernel.stop()


_CONCURRENT_ADVANCE = """
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from steward_harness.kernel import Dispatch, StewardKernel
from steward_harness.state import StateDatabase

path, tag, writers = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
state = StateDatabase(path)
directory = path.parent


def publish_one(name):
    # Hold the repository for long enough that every peer has certainly tried.
    (directory / f"advanced-{tag}").write_text(name)
    time.sleep(2.0)


kernel = StewardKernel(
    state,
    SimpleNamespace(repositories={"app": None}, publish_one=publish_one),
    SimpleNamespace(),
    dispatch=Dispatch(1, state.attempts),
)
(directory / f"ready-{tag}").touch()
deadline = time.monotonic() + 60
while len(list(directory.glob("ready-*"))) < writers:
    assert time.monotonic() < deadline, "peers never started"
    time.sleep(0.01)
kernel._advance_repository("app")
kernel.stop()
"""


def test_only_one_process_advances_a_repository_at_once(tmp_path: Path) -> None:
    """The exclusion `scheduler_claim` was believed to give, actually given.

    `UNIQUE(repository)` on the claim row stopped a *second owner* being
    recorded. It never stopped a second driver of the *same* owner, because
    recovery is defined to hand the existing owner back to whoever asks — so
    two daemons over one state directory each received the same work and each
    ran it against the same repository checkout, concurrently. Nothing in
    SQLite was ever going to prevent that; the transaction had already
    committed by the time the gates started.

    So the property is stated where it can be enforced: the repository is
    locked before anything is read and stays locked until its owner is
    finished with, and a peer that cannot take the lock does not advance.
    Publication has no row at all now, which leaves the lock as the only
    exclusion there is — this is the test that it is enough.
    """
    state = StateDatabase(tmp_path / "state.db")
    writers = 3
    running = [
        subprocess.Popen(
            [sys.executable, "-c", _CONCURRENT_ADVANCE,
             str(state.path), f"p{index}", str(writers)],
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(writers)
    ]
    for writer in running:
        _, errors = writer.communicate(timeout=180)
        assert writer.returncode == 0, errors

    advanced = sorted(tmp_path.glob("advanced-*"))
    assert len(advanced) == 1, [item.name for item in advanced]
    assert advanced[0].read_text() == "app"


def test_dispatch_observation_distinguishes_world_queue_from_running_work(tmp_path):
    dispatch = Dispatch(1, StateDatabase(tmp_path / "state.db").attempts)
    occupied, release, world_started, finish = (threading.Event() for _ in range(4))

    def busy():
        occupied.set()
        assert release.wait(5)

    def world():
        world_started.set()
        assert finish.wait(5)

    try:
        dispatch.submit(Attempt('task:fixture'), busy)
        assert occupied.wait(5)
        for _ in range(20):
            dispatch.submit(Attempt('rhythm:world'), world)
        assert dispatch.observation() == {'running': 1, 'queued': 1, 'world': 'queued'}
        release.set()
        assert world_started.wait(5)
        assert dispatch.observation() == {'running': 1, 'queued': 0, 'world': 'running'}
    finally:
        release.set()
        finish.set()
        dispatch.stop()
    dispatch.reap()
    assert dispatch.observation() == {'running': 0, 'queued': 0, 'world': 'idle'}


def test_faulted_owner_is_held_after_restart_and_changed_input_runs(tmp_path):
    state = StateDatabase(tmp_path / "attempts.db")
    attempt = Attempt("worker", "first input")
    def fail():
        raise ValueError("broken invariant")
    first = Dispatch(1, state.attempts)
    try:
        first.submit(attempt, fail)
        first._inflight[attempt.owner][1].exception()
        with pytest.raises(ValueError, match="broken invariant"):
            first.reap()
    finally:
        first.stop()
    restarted = Dispatch(1, StateDatabase(state.path).attempts)
    ran = []
    try:
        restarted.submit(attempt, lambda: ran.append("repeated"))
        restarted.submit(Attempt("worker", "new input"), lambda: ran.append("changed"))
        restarted._inflight["worker"][1].result()
        restarted.reap()
    finally:
        restarted.stop()
    assert ran == ["changed"] and state.attempts.last("worker") is None


def test_a_task_whose_slice_faults_is_not_run_again_by_the_restart(tmp_path, monkeypatch):
    """2026-12-01: left dispatchable, one task met the same fault on 470 restarts.

    The fault still ends the process. The ledger records the task and the
    revision it faulted on before it does, so the restart leaves the task alone
    until its record moves or the operator sends `/retry`.
    """
    from state_fixtures import reports
    original, _ = build(tmp_path, DistinctFiles(), workers=1)
    task_id = admit(original.state)
    monkeypatch.setattr(TaskRunner, "_work", lambda *args, **kwargs: (_ for _ in ()).throw(
        ValueError("Prompt must be non-empty and bounded")))
    try:
        with pytest.raises(ValueError, match="Prompt must be non-empty"):
            until(original, lambda: False)
    finally:
        original.stop()

    ran = []
    monkeypatch.setattr(TaskRunner, "prepare", lambda self, task: ran.append(task))
    for _restart in range(3):
        kernel, _ = build(tmp_path, DistinctFiles(), workers=1,
                          state=StateDatabase(tmp_path / "state.db"))
        try:
            assert kernel.state.tasks.get(task_id).dispatchable
            for _ in range(3):
                advance(kernel)
        finally:
            kernel.stop()
    assert ran == []
    [held] = kernel.state.attempts.held()
    assert held.owner == f"task:{task_id}" and "ValueError: Prompt must be non-empty" in held.detail
    [told] = reports(kernel.state)
    assert f"/retry task:{task_id}" in told

    assert kernel.state.attempts.release(f"task:{task_id}")
    kernel, _ = build(tmp_path, DistinctFiles(), workers=1, state=StateDatabase(tmp_path / "state.db"))
    try:
        advance(kernel)
    finally:
        kernel.stop()
    assert ran == [task_id]


def test_a_task_that_moves_its_own_record_before_faulting_is_held_at_the_second_fault(tmp_path, monkeypatch):
    """A hold on the revision alone never stops a slice that commits to its task record and then faults."""
    from state_fixtures import reports
    original, _ = build(tmp_path, DistinctFiles(), workers=1)
    task_id = admit(original.state)
    original.stop()
    ran = []

    def write_then_fault(self, task):
        ran.append(self.state.tasks.get(task).revision)
        self.state.tasks.note(task, f"progress {len(ran)}", source="steward")
        raise ValueError("Prompt must be non-empty and bounded")

    monkeypatch.setattr(TaskRunner, "prepare", write_then_fault)
    for _start in range(4):
        kernel, _ = build(tmp_path, DistinctFiles(), workers=1, state=StateDatabase(tmp_path / "state.db"))
        try:
            assert kernel.state.tasks.get(task_id).dispatchable
            for _pass in range(15):
                try:
                    advance(kernel)
                except ValueError:
                    break
                threading.Event().wait(0.05)
        finally:
            kernel.stop()
    assert len(ran) == 2 and ran[0] != ran[1], "each fault met a record the slice itself had moved"
    [held] = kernel.state.attempts.held()
    assert (held.owner, held.count) == (f"task:{task_id}", 2)
    first, second = reports(kernel.state)
    assert "until its input changes" in first and "2 times in a row" in second
    assert f"/retry task:{task_id}" in second

    # The operator's retry is one more attempt, and a slice that returns clears the count.
    assert kernel.state.attempts.release(f"task:{task_id}")
    monkeypatch.setattr(TaskRunner, "prepare", lambda self, task: ran.append("returned") or task)
    kernel, _ = build(tmp_path, DistinctFiles(), workers=1, state=StateDatabase(tmp_path / "state.db"))
    try:
        until(kernel, lambda: ran[-1] == "returned")
    finally:
        kernel.stop()
    assert kernel.state.attempts.last(f"task:{task_id}") is None


def test_a_ledger_that_cannot_record_a_fault_does_not_replace_it(tmp_path, monkeypatch, caplog):
    """On a full disk the ledger write fails too; the fault is still what ends the pass."""
    state = StateDatabase(tmp_path / "state.db")
    dispatch = Dispatch(1, state.attempts)
    def unwritable(*args, **kwargs):
        raise OSError("database or disk is full")
    monkeypatch.setattr(state.attempts, "settle", unwritable)
    try:
        dispatch.submit(Attempt("worker", "input"), lambda: (_ for _ in ()).throw(ValueError("broken invariant")))
        dispatch._inflight["worker"][1].exception()
        with pytest.raises(ValueError, match="broken invariant"):
            dispatch.reap()
    finally:
        dispatch.stop()
    assert "the fault of worker could not be recorded" in caplog.text


def test_a_fault_nobody_answered_waits_instead_of_holding_and_never_loops_fast(tmp_path):
    from steward_harness import attempts as attempts_module
    state = StateDatabase(tmp_path / "state.db")
    dispatch = Dispatch(1, state.attempts, "boot")
    try:
        dispatch.submit(Attempt("repository:world"), lambda: (_ for _ in ()).throw(TimeoutError("fetch timed out")))
        dispatch._inflight["repository:world"][1].exception()
        with pytest.raises(TimeoutError):
            dispatch.reap()
    finally:
        dispatch.stop()
    last = state.attempts.last("repository:world")
    assert last.outcome == "unreachable" and state.attempts.held() == []
    waiting = attempts_module.decide(Attempt("repository:world", "boot"), last, last.at + 60)
    assert waiting == attempts_module.Wait(last.at + attempts_module.FAULT_WAIT_SECONDS)
    assert attempts_module.decide(Attempt("repository:world", "boot"), last, last.at + 901) is None

