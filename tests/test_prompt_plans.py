"""Current conversation interface, observations, and task boundary coverage."""

import pytest

from steward_harness.prompts import READABLE_REFERENCES, build_task_prompt, build_turn_prompt


def test_turn_contains_current_interface_and_observations() -> None:
    turn = build_turn_prompt("  review this  ", "ORIENTATION-SENTINEL", "EVENT-SENTINEL", transport="telegram")
    assert "[[" not in turn
    assert "An empty final reply sends nothing" in turn
    assert "TASK_PROPOSAL:" not in turn
    assert "TASK_ACTION:" not in turn
    assert "EVENT-SENTINEL" in turn
    assert "ORIENTATION-SENTINEL" in turn
    assert turn.endswith("## Request\nreview this")


def test_turn_names_only_enabled_scoped_telegram_actions() -> None:
    turn = build_turn_prompt("pin that", transport="telegram", telegram_actions=("set_photo",))
    assert "pin_message" not in turn
    turn = build_turn_prompt("pin that", transport="telegram", telegram_actions=("pin_message",))
    assert 'operation="telegram", action="pin_message"' in turn
    desk = build_turn_prompt("review this", transport="desk", telegram_actions=("pin_message",),
                             delivery_roots=("/srv/delivery",))
    assert "pin_message" not in desk and "send_image" not in desk
    assert "TASK_PROPOSAL:" not in desk and "TASK_ACTION:" not in desk


def test_turn_names_authorized_delivery_roots() -> None:
    turn = build_turn_prompt("send image", transport="telegram", delivery_roots=("/var/lib/steward/world/artifacts/delivery",))
    assert "/var/lib/steward/world/artifacts/delivery" in turn
    assert 'action="send_image"' in turn and "never parsed" in turn
    assert "/tmp" not in turn
    # A worldless turn cannot make a file, so it is told nothing about making one.
    assert "working directory" not in turn
    world = build_turn_prompt("send image", transport="telegram", world_checkout=True,
                              delivery_roots=("/var/lib/steward/world/artifacts/delivery",))
    # A made file is written where the send reads it, never only in the turn's own checkout.
    assert "write it at that absolute path itself, not under your working directory" in world
    assert "holds the turn's acceptance" in world
    for transport in ("desk", "rhythm"):
        other = build_turn_prompt("send image", transport=transport, world_checkout=True,
                                  delivery_roots=("/var/lib/steward/world/artifacts/delivery",))
        assert "working directory" not in other and "send_image" not in other
    assert "working directory" not in build_turn_prompt("send image", transport="telegram", world_checkout=True)


def test_task_prompt_carries_turn_id() -> None:
    task = build_task_prompt(
        title="t",
        procedure_scope="",
        repository="r",
        event_id="task_1",
        brief="Do the thing.",
    )
    assert "Turn id: task_1" in task


def test_task_prompt_has_boundary_rules() -> None:
    prompt = build_task_prompt(
        title="Fix bug",
        procedure_scope="",
        repository="app",
        brief="Do the thing.",
    )
    assert "Task: Fix bug" in prompt
    assert "Repository: app" in prompt
    assert "Do not push or deploy" in prompt
    assert "canonical owner of its project-local knowledge" in prompt
    assert "update the appropriate repository documentation" in prompt
    assert "Do not copy repository knowledge into the parent" in prompt


def test_task_prompt_leaves_no_hole_without_a_procedure() -> None:
    """An ordinary task adds no scope section."""
    prompt = build_task_prompt(
        title="Fix bug", procedure_scope="", repository="app",
        brief="Do the thing.",
    )
    assert "## Task\nTask: Fix bug\n\nRepository: app\n\n## Brief\nDo the thing." in prompt
    assert "\n\n\n" not in prompt


def test_task_prompt_places_procedure_scope_between_title_and_repository() -> None:
    prompt = build_task_prompt(
        title="light-review: abc123", procedure_scope="\n\nSCOPE-SENTINEL\n",
        repository="app", brief="Do the thing.",
    )
    assert "## Task\nTask: light-review: abc123\n\nSCOPE-SENTINEL\n\nRepository: app" in prompt


def test_a_rhythm_is_told_who_its_owner_is_or_that_it_has_none() -> None:
    owned = build_turn_prompt("consolidate", transport="rhythm", notify_owner="telegram:3")
    assert "This run's owner is the\nconversation telegram:3. To notify it" in owned
    assert owned.count('operation="notify"') == 1 and "inspect that owner's tasks" in owned
    alone = build_turn_prompt("consolidate", transport="rhythm")
    assert "recorded only. This run has no configured\nowner" in alone
    # A call that can only be refused, and tasks it has no owner to read, are not described.
    assert 'operation="notify"' not in alone and "operation=list" not in alone
    for transport in ("telegram", "desk"):
        assert "telegram:3" not in build_turn_prompt("hi", transport=transport, notify_owner="telegram:3")


def test_every_world_turn_is_told_once_that_the_harness_commits_its_edits() -> None:
    for transport in ("telegram", "desk", "rhythm"):
        world = build_turn_prompt("consolidate", transport=transport, world_checkout=True,
                                  delivery_roots=("/srv/delivery",))
        # The run does not make the turn's commit: it leaves its edits for the harness.
        assert world.count("the harness commits the edits you\nleave uncommitted, "
                           "together with this reply, as one commit") == 1
        assert world.count("The world is Git.") == 1 and "TASK_PROPOSAL:" not in world
        # Rewriting files in place is a rhythm's work, not a conversation's.
        assert ("So each file should say only what is true now" in world) is (transport == "rhythm")
        # A worldless turn writes nothing, so nothing of its is committed.
        worldless = build_turn_prompt("hi", transport=transport)
        assert "The world is Git." not in worldless and "say only what is true now" not in worldless


@pytest.mark.parametrize("transport", ["telegram", "desk", "rhythm"])
@pytest.mark.parametrize("orientation", [None, "Worldless read-only workspace"])
def test_reference_guidance_sits_between_the_interface_and_the_request(transport, orientation):
    """Who receives it, and that its operation answers, is tests/test_references.py."""
    prompt = build_turn_prompt(
        "Inspect turn_missing; do not invent its destination.",
        orientation=orientation, event_id="turn_current", transport=transport,
        notify_owner="telegram:3", operations=("cite",),
    )
    assert prompt.count(READABLE_REFERENCES) == 1 and "## References for people" not in prompt
    assert prompt.index("Turn id: turn_current") < prompt.index(READABLE_REFERENCES)
    # The harness does not put its own CLI on an execution's PATH.
    assert "steward cite" not in prompt and "when available" not in prompt
    assert prompt.endswith("## Request\nInspect turn_missing; do not invent its destination.")


@pytest.mark.parametrize("read_only", [False, True])
def test_task_prompt_keeps_its_boundary_beside_reference_guidance(read_only):
    prompt = build_task_prompt(
        title="Investigate history", brief="Inspect abc1234.", repository="app",
        procedure_scope="", event_id="turn_task", read_only=read_only, operations=("cite",),
    )
    assert prompt.count(READABLE_REFERENCES) == 1 and "steward cite" not in prompt
    assert "Turn id: turn_task" in prompt
    assert "Inspect abc1234." in prompt
    if read_only:
        assert "Do not stage or commit" in prompt
    else:
        assert "Do not push or deploy" in prompt


def test_only_the_orientation_line_points_at_the_workspace_entry_files() -> None:
    """One owner for "read AGENTS.md and README.md": no other harness text repeats it."""
    import steward_harness
    from steward_harness.world import orientation
    package = __import__("pathlib").Path(steward_harness.__file__).parent
    builders = ("prompts.py", "task_calls.py", "conversations.py", "task_runner.py", "procedures.py",
                "runtime/task_call_mcp.py", "world/orientation.py",
                *(skill.relative_to(package).as_posix() for skill in package.glob("skills/*/SKILL.md")))
    assert [name for name in builders if "AGENTS.md" in (package / name).read_text()] == ["world/orientation.py"]
    for orient in (orientation.world_orientation, orientation.repository_orientation):
        assert orient().count("AGENTS.md") == 1
    # A repository task loads its repository's own instruction file natively.
    task = build_task_prompt(title="t", procedure_scope="", repository="r", brief="Do the thing.")
    assert "AGENTS.md" not in task and "README.md" not in task
