"""Readable references for the people a run writes for, resolved by the controller.

A run names a task, a turn or a commit by an identifier only it and Git can
read. The titles and published destinations behind those identifiers live in
stores the controller owns: the accepted task store and the mirrored history of
each configured remote. A run asks for the readable form through its task tool
and writes it itself; nothing here rewrites what a run has written.
"""

from __future__ import annotations

import re
import subprocess
import time

from collections.abc import Callable

from steward_harness.citations import GitCitations, NoWebDestination, markdown_label
from steward_harness.git_transport import ControllerGitTransport, GitTransportError

TURN_REFERENCE = re.compile(r"turn_[0-9a-f]{32}")
COMMIT_REFERENCE = re.compile(r"[0-9a-f]{7,40}")


def published_web_url(remote: str) -> str:
    """Use the controller's trusted OpenSSH config, never alias-name heuristics.

    This is only for an operator-configured remote. GitCitations itself must
    not evaluate SSH config for remotes read from an agent-owned checkout.
    """
    separator = "/" if remote.startswith("ssh://") else ":"
    ssh = re.fullmatch(
        rf"git@([A-Za-z0-9][A-Za-z0-9.-]*){separator}([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
        remote.removeprefix("ssh://"),
    )
    if ssh is None or ssh[1] == "github.com":
        return remote
    result = subprocess.run(
        ["ssh", "-G", "-o", "CanonicalizeHostname=no", "-o", "PermitLocalCommand=no", f"git@{ssh[1]}"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
    )
    settings = dict(line.split(None, 1) for line in result.stdout.splitlines() if " " in line)
    if result.returncode or settings.get("hostname", "").lower() != "github.com":
        raise NoWebDestination("configured SSH alias has no verified GitHub web identity")
    return "https://github.com/" + ssh[2]


#: One lookup's whole budget for Git reads. The bridge's client waits 120 s
#: and a run waits on the answer, so a slow store is a refusal, not a stall.
CITE_SECONDS = 20.0


def published_history(transport: ControllerGitTransport, *,
                      deadline: float | None = None) -> GitCitations | None:
    """A reader pinned to the remote tip the controller last observed, if any.

    This reads the controller-owned store. It never inspects an agent's
    mutable checkout and never fetches just to label a reference. ``deadline``
    is a `time.monotonic()` instant that bounds every read the reader makes.
    """
    observed = (transport.observed_tip() if deadline is None
                else transport.observed_tip(timeout=max(0.1, deadline - time.monotonic())))
    if observed is None:
        return None
    return GitCitations(transport.git_dir, web_url=published_web_url(transport.remote_url),
                        revision=observed[0], deadline=deadline)


class References:
    """What a task id, turn id or commit hash is called, and where a person can open it."""

    def __init__(self, *, world: ControllerGitTransport | None = None,
                 repositories: dict[str, ControllerGitTransport] | None = None,
                 task_link: Callable[..., str | None] = lambda _task: None) -> None:
        self.world = world
        self.repositories = dict(repositories or {})
        # Where a person opens a task is the transport's knowledge, not Git's.
        self.task_link = task_link

    @property
    def resolves(self) -> bool:
        """Whether any reference can resolve at all.

        Tasks exist only in configured repositories, and turns and commits
        only in a published world or repository, so with neither there is
        nothing to ask for and the operation is not offered.
        """
        return bool(self.world or self.repositories)

    @staticmethod
    def names_turn(reference: str) -> bool:
        return bool(TURN_REFERENCE.fullmatch(reference))

    @staticmethod
    def names_evidence(reference: str) -> bool:
        """A turn id or a commit hash, which Git answers; anything else names a task."""
        return bool(TURN_REFERENCE.fullmatch(reference) or COMMIT_REFERENCE.fullmatch(reference))

    def task(self, task) -> dict:
        """The task's title, linked to its card or discussion when one exists.

        Without a destination the title is followed by the exact id, so the
        reference stays resolvable by whoever reads it.
        """
        link = self.task_link(task)
        title = markdown_label(task.title)
        return {"operation": "cite", "reference": str(task.task_id), "title": task.title, "url": link,
                "markdown": f"[{title}]({link})" if link else f"{title} (`{task.task_id}`)"}

    def evidence(self, reference: str, repository: str | None = None) -> dict:
        """A turn or commit in published history: its subject, original date and link.

        A turn belongs to the world. A commit is read in the named configured
        repository, or the world when none is named, and only when the
        observed remote tip contains it: local Git does not prove publication.
        """
        turn = bool(TURN_REFERENCE.fullmatch(reference))
        if not turn and not COMMIT_REFERENCE.fullmatch(reference):
            raise ValueError("cite takes a task id, a turn id or a commit hash")
        if turn or repository is None:
            transport, where = self.world, "the world"
        else:
            transport, where = self.repositories.get(repository), repository
        if transport is None:
            raise ValueError(
                "name the configured repository that owns this commit" if not turn and repository is None
                else f"{where} has no configured published history")
        try:
            reader = published_history(transport, deadline=time.monotonic() + CITE_SECONDS)
            if reader is None:
                raise ValueError(f"no published history of {where} has been observed")
            citation = reader.resolve(reference)
            if not turn:
                try:
                    reader._git("merge-base", "--is-ancestor", citation.commit, reader._revision)
                except ValueError:
                    raise ValueError(f"{reference} is not in the published history of {where}") from None
        except NoWebDestination:
            # What is true for the caller: there is nothing to link to.
            raise ValueError(f"{where} is not published on GitHub, so there is no link to give; "
                             "keep the exact id") from None
        except (OSError, subprocess.SubprocessError, GitTransportError) as error:
            raise ValueError(f"published history of {where} is unavailable: {type(error).__name__}") from None
        return {"operation": "cite", "reference": reference, "title": citation.title,
                "url": citation.url, "commit": citation.commit, "authored_at": citation.authored_at,
                "markdown": citation.markdown()}
