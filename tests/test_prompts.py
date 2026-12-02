"""Prompt builders: conflict resolution operator-note threading."""

from __future__ import annotations

from steward_harness import prompts
from steward_harness.prompts import build_conflict_prompt


def test_conflict_prompt_omits_note_block_by_default() -> None:
    prompt = build_conflict_prompt(("a.py",), "origin/main", "steward", 1, max_stops=20)
    assert "Operator context" not in prompt


def test_conflict_prompt_includes_operator_note() -> None:
    prompt = build_conflict_prompt(
        ("a.py",), "origin/main", "steward", 1, max_stops=20,
        note="watch out, the auth module was refactored upstream",
    )
    assert "Operator context for this reconcile:" in prompt
    assert "watch out, the auth module was refactored upstream" in prompt


def test_task_prompt_inspects_retained_work_with_current_operator_context() -> None:
    prompt = prompts.build_task_prompt(
        repository="app",
        title="Repair traversal",
        procedure_scope="",
        event_id="task_task_123",
        operator_context=("answer: Use production-eu.",),
        brief="Do the thing.",
    )

    assert "inspect this retained branch" in prompt.lower()
    assert "existing provider-session context" in prompt
    assert "preserve completed work" in prompt
    assert "finish only what remains of the accepted task" in prompt
    assert "app" in prompt
    assert "Repair traversal" in prompt
    assert "## Incoming task context" in prompt
    assert "answer: Use production-eu." in prompt
    assert "## Brief\nDo the thing." in prompt
    assert "findings are the messages of this branch's commits" in prompt


def test_task_prompt_allows_native_local_work_but_not_publication() -> None:
    prompt = prompts.build_task_prompt(
        title="Change behavior", procedure_scope="", repository="app",
        brief="Do the thing.",
    )
    assert "Do not push or deploy" in prompt
    assert "native tools, search, and local commits" in prompt
    assert "Keep the assigned branch" in prompt
    assert "native commit skill" in prompt
    assert "Do not stage or commit" not in prompt


def test_task_execution_finishes_natively_with_explicit_wait_escape() -> None:
    prompt = prompts.build_task_prompt(
        title="Change behavior", repository="app", procedure_scope="",
        brief="Do the thing.",
    )
    assert "no close call" in prompt
    assert 'disposition="ask"' in prompt
    assert 'disposition="continue"' in prompt
    assert 'Your final response is retained as findings' in prompt
    assert 'DISPOSITION:' not in prompt and 'QUESTION:' not in prompt
    assert "publication and deployment" in prompt


def test_requirement_audit_is_asked_for_the_verdict_its_gate_reads() -> None:
    scope = prompts.build_procedure_scope(
        candidate="abc123", base="def456", read_only=True, full_tree=True, verdict=True)
    assert "Review the complete candidate tree at abc123" in scope
    assert 'operation="verdict"' in scope
    assert "never read as a verdict" in scope
    assert "never infer pass from missing evidence" in scope


def test_recurring_run_is_not_asked_to_compress_its_scope_into_a_gate_token() -> None:
    """A rhythm's verdict is written and never read; asking for one distorts it."""
    scope = prompts.build_procedure_scope(
        candidate="abc123", base="def456", read_only=True, full_tree=False, verdict=False)
    assert "VERDICT" not in scope
    # A recurring procedure keeps the scope its accepted instructions own.
    assert scope == ""


def test_workspace_write_procedure_adds_no_scope_block() -> None:
    assert prompts.build_procedure_scope(
        candidate="abc", base="def", read_only=False, full_tree=True, verdict=True) == ""


def test_task_context_keeps_the_newest_inputs_and_names_what_it_leaves_to_git() -> None:
    inputs = tuple(f"note {i}: " + "x" * 1000 for i in range(60))
    block = prompts._operator_context_block(inputs, budget=5000)
    kept = block.count("\n- note")
    assert 3 <= kept <= 5
    assert "note 59:" in block and "note 0:" not in block
    assert block.startswith(f"## Incoming task context\n{60 - kept} earlier input(s) are not repeated here")
    short = prompts._operator_context_block(inputs[:2], budget=5000)
    assert short.count("\n- note") == 2 and short.startswith("## Incoming task context\n- note 0")
    assert "earlier input" not in short
    # The newest input is always carried, even past the budget on its own.
    assert "note 59:" in prompts._operator_context_block(inputs, budget=10)
    prompt = prompts.build_task_prompt(
        "Keep going", "The brief", procedure_scope="", repository="app",
        operator_context=tuple(f"answer {i}: " + "y" * 2000 for i in range(100)),
    )
    assert len(prompt) < 128_000
    assert "answer 99:" in prompt


def test_read_only_review_carries_no_slice_or_publication_text() -> None:
    """A review starts each slice from its candidate, and nothing of its own publishes."""
    review = prompts.build_task_prompt(
        title="security-review: abc123", repository="app", brief="Execute security-review.",
        procedure_scope=prompts.build_procedure_scope(
            candidate="abc123", base="def456", read_only=True, full_tree=True, verdict=True),
        read_only=True, operations=("query", "close", "verdict"),
    )
    for unusable in ("Earlier slices", "preserve completed work", 'disposition="continue"',
                     "checkpoint", "publication and deployment", "writer teardown",
                     "Durable repository knowledge", "## Finish this task execution",
                     "sent when it finishes", 'operation="cite"'):
        assert unusable not in review
    # What a review can use stays: its boundary, its verdict, a wait and the ownership query.
    assert "This is a read-only procedure." in review
    assert 'operation="verdict"' in review
    assert 'disposition="ask"' in review and "cannot establish a wait" in review
    assert 'operation="query"' in review
    writing = prompts.build_task_prompt(
        title="Change behavior", repository="app", procedure_scope="", brief="Do the thing.")
    assert "Earlier slices' findings" in writing and "## Finish this task execution" in writing
    assert 'disposition="continue"' in writing and "publication and deployment" in writing
    # An ordinary task's findings are sent; a rhythm's finished run is recorded.
    assert "sent when it finishes" in writing and "recorded when it" not in writing
    nightly = prompts.build_task_prompt(
        title="Consolidate", repository="app", procedure_scope="", brief="Do the thing.", recorded=True)
    assert "sent when it finishes" not in nightly and "recorded when it\nfinishes, not sent" in nightly
