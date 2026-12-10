# Native provider runtime

The harness does not reimplement an agent. It runs the real ones: Codex through
App Server, Claude Code (for both the Claude and GLM families) through its
stream-json protocol, and DeepSeek through DSH headless JSON, each over the
untrusted process broker and each in its own private configuration home. Native tools, subagents and task decomposition stay
provider-owned. What the harness owns is the boundary around them: which home,
which identity, which input, and whether the result is accepted into Git.

Keep four things apart: a provider session, an incoming message, an active
execution and an accepted external effect. None of them maps one-to-one onto
another.

Production runs these on a Linux host under the separate execution identity.
There is no container execution backend.

A task's outcome reaches its owner by direct delivery; no model turn assesses it.
Working tasks report findings and finish their native turn; they do not decide whether to
notify the operator or produce a silence token. Completion may finish without a
final message. Conversation, task and automatic turns allow empty output; only a correlated,
successful native terminal result can establish it. Codex commentary is never
used as final output. Missing completion, failure and truncated streams remain
errors. Accepted world changes and task actions survive a quiet completion;
transport records the empty reply without sending a message.

```yaml
provider:
  native_homes:
    codex: /home/steward/native/codex
    claude: /home/steward/native/claude
    glm: /home/steward/native/glm
```

Provision these directories as the execution account, including its provider
login and approved settings/plugins. They must be distinct and outside the Git
world and managed repositories: they can contain private authentication and live
databases. The host check includes each as an execution-writable path. Provider
home variables pass through the provider broker only; repository gates and
product commands do not inherit them. Adapters discard ambient provider-home
variables and use the explicit mapping. First-party Claude login sets
`CLAUDE_SECURESTORAGE_CONFIG_DIR` to its configured private seed home, preserving
one native credential store and refresh-lock location while `CLAUDE_CONFIG_DIR`
selects each owner's runtime state. Explicitly routed Claude/GLM calls instead
select a separate `.steward-routed-auth` path within the execution home, so router
authentication does not fall back to seed OAuth credentials. Do not clone or merge rotating OAuth credentials
between owner homes. Codex owner homes all link the one seed `auth.json`, so
concurrent Codex processes share a credential file; Codex's maintainers permit
bounded refresh-token reuse, so a duplicate refresh submission is not a failure.
None of this replaces an authenticated refresh or Linux boundary acceptance.

The runtime factory rejects missing homes for built-in providers in the configured
order. Provision each selected provider or remove unused fallbacks from that order.
It builds only selected built-ins and never substitutes a personal home or a
second restricted executor. Custom adapters supplied by an embedding application
remain independent of this native-runtime factory.

`steward check` validates configuration, the declared OS boundary, and local
launch prerequisites. Claude/Codex availability checks the executable; GLM also
checks local credential availability. These checks do not authenticate a native
turn, refresh OAuth, or prove retained history can resume. Configured fallback
skips unregistered, incapable or locally unavailable adapters. A native refusal
classified as provider unavailability also advances the configured sequence.
Claude's expired-login and session/usage-limit refusals qualify before any tool
use is observed. After a tool-use event, the adapter retains the failed operation
and session instead of replaying work through another provider. Ordinary failures
remain terminal. The sole missing-session retry
uses the same provider and current input under its existing provenance fence.

## DeepSeek native family

`deepseek` runs `@deepseek-ai/dsh` 0.2.0-rc.2 (`deepseek_executable`, default
`/usr/local/bin/dsh`) as `dsh headless --patch <file> --json -` with `DSH_HOME`
set to its launch home under `native_homes.deepseek`. That home holds the 0600
`.credentials.yaml` DSH reads in place; `sessions/*/<session>/session.v4.jsonl*`
records are captured beneath `artefacts/deepseek/sessions` and resume as
`session-<UUID>` with `--session-id`. Only the seed's `cordis.patch.yml` and
skills are shared into launch homes.

| profile | model | effort |
| --- | --- | --- |
| fast | deepseek-flash | low |
| balanced | deepseek-flash | high |
| deep | deepseek-v4-pro | max |

Effort is `low`, `high`, `max` or omitted. DSH headless has no image transport,
no live input and no `text_only` isolation; the adapter advertises none and
refuses such requests. Cancellation, deadlines and token exhaustion send SIGINT
to DSH's main process so it flushes its session record before containment.

## Anthropic-compatible endpoint routing

The Claude and GLM families speak the Claude CLI's Anthropic-compatible
protocol, so one explicit endpoint selection routes either family through a
third-party gateway without touching lifecycle code:

```yaml
provider:
  glm_anthropic_base_url: "https://gateway.example.com"
  claude_anthropic_base_url: "https://gateway.example.com"
  claude_credential_path: "/etc/steward/gateway-token"
```

GLM targets `glm_anthropic_base_url` (default `https://api.z.ai/api/anthropic`)
and keeps reading its token from `glm_credential_path`. Claude keeps native-home
login unless the optional base URL and credential path are configured together;
that pair replaces any ambient Anthropic endpoint identity in the child
environment, mirroring GLM's existing credential isolation. Availability checks
read the credential file for both families, and any configured router token is
rejected if it appears in a recorded event stream.

Model IDs under `provider.models` must then match the gateway's exact catalog
IDs, not vendor aliases. A gateway that bills per request changes what a turn
costs; execution deadlines, one-prompt-per-execution, and session fencing are
unchanged. Codex routing stays provider-owned instead: configure a
`wire_api = "responses"` model provider inside the Codex native home so Codex
itself selects the gateway, with its key arriving through the daemon
environment the adapter already passes.

## Codex native turns and live input

`CodexAppServerRuntime` maps `initialize`, `thread/start` or `thread/resume`,
`turn/start`, and `turn/steer`. Its reader matches the parent thread and exact
turn before accepting completion or final output. Child completions and previous
turns cannot complete the parent. An unfinished reported child prevents returning
a successful candidate. The broker retains deadlines, cancellation, environment,
identity, stream bounds, and process cleanup. The adapter requests native terminal
cleanup for the parent and reported children, then closes stdin after those
acknowledgements. Native records are written into the owner home; execution
returns after the process and owned descendants exit. Owner homes remain durable;
native records are captured into Git and anonymous homes are retained. A connection can
be recreated while resuming the same native thread.

Embedders may supply `CognitionRequest.on_input_ready(send)` and
`on_input_result(receipt)`. `send(RuntimeInput(source_id, text))` offers a durable,
caller-owned source to the current native turn. It rejects a source offered twice
on the same connection and refuses input after completion. Receipts distinguish:

- `accepted`: a matching native steering acknowledgement arrived;
- `rejected`: the provider explicitly rejected that request;
- `unresolved`: the connection ended without a valid acknowledgement.

Acceptance describes input delivery, not consumption or completed external work.
There is no automatic resend. The caller must keep its durable source until
its owning acceptance/recovery path resolves it. Callback code must return promptly.

Telegram text and attributed task results route into active native
conversations. The conversation API supports the same mapping for desk messages,
but the inbox drain orders each conversation's messages and only Telegram's
ingress offers a second message to a running execution: a desk client expects one
reply per message. The existing source turn records its owning execution and
native delivery disposition before sending. Accepted sources complete together
with that execution's world acceptance; replay uses its one receipt and cannot
admit a second task. An input acknowledged by the provider but interrupted before
world preparation remains retained evidence, not permission to repeat it.
Unresolved delivery remains retained for inspection. Explicit rejection proves
that the offered input was not applied: once the old writer stops, only that
rejected linkage is removed and the original durable source can retry through
the ordinary path. No accepted world effect exists for that linkage; unlinking
it does not undo independently accepted task calls.

`RuntimeInput` carries `origin` and `author` in a JSON text envelope so controller
observations remain visibly attributed. Codex maps this through `turn/steer`;
this is not a claim of native `toolOutput` role attribution. An idle session still
needs activation to assess a result. A superseded active result fences the owning
execution's unaccepted actions.

Cognition offers ongoing input opportunistically.
Callbacks are installed only when the selected
adapter supports them; a nonstreaming provider is not silently replaced merely
to obtain steering. Image messages wait for a new execution. Result delivery dispatches independently by owning conversation and starts no
execution.

### Native questions within a turn

Live steering and answering a provider question are different protocol operations.
Codex documents `item/tool/requestUserInput`, with structured questions and an answer
to the outstanding server request; Claude documents `AskUserQuestion` through its SDK
`canUseTool` callback. Both can keep the native execution open while it waits. See the
[Codex app-server contract](https://developers.openai.com/codex/app-server) and
[Claude user-input contract](https://code.claude.com/docs/en/agent-sdk/user-input).

The harness has not yet connected those question callbacks to controller cognition.
Codex's adapter answers every server request with an error, ordinary questions
included, because it never grants authority just to keep a transport moving.
Claude SDK support also does not prove the installed CLI adapter handles its control
protocol. This remains an explicit runtime gap, separate from live text steering.

The intended boundary is a typed question addressed to the owning controller session.
It may answer from accepted context within the same tick; missing operator decisions
must remain questions. Tool permission and MCP side-effect approvals can share these
protocols, so answering ordinary questions must not silently grant extra authority.
Implement and prove the native response correlation, cancellation and unresolved-question
behavior before claiming that this works for either adapter.

The [native probes](../experiments/native_sessions/README.md) include a live-source
journey through a real provider.

## Claude and GLM native input

With a configured native home, Claude/GLM use native streaming input when the
caller supplies ongoing-input callbacks. Native `command_lifecycle` records
correlate each supplied command UUID through queuing, start, and completion.
A correction folded into an active command completes before that command's
result; a command starting a fresh native turn completes after its own result.
The adapter requires every offered command to complete and every fresh native
turn to supply a successful result before closing the writer. It does not count
result messages or treat a user-message echo as completion.

A Claude Code release that emits no `command_lifecycle` cannot run here, and is
named as too old rather than reported as an identity mismatch; upgrade the CLI
instead of patching the adapter. A failed result is reported in the provider's own
words before any identity is checked, so a sandbox that could not start, or a
sign-in that a fallback could cover, is not hidden behind a correlation error.

Claude's `system/dev_intent` and `system/task_notification` notices are
informational and may arrive before initialization or during a turn without a
session identity. They neither establish a session nor complete a command.
The adapter still requires `system/init` with a valid session UUID and effective
model, the expected identity on resume, and a successful correlated terminal
result. A real Claude Code project scanner does emit `dev_intent` before `init`,
which is why the parser tolerates it; regressions live in
`tests/test_runtime_lifecycle.py` and `tests/test_claude_stream.py`.

Claude Code also writes a liveness heartbeat, `{"type":"keep_alive"}`, while
it waits after a turn for a background command, a queued notice or a scheduled
wakeup to settle. The frame has no payload and names no session, and its
schema tells receivers to ignore it. The stream drops it before the lifecycle
sees it: it establishes no session, completes no command, replaces no result
and is not the notice that opens a continuation. The lifecycle keeps no
exemption of its own, and a heartbeat that does name a session (`session_id`
or `sessionId`) must name the already established turn's session. Both fields
are checked when present; null, malformed, conflicting or premature identities
fail closed. That wait belongs to the execution: it
ends when the pending work settles, and a notification or wakeup that opens a
native turn supplies the latest word.

The first frame arrives about 30 seconds after the adapter closes stdin in a
young session and at once in one older than 30 seconds. That is how a
28-minute GLM turn on Claude Code 2.1.337 ended as "emitted an invalid
persistent session identity" just after its final result, with two background
commands and a wakeup pending. The `cost-state` and `queue-operation` records
at the end of that turn's transcript are the CLI's shutdown flush, written
when the failed execution was torn down; they never appear on stdout.

Verified against Claude Code 2.1.337 with the
[keep-alive probe](../experiments/native_sessions/README.md), which drives the
shipped adapter through such a turn end; the regressions replay the stdout it
retained. 2.1.281 wrote no heartbeat: it exited at the turn's result without
waiting for the pending work. Re-run the probe after a Claude Code upgrade.

The result's `user_message_uuid` is optional. If absent, the serial native
command lifecycle identifies its root; a conflicting explicit identity fails.
Cancellation, discarded commands, missing results, malformed protocol fields,
and unresolved disconnects cannot become accepted world updates. Supplied
operator/controller origin and author use the same JSON text envelope as Codex.
This preserves native queue semantics without claiming all providers steer in
the same way or introducing a second source ledger.

Installed Claude Code CLIs must support this lifecycle protocol. The Python agent
SDK drops the lifecycle frames, so wrapping it would remove the completion evidence
rather than simplify anything. The [native probes](../experiments/native_sessions/README.md)
record what the installed CLIs actually do.

GLM runs through `ClaudeRuntime(family="glm", base_url=..., credential_path=...)`
pointed at the z.ai Anthropic-compatible endpoint (`https://api.z.ai/api/anthropic`
by default). It reads only the configured `provider.glm_credential_path`.
A missing or empty file fails its local prerequisite check; an ambient
`ZAI_AUTH_TOKEN` cannot silently replace the configured identity. Experiments
that acquire a credential separately must write their explicit private token
file before constructing the runtime.

## Failure evidence for provider fallthrough

Writable native calls prepare their private launch links and candidate record
paths before starting the provider. A failed setup reports its bounded terminal
process diagnostic and known saved session ID; the harness does not replace all
setup errors with guessed history-import advice. This can distinguish missing
candidate history from a filesystem failure. It does not establish provider
authentication, authorize replay, or prove deployed workspace readiness.

Adapters retain native failure messages and known session IDs in
`RuntimeExecutionError`. `Cognition` preserves the exception when adding session
provenance. The harness does not classify provider billing/rate codes or copy
token accounting into its result; original telemetry remains in native records.
No lifecycle consumer used those projections. Explicit missing-session recovery
and process deadlines remain distinct because they control real behavior.

Limit telemetry and warnings alone do not fail a turn. A native recovery followed
by success remains successful; child failures and ordinary assistant/tool text
cannot replace the parent's native failure. Native error detail is reported at a
failed terminal boundary or failed process exit, after process cleanup.

An execution error does not prove that no tools ran. It introduces no automatic
provider switch, retry loop, cooldown database, or inferred reset time. The
existing availability fallback remains distinct from replaying interrupted work.
Fallthrough policy must retain partial work and resolve accepted live inputs;
it must never pass another provider's session ID onward. Every execution receives
one current prompt; replacing a missing session retries that same prompt.

Claude and GLM always send the initial prompt through the same native command
queue, including task and read-only executions without an ongoing-input hook.
The optional hook exposes further source delivery; it does not choose another
CLI or completion protocol. Session binding occurs once, from the first native event
rather than at completion, so a crash mid-turn resumes the session instead of
starting over. Every known native
command requires its terminal result and completion before input closes.
The [native probes](../experiments/native_sessions/README.md) exercise this against
installed CLIs, including fresh and resumed task calls and a real writer deadline.

Eligible conversation prompts describe the live task tool and transport markers
on every execution. Task operations use the tool, not final-output markers.
Interface changes do not clear native history.
Filesystem orientation remains in the turn. Agents read their
[brief and Git history](provenance-discovery.md) directly; no history map
or controller task-state snapshot is generated for cognition. This
removes prompt compatibility tracking at the cost of repeating the compact
interface on resumed turns. Native model behavior with the shorter wording
still requires validation; local fixtures establish routing and enforcement.

Protocol references: [Codex App Server errors](https://learn.chatgpt.com/docs/app-server),
[Claude native SDK message parsing](https://github.com/anthropics/claude-agent-sdk-python/blob/main/src/claude_agent_sdk/_internal/message_parser.py),
and [z.ai business errors](https://docs.z.ai/api-reference/api-code).

## World Git reconciler

```yaml
repositories:
  world:
    # Other repository settings omitted here.
    reconcile: resolve-world
procedures:
  resolve-world:
    instructions: /etc/steward/procedures/resolve-world.md
    provider: codex
    model: {model: configured-reconciliation-model}
    access: workspace-write
```

A conversation repository's `reconcile` names the procedure for its turn
acceptance conflicts. Without
it, default cognition settings apply. Repository publication performs deterministic
integration only: conflicts and failed gates return evidence to the owning ordinary
task, preserving its native session and exploration history.

Already-reconciled history needs no model call. Divergent candidates receive
bounded rebase resolution; native resolver records and remaining edits are
committed before gates or world acceptance. Provider failure retains a bounded
reason and the original candidate. World resolution happens outside the lease;
only exact revision application and SQL acceptance hold it. A changed world is
rechecked before any application or dependent task admission.

## Bundled native skills

Codex owns `skills/.system` inside each native launch home. Its CLI installs
and replaces this directory during initialization, so the harness leaves it
private rather than linking it to the instance's system skills. Preparation
detaches an existing link to the instance's `.system` directory and preserves
provider-installed directories across turns. Other instance skills retain
their checked links.

The package ships `skills/commit/SKILL.md` and `skills/git-reconciler/SKILL.md`.
Writable native launches expose them through `<launch-home>/skills/`, using
both providers' existing native skill discovery. Instance-provided skills remain
linked and take precedence over a bundled skill of the same name. The private
launch owns the overlay, so it never mutates shared configuration or adds skill
links to a candidate Git tree. Restricted
non-native launches retain their existing customization limits.

The skills a session can load belong to the harness, the instance and the
workspace, whichever provider runs it. Codex finds the working repository's
`.agents/skills/` itself. Every other provider's launch home is given a link to
each of those skills, renewed at every launch for the checkout it runs in; a
workspace skill never takes the name of a bundled or instance skill. What a
provider account adds is withheld: Claude Code's `skills/synced` bucket is not
linked into launch homes, and Codex launches switch off account plugins. To offer
such a skill anyway, install it as an instance skill in the provider's seed home.

Both providers' own discovery (`skills/list` on Codex, SDK initialization on
Claude Code) reports the linked skills. The wheel includes both skills; discovery
and cleanup are regression tested.
See [Codex skills](https://learn.chatgpt.com/docs/build-skills) and
[Claude skills](https://code.claude.com/docs/en/skills).

## Tool servers

A native execution's tool servers are the harness's own `steward_tasks` server
plus the servers the instance declares for it. Tool servers from anywhere else
do not load: not the connectors of the logged-in provider account, not servers
registered in a provider's seed home, not a working repository's own server
configuration, not plugins. An unattended run is therefore never offered a tool
server nobody chose for it.

This is about tool servers, not every native tool. Each CLI's built-in tools
stay as the vendor ships them. On Codex that includes the `browser_use`,
`computer_use`, `image_generation` and `in_app_browser` features, which the
harness leaves on; only the account's `apps`, `plugins`, `remote_plugin`,
`tool_suggest` and `skill_mcp_dependency_install` features are switched off.

```yaml
tool_servers:
  browser:
    command: /usr/local/bin/browser-mcp
    args: [--profile, /var/lib/steward/browser]
    tool_timeout_seconds: 60
    conversations: true          # operator conversations: Telegram and desk turns
    tasks: true                  # repository tasks that run no procedure
  broker:
    command: /usr/local/bin/broker-mcp
    startup_timeout_seconds: 60
    procedures: [finance]        # rhythms and tasks running these procedures
```

Each server is a stdio command. `conversations`, `tasks` and `procedures` say who
is offered it, and each defaults to nobody. A procedure's run receives only the
servers that name its procedure. The two timeouts apply where the native CLI has
the setting (Codex) and are ignored elsewhere.

An account connector has no declared equivalent. A connector is hosted by the
provider and authorised by the account, not launched as a command, so it cannot
be named here and no execution is offered one. Work that used a connector needs
a route the instance owns: a CLI on the execution's `PATH`, or a stdio server
declared above.

Claude Code and GLM launch with `--strict-mcp-config` and one `--mcp-config`
holding exactly those servers, with account connectors switched off in the
environment; a declared server's tools are allowed in restricted permission
modes.

Codex merges command-line overrides into its configuration, so nothing can empty
its server table at once. Before each launch the adapter asks Codex itself,
with `codex mcp list --json` under the launch home and working directory, which
servers it resolves, and disables each enabled one by name; declared servers
are passed complete. Only Codex is asked, because it alone knows which
workspace files it trusts and what its configuration syntax accepts. Each
disabling override repeats the listed `command` or `url`, so it remains a valid
entry when Codex reloads configuration somewhere that does not see the file the
server came from.

The listing is not free of side effects for an HTTP server. For each `url`
server registered in the home or a trusted workspace, Codex checks its
authentication state while listing: it contacts that server, including one that
is about to be withheld, and waits up to about five seconds for it. Register
only stdio servers in a provider home, or none, to keep launches off the network.

Codex declines the run, and the next configured provider takes it, when

- the listing fails;
- a configured server's name cannot be addressed by an override (a dotted
  name), so it cannot be withheld; or
- a declared server's name is also configured in the Codex home or workspace.
  Codex would merge the two entries key by key, so the file's `url` or `env`
  would reach or break the declared command. Remove the entry from the Codex
  configuration when declaring a server of that name.

Every decline is logged with the provider and the reason. These three last until
configuration changes, so the operator is also told through the controller's
report route, once a day per cause, that the provider is declining runs while
another takes them.

DeepSeek's launch home carries only the instance's patch file; the harness adds
its own server and one client per declared server to the launch patch. Its
client has a per-call timeout, which receives `tool_timeout_seconds`, and no
startup timeout.

After startup the controller logs once, per provider, what its home and account
hold that no execution is offered: servers registered in the home that are not
declared, account connectors, account skills and the account features switched
off. That line is where an operator sees what an upgrade removed. A declared
name the Codex home also configures, or a name no override can address, is
reported to the operator then too, before any run meets it. The inventory runs
beside the controller once health is bound, so a provider slow to answer delays
neither startup nor a rollback.

### Rolling it out and back

Deploy the harness build first, then add `tool_servers` to the configuration: a
build without the key refuses a configuration that contains it. On the first
start of the new build every undeclared tool server stops loading, so read the
startup line, declare the ones the instance relies on, and take the same names
out of the Codex configuration. To go back, remove `tool_servers` from the
configuration before reverting the build, for the same reason.

## Native workflows and storage boundary

For discovering available tools and distinguishing missing integration from
missing host grants, follow the [onboarding discovery procedure](../skills/org-onboarding/SKILL.md#discover-capabilities-before-requesting-new-authority).
Native tools, repository/world instructions and installed target contracts are
the discovery surfaces; there is no separate harness capability registry.


The Codex App Server uses the configured native home without blanket suppression
of native goals, skills or agents. With a native home, Claude/GLM do not run in
safe mode and do not suppress settings. Writable turns allow the native Agent
tool alongside search, file, and shell tools. The native sandbox and request-specific permission mode remain
enforced. A read-only Claude/GLM turn on an owned host (Linux with an execution
user) is bounded by the operating system, not by a list of commands: its
invocation unit mounts the whole filesystem read-only, re-opens only the
provider's own home and scratch and a private /tmp, and makes the account's Git,
GitHub CLI and SSH credentials (and any `execution.read_only_hidden`)
inaccessible. It may run any command, so `git -C
<checkout>` reads, unit state and logs it can read work, while touching a
checkout, the world or anything else the account owns, committing, planting a
file or link, or publishing with the account's credentials fails, provided
every credential the account can read is a conventional store or declared in
`execution.read_only_hidden`; the network itself is open. The provider's
credential store is re-opened so a token refresh can be saved, so a fenced run
needs that store apart from its native home: a GLM-style routed store inside
the launch home is, and a Claude OAuth home holding its own `.credentials.json`
is not until `provider.native_credential_homes` separates it. Until then such a
run keeps the provider sandbox and its limited tool grants. Elsewhere read-only turns keep their limited tool grants
inside the provider sandbox.

For writable Claude/GLM conversation turns and ordinary tasks,
`autoMemoryDirectory` points to `<current-worktree>/memories/<provider>` and
automatic memory is enabled. A rhythm turn or a procedure run takes no provider
memory: its work is set by its procedure, so it neither receives the notes of
unrelated sessions nor leaves its own. Codex's memory feature is off by default
and is given no directory; the harness also switches it off for those runs.
These ordinary files follow the same checkpoint and acceptance as other edits.
An isolated conversation/rhythm turn cannot change the accepted world's memory
before acceptance; a later checkout inherits the accepted files. Concurrent
edits use ordinary Git conflict handling, retaining conflicting candidates.
No mutable per-home symlink or cross-world memory synchronization is introduced.
Read-only and non-native turns still disable automatic memory.

The mapping uses Claude's [native memory directory setting](https://code.claude.com/docs/en/memory#storage-location).
Keep this directory tracked; repository ignore rules still apply to ordinary
checkpointing. Consolidated scope truth remains in `docs/`; native memory is
readable working knowledge, not a replacement authority.

Each conversation or task keeps its own provider home across turns and lineage
changes. Native turns with a retained lineage use a private
`.steward-owner-<hash>` home beneath the configured native home. The hash covers
the actual conversation or task session owner, the selected provider and the
lineage generation. Profile changes and controller restarts keep the same home;
clearing the conversation, switching provider or invalidating a missing session
selects a new generation. The home is selected on every adapter attempt,
fallback and recovery included. A checkout path or a per-turn execution ID is
never an owner. Anonymous conflict-resolution calls use separate retained launch homes.

Preparing a new generation preserves all older owner homes; nothing deletes
them. Claude/GLM launches also set `CLAUDE_CODE_TMPDIR` in the environment and inline
settings to an owned 0700 `.steward-tmp` directory inside that home. Preparation
rejects a redirected or non-private directory. Anonymous homes do not link to
the seed's temp root. Anonymous launch homes survive setup and provider failures.
A storage reserve stops new native admissions rather than filling the disk.
Native records live in Git, captured as described below.

Only native configuration, authentication and integration entries are linked in
from the configured seed home. SQLite, caches, queues, goals and jobs stay
provider-owned inside the owner home. If a configured Codex `auth.json` link is
replaced locally, the replacement is preserved, but the home refuses re-entry
until someone inspects it; preparation never copies it back to the seed. With no
seed credential, an independent native local login is kept. Bundled skills stay
available without modifying the configured skill links. Writable owners map
native records in their home and capture them into their retained candidate:

- Codex `sessions/` and `archived_sessions/` hold native rollouts, captured beneath
  `artefacts/codex/`.
- Claude/GLM `projects/` holds native project/session files, captured beneath
  `artefacts/<provider>/projects/`; for conversations and ordinary tasks the memory
  setting points to `memories/<provider>/`.

The provider writes original files directly; the harness writes no
`thread/read` snapshots of its own. Capture stages the home's files into the
candidate's index after the provider process has exited, success or failure. An
existing home cannot silently retarget its memory link to another candidate.
Directory creation uses the execution broker, existing symlinks in mapped record
directories are rejected, and setup shares the execution deadline. Anonymous
launch homes (conflict resolution) hold and capture their records the same way.
Read-only runs capture every mapping, native memory included, into the record
checkout their caller names.

Capture and publication differ. Publication leaves every `artefacts/` path as the
base has it: transcripts and rollouts are evidence of the task and stay on its task
ref, one hop from the outcome commit's `Steward-Work` trailer. `memories/`
publishes with the work, as the knowledge the next task starts from. Nothing
leaves Git; the private tasks remote is where the task refs, transcripts included,
become durable off-host.

The home persists, the process does not. Every invocation starts a new provider
process, and no provider process is kept between turns. Goals and jobs therefore
have no process that could admit or publish work on its own outside a harness
invocation.

Read-only owners keep their records inside their private owner home and create
nothing in the candidate. For an existing saved lineage, preparation can import
that session's exact primary original from the seed home once. The copy uses
checked regular-file descriptors, fsync and an exclusive atomic link, so an
incomplete copy can never become a resumable original. No other session and no
seed database is ever imported, and the seed original is left untouched. Child
records, sidecars and any older leaked launch homes still need explicit
inspection when upgrading.

Removing an owner's workspace removes all of that owner's homes, under the same
fence as the workspace itself. A retained workspace keeps its homes. Read-only
owners without a world are never retired, because their home holds their only
records.

Conversation/rhythm checkouts use `session-<owner-hash>` while their owner is
executing. Native originals and memory are committed into the candidate; once
accepted, the Git world is their source and the materialized checkout is removed.
A latest interrupted turn without a prepared receipt retains its checkout as its
only evidence. Startup and turn completion derive that live set from root turns,
world receipts, and declared conversation/rhythm ownership. Obsolete worktrees are reclaimed; the controller object store owns every
prepared candidate. Ignored environments are disposable and must be recreated.
Task checkouts follow the same rule: queued or open pre-checkpoint work may still
own evidence; checkpoints and task branches own everything after that boundary,
so inactive and publication-owned materializations are reclaimed.

Native resume selects the exact session's original file from the current
candidate. It uses Codex's experimental native transcript path or Claude's
`--resume` file path. Missing/ambiguous records block with the saved session
identity; they do not silently start a fresh session.

Read-only calls retain private native storage and do not create candidate
record directories. Original records contain conversation and tool data and
follow the owning world's publication rules. Native background memory generation
and escaped descendants still require their own quiescence evidence; direct
foreground writes do not prove every background writer has stopped.

On cancellation or timeout, Codex receives `turn/interrupt`; Claude/GLM receive
the native `control_request` interruption. The broker keeps draining protocol
events for up to ten seconds, then requests termination with a bounded grace
before killing. Ten seconds is a containment policy, not a measured promise
that every provider has checkpointed. Cancellation/timeout remains an error even
when native interruption succeeds. Ordinary task turns have no routine deadline;
a bound-session procedure deadline, or a controller-shutdown interruption,
retains its ordinary next-tick continuation.

Cognition also checks cancellation after the final provider declines admission.
A cancellation observed during the last availability check or runtime refusal
remains a cancellation error, rather than being reported as provider exhaustion.
This does not alter fallback when no cancellation was requested.

The cleanup endpoint requires App Server's experimental API capability, which
this adapter declares. A failed/malformed cleanup acknowledgement cannot produce
a successful candidate. This uses the documented
[native terminal cleanup API](https://learn.chatgpt.com/docs/app-server#clean-background-terminals).

Codex will acknowledge an interrupt while a foreground shell it started keeps
running; native cleanup is what actually stops it, and the probes check both
cancellation and same-session resume afterwards. This is not proof of arbitrary detached descendants or cleanup after provider/host
failure. Linux host-UID invocations use individual systemd services for
descendant containment; macOS process groups retain the escaped-group limitation.
See [execution ownership](execution-boundary.md#execution-ownership).

## Verification

[Native workspace tests](../tests/test_native_workspace.py) cover candidate
storage and private launch setup. [Codex transport](../tests/test_codex_app_server.py)
and [Claude stream tests](../tests/test_claude_stream.py) cover protocol identity,
completion and live-input correlation. [Runtime lifecycle](../tests/test_runtime_lifecycle.py)
and [world durability](../tests/test_world_durability.py) cover retained work and
acceptance.

The [native probes](../experiments/native_sessions/README.md) drive installed
providers through correction during execution, resume, child artifacts and memory
recall from Git. A passing probe is evidence about that provider version on that
machine, not a suite total and not proof that a deployed rhythm completed. Use
runtime readiness to accept an installation. Before moving real native histories
between versions, follow the [upgrade procedure](upgrading.md).

## Desk cognition policy

Optional `desk.provider` and `desk.profile` seed a new desk conversation through
the ordinary admission path, before its first native call. Omitted values inherit
`provider.family_order[0]` and `provider.default_profile`. The selected provider
must belong to the configured family order. An existing conversation keeps its
lineage: changing these defaults never silently retargets an active session.
Configured fallback providers still apply. Browser visitors cannot set either
field. A configured desk profile also suppresses the trusted inbox's per-message
profile hint; leave it unset to keep the phone ingress behavior.

For example, a desk can select `desk.provider: codex` and `desk.profile: fast`,
with `provider.models.codex.fast: gpt-5.6-luna`, once you have checked the
installed model catalogue and upgraded safely. That is a per-installation
override, not a generic model default, and no `gpt-6-luna` alias is supplied.

## Tool-free application calls

`CognitionRequest.text_only` and `RuntimeRequest.text_only` opt into fresh,
text-only native inference. Adapters advertise this capability; unsupported
adapters cannot receive such calls. The request rejects session reuse, native
owners, record checkouts, images, tool sockets, writable sandbox modes and live
input. Ordinary stewardship defaults and its retained-record behavior remain
unchanged.

The native workspace creates a private per-call home and working directory,
imports only native credential linkage, skips bundled skills and evidence
capture, and removes the home after process teardown even when the call fails.
`provider.native_credential_homes` optionally separates each provider's common
auth/refresh authority from its configured runtime seed. Claude uses that path
for secure storage and its refresh lock; Codex links its common auth file.
Credentials are never copied into per-call snapshots.

Audited native option/version guards remove tools before inference. Tool events
fail the call; a prompt asking the model not to use tools is not the boundary.
Installed-binary dummy acceptance verifies the model-facing tool inventory
against localhost endpoints. The LLMPsych bridge contract, kept in that private
instance, owns its HTTP admission, identity checks, configured models, output validation,
installation and acceptance procedure.

Text-only Claude requests with a token budget also send that budget as the
native provider's output-token cap, so the provider request is bounded as well
as the local stream meter. Their effective model comes from assistant message
metadata rather than the requested selection repeated at initialization, so a
native fallback is reported as the model that answered; a missing or changing
answer identity fails closed. Claude Code's own notices, assistant messages
from `<synthetic>` such as reaching the output-token limit, are not an answer:
a call answered only by one fails naming the notice. Both apply to the `claude`
family; GLM runs the same CLI against its own endpoint and keeps its own model
report and output default. Ordinary agent calls keep their existing
model-selection behavior.
