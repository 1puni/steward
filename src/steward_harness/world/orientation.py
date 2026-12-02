"""Point cognition at its own filesystem instead of copying world knowledge."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path


def _situation_charter(workspace: Path | None, transport: str | None) -> str:
    """Name the file that describes this session's setting, when the workspace has one.

    The convention is the filename: `<TRANSPORT>-CHARTER.md` at the workspace
    root, beside the charter every session shares. A workspace adds a setting
    by adding a file; no setting is listed here.
    """
    if workspace is None or not transport:
        return ""
    name = f"{transport.upper()}-CHARTER.md"
    if not (workspace / name).is_file():
        return ""
    return f"{name} there describes where this session is: read it with the charter. "


def _workspace_header(now: datetime | None, workspace: Path | None, transport: str | None) -> str:
    current = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        f"Steward workspace ({current})\n"
        "Read AGENTS.md and README.md in your current workspace, then its charter "
        "(CHARTER.md, or rules.md) and docs/README.md as needed. "
        + _situation_charter(workspace, transport)
    )


def world_orientation(
    now: datetime | None = None, *, workspace: Path | None = None, transport: str | None = None,
) -> str:
    """World files are read from the executing session's retained worktree.

    ``workspace`` is the accepted world that worktree is checked out from; it is
    consulted only for the existence of the transport's situation charter.
    """
    return (
        _workspace_header(now, workspace, transport)
        + "Read project knowledge from its owning files. Earlier exchanges are the "
        "messages of this world's turn commits: use git log and git show for history."
    )


def repository_orientation(
    now: datetime | None = None, *, workspace: Path | None = None, transport: str | None = None,
) -> str:
    """A worldless steward orients in the checkout of the repository it serves.

    There is no world to hold episodes, so the repository's own documentation
    is the durable surface. The workspace is read-only here: changes reach the
    repository through gated tasks, not through the conversation turn.
    """
    return (
        _workspace_header(now, workspace, transport)
        + "Read project knowledge from its owning files. "
        "The checkout's HEAD may lag published work. Before reporting current "
        "status or choosing work, compare HEAD with the configured repository's "
        "observed remote branch and read the published charter and owner documents "
        "with git show when they differ. A local branch or tracking ref alone "
        "does not prove current deployment; use controller task/target evidence "
        "and the actual served behavior. Use git log and git show for history. "
        "This workspace is read-only; "
        "changes reach the repository through gated tasks."
    )
