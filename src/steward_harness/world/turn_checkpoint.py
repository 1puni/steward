"""Retained session workspaces and exact, recoverable world checkpoints.

Conversations and rhythms keep their working environment across executions.
Only integration uses disposable checkouts. The world lease serializes Git
acceptance, while independent sessions can work concurrently.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from steward_harness.attempts import Attempt, Attempts, Held, Wait, decide, unreachable
from steward_harness.git import (
    git_operation_paths,
    ISOLATED_GIT_ENV,
    run_agent_git,
    steward_commit_argv,
)
from steward_harness.git_reconcile import ResolveTurn, merge_git, reconcile_git
from steward_harness.state import StateDatabase
from steward_harness.runtime.native_evidence import EVIDENCE_PENDING, held_paths
from steward_harness.runtime.execution import UntrustedExecutionBroker
from steward_harness.world.git_world import BASE_TRAILER, TURN_TRAILER, GitWorld
from steward_harness.lease import Lease

if TYPE_CHECKING:
    from steward_harness.git_transport import ControllerGitTransport

log = logging.getLogger(__name__)

_WORKSPACE_PREFIX = "session-"
# Writing every file of a multi-gigabyte world takes longer than any other Git step here.
MATERIALIZE_SECONDS = 900
# Git never expires `index.lock`: one left by a killed command refuses every
# later command in that checkout. A lock older than two of the longest
# deadline any Git step here is given outlived the command that took it.
STALE_INDEX_LOCK_MINUTES = 2 * MATERIALIZE_SECONDS // 60

_INDEX_LOCK = Path(__file__).with_name("index_lock.py").read_text()
_NATIVE_EVIDENCE = (Path(__file__).parents[1] / "runtime" / "native_evidence.py").read_text()


class WorldUpdatePending(RuntimeError):
    """An exact world application must be recovered before another writer."""

    #: The world moved or is occupied; see `attempts.unreachable`.
    unreachable = True


class WorldPathsUncommitted(WorldUpdatePending):
    """Uncommitted world work sits on paths this revision writes: the same answer until they change."""

    unreachable = False


class WorldCursorUnavailable(WorldUpdatePending):
    """The current world revision could not be read."""


_CURSOR_ERRORS = (RuntimeError, OSError, subprocess.SubprocessError)


def read_world_cursor(world: GitWorld) -> str:
    try:
        return world.input_cursor()
    except _CURSOR_ERRORS as error:
        raise WorldCursorUnavailable("Could not read HEAD") from error


def world_integration_waiting(attempts: Attempts, name: str, head: str) -> bool:
    """Pace fetches while the integration attempt on this local commit backs off."""
    last = attempts.last(f"{name}:integrate")
    return (last is not None and last.outcome == "unreachable"
            and json.loads(last.input)[0] == head
            and isinstance(decide(Attempt(last.owner, last.input), last, time.time()), Wait))


class WorldContentConflict(RuntimeError):
    """A retained candidate needs content resolution, not replayed cognition."""


@dataclass(frozen=True, slots=True)
class WorldTurnWorktree:
    """An execution's input revision in its owner's retained checkout."""

    path: Path
    base_sha: str


@dataclass(frozen=True, slots=True)
class Discarded:
    """What a removed checkout held that no accepted commit does."""

    path: Path
    changed: tuple[str, ...]  # `git status --porcelain` lines.
    commits: tuple[str, ...]  # Local commits no acceptance took, as `<sha> <subject>`.

    def summary(self, shown: int = 5) -> str:
        parts = []
        if self.changed:
            parts.append(f"{len(self.changed)} changed or untracked path{'s' if len(self.changed) != 1 else ''} ("
                         + ", ".join(line[3:] for line in self.changed[:shown])
                         + (", …" if len(self.changed) > shown else "") + ")")
        if self.commits:
            parts.append(f"{len(self.commits)} unaccepted commit{'s' if len(self.commits) != 1 else ''} ("
                         + "; ".join(self.commits[:shown]) + (", …" if len(self.commits) > shown else "") + ")")
        return " and ".join(parts) or "nothing but a pending-records marker"


class WorldTurnCheckpoint:
    """Isolate world edits, retain their objects, and accept one exact revision."""

    def __init__(
        self,
        world: GitWorld,
        lease: Lease,
        worktrees_root: str | Path,
        *,
        execution_broker: UntrustedExecutionBroker,
        state: StateDatabase,
        resolve_turn: ResolveTurn | None = None,
        transport: ControllerGitTransport | None = None,
        name: str = "world",
        validate_revision: Callable[[str, str], object] | None = None,
        publish_revision: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.world = world
        # The repository this checkpoint accepts for: its exchange with the
        # remote is attempted as `<name>:integrate` and `<name>:publish`.
        self.name = name
        # The repository's gates and required reviews, when it has any: run
        # on a turn's revision before it is applied, and on what the exchange
        # publishes before the push. Raising keeps the candidate.
        self.validate_revision = validate_revision
        self.publish_revision = publish_revision
        self.lease = lease
        self.transport = transport
        self.worktrees_root = execution_broker.resolve_path(worktrees_root)
        self.broker = execution_broker
        self.state = state
        self.resolve_turn = resolve_turn
        created = execution_broker.run(
            ["mkdir", "-p", str(self.worktrees_root)],
            cwd=self.world.root,
            timeout=30,
        )
        if created.returncode != 0 or not execution_broker.is_directory(self.worktrees_root):
            raise ValueError(
                f"Agent could not create world-turn worktree root: {self.worktrees_root}"
            )

    def integration_scratch(self) -> tuple[Path, ...]:
        """Snapshot abandoned paths before the daemon starts another integration."""
        return tuple(path for path in self.broker.child_directories(self.worktrees_root)
                     if path.name.startswith("integration-"))

    def cleanup_integrations(self, abandoned: tuple[Path, ...]) -> None:
        """Remove only scratch identified before this daemon started accepting work."""
        with self.lease:
            for path in abandoned:
                self._remove_worktree(path)
            # Removal falls back to deleting the checkout when Git cannot write
            # its administrative files on a full disk. Prune stale registrations
            # after space has been reclaimed.
            self._git(self.world.root, "worktree", "prune", check=False)

    def workspace(self, workspace_id: str) -> Path:
        """The owner's retained checkout, whether or not it exists yet."""
        if not workspace_id:
            raise ValueError("a retained workspace requires an owner")
        return self.worktrees_root / (
            _WORKSPACE_PREFIX + hashlib.sha256(workspace_id.encode()).hexdigest())

    def checkout(self, *, workspace_id: str) -> WorldTurnWorktree:
        """Resume an owner's workspace at its retained input revision.

        New workspaces start at the accepted world. Clean retained workspaces
        merge accepted knowledge; interrupted local work remains available.
        """
        if not workspace_id:
            raise ValueError("a retained workspace requires an owner")
        with self.lease:
            sha = self.world.input_cursor()
            path = self.workspace(workspace_id)
            if self.broker.path_exists(path):
                self._refresh_workspace(path, sha)
                sha = self._git(path, "rev-parse", "HEAD").stdout.strip()
            else:
                self._add_worktree(path, sha)
        return WorldTurnWorktree(path, sha)

    def discard(self, *, workspace_id: str) -> Discarded | None:
        """Remove an owner's checkout unless it is a clean copy of accepted work.

        For an owner whose unfinished work is over: its next checkout is then
        built from the accepted world, with none of the files or local commits
        that work left. A clean, accepted checkout stays, since rebuilding it
        would only cost time. A pending-evidence marker does not keep the
        checkout here: the records it waits for are files in the owner's
        native home, not in this tree, and capture stages them from there.

        What is removed is read first, logged whole, and returned, so the
        only record of work that is about to stop existing is not the removal.
        """
        with self.lease:
            path = self.workspace(workspace_id)
            if not self.broker.path_exists(path):
                return None
            self._verify_workspace(path)
            changed = tuple(line for line in self._git(
                path, "status", "--porcelain", "--untracked-files=all").stdout.splitlines()
                if line[3:] != EVIDENCE_PENDING)
            unaccepted = self.unaccepted(path, self.world.input_cursor())
            commits = tuple(self._git(
                path, "log", "--format=%h %s", "--no-walk=unsorted",
                *unaccepted).stdout.splitlines() if unaccepted else ())
            if not changed and not commits and not self.broker.path_exists(path / EVIDENCE_PENDING):
                return None
            left = Discarded(path, changed, commits)
            log.warning("discarding world checkout %s: %d changed or untracked paths, %d unaccepted commits\n%s",
                        path, len(changed), len(commits), "\n".join([*changed, *commits]))
            self._git(self.world.root, "worktree", "remove", "--force", str(path))
            if self.broker.path_exists(path):
                raise WorldUpdatePending(f"world checkout {path.name} could not be removed")
        return left

    def _clear_stale_index_lock(self, path: Path) -> None:
        """Remove an index lock no live command can hold from an owner's checkout.

        The next turn holds the world lease and the previous Git deadline has
        passed twice. On Linux the execution user also checks its open file
        descriptors before removal. Other platforms use the age and lease.
        """
        git_dir = self._git(path, "rev-parse", "--absolute-git-dir").stdout.strip()
        removed = self.broker.run(
            [self.broker.python_executable, "-I", "-c", _INDEX_LOCK,
             git_dir, str(STALE_INDEX_LOCK_MINUTES * 60)],
            cwd=path, timeout=60,
        ).stdout.strip()
        if removed:
            log.warning("removed stale Git index lock %s", removed)

    def _add_worktree(self, path: Path, sha: str) -> None:
        """Check out `sha` without the records and `steward-held` paths Git already holds.

        Owner homes hold live records and capture them into the index, so no
        checkout needs every session the world ever kept. Skip-worktree, not
        sparse-checkout: sparse mode lets an incoming path overwrite an
        untracked local file instead of refusing.

        A checkout exists whole or not at all. One cut short by a full disk or
        a deadline has most of the world missing from its files, and the owner
        resuming there would commit that absence as its own work.
        """
        try:
            self._git(self.world.root, "worktree", "add", "--no-checkout", "--detach", str(path), sha)
            self._git(path, "read-tree", sha)
            held = held_paths(lambda *args, input_text=None: self._git(path, *args, input_text=input_text).stdout)
            if held:
                self._git(path, "update-index", "-z", "--skip-worktree", "--stdin",
                          input_text="".join(f"{entry}\0" for entry in held))
            self._git(path, "checkout-index", "--all", "--index", timeout=MATERIALIZE_SECONDS)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            self._remove_worktree(path)
            self._git(self.world.root, "worktree", "prune", check=False)
            raise WorldUpdatePending(f"world checkout {path.name} was not built: {error}") from error

    def _leave_records_to_git(self, path: Path) -> None:
        """A merge or checkout writes the records it changed; take them back out."""
        result = self.broker.run(
            [self.broker.python_executable, "-I", "-c", _NATIVE_EVIDENCE], cwd=path, timeout=300,
            input_text=json.dumps(["release", None, {}, str(path)]),
        )
        if result.returncode:
            raise RuntimeError(f"could not leave native records to Git in {path}: "
                               + result.stderr.strip()[-500:])

    def _verify_workspace(self, path: Path) -> None:
        common = Path(self._git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
        expected = Path(self._git(self.world.root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
        top = Path(self._git(path, "rev-parse", "--show-toplevel").stdout.strip())
        if self.broker.is_symlink(path) or top != path or common != expected:
            raise WorldUpdatePending(f"retained workspace no longer belongs to its world: {path}")

    def _refresh_workspace(self, path: Path, head: str) -> None:
        """Bring accepted knowledge into a clean checkout; never erase local work."""
        self._verify_workspace(path)
        self._clear_stale_index_lock(path)
        # Interrupted tools, ignored environments, and uncommitted edits belong
        # to the session. Resume them as-is; acceptance will reconcile later.
        if self.broker.path_exists(path / EVIDENCE_PENDING):
            return
        if self._git(path, "status", "--porcelain").stdout.strip():
            return
        for git_path in git_operation_paths(lambda *args: self._git(path, *args).stdout).values():
            if self.broker.path_exists(git_path):
                return
        accepted = self._accepted_candidates(path, head)
        consumed = accepted and not self.unaccepted(path, head, accepted)
        command = (
            ("checkout", "--detach", "--no-overwrite-ignore", head)
            if consumed else
            steward_commit_argv("merge", "--no-edit", "--no-overwrite-ignore", head)
        )
        result = self._git(path, *command, check=False)
        if result.returncode:
            conflicted = self._git(
                path, "diff", "--name-only", "--diff-filter=U", check=False,
            ).stdout.splitlines()
            # Leaving the conflict in place is worse than not merging at all:
            # the next refresh reads a dirty tree, returns above, and hands the
            # session a checkout of conflict markers to commit as its own work.
            merge_head = Path(self._git(
                path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD",
            ).stdout.strip())
            if self.broker.path_exists(merge_head):
                self._git(path, "merge", "--abort")
            detail = ", ".join(conflicted) or (
                result.stderr.strip() or result.stdout.strip()
            )
            raise WorldContentConflict(
                f"accepted world conflicts with retained workspace: {path}: {detail}"
            )
        self._leave_records_to_git(path)

    def _accepted_candidates(self, path: Path, head: str, connection=None) -> set[str]:
        """Local commits of `path` that completed acceptance into this world consumed.

        Only completed acceptance for this world authorizes retiring the
        original candidate history after a rebase. Trailers alone can also
        appear in unaccepted native commits.
        """
        local = set(self._git(path, "rev-list", "HEAD", f"^{head}").stdout.splitlines())
        if not local:
            return set()
        query = ("SELECT candidate_sha FROM turns WHERE state='completed' AND world_root=? "
                 "AND candidate_sha IS NOT NULL", (str(self.world.root),))
        if connection is not None:
            return local & {row[0] for row in connection.execute(*query)}
        with self.state.connect() as connection:
            return local & {row[0] for row in connection.execute(*query)}

    def unaccepted(self, path: Path, head: str, accepted: set[str] | None = None,
                   *, connection=None) -> list[str]:
        """Commits of `path` that neither `head` nor a completed acceptance holds.

        A candidate the world rebased past a concurrent writer lands as a new
        commit, so its original is never an ancestor of the world. Its turn's
        completed receipt is what says the work was accepted.
        """
        if accepted is None:
            accepted = self._accepted_candidates(path, head, connection)
        return self._git(
            path, "rev-list", "HEAD", "--not", head, *sorted(accepted),
        ).stdout.split()

    def retain(
        self,
        turn: WorldTurnWorktree,
        event_id: str,
        user_text: str,
        reply_text: str,
        source: str,
    ) -> str:
        """Commit the complete candidate in its owner's checkout before SQL preparation."""
        if self.state.prepared_turn(event_id) is not None:
            raise WorldUpdatePending("prepared world turns must replay their retained candidate")
        GitWorld(turn.path, execution_broker=self.broker).finish(
            event_id, user_text, reply_text, base=turn.base_sha, source=source,
        )
        return self._git(turn.path, "rev-parse", "HEAD").stdout.strip()

    def _applied(self, event_id: str, base: str, head: str) -> bool:
        """Did this turn's commit already reach the world since its base?"""
        closed = self._git(self.world.root, "log", "--format=%(trailers:key="
                           f"{TURN_TRAILER},valueonly)", f"{base}..{head}", "--").stdout
        return event_id in closed.split()

    def apply(
        self,
        event_id: str,
        finalize: Callable[[], object],
    ) -> object:
        """Apply or recognize one retained revision, finalizing before releasing the lease.

        The world branch only fast-forwards under the lease, so its history
        since the turn's base answers whether the turn already applied.

        One application is one attempt on the candidate, the world head and
        the uncommitted paths in its way. Refused on those (a conflict the
        resolver could not settle, a stray edit), it is held until one of
        them changes, so no replay runs the resolver on the same input again.
        """
        with self.lease:
            row = self.state.prepared_turn(event_id)
            if row is None or row["world_root"] != str(self.world.root):
                raise ValueError("prepared turn belongs to another world")
            head = self.world.input_cursor()
            if row["state"] == "completed" or self._applied(event_id, row["base_sha"], head):
                self._forget_integration(event_id)
                self.state.attempts.settle(Attempt(f"apply:{event_id}"), "moved")
                return finalize()
            blocking = sorted(self._blocking_paths(head, row["candidate_sha"]))
            attempt = Attempt(f"apply:{event_id}", hashlib.sha256(json.dumps(
                [row["candidate_sha"], head, blocking]).encode()).hexdigest(), model=True)
        try:
            with self.state.attempts.attempting(attempt):
                return self._apply(event_id, finalize)
        except Held as held:
            raise WorldUpdatePending(f"{held}; candidate retained") from None

    def _integration_ref(self, event_id: str) -> str:
        return "refs/steward/turn-integrations/" + hashlib.sha256(event_id.encode()).hexdigest()

    def _forget_integration(self, event_id: str) -> None:
        with self.state.connect() as connection:
            present = connection.execute("SELECT 1 FROM turn_integrations WHERE turn_id=?", (event_id,)).fetchone()
        if present:
            self._git(self.world.root, "update-ref", "-d", self._integration_ref(event_id))
            with self.state.connect(write=True) as connection:
                connection.execute("DELETE FROM turn_integrations WHERE turn_id=?", (event_id,))

    def _apply(self, event_id: str, finalize: Callable[[], object]) -> object:
        for _round in range(2):
            with self.lease:
                row = self.state.prepared_turn(event_id)
                if row["state"] == "completed":
                    return finalize()
                head = self.world.input_cursor()
                if self._applied(event_id, row["base_sha"], head):
                    return finalize()
                if head == row["base_sha"]:
                    if self.validate_revision is not None:
                        self.validate_revision(row["candidate_sha"], head)
                    self._apply_revision(head, row["candidate_sha"])
                    return finalize()
                with self.state.connect() as connection:
                    prior = connection.execute(
                        "SELECT base, candidate FROM turn_integrations WHERE turn_id=?", (event_id,)).fetchone()
                if prior is not None and prior["base"] == head:
                    candidate = prior["candidate"]
                    if self.validate_revision is not None:
                        self.validate_revision(candidate, head)
                    self._apply_revision(head, candidate)
                    self._forget_integration(event_id)
                    return finalize()
                integration = self.worktrees_root / f"integration-{uuid.uuid4().hex}"
                self._add_worktree(integration, row["candidate_sha"])
            try:
                error = reconcile_git(
                    integration, head, event_id, broker=self.broker,
                    resolve_turn=self.resolve_turn,
                )
                if error is not None:
                    raise WorldContentConflict(
                        f"world content conflict for {event_id}; candidate retained: {error}"
                    )
                self._rebase_trailer(integration, event_id, head)
                with self.lease:
                    if self.state.prepared_turn(event_id)["state"] == "completed":
                        return finalize()
                    # Another acceptance may have won while the resolver ran.
                    if self.world.input_cursor() != head:
                        continue
                    candidate = self._git(integration, "rev-parse", "HEAD").stdout.strip()
                    if self.validate_revision is not None:
                        # A required review may take hours. Keep the exact reconciled
                        # object reachable after removing the scratch checkout and
                        # use the controller receipt to identify it on replay.
                        self._git(self.world.root, "update-ref", self._integration_ref(event_id), candidate)
                        with self.state.connect(write=True) as connection:
                            connection.execute("INSERT OR REPLACE INTO turn_integrations VALUES (?, ?, ?)",
                                               (event_id, head, candidate))
                        self.validate_revision(candidate, head)
                    self._apply_revision(head, candidate)
                    if prior is not None or self.validate_revision is not None:
                        self._forget_integration(event_id)
                    return finalize()
            finally:
                self._remove_worktree(integration)
        raise WorldUpdatePending(f"world moved during reconciliation of {event_id}; candidate retained")

    def converge(self) -> str | None:
        """Take in what other writers pushed to the world's remote, then publish.

        The remote is one more concurrent writer. Its commits join the world
        under the lease the way a turn does: a fast-forward when the world has
        nothing unpublished, otherwise a merge, since both sides are already
        published and a rebase would rewrite them. The push is a
        compare-and-swap on the tip just observed; a writer that pushed in
        between is taken in on the next pass. Returns the published commit.
        """
        if self.transport is None:
            return None
        remote = self.transport.fetch()
        ref = self.transport.remote_ref
        # The fetch is an observation. A refused merge must keep observing
        # both writers so that a changed remote or a cleared path can unblock it.
        owner = f"{self.name}:integrate"
        for _round in range(2):
            with ExitStack() as integration_attempt:
                with self.lease:
                    head = read_world_cursor(self.world)
                    self.transport.push_to_agent(self.world.root, self.broker, f"+{ref}:{ref}")
                    if self._is_ancestor(remote, head):
                        self.state.attempts.settle(Attempt(owner), "moved")
                        break
                    fast_forward = self._is_ancestor(head, remote)
                    blocking = sorted(self._blocking_paths(head, remote))
                    attempt = Attempt(owner, json.dumps([head, remote, blocking]), model=not fast_forward)
                    integration_attempt.enter_context(self._integrating_remote(attempt))
                    if fast_forward:
                        self._apply_revision(head, remote)
                        self.state.attempts.settle(Attempt(f"{self.name}:publish"), "moved")
                        return None
                    integration = self.worktrees_root / f"integration-{uuid.uuid4().hex}"
                    self._git(self.world.root, "worktree", "add", "--detach", str(integration), head,
                              timeout=MATERIALIZE_SECONDS)
                try:
                    error = merge_git(integration, remote, "world-remote", broker=self.broker,
                                      resolve_turn=self.resolve_turn)
                    if error is not None:
                        raise WorldContentConflict(f"world remote conflicts with the world: {error}")
                    merged = self._git(integration, "rev-parse", "HEAD").stdout.strip()
                    with self.lease:
                        if read_world_cursor(self.world) != head:
                            continue
                        self._apply_revision(head, merged)
                        head = merged
                        break
                finally:
                    self._remove_worktree(integration)
        else:
            raise WorldUpdatePending("world moved while taking in its remote; retried next pass")
        if head == remote:
            self.state.attempts.settle(Attempt(f"{self.name}:publish"), "moved")
            return None
        with self.state.attempts.attempting(Attempt(f"{self.name}:publish", f"{head}:{remote}")):
            if self.publish_revision is not None:
                published = self.publish_revision(head, remote)
            else:
                self.transport.fetch_from_agent(self.world.root, self.broker,
                                                f"+{head}:refs/steward/world/published")
                published = self.transport.push_candidate(head, remote)
            if not published:
                if self.transport.fetch() != remote:
                    raise WorldUpdatePending("world remote moved during publication; retried next pass")
                raise WorldContentConflict("world remote refused publication of the same revision")
        return head

    @contextmanager
    def _integrating_remote(self, attempt: Attempt) -> Iterator[None]:
        try:
            with self.state.attempts.attempting(attempt):
                yield
        except _CURSOR_ERRORS as error:
            if not unreachable(error):
                raise
            # The inner attempt already owns this backoff. The outer attempt
            # must not set a second deadline for the same failure.
            raise Held(f"{attempt.owner} will retry after backoff") from error

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        try:
            result = self._git(self.world.root, "merge-base", "--is-ancestor",
                               ancestor, descendant, check=False)
        except _CURSOR_ERRORS as error:
            raise WorldUpdatePending(f"world ancestry check failed: {error}") from error
        if result.returncode not in {0, 1}:
            raise WorldUpdatePending(f"world ancestry check failed: {result.stderr.strip()}")
        return result.returncode == 0

    def _rebase_trailer(self, integration: Path, event_id: str, head: str) -> None:
        """Keep the closing commit's base truthful once it sits on a new one."""
        message = self._git(integration, "log", "-1", "--format=%B").stdout
        if GitWorld(integration, execution_broker=self.broker).trailers("HEAD").get(TURN_TRAILER) != event_id:
            return
        body, _, trailers = message.rstrip("\n").rpartition("\n\n")
        rebased = body + "\n\n" + re.sub(rf"(?m)^{BASE_TRAILER}: .*$", f"{BASE_TRAILER}: {head}", trailers)
        self._git(integration, *steward_commit_argv(
            "commit", "--amend", "--allow-empty", "--quiet", "-F", "-"), input_text=rebased)

    def _apply_revision(self, head: str, sha: str) -> None:
        collisions = self._blocking_paths(head, sha)
        # An unborn HEAD would let merge initialize the branch. Apply only
        # while the pinned base is still current under the world lease.
        if read_world_cursor(self.world) != head:
            raise WorldUpdatePending("world moved before application; retried next pass")
        if collisions:
            raise WorldPathsUncommitted(
                "world has uncommitted work on paths this revision applies or unmerged index entries; "
                f"application retained: {', '.join(sorted(collisions)[:5])}"
            )
        try:
            self._git(self.world.root, "-c", "core.fsync=all", "merge", "--ff-only", sha)
        except _CURSOR_ERRORS as error:
            # A later cursor read can succeed even if Git lost the checkout.
            raise WorldUpdatePending(f"world application failed: {error}") from error

    def _blocking_paths(self, head: str, sha: str) -> set[str]:
        """Unmerged entries and dirty paths the update would replace."""
        try:
            dirty, unmerged = self._dirty_paths()
            if unmerged:
                return unmerged
            if not dirty:
                return set()
            raw = self._git(
                self.world.root, "diff", "--no-renames", "--name-only", "-z", head, sha
            ).stdout
        except _CURSOR_ERRORS as error:
            raise WorldUpdatePending(f"world path check failed: {error}") from error
        writes = set(raw.split("\0")) - {""}
        def parents(path: str):
            while "/" in path:
                path = path.rsplit("/", 1)[0]
                yield path

        collisions = dirty & writes
        for path in writes:
            collisions.update(dirty.intersection(parents(path)))
        collisions.update(path for path in dirty if not writes.isdisjoint(parents(path)))
        return collisions

    def _dirty_paths(self) -> tuple[set[str], set[str]]:
        """Name every path the working tree has diverged on, tracked or not.

        Only a path that is *both* dirty and applied can be lost, so the
        working tree is not required to be clean as a whole. It used to be,
        and that read the world's own delivery artifacts — written into the
        world root by configuration, and committed by nothing but an
        application — as a reason to refuse every application forever.
        """
        raw = self._git(self.world.root, "status", "--porcelain", "--untracked-files=all", "-z").stdout
        fields = [field for field in raw.split("\0") if field]
        paths: set[str] = set()
        unmerged: set[str] = set()
        index = 0
        while index < len(fields):
            entry = fields[index]
            status, path = entry[:2], entry[3:]
            paths.add(path)
            if "U" in status or status in {"AA", "DD"}:
                unmerged.add(path)
            # A rename or copy carries its source in the following field.
            if "R" in status or "C" in status:
                index += 1
                if index < len(fields):
                    paths.add(fields[index])
            index += 1
        return paths, unmerged

    def _remove_worktree(self, path: Path) -> None:
        if not self.broker.path_exists(path):
            return
        if self.broker.path_exists(path / EVIDENCE_PENDING):
            raise WorldUpdatePending("native evidence preservation is pending; checkout retained")
        self._git(self.world.root, "worktree", "remove", "--force", str(path), check=False)
        self.broker.run([self.broker.python_executable, "-I", "-c",
            "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)", str(path)],
            cwd=self.world.root, timeout=30)

    def _git(
        self, cwd: Path, *args: str, check: bool = True, input_text: str | None = None,
        timeout: float = 60,
    ) -> subprocess.CompletedProcess[str]:
        result = run_agent_git(
            self.broker, *args, cwd=cwd, timeout=timeout, extra_env=ISOLATED_GIT_ENV,
            input_text=input_text,
        )
        if check and result.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} failed in {cwd}: {result.stderr.strip()}"
            )
        return result


__all__ = ["WorldTurnWorktree", "WorldTurnCheckpoint"]
