"""Declarative Pydantic V2 schemas for steward and repository configurations."""

from __future__ import annotations

import logging
import os
import re
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from steward_harness.git import validate_git_branch, validate_git_remote_url
from steward_harness.runtime.contracts import ToolServer
from steward_harness.provider_types import (
    ModelChoice,
    ModelEntry,
    ProviderFamily,
    ProviderProfile,
)

TelegramAgentAction = Literal["pin_message", "set_photo", "set_description"]

_DEFAULT_UNTRUSTED_ENVIRONMENT = (
    "COLORTERM",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "NO_PROXY",
    "PATH",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "TERM",
    "TZ",
)
_PRIVILEGED_ENVIRONMENT_NAMES = frozenset(
    {
        "DOCKER_AUTH_CONFIG",
        "DOCKER_CONFIG",
        "DOCKER_CONTEXT",
        "DOCKER_HOST",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "KUBECONFIG",
        "SSH_AGENT_PID",
        "SSH_AUTH_SOCK",
        "TELEGRAM_BOT_TOKEN",
    }
)
_PRIVILEGED_ENVIRONMENT_PREFIXES = ("AWS_", "AZURE_", "ARM_", "KUBE_")


def _absolute_path(path: str) -> Path:
    """Normalize configured topology without following a live terminal symlink."""
    return Path(os.path.abspath(path))


def _require_bounded_absolute(label: str, value: str) -> None:
    path = Path(value)
    if not path.is_absolute() or path == Path(path.anchor):
        raise ValueError(f"{label} must be a bounded absolute path")


def _require_https_base_url(label: str, value: str) -> None:
    # Provider credentials travel to this endpoint, so plain HTTP never applies.
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.netloc or len(value) > 512:
        raise ValueError(f"{label} must be a bounded https:// base URL")


class RepairMode(StrEnum):
    """The repair authority granted to a pipeline."""

    MONITOR_ONLY = "monitor_only"
    AUTONOMOUS = "autonomous"


class IdentityConfig(BaseModel):
    """Operational identity of the steward instance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    slug: str = Field(min_length=1, pattern=r"^[a-z0-9_-]+$")


class UntrustedExecutionConfig(BaseModel):
    """OS identity and inherited environment for model-controlled commands."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user: str | None = None
    group: str | None = None
    home: str | None = None
    tmpdir: str = "/tmp"
    inherited_environment: tuple[str, ...] = _DEFAULT_UNTRUSTED_ENVIRONMENT
    # Credentials the account can read that a read-only run must not: the
    # instance's provisioned Git/GitHub authentication beyond the account
    # home's conventional stores, which are always hidden.
    read_only_hidden: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validates_identity_boundary(self) -> "UntrustedExecutionConfig":
        if self.user is None and (self.group is not None or self.home is not None):
            raise ValueError("execution group/home requires an execution user")
        if self.user in {"root", "0"}:
            raise ValueError("untrusted execution user must not be root")
        for field_name, value in (("home", self.home), ("tmpdir", self.tmpdir)):
            if value is None:
                continue
            _require_bounded_absolute(f"execution {field_name}", value)
        for value in self.read_only_hidden:
            _require_bounded_absolute("execution read_only_hidden", value)
        if len(set(self.inherited_environment)) != len(self.inherited_environment):
            raise ValueError("execution inherited_environment must be unique")
        for name in self.inherited_environment:
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
                raise ValueError(f"invalid inherited environment name: {name!r}")
            if name in _PRIVILEGED_ENVIRONMENT_NAMES or name.startswith(
                _PRIVILEGED_ENVIRONMENT_PREFIXES
            ):
                raise ValueError(
                    f"privileged environment variable cannot be inherited: {name}"
                )
        return self


class CommandSpec(BaseModel):
    """One allowlisted command expressed without an arbitrary shell."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    argv: tuple[str, ...] = Field(min_length=1)
    timeout_seconds: int = Field(default=600, ge=1, le=7200)
    cwd: str = "."

    @model_validator(mode="after")
    def rejects_shell_launchers(self) -> "CommandSpec":
        if len(self.argv) >= 2:
            launcher = (
                self.argv[0]
                .replace("\\", "/")
                .rsplit("/", maxsplit=1)[-1]
                .lower()
                .removesuffix(".exe")
            )
            option = self.argv[1].lower()
            shell_launchers = {
                "sh",
                "bash",
                "zsh",
                "fish",
                "dash",
                "ksh",
                "cmd",
                "powershell",
            }
            shell_options = {"-c", "-lc", "/c", "-command"}
            if launcher in shell_launchers and option in shell_options:
                raise ValueError("shell launchers are not allowed in command argv")
        return self


class CommandProbeSpec(BaseModel):
    """A pipeline observed by running an allowlisted argument array."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["command"]
    command: CommandSpec


class FilesystemProbeSpec(BaseModel):
    """A freshness check over matching produced files."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["filesystem"]
    path: str
    pattern: str = "*"
    recursive: bool = False
    minimum_files: int = Field(default=1, ge=1)
    minimum_bytes: int = Field(default=1, ge=1)
    max_age_seconds: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validates_bounded_location(self) -> "FilesystemProbeSpec":
        location = Path(self.path)
        if not location.is_absolute():
            raise ValueError("filesystem probe path must be absolute")
        if not self.pattern or "/" in self.pattern or "\\" in self.pattern or ".." in self.pattern:
            raise ValueError("filesystem probe pattern must be one filename pattern")
        return self


ProbeSpec = Annotated[
    CommandProbeSpec | FilesystemProbeSpec,
    Field(discriminator="type"),
]


class PipelineConfig(BaseModel):
    """Health and repair policy for one data pipeline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repository: str
    observation_interval_seconds: int = Field(default=300, ge=1)
    repair_mode: RepairMode = RepairMode.AUTONOMOUS
    probe: ProbeSpec


class UpstreamConfig(BaseModel):
    """The accepted source branch a downstream repository can integrate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    remote_url: str
    branch: str = "main"

    @model_validator(mode="after")
    def validates_source(self) -> "UpstreamConfig":
        validate_git_remote_url(self.remote_url, allow_local=True)
        validate_git_branch(self.branch)
        return self


class RepositoryConfig(BaseModel):
    """Policy for one managed repository."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    # Explicitly null for a repository that is only ever local: conversations
    # may still write it, but tasks, targets and publication need a remote.
    remote_url: str | None
    conversation_only: bool = False
    default_branch: str = "main"
    # The workspace-write procedure that resolves a conversation merge conflict.
    reconcile: str | None = None
    # Optional pre-created directory whose `world.lock` the controller shares
    # with external writers. Set it only when another process already
    # serializes writes to this checkout.
    lock_dir: str | None = None
    # Where conversation turns keep their retained checkouts of this
    # repository. Defaults to `provider.workdir/sessions/<repository>`.
    session_workdir: str | None = None
    upstream: UpstreamConfig | None = None
    gates: tuple[CommandSpec, ...] = ()
    requires: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validates_path(self) -> "RepositoryConfig":
        _require_bounded_absolute("repository path", self.path)
        if self.remote_url is not None:
            validate_git_remote_url(self.remote_url, allow_local=True)
        for label in ("lock_dir", "session_workdir"):
            if (value := getattr(self, label)) is not None:
                _require_bounded_absolute(f"repository {label}", value)
        validate_git_branch(self.default_branch)
        if self.remote_url is None and (self.upstream or self.gates or self.requires):
            raise ValueError("upstream sources and publication checks require a repository remote")
        return self

    def lock_path(self, name: str, state_db: str | Path) -> Path:
        """The conversation lease file: the process takes it, the boundary protects it."""
        if self.lock_dir is not None:
            return Path(self.lock_dir) / "world.lock"
        state = Path(state_db)
        return state.parent / f".{state.name}.{name}.lock"


class ConversationConfig(BaseModel):
    """Which configured repository each operator conversation writes.

    Trusted configuration: a model call cannot choose another destination,
    and topic words do not switch it. `bindings` names conversations, such as
    `telegram:7` or `desk:company`, that write another repository instead.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    repository: str
    bindings: dict[str, str] = Field(default_factory=dict)


class TelegramAdapterCommandConfig(BaseModel):
    """One product-specific Telegram command executed without a shell.

    The harness owns parsing, authorization, topic scoping, and reporting. The
    adapter owns only the allowlisted executable (for example an app's APK
    builder). Any parsed argument is appended as one argv element.

    ``authority`` says whose identity runs it. ``agent`` goes through the
    execution broker like any model tool. ``controller`` is for acts only the
    operator may cause, such as minting a pairing link: a model turn can reach
    anything the agent identity can run, so these run as the controller
    instead, from an executable the agent cannot replace.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    description: str = Field(min_length=1, max_length=256)
    argument_mode: Literal[
        "none",
        "optional_token",
        "optional_remainder",
        "required_token",
        "required_remainder",
    ] = "none"
    command: CommandSpec
    allowed_topics: tuple[str, ...] = ()
    authority: Literal["agent", "controller"] = "agent"

    @model_validator(mode="after")
    def validates_controller_executable(self) -> "TelegramAdapterCommandConfig":
        if self.authority == "controller":
            _require_bounded_absolute("controller adapter executable", self.command.argv[0])
        return self


class TelegramConfig(BaseModel):
    """Configured fixed-chat Telegram bot interface."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    token_path: str = "/etc/steward/telegram-token"
    chat_id: int
    allowed_users: tuple[int, ...] = Field(min_length=1)
    # Admit whoever currently administers the chat, on top of `allowed_users`.
    # Group membership is the operator's existing, visible record of who speaks
    # for the project, so this stops admission drifting from it — the failure it
    # exists for is a new administrator being silently ignored, which reads as
    # the steward being broken rather than as a permission. `allowed_users`
    # stays required and stays break-glass: it is the list that still admits
    # when Telegram is unreachable or someone loses their admin rights.
    allow_group_administrators: bool = False
    topics: dict[str, int] = Field(default_factory=dict)
    # Opt-in deny-list over `topics`: a named topic is a one-way feed the
    # steward consumes but never acts on. Absence still means admitted, so an
    # undeclared topic stays a live session surface — the whole point of
    # e8a6d36, which removed the topic allowlist that silently swallowed
    # operator messages. Only a deliberately named topic goes inert.
    passive_topics: tuple[str, ...] = ()
    media_max_mb: int = Field(default=50, ge=1, le=2000)
    inbound_media_dir: str | None = None
    botapi_base: str | None = None
    # A BotFather-registered Mini App link; the HTTPS hosting stays external.
    task_app_url: str | None = None
    delivery_outbox_dir: str | None = None
    delivery_quarantine_dir: str | None = None
    delivery_roots: tuple[str, ...] = ()
    agent_actions: tuple[TelegramAgentAction, ...] = ()
    adapter_commands: dict[str, TelegramAdapterCommandConfig] = Field(default_factory=dict)

    @field_validator("agent_actions", mode="before")
    @classmethod
    def retires_pin_reply(cls, actions):
        # pin_reply pinned a reply that does not exist while the turn that
        # asks for it is running; no instance used it. Existing configs load.
        if isinstance(actions, (list, tuple)) and "pin_reply" in actions:
            logging.getLogger(__name__).warning(
                "Telegram agent_actions: pin_reply is retired and ignored; "
                "a conversation pins an existing message with pin_message")
            return tuple(action for action in actions if action != "pin_reply")
        return actions

    @model_validator(mode="after")
    def validates_adapter_commands(self) -> "TelegramConfig":
        _require_bounded_absolute("Telegram token_path", self.token_path)
        if self.task_app_url is not None and not re.fullmatch(
            r"https://t\.me/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)?", self.task_app_url
        ):
            raise ValueError("task_app_url must be https://t.me/bot or https://t.me/bot/app")
        if len(set(self.topics.values())) != len(self.topics):
            raise ValueError("Telegram topic IDs must be unique")
        unknown_passive = set(self.passive_topics) - set(self.topics)
        if unknown_passive:
            names = ", ".join(sorted(unknown_passive))
            raise ValueError(f"Telegram passive_topics has unknown topics: {names}")
        if self.inbound_media_dir is not None:
            _require_bounded_absolute(
                "Telegram inbound_media_dir", self.inbound_media_dir
            )
        if len(set(self.agent_actions)) != len(self.agent_actions):
            raise ValueError("Telegram agent_actions must be unique")
        builtins = {
            "cancel", "clear", "git", "model", "model_family", "pause",
            "resume", "retry", "rhythm", "status", "task", "tasks",
        }
        for name, adapter in self.adapter_commands.items():
            if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name) is None:
                raise ValueError(f"invalid Telegram adapter command name: {name!r}")
            if name in builtins:
                raise ValueError(f"Telegram adapter command shadows harness command: {name}")
            unknown_topics = set(adapter.allowed_topics) - set(self.topics)
            if unknown_topics:
                names = ", ".join(sorted(unknown_topics))
                raise ValueError(f"Telegram adapter command {name!r} has unknown topics: {names}")
        for field_name, configured_path in (
            ("delivery_outbox_dir", self.delivery_outbox_dir),
            ("delivery_quarantine_dir", self.delivery_quarantine_dir),
        ):
            if configured_path is not None:
                _require_bounded_absolute(f"Telegram {field_name}", configured_path)
        if self.delivery_outbox_dir is not None and self.delivery_quarantine_dir is None:
            raise ValueError(
                "Telegram delivery_outbox_dir requires delivery_quarantine_dir"
            )
        if self.delivery_outbox_dir is not None and not self.delivery_roots:
            raise ValueError("Telegram delivery_outbox_dir requires delivery_roots")
        if (
            self.delivery_outbox_dir is not None
            and self.delivery_outbox_dir == self.delivery_quarantine_dir
        ):
            raise ValueError("Telegram delivery outbox and quarantine must be distinct")
        for root in self.delivery_roots:
            path = Path(root)
            if not path.is_absolute() or path == Path(path.anchor):
                raise ValueError("Telegram delivery_roots must be bounded absolute paths")
        return self


class ProviderConfig(BaseModel):
    """Provider execution limits and model selection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_family: ProviderFamily = "codex"
    fallback_families: tuple[ProviderFamily, ...] = ("claude", "glm")
    default_profile: ProviderProfile = "balanced"
    workdir: str = "/var/lib/steward/work"
    state_db: str = "/var/lib/steward/state.db"
    timeout_seconds: int = Field(default=1200, ge=10, le=7200)

    claude_executable: str = "/usr/local/bin/claude"
    codex_executable: str = "/usr/bin/codex"
    deepseek_executable: str = "/usr/local/bin/dsh"
    glm_credential_path: str = "/etc/steward/zai-token"
    # Anthropic-compatible endpoint the Claude CLI families target. Routing
    # through a gateway is one base URL plus a credential file; omit the pair
    # to keep native-home login.
    glm_anthropic_base_url: str = "https://api.z.ai/api/anthropic"
    claude_anthropic_base_url: str | None = None
    claude_credential_path: str | None = None

    # A profile names a model, or a model and the effort to run it at. The
    # bare string keeps meaning exactly what it always did; see `ModelChoice`.
    models: dict[str, dict[str, ModelChoice | str]] = Field(default_factory=dict)
    # Explicit stewardship-owned native configuration, separate from personal
    # provider homes. Adapters interpret their own path; lifecycle stays neutral.
    native_homes: dict[str, str] = Field(default_factory=dict)
    # Shared native refresh authority, separate from isolated application state.
    native_credential_homes: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validates_provider_order(self) -> "ProviderConfig":
        order = (self.default_family, *self.fallback_families)
        if len(set(order)) != len(order):
            raise ValueError("provider order must contain unique families")
        for provider_id in (*order, *self.models, *self.native_homes, *self.native_credential_homes):
            if re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider_id) is None:
                raise ValueError(f"invalid provider ID: {provider_id!r}")
        for provider_id, path in {**self.native_homes, **self.native_credential_homes}.items():
            _require_bounded_absolute(f"provider native home {provider_id!r}", path)
        paths = [Path(path).resolve() for path in self.native_homes.values()]
        for i, path in enumerate(paths):
            if any(path == other or path in other.parents or other in path.parents for other in paths[:i]):
                raise ValueError("provider native homes must not overlap")
        for label, value in (
            ("provider workdir", self.workdir),
            ("provider state_db", self.state_db),
            ("provider glm_credential_path", self.glm_credential_path),
        ):
            _require_bounded_absolute(label, value)
        _require_https_base_url("provider glm_anthropic_base_url", self.glm_anthropic_base_url)
        if (self.claude_anthropic_base_url is None) != (self.claude_credential_path is None):
            raise ValueError(
                "provider claude_anthropic_base_url and claude_credential_path "
                "must be configured together"
            )
        if self.claude_anthropic_base_url is not None:
            _require_https_base_url(
                "provider claude_anthropic_base_url", self.claude_anthropic_base_url,
            )
        if self.claude_credential_path is not None:
            _require_bounded_absolute(
                "provider claude_credential_path", self.claude_credential_path,
            )
        profiles = {"fast", "balanced", "deep"}
        for family, configured in self.models.items():
            unknown_profiles = set(configured) - profiles
            if unknown_profiles:
                raise ValueError(
                    f"unsupported {family} model profiles: "
                    + ", ".join(sorted(unknown_profiles))
                )
        return self

    @property
    def family_order(self) -> tuple[ProviderFamily, ...]:
        """Ordered automatic provider policy, primary first."""
        return (self.default_family, *self.fallback_families)


class WorldConfig(BaseModel):
    """The former `world:` block, read only to normalize it into a repository.

    An installation's existing configuration keeps loading: `StewardConfig`
    turns it into `repositories.world` plus `conversations.repository: world`,
    with the same transport name, checkout, lock and retained session
    location, so unfinished turns recover over exactly the same Git objects.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: str = "/var/lib/steward/world"
    reconcile: str | None = None
    lock_dir: str | None = None
    remote_url: str | None = None
    branch: str = "main"


class IncidentPolicy(BaseModel):
    """Automated incident diagnosis and rate limits."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    confirm_after_failures: int = Field(default=2, ge=1)
    transient_retries: int = Field(default=1, ge=0)
    repair_attempts_per_24h: int = Field(default=3, ge=0)
    landed_changes_per_24h: int = Field(default=2, ge=0)
    recovery_cooldown_seconds: int = Field(default=1800, ge=0)
    # Pacing between failed repair attempts, so a broken pipeline cannot burn
    # its whole 24h budget in back-to-back probe ticks.
    repair_failure_cooldown_seconds: int = Field(default=900, ge=0)
    # Consecutive failed repairs (since the last landed one) before the harness
    # gives up, escalates to an operator task, and suspends auto-repair.
    escalate_after_failed_repairs: int = Field(default=2, ge=1)


class ControllerConfig(BaseModel):
    """Scheduler limits."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    poll_seconds: int = Field(default=5, ge=1, le=60)
    # One budget for everything the steward schedules for itself. It used to
    # be two pools of this size, one for tasks and one for repositories, so 8
    # keeps the capacity that split gave and drops the reservation.
    workers: int = Field(default=8, ge=1, le=32)
    health_bind: str | None = None  # host:port loopback healthz for self-deploy
    world_session_idle_seconds: int = Field(default=3600, ge=1)
    # The hourly retention pass keeps the bytes only the execution identity's
    # uv cache holds under this bound. Sized above one suite's dependency
    # closure, so ordinary traffic never evicts what the next suite would hit.
    uv_cache_limit_bytes: int = Field(default=3 * 2**30, ge=2**30)


class DeskConfig(BaseModel):
    """The filesystem desk transport: clients write `inbox_dir`, read replies from `events_file`.

    Its messages share the inbox drain with Telegram; the directory's
    permissions are the boundary of who may speak as the desk.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: ProviderFamily | None = None
    profile: ProviderProfile | None = None
    inbox_dir: str = "/var/lib/steward/desk-inbox"
    events_file: str = "/var/lib/steward/desk/events.jsonl"

    @model_validator(mode="after")
    def validates_paths(self) -> "DeskConfig":
        _require_bounded_absolute("desk inbox_dir", self.inbox_dir)
        _require_bounded_absolute("desk events_file", self.events_file)
        return self


class TaskIntakeConfig(BaseModel):
    """A private Git remote whose tasks/* refs are accepted controller decisions."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    remote_url: str | None = None

    @model_validator(mode="after")
    def validates_remote(self):
        if self.remote_url:
            validate_git_remote_url(self.remote_url, allow_local=True)
        return self


class ProcedureConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    instructions: str
    # The preference: this provider running this model at this effort. Unless
    # `fallback` is false, `provider.family_order` follows it, each fallback
    # running its own configured model for the profile.
    provider: str | None = None
    model: ModelChoice | None = None
    # Alternative to `provider` and `model`: an ordered list walked until an
    # entry can take the run. Each entry runs its own provider, model and
    # effort exactly. Absent, the single preference above applies unchanged.
    models: tuple[ModelEntry, ...] | None = None
    access: Literal["read-only", "workspace-write"] = "read-only"
    fallback: bool = True
    # A procedure is bounded by its work: output tokens, reasoning included.
    # Its own deadline then only has to catch a stalled provider, so it may
    # be longer than the conversational `provider.timeout_seconds`.
    token_budget: int | None = Field(default=None, ge=1000)
    timeout_seconds: int | None = Field(default=None, ge=10, le=7200)

    @model_validator(mode="after")
    def validates_preference(self) -> "ProcedureConfig":
        if self.models is None:
            if self.provider is None or self.model is None:
                raise ValueError("procedure requires provider and model, or a models list")
            return self
        if self.provider is not None or self.model is not None:
            raise ValueError("procedure models list conflicts with provider and model")
        if not self.models:
            raise ValueError("procedure models list must not be empty")
        providers = [entry.provider for entry in self.models]
        if len(set(providers)) != len(providers):
            raise ValueError("procedure models list must name each provider once")
        return self

    @property
    def lead_provider(self) -> str:
        """The provider its run leads with."""
        return self.models[0].provider if self.models else self.provider

    def _entries(self) -> tuple[ModelEntry, ...]:
        # `fallback: false` keeps only the first entry: a pin.
        return (self.models or ())[:None if self.fallback else 1]

    def provider_order(self, family_order: tuple[ProviderFamily, ...]) -> tuple[ProviderFamily, ...]:
        """Its provider first, then the configured order unless it is pinned.

        A models list is the whole order: `family_order` is not appended.
        """
        if self.models:
            return tuple(entry.provider for entry in self._entries())
        return (self.provider, *(family for family in family_order
                                 if self.fallback and family != self.provider))

    def limits(self, timeout_seconds: int | None) -> dict:
        """The cognition request bounds: its own, else the caller's deadline."""
        return dict(
            timeout_seconds=self.timeout_seconds or timeout_seconds,
            token_budget=self.token_budget,
        )

    def routing(self, family_order: tuple[ProviderFamily, ...]) -> dict:
        """The cognition request fields that carry this procedure's preference."""
        return dict(
            provider_order=self.provider_order(family_order),
            model=self.model,
            entry_models=tuple((entry.provider, entry.choice) for entry in self._entries()),
        )


class ToolServerConfig(BaseModel):
    """One stdio tool server, and the executions that are offered it.

    A native execution's tool servers are the harness's own plus the servers
    declared here for it. Servers a provider account, a provider home or a
    working repository would otherwise add are not loaded, so an undeclared
    server is offered to no run.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    command: str
    args: tuple[str, ...] = ()
    # Applied where the native CLI has the setting; elsewhere its default holds.
    startup_timeout_seconds: int | None = Field(default=None, ge=1, le=600)
    tool_timeout_seconds: int | None = Field(default=None, ge=1, le=7200)
    # Who is offered it. Each defaults to nobody.
    conversations: bool = False  # operator conversations: Telegram and desk turns
    tasks: bool = False  # repository tasks that run no procedure
    procedures: tuple[str, ...] = ()  # rhythms and tasks running these procedures

    @model_validator(mode="after")
    def validates_launch(self) -> "ToolServerConfig":
        _require_bounded_absolute("tool server command", self.command)
        if len(set(self.procedures)) != len(self.procedures):
            raise ValueError("tool server procedures must be unique")
        return self


class QuietSchedule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    quiet: int = Field(gt=0, description="Seconds the rhythm's new input must stay unchanged")


class ChangeGuard(BaseModel):
    """Debounce an interval rhythm's admission once its input has changed.

    An interval task rhythm already admits only input none of its finished
    runs has seen. `guard` adds a minimum quiet period and run spacing on top
    of that, with a staleness cap so a long-quiet rhythm still runs
    occasionally. Absent, an interval rhythm's admission is unchanged.
    """
    model_config = ConfigDict(frozen=True, extra="forbid")
    debounce: int = Field(default=0, ge=0,
        description="Seconds new input must stay unchanged before it may run")
    window: int = Field(default=0, ge=0,
        description="Minimum seconds between two admitted runs")
    max_stale: int | None = Field(default=None, gt=0,
        description="Run even without new input once the last run is this old")


#: How many times a world rhythm with a repair owner continues a held run by
#: itself. Each attempt is one failing health observation, so its incident
#: policy must reach a repair within the original attempt and these.
HELD_CONTINUATIONS = 3


class ProcedureRhythmConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    # Exactly one of `schedule` or `after`: a world rhythm may run in each
    # interval of another world rhythm, once that rhythm's run has completed.
    schedule: Annotated[int, Field(gt=0)] | QuietSchedule | None = None
    guard: ChangeGuard | None = None
    after: str | None = None
    # Where an interval starts, in seconds past the epoch's interval boundary.
    offset: int = Field(default=0, ge=0)
    procedure: str
    input: str
    # `conversation` runs the procedure as a turn in its own conversation over
    # the input repository, accepted like an operator's; `task` (the default)
    # admits ordinary task work over the input ref.
    mode: Literal["task", "conversation"] = "task"
    owner: str | None  # Explicit null retains findings without delivery.
    workdir: str | None = None
    drive_tasks: bool = False
    # What counts as input. For a world rhythm, world paths whose change since
    # its last accepted run is its input; for an organisation (`workdir`)
    # rhythm, the prefixes of its activity keys, such as `repositories/app/main`.
    paths: tuple[str, ...] = ()
    # World turn source prefixes, matched against accepted Git trailers. OR
    # with paths: a conversation may change no file. This selects input only.
    sources: tuple[str, ...] = ()
    # An executable the agent runs in the accepted world, once per interval
    # the rhythm has not yet run: exit 0 is an event, 1 is none. Also OR.
    watch: str | None = None
    # The repository that owns this world rhythm's mechanism. A held run or a
    # failing watch is then a failed health observation: a hold continues by
    # itself, and only one that outlasts its transient rechecks admits a
    # bounded repair task there, under the instance's incident policy.
    repair: str | None = None

    @model_validator(mode="after")
    def validates_workdir(self):
        if self.sources and (self.mode != "conversation" or self.workdir is not None):
            raise ValueError("rhythm sources apply only to world rhythms")
        if self.watch is not None:
            if self.mode != "conversation" or self.workdir is not None:
                raise ValueError("rhythm watch applies only to world rhythms")
            _require_bounded_absolute("rhythm watch", self.watch)
        if any(not source.strip() or source != source.strip()
               or any(char.isspace() for char in source) for source in self.sources):
            raise ValueError("rhythm source prefixes must be nonempty and contain no whitespace")
        if self.drive_tasks and not self.owner:
            raise ValueError("drive_tasks requires a result owner")
        if self.workdir is not None:
            _require_bounded_absolute("rhythm workdir", self.workdir)
        if (self.schedule is None) == (self.after is None):
            raise ValueError("rhythm requires exactly one of schedule or after")
        if self.offset and not (isinstance(self.schedule, int) and self.offset < self.schedule):
            raise ValueError("rhythm offset requires an interval schedule longer than it")
        if self.guard is not None and not (isinstance(self.schedule, int) and self.mode != "conversation"):
            raise ValueError("rhythm guard applies only to an interval task rhythm")
        for path in self.paths:
            parts = PurePosixPath(path).parts
            if not path.strip() or path.startswith("/") or ".." in parts or ".git" in parts:
                raise ValueError(f"rhythm path must stay inside the world: {path!r}")
        return self


class TargetConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ref: str
    driver: str
    requires: tuple[str, ...] = ()
    timeout_seconds: int = Field(default=300, ge=1, le=3600)


def _plain(item):
    return item.model_dump() if isinstance(item, BaseModel) else dict(item)


def _field(item, name):
    return getattr(item, name, None) if isinstance(item, BaseModel) else item.get(name)


class StewardConfig(BaseModel):
    """Root configuration document for a steward instance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    procedures: dict[str, ProcedureConfig] = Field(default_factory=dict)
    rhythms: dict[str, ProcedureRhythmConfig] = Field(default_factory=dict)
    targets: dict[str, TargetConfig] = Field(default_factory=dict)
    tasks: TaskIntakeConfig = Field(default_factory=TaskIntakeConfig)
    identity: IdentityConfig
    execution: UntrustedExecutionConfig = UntrustedExecutionConfig()
    controller: ControllerConfig = ControllerConfig()
    incident_policy: IncidentPolicy = IncidentPolicy()
    provider: ProviderConfig = ProviderConfig()
    telegram: TelegramConfig | None = None
    conversations: ConversationConfig | None = None
    desk: DeskConfig | None = None
    repositories: dict[str, RepositoryConfig] = Field(default_factory=dict)
    pipelines: dict[str, PipelineConfig] = Field(default_factory=dict)
    tool_servers: dict[str, ToolServerConfig] = Field(default_factory=dict)

    def tool_servers_for(
        self, *, procedure: str | None = None,
        kind: Literal["conversations", "tasks"] | None = None,
    ) -> tuple[ToolServer, ...]:
        """The declared servers of one execution: its procedure's, or its kind's."""
        return tuple(
            ToolServer(name, server.command, server.args,
                       server.startup_timeout_seconds, server.tool_timeout_seconds)
            for name, server in self.tool_servers.items()
            if (procedure in server.procedures if procedure is not None
                else kind is not None and getattr(server, kind))
        )

    @model_validator(mode="before")
    @classmethod
    def normalizes_legacy_world(cls, value):
        """Read a `world:` block as the repository it always was.

        The transport name, checkout, lock and retained session location are
        kept exactly, so an unfinished turn recovers over the same Git objects
        and an external writer keeps sharing the same lock. Serialized
        configuration has no world block; `input: world` rhythms become
        conversation rhythms over that repository's default branch.
        """
        if not isinstance(value, dict) or ("world" not in value and not any(
                _field(rhythm, "input") == "world" for rhythm in (value.get("rhythms") or {}).values())):
            return value
        value = dict(value)
        legacy = value.pop("world", None)
        if legacy is not None:
            world = WorldConfig.model_validate(legacy)
            if value.get("conversations"):
                raise ValueError("configure either a legacy world or conversations, not both")
            repositories = {name: _plain(repository)
                            for name, repository in (value.get("repositories") or {}).items()}
            if "world" in repositories:
                raise ValueError("a legacy world needs the repository name 'world' for itself")
            if any(Path(repository["path"]) == Path(world.root) for repository in repositories.values()):
                raise ValueError("a legacy world cannot also be a managed repository; "
                                 "name that repository in conversations instead")
            workdir = _field(value.get("provider") or {}, "workdir") or ProviderConfig().workdir
            repositories["world"] = dict(
                path=world.root, remote_url=world.remote_url, default_branch=world.branch, conversation_only=True,
                reconcile=world.reconcile, lock_dir=world.lock_dir,
                session_workdir=str(Path(workdir) / "world-turns"))
            value.update(repositories=repositories, conversations={"repository": "world"})
        rhythms = {}
        for name, rhythm in (value.get("rhythms") or {}).items():
            if _field(rhythm, "input") == "world":
                bound = _field(value.get("conversations") or {}, "repository")
                if bound is None:
                    raise ValueError("world rhythm requires a configured world")
                branch = _field((value.get("repositories") or {}).get(bound) or {}, "default_branch") or "main"
                rhythm = _plain(rhythm) | dict(input=f"repositories/{bound}/{branch}", mode="conversation")
            rhythms[name] = rhythm
        value["rhythms"] = rhythms
        return value

    @model_validator(mode="after")
    def validates_cross_references(self) -> "StewardConfig":
        for name, server in self.tool_servers.items():
            # The name is a native tool namespace and a native configuration key.
            if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name) is None or name == "steward_tasks":
                raise ValueError(f"invalid tool server name: {name!r}")
            for procedure in server.procedures:
                if procedure not in self.procedures:
                    raise ValueError(f"tool server {name} names an unknown procedure {procedure!r}")
        if self.conversations is not None:
            for name in (self.conversations.repository, *self.conversations.bindings.values()):
                if name not in self.repositories:
                    raise ValueError(f"conversations name unknown repository {name!r}")
            for owner in self.conversations.bindings:
                if not re.fullmatch(r"(?:telegram|desk):[^\s:]+", owner):
                    raise ValueError(f"invalid conversation binding {owner!r}")
        if (self.desk and self.desk.provider is not None
                and self.desk.provider not in self.provider.family_order):
            raise ValueError("desk provider must be in provider.family_order")
        for name in (*self.procedures, *self.rhythms, *self.targets):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name):
                raise ValueError(f"invalid procedure, rhythm or target name: {name!r}")
        for name, procedure in self.procedures.items():
            _require_bounded_absolute(f"procedure {name} instructions", procedure.instructions)
            for provider in ([procedure.provider] if procedure.models is None
                             else [entry.provider for entry in procedure.models]):
                if not provider.strip():
                    raise ValueError("procedure provider must be nonblank")
                if procedure.models is not None and provider not in self.provider.family_order:
                    raise ValueError(
                        f"procedure {name} models list names unprovisioned provider {provider!r}")
        for binding in (*self.rhythms.values(), *self.targets.values()):
            reference = binding.input if isinstance(binding, ProcedureRhythmConfig) else binding.ref
            parts = reference.split("/", 2)
            if len(parts) != 3 or parts[0] != "repositories" or parts[1] not in self.repositories:
                raise ValueError(f"unknown configured input {reference!r}")
            validate_git_branch(parts[2])
            conversation = isinstance(binding, ProcedureRhythmConfig) and binding.mode == "conversation"
            if not conversation and self.repositories[parts[1]].conversation_only:
                raise ValueError(f"task and target input cannot name a conversation-only repository: {reference}")
            if not conversation and self.repositories[parts[1]].remote_url is None:
                raise ValueError(f"task and target input {reference!r} requires a repository remote")
        for rhythm in self.rhythms.values():
            if rhythm.procedure not in self.procedures:
                raise ValueError("rhythm names an unknown procedure")
            if rhythm.repair is not None and (rhythm.mode != "conversation"
                                              or rhythm.repair not in self.task_repositories):
                raise ValueError("rhythm repair names a configured repository for a world rhythm")
            # A held run is observed only when it runs: a policy that needs more
            # failures than the held attempts make would never admit a repair.
            policy = self.incident_policy
            if (rhythm.repair is not None
                    and policy.confirm_after_failures + policy.transient_retries > HELD_CONTINUATIONS + 1):
                raise ValueError(
                    f"rhythm repair needs an incident policy that reaches repair within "
                    f"{HELD_CONTINUATIONS + 1} failures (confirm_after_failures + transient_retries)")
            if rhythm.mode == "conversation":
                if rhythm.workdir is not None:
                    raise ValueError("a world rhythm takes no organisation workdir")
                # A world rhythm is an ordinary world turn: it writes its
                # repository through the same checkpoint as a conversation,
                # so it needs that checkpoint and needs to write.
                _, repository, branch = rhythm.input.split("/", 2)
                if branch != self.repositories[repository].default_branch:
                    raise ValueError("world rhythm input must be its repository's default branch")
                if self.procedures[rhythm.procedure].access != "workspace-write":
                    raise ValueError("world rhythm requires a workspace-write procedure")
                if rhythm.after is None and not isinstance(rhythm.schedule, int):
                    raise ValueError("world rhythm requires an interval schedule")
            elif rhythm.after is not None or (rhythm.paths and rhythm.workdir is None):
                raise ValueError("rhythm after applies only to world rhythms, "
                                 "and paths only to world or organisation rhythms")
            else:
                if rhythm.workdir is not None and self.procedures[rhythm.procedure].access == "workspace-write":
                    own = f"repositories/{rhythm.input.split('/', 2)[1]}"
                    if not rhythm.paths or any(path == own or path.startswith(own + "/") for path in rhythm.paths):
                        raise ValueError("a writing organisation rhythm needs paths that leave out its own "
                                         "input repository, or its own landings wake it")
                for path in rhythm.paths:
                    # An organisation rhythm's input is keyed by repository
                    # ref or task; a prefix naming neither would silence it.
                    root, _, rest = path.partition("/")
                    repository = rest.partition("/")[0]
                    if not (root == "tasks" or (root == "repositories" and repository in self.task_repositories)):
                        raise ValueError(f"organisation rhythm path must name tasks/ or a "
                                         f"configured repositories/<name>: {path!r}")
            if rhythm.owner is not None:
                kind, _, reference = rhythm.owner.partition(":")
                if kind == "telegram":
                    if not self.telegram or reference not in {str(t) for t in self.telegram.topics.values()}:
                        raise ValueError("rhythm owner must name a configured Telegram topic")
                elif kind != "desk" or not self.desk or not reference.strip():
                    raise ValueError("rhythm owner must name an enabled desk or Telegram conversation")
        for name, rhythm in self.rhythms.items():
            chain = [name]
            while (predecessor := self.rhythms[chain[-1]].after) is not None:
                if predecessor not in self.rhythms or self.rhythms[predecessor].mode != "conversation":
                    raise ValueError(f"rhythm {chain[-1]} must follow a configured world rhythm")
                if predecessor in chain:
                    raise ValueError("rhythm after chain is a cycle: " + " > ".join((*chain, predecessor)))
                chain.append(predecessor)
        for name, repository in self.repositories.items():
            if repository.conversation_only and (name not in self.conversation_repositories
                    or repository.gates or repository.requires or repository.upstream):
                raise ValueError("a conversation-only repository must bind conversations and has no task policy")
            if name not in self.conversation_repositories and (
                    repository.reconcile or repository.lock_dir or repository.session_workdir):
                raise ValueError(f"reconcile, lock_dir and session_workdir apply only to a "
                                 f"conversation repository, not {name!r}")
            if repository.reconcile is not None:
                procedure = self.procedures.get(repository.reconcile)
                if procedure is None or procedure.access != "workspace-write":
                    raise ValueError("repository reconciliation must name a workspace-write procedure")
            for requirement in repository.requires:
                if requirement not in self.procedures or self.procedures[requirement].access != "read-only":
                    raise ValueError("publication requirements must name read-only procedures")
        for name, target in self.targets.items():
            _require_bounded_absolute(f"target {name} driver", target.driver)
            if len(set(target.requires)) != len(target.requires):
                raise ValueError("target requirements must be unique")
            for requirement in target.requires:
                if requirement not in self.procedures or self.procedures[requirement].access != "read-only":
                    raise ValueError("target requirements must name read-only procedures")
        git_roots = [Path(repo.path).resolve() for repo in self.repositories.values()]
        sessions = [Path(self.session_workdir(name)).resolve() for name in self.conversation_repositories]
        if len(sessions) != len(set(sessions)):
            raise ValueError("repository session workdirs must be distinct")
        for path in (*[Path(p.instructions).resolve() for p in self.procedures.values()],
                     *[Path(t.driver).resolve() for t in self.targets.values()]):
            if any(path == root or root in path.parents for root in git_roots):
                raise ValueError("procedure and target authority must be outside model-writable roots")
        for path in self.provider.native_homes.values():
            native_home = Path(path).resolve()
            if any(root == native_home or root in native_home.parents for root in git_roots):
                raise ValueError("native provider homes contain private runtime data and must be outside Git worlds and repositories")
        self._validate_controller_paths()
        repository_paths: dict[str, str] = {}
        publication_targets: dict[tuple[str, str], str] = {}
        for repository_name, repository in self.repositories.items():
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", repository_name) is None:
                raise ValueError(
                    f"repository name {repository_name!r} must be a simple slug"
                )
            prior = repository_paths.setdefault(str(Path(repository.path).resolve()), repository_name)
            if prior != repository_name:
                raise ValueError(f"repositories {prior!r} and {repository_name!r} share a working repository")
            if repository.remote_url is None:
                continue
            target = (repository.remote_url, repository.default_branch)
            prior = publication_targets.setdefault(target, repository_name)
            if prior != repository_name:
                raise ValueError(f"repositories {prior!r} and {repository_name!r} share a publication target")
            if self.execution.user is not None and Path(
                repository.remote_url
            ).is_absolute():
                raise ValueError(
                    f"repository {repository_name!r} local remote_url is not allowed "
                    "across a split-identity boundary"
                )
        for pipeline_name, pipeline in self.pipelines.items():
            if (
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", pipeline_name)
                is None
            ):
                raise ValueError(
                    f"pipeline name {pipeline_name!r} must be a simple slug"
                )
            if pipeline.repository not in self.task_repositories:
                raise ValueError(
                    f"pipeline {pipeline_name!r} references unknown repository {pipeline.repository!r}"
                )
        return self

    @property
    def conversation_repositories(self) -> set[str]:
        """Repositories that conversation turns write through a checkpoint."""
        bound = ({self.conversations.repository, *self.conversations.bindings.values()}
                 if self.conversations else set())
        return bound | {rhythm.input.split("/", 2)[1] for rhythm in self.rhythms.values()
                        if rhythm.mode == "conversation"}

    def conversation_repository(self, owner: str) -> str | None:
        """The repository a conversation owner writes, or None for a read-only turn."""
        kind, _, name = owner.partition(":")
        if kind == "rhythm" and (rhythm := self.rhythms.get(name)) and rhythm.mode == "conversation":
            return rhythm.input.split("/", 2)[1]
        if self.conversations is None:
            return None
        return self.conversations.bindings.get(owner, self.conversations.repository)

    @property
    def task_repositories(self) -> set[str]:
        return {name for name, repo in self.repositories.items()
                if repo.remote_url is not None and not repo.conversation_only}

    def session_workdir(self, repository: str) -> str:
        """Where conversation turns keep their checkouts of this repository."""
        return (self.repositories[repository].session_workdir
                or str(Path(self.provider.workdir) / "sessions" / repository))

    def _validate_controller_paths(self) -> None:
        """Keep controller authority outside model-writable filesystem roots."""
        if self.execution.user is None:
            return
        telegram = self.telegram
        if telegram is not None and telegram.inbound_media_dir is None:
            raise ValueError(
                "split-identity Telegram requires an explicit inbound_media_dir"
            )

        writable_roots = {
            _absolute_path(self.execution.tmpdir),
            _absolute_path(self.provider.workdir),
            *(_absolute_path(path) for path in self.provider.native_homes.values()),
            *(
                _absolute_path(repository.path)
                for repository in self.repositories.values()
            ),
        }
        if self.execution.home is not None:
            writable_roots.add(_absolute_path(self.execution.home))
        writable_roots.update(_absolute_path(self.session_workdir(name)) for name in self.conversation_repositories)

        private_files = {"provider.state_db": _absolute_path(self.provider.state_db)}
        if telegram is not None:
            private_files["telegram.token_path"] = _absolute_path(
                telegram.token_path
            )
            if telegram.inbound_media_dir is not None:
                private_files["telegram.inbound_media_dir"] = _absolute_path(
                    telegram.inbound_media_dir
                )
        for name, repository in self.repositories.items():
            if repository.lock_dir is not None:
                private_files[f"repositories.{name}.lock_dir"] = _absolute_path(repository.lock_dir)

        for label, path in private_files.items():
            for root in writable_roots:
                if path == root or root in path.parents:
                    raise ValueError(
                        f"controller-owned {label} must be outside model-writable root {root}"
                    )

        for label, path in (
            *((f"procedure {name}", Path(p.instructions).resolve()) for name, p in self.procedures.items()),
            *((f"target {name}", Path(t.driver).resolve()) for name, t in self.targets.items()),
        ):
            if any(path == root.resolve() or root.resolve() in path.parents for root in writable_roots):
                raise ValueError(f"{label} authority must be outside model-writable roots")

    @property
    def requires_execution_boundary(self) -> bool:
        """Whether the configured instance must prove a separate execution identity."""
        return (
            self.execution.user is not None
            or self.telegram is not None
            # A repository with a remote is published with credentials the
            # agent must never hold; a local-only one is just a directory.
            or bool(self.task_repositories)
        )
