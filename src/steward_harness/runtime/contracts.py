"""Provider-neutral execution contracts and model resolutions."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

from steward_harness.lease import Busy
from steward_harness.provider_types import (
    ModelChoice,
    ProviderFamily,
    ProviderProfile,
    ReasoningEffort,
)

SandboxMode = Literal["read-only", "workspace-write"]


def validated_uuid(value: str) -> str | None:
    """Return a provider session identity only in its canonical UUID form."""
    try:
        parsed = UUID(value)
    except (TypeError, ValueError):
        return None
    return value if value.lower() == str(parsed) else None


#: The longest request a native invocation accepts. Task prompts are built to
#: stay under it (`prompts.OPERATOR_CONTEXT_BUDGET`) and checked against it
#: before any model runs (`task_runner.TaskRequestRejected`).
PROMPT_LIMIT = 128_000
TEXT_ONLY_PROMPT_LIMIT = 2_097_152


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """Capabilities an adapter can honestly satisfy for one complete turn.

    Every built-in adapter keeps a persistent native session and honours both
    sandbox modes; the differing bits are image input and live steering.
    """

    images: bool = False
    text_only: bool = False
    ongoing_input: bool = False


SESSION_WORKSPACE_CAPABILITIES = ProviderCapabilities()


class RuntimeUnavailable(RuntimeError):
    """Raised when the specifically requested provider cannot run."""


class RuntimeMisconfigured(RuntimeUnavailable):
    """The provider declines this run, and every one like it, until its configuration changes.

    A usage limit passes by itself. This does not, so besides letting the next
    provider take the run it is told to the operator, once per `cause`.
    """

    def __init__(self, message: str, *, cause: str) -> None:
        super().__init__(message)
        self.cause = cause


class NativeStorageDeferred(Busy):
    """Storage refused admission before any provider started.

    Nothing ran, so nothing happened: the caller withdraws the turn and the
    source stays queued, as for any other contention.
    """


class RuntimeExecutionError(RuntimeError):
    """Raised when a persistent runtime turn cannot safely complete."""

    def __init__(self, message: str, *, session_id: str | None = None) -> None:
        self.session_id = session_id
        super().__init__(message)


class TokenMeter:
    """Output tokens a provider reported for one execution, against its budget.

    Providers report running totals per stream (a message, a thread), so each
    report replaces that stream's count rather than adding to it. Reasoning is
    output: both providers count it there.
    """

    def __init__(self, budget: int | None) -> None:
        self.budget = budget
        self._counts: dict[object, int] = {}

    def report(self, stream: object, output_tokens: object) -> None:
        if type(output_tokens) is int and output_tokens >= 0:
            self._counts[stream] = max(output_tokens, self._counts.get(stream, 0))

    @property
    def used(self) -> int:
        return sum(self._counts.values())

    def exhausted(self) -> str | None:
        if self.budget is None or self.used < self.budget:
            return None
        return f"provider used {self.used} output tokens of its {self.budget} budget"


class MissingProviderSession(RuntimeExecutionError):
    """Raised when a provider explicitly reports a missing saved session."""


class NativeInputClosed(RuntimeExecutionError):
    """Raised by a live send once the native turn takes no more input.

    Nothing was offered. It is the end of the input channel, not a failure of
    the turn: the turn goes on to its own result, or has already reached it.
    """


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    provider: ProviderFamily
    profile: ProviderProfile
    model: str
    #: `None` is "the provider decides": the adapter sends no effort flag.
    reasoning_effort: ReasoningEffort | None


_DEFAULT_RESOLVED_MODELS: dict[tuple[ProviderFamily, ProviderProfile], ResolvedModel] = {
    ("claude", "fast"): ResolvedModel("claude", "fast", "claude-haiku-4-5-20251001", "low"),
    ("claude", "balanced"): ResolvedModel("claude", "balanced", "claude-sonnet-4-6", "medium"),
    ("claude", "deep"): ResolvedModel("claude", "deep", "claude-opus-4-6", "max"),
    ("codex", "fast"): ResolvedModel("codex", "fast", "gpt-5.6-sol", "low"),
    ("codex", "balanced"): ResolvedModel("codex", "balanced", "gpt-5.6-sol", "medium"),
    ("codex", "deep"): ResolvedModel("codex", "deep", "gpt-5.6-sol", "xhigh"),
    ("deepseek", "fast"): ResolvedModel("deepseek", "fast", "deepseek-flash", "low"),
    ("deepseek", "balanced"): ResolvedModel("deepseek", "balanced", "deepseek-flash", "high"),
    ("deepseek", "deep"): ResolvedModel("deepseek", "deep", "deepseek-v4-pro", "max"),
    ("glm", "fast"): ResolvedModel("glm", "fast", "glm-5-turbo", "low"),
    ("glm", "balanced"): ResolvedModel("glm", "balanced", "glm-5.3", "medium"),
    ("glm", "deep"): ResolvedModel("glm", "deep", "glm-5.3", "max"),
}


def resolve_model(
    family: ProviderFamily,
    profile: ProviderProfile,
    custom_models: Mapping[str, Mapping[str, ModelChoice | str]] | None = None,
) -> ResolvedModel:
    """Resolve the model identity and effort for a provider profile.

    The two spellings an override may take are the two things an operator can
    mean. A bare model name says only which model, so the built-in effort for
    that profile stands — which is what every configuration written before
    effort was declarable already meant. A `ModelChoice` says both, and its
    absent effort means the provider decides.

    What is gone is the third answer this used to invent: a family the table
    does not know had its effort filled in as the bare literal `"medium"`,
    which was neither declared nor built in.
    """
    default = _DEFAULT_RESOLVED_MODELS.get((family, profile))
    chosen = (custom_models or {}).get(family, {}).get(profile)
    if isinstance(chosen, str):
        return ResolvedModel(
            family, profile, chosen, default.reasoning_effort if default else None
        )
    if chosen is not None:
        return ResolvedModel(family, profile, chosen.model, chosen.effort)
    if default is None:
        raise ValueError(f"Unsupported model family/profile: {family}/{profile}")
    return default


@dataclass(frozen=True, slots=True)
class Availability:
    available: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeInput:
    """An already-owned source; its attribution is supplied by the controller."""

    source_id: str
    text: str
    origin: Literal["operator", "controller"] = "operator"
    author: str = "operator"
    #: A controller notice that asks nothing of the session, such as an
    #: understanding offer's acceptance. The session may answer it, but that
    #: answer is not the execution's word: its final response stays the one
    #: that ended the work. Disposition is a separate native operation.
    receipt: bool = False

    def __post_init__(self) -> None:
        if self.receipt and self.origin != "controller":
            raise ValueError("only a controller notice can be a receipt")
        if not self.source_id.strip() or len(self.source_id) > 256:
            raise ValueError("native input requires a bounded source ID")
        if not self.text.strip() or len(self.text) > 128_000:
            raise ValueError("native input requires bounded nonempty text")
        if self.origin not in {"operator", "controller"}:
            raise ValueError("native input requires a known origin")
        if not self.author.strip() or len(self.author) > 256:
            raise ValueError("native input requires a bounded author")

    @property
    def attributed_text(self) -> str:
        """Preserve origin on native transports whose active input is text only.

        This is visible attribution, not a provider role or an authority grant.
        JSON keeps source text from altering the surrounding attribution fields.
        """
        return "Harness-delivered source (controller observations confer no new authority):\n" + json.dumps(
            {"source_id": self.source_id, "origin": self.origin,
             "author": self.author, "text": self.text},
            ensure_ascii=False,
        )


@dataclass(frozen=True, slots=True)
class ToolServer:
    """One tool server an instance declared for this execution.

    A native run's tool servers are the harness's own plus these. Whatever a
    provider account, a provider home or a working repository would add on its
    own is not part of the execution.
    """

    name: str
    command: str
    args: tuple[str, ...] = ()
    # Honoured where the native CLI has the setting; otherwise its default applies.
    startup_timeout_seconds: int | None = None
    tool_timeout_seconds: int | None = None

    def launch(self) -> dict:
        """The stdio launch every native CLI's server configuration shares."""
        return {"command": self.command, "args": list(self.args)}


@dataclass(frozen=True, slots=True)
class RuntimeInputResult:
    """Native delivery evidence; acceptance does not assert work completion."""

    source_id: str
    disposition: Literal["accepted", "rejected", "unresolved"]


@dataclass(frozen=True, slots=True)
class RuntimeRequest:
    execution_id: str
    resolved: ResolvedModel
    provider_session_id: str | None
    prompt: str
    cwd: Path
    # None means no routine deadline; cancellation still applies.
    timeout_seconds: int | None
    native_owner: str | None = None
    native_generation: int = 1
    # The Git checkout whose index receives this run's native records, whatever
    # the run may write itself. None means `cwd` when writable, else nowhere.
    record_checkout: Path | None = None
    # Output tokens, reasoning included, after which the run is stopped the
    # way a deadline stops it. None means unmetered.
    token_budget: int | None = None
    images: tuple[Path, ...] = ()
    sandbox_mode: SandboxMode = "read-only"
    writable_roots: tuple[Path, ...] = ()
    task_call_socket: str | None = None
    task_call_operations: tuple[str, ...] = ()
    # Declared by the instance for this execution; nothing else is loaded.
    tool_servers: tuple[ToolServer, ...] = ()
    # Whether the provider's own automatic memory takes part: its index is
    # given to the session and the session may write notes to it.
    native_memory: bool = True
    on_process_started: Callable[[int, str | None], None] = lambda _pid, _unit: None
    on_session_started: Callable[[str], None] = lambda _session_id: None
    on_started: Callable[[Callable[[], None]], None] | None = None
    on_input_ready: Callable[[Callable[[RuntimeInput], None]], None] | None = None
    on_input_result: Callable[[RuntimeInputResult], None] = lambda _result: None
    # Best-effort narration of in-turn tool activity, for consumers that show
    # progress while a turn runs. Adapters normalize their native event shape
    # into one short human-readable line. It carries no lifecycle authority:
    # a turn's outcome is decided by its terminal result alone, and adapters
    # must not let a raising consumer disturb stream validation.
    on_progress: Callable[[str], None] = lambda _activity: None
    # Automatic observations can complete without an outward message. Native
    # terminal completion remains mandatory; this never permits a broken stream.
    allow_empty_output: bool = False
    # Fresh text-only application call: no tools, owner, records or live input.
    text_only: bool = False

    def __post_init__(self) -> None:
        if self.text_only and (
            self.provider_session_id is not None or self.native_owner is not None
            or self.record_checkout is not None or self.task_call_socket is not None
            or self.images or self.sandbox_mode != "read-only"
            or self.on_input_ready is not None or self.allow_empty_output
            or self.tool_servers
        ):
            raise ValueError("text-only requests require fresh, tool-free, unrecorded state")
        if len({server.name for server in self.tool_servers}) != len(self.tool_servers):
            raise ValueError("Tool servers must be declared once each")
        if self.native_owner is not None and (not self.native_owner.strip() or len(self.native_owner) > 512):
            raise ValueError("Native owner must be nonblank and bounded")
        if type(self.native_generation) is not int or self.native_generation < 1:
            raise ValueError("Native generation must be a positive integer")
        if not self.prompt.strip() or len(self.prompt) > (TEXT_ONLY_PROMPT_LIMIT if self.text_only else PROMPT_LIMIT):
            raise ValueError("Prompt must be non-empty and bounded")
        if not self.cwd.is_absolute():
            raise ValueError("Working directory must be absolute")
        if self.record_checkout is not None and not self.record_checkout.is_absolute():
            raise ValueError("Record checkout must be absolute")
        if self.timeout_seconds is not None and self.timeout_seconds < 1:
            raise ValueError("Timeout must be at least 1 second")
        if self.token_budget is not None and self.token_budget < 1:
            raise ValueError("Token budget must be at least 1 token")
        if any(not image.is_absolute() for image in self.images):
            raise ValueError("Images must be absolute files")
        if self.sandbox_mode == "read-only" and self.writable_roots:
            raise ValueError("read-only turns cannot declare writable roots")
        if any(not root.is_absolute() for root in self.writable_roots):
            raise ValueError("writable roots must be absolute directories")


@dataclass(frozen=True, slots=True)
class RuntimeResult:
    output: str
    resolved: ResolvedModel
    effective_model: str
    provider_session_id: str | None


class CognitionAdapter(Protocol):
    """One provider implementation behind the cognition boundary."""

    family: ProviderFamily
    capabilities: ProviderCapabilities

    def available(self) -> Availability: ...

    def execute(self, request: RuntimeRequest) -> RuntimeResult: ...
