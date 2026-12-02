# Fork it. Give it a world. Let it work.

Steward is opinionated about authority and deliberately indifferent to your application
stack. The agent works; the controller accepts. Git holds the work. Your repository's
gates decide what can land. Your chosen release system decides how that commit reaches
users.

This guide picks up where the [README](../README.md) leaves off: you have cloned it,
watched `steward check` refuse your laptop, and want a steward that does real work on a
real host. It ends at a first task you can actually believe. Upgrading an instance that
already runs is a different job: see [upgrading](upgrading.md).

## Fork it first

Fork this repository and install from your fork. Your steward can then propose fixes to
the harness that runs it as ordinary tasks against its own repository, and you decide
what comes home upstream.

```sh
git clone https://github.com/YOUR-OWNER/steward.git steward-harness
cd steward-harness
uv sync --extra dev
uv run --extra dev python -m pytest -q -p no:cacheprovider
```

The suite takes a few minutes and runs against fixtures and a scripted provider. On
macOS the Linux identity tests skip, which is honest, not green.

## Take the tour

With Docker Compose available, run a real daemon against the bundled fake Bot API and a
scripted native CLI:

```sh
ACCEPT_PROJECT=my-first-steward SELFTEST_PROJECT=my-first-steward-selftest \
  FAKE_PORT=8099 sh scripts/follow-through-acceptance.sh
```

No Telegram or model credentials needed. A message goes in, a reply comes out, the
accepted world gets edited, a task asks a question, the answer resumes it, the work
publishes through a gate and the resulting revision is checked. All of it in disposable
fixtures. The runner recreates its named projects **and volumes**, so pick names you do
not mind losing. [The follow-through environment](follow-through-environment.md) has
inspection commands, and explains where its service adapter differs from real systemd.

It is the executable tour. It is not your production installation, and a green run is
not evidence about your host.

Your fork is where you contribute from, not where harness fixes should live. Keep your
instance in configuration, installed drivers, procedures and instance files, and send
harness changes upstream as pull requests. A fix carried only on a fork's diverged main
is stranded there, and every one makes the next upgrade more expensive. A change
belongs upstream when it fixes a reproducible generic failure or adds a broadly useful
capability, keeps provider neutrality and the controller/agent credential boundary,
brings evidence or a regression test, and imports no single organisation's policy.

## Choose who deploys each repository

Decide this before you write any YAML, because the answer changes what you configure and
what stays where it already is.

| Existing release path | Harness configuration | Release owner |
| --- | --- | --- |
| Service on the controller's Linux host | Repository `gates` plus a named target bound to an installed systemd driver | Installed release driver, systemd and exact-revision health check |
| GitHub Actions on a branch push | Repository `gates`; bind a target driver for external convergence | Existing workflow and its deployment target |
| Vercel Git integration | Repository `gates`; bind a target driver for external convergence | Connected Vercel project |
| Another platform triggered by Git | Repository `gates`; bind a target driver for external convergence | That platform's configured integration |
| PR-only, tag-only or manual release | An explicit integration decision is still needed | Preserve the existing owner; do not pretend a main push completes it |

The current publisher pushes the gated revision directly to `default_branch`. It does
not open PRs, mint release tags or dispatch arbitrary deployment APIs. A branch rule
requiring a PR cannot be satisfied by a YAML switch that does not exist, and the fix is
not to remove the branch rule: do not relax branch protection to get onboarding green.
If that is your release path, the integration is still an open decision and this guide
will not close it for you.

The [deployment guide](automatic-deployment.md) shows both native and Git-triggered
release paths. The [onboarding skill](../skills/org-onboarding/SKILL.md) can inspect an
organisation, produce the supported configuration per repository, and name the specific
external setup still missing.

## Install one real steward

Production is a Linux controller and a separate execution account. The controller may
start out running as root. Models must not, ever, and no amount of convenience changes
that.

Install a reviewed harness revision under a controller-owned path such as
`/opt/steward-harness`, then run `uv sync --frozen` there as its owner. The source, venv
and parents must be readable and traversable by the execution account, because brokered
Python helpers run that interpreter. Keep the source controller-owned; managed task
checkouts live elsewhere.

For a **new** Linux account and empty installation, provision as root:

```sh
useradd --create-home --shell /bin/bash steward
install -d -o root -g root -m 0700 /etc/steward /var/lib/steward-controller
install -d -o steward -g steward -m 0700 \
  /home/steward/work /home/steward/world /home/steward/repos \
  /home/steward/native /home/steward/native/claude /home/steward/tmp
install -d -o root -g steward -m 0750 /var/lib/steward-inbound
```

Install one supported provider CLI at a stable executable path. Authenticate it as
`steward` using the **configured native home**, not root's personal login — a session
that lives in the wrong home is a session the steward cannot resume. For Claude, set
`CLAUDE_CONFIG_DIR=/home/steward/native/claude` during login; for Codex, use its
configured `CODEX_HOME`. Follow [native runtime setup](native-provider-runtime.md).
Enable only providers you actually provisioned, because `check` cannot prove an
authenticated turn and will happily pass a provider that has never spoken to anyone.

Create an agent-owned Git repository for each managed remote. Public repositories can be
cloned as `steward`; private repositories need read-only source access or
controller-provided objects. The controller's Git identity needs the authorized push
capability and trusted host keys. Do not copy its write key, token or SSH agent socket
into the agent account — that single shortcut collapses the entire boundary this layout
exists to create. Each remote needs an existing default branch with at least one commit.

Initialize the world as `steward`, with a first commit containing a short `README.md`
and `docs/README.md`. State who the steward serves, what it owns, which repositories it
may work on and what good evidence looks like. This is orientation, not authority: it
tells the steward what it is for, and it grants nothing. Grants live in controller
config. Do not put credentials in the world.

Every turn's orientation line points the session at `AGENTS.md` and `README.md` in its
workspace, then at the charter (`CHARTER.md`, or `rules.md`) and `docs/README.md`.
Keep the charter to what holds in every setting. To describe one setting, add
`<TRANSPORT>-CHARTER.md` beside it, named for the transport in capitals:
`TELEGRAM-CHARTER.md`, `DESK-CHARTER.md` or `RHYTHM-CHARTER.md`. When that file exists
at the workspace root, the orientation line of a turn on that transport names it as
the description of where the session is; when it does not, nothing is added. The
filename is the whole convention. The harness reads none of these files, lists no
settings, and a repository task, which has no transport, is pointed at none.

Procedure instructions and target drivers are authority, not content, so install them
outside every model-writable root; see [targets and deployment](automatic-deployment.md).
There are no default rhythms. Nothing recurs until you configure it, and
[give it a body of work](ongoing-work.md) explains how.

Create a Telegram bot and place its token in `/etc/steward/telegram-token`, owned by
root with mode `0600`. Use the actual numeric chat and allowed user IDs. The allowed-user
list must be explicit; there is no wildcard, deliberately. Topic `0` is the general
conversation where no forum topic is used.

Copy [config/steward.minimal.yaml](../config/steward.minimal.yaml) to
`/etc/steward/steward.yaml` and replace the example remote, IDs and gate with the
repository's actual values. It selects one provider, one world, one Telegram
conversation and one repository. The annotated [full
example](../config/steward.example.yaml) adds incident policy, product adapters and
named target drivers. Keep only the pieces the installation actually uses; every block you
paste in hopefully is a block you will later debug.

That minimal file describes a publishing steward: a finished task can land on `main`.
Omitting `targets` means the harness will not stage a host release — it does not mean
nothing happens, because a connected remote platform may still deploy that push.

Gates run in the task's integration environment, so install its toolchain and use the
repository's real reproducible install, test and build commands. Do not copy the
illustrative npm gate into an unrelated stack. Gates must leave committed input and HEAD
unchanged; a gate that mutates the tree is gating something other than what gets pushed.

Protect the config as root-owned `0600`. Check it using the installed service
interpreter, not your shell's:

```sh
/opt/steward-harness/.venv/bin/steward check /etc/steward/steward.yaml
```

Fix the reported boundary or prerequisite. Do not add sudo to the execution account;
that is not a fix, it is the deletion of the thing being checked.
[Execution identities](execution-boundary.md) explains path ownership, private Git and
inbound media. A schema-only check is useful while you are still writing config, but it
cannot replace this host check.

## Keep it running

Install `/etc/systemd/system/steward.service` as root:

```ini
[Unit]
Description=Steward Harness
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=root
WorkingDirectory=/opt/steward-harness
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/steward-harness/.venv/bin/steward run --config /etc/steward/steward.yaml
Restart=on-failure
RestartSec=5
UMask=0077
# The controller drains running turns on SIGTERM. Signal only the main process,
# and give the drain time to finish.
KillMode=mixed
TimeoutStopSec=1300s

[Install]
WantedBy=multi-user.target
```

A controller that cannot write its state has no way to record a failed start.
The unit stops after five starts in five minutes. Set `OnFailure=` in the unit's
`[Unit]` section to your installation's host alert unit, using a channel that
works while Steward is down. After restoring storage or permissions, run
`systemctl reset-failed steward && systemctl start steward`.

```sh
systemctl daemon-reload
systemctl enable --now steward.service
journalctl -u steward.service -f
```

Supervision belongs to systemd, not to the harness: an unexpected worker fault
propagates out and exits the process, and `Restart=on-failure` is the recovery
mechanism.

On `SIGTERM` the controller stops taking work and drains what is running, so an
in-flight turn can reach durable acceptance. `TimeoutStopSec` bounds that wait, so
set it longer than your longest turn, and a unit "deactivating" for several
minutes is the drain doing its job, not a hang.
`KillMode=mixed` sends the signal to the controller alone; the default,
`control-group`, signals every process in the unit at once and defeats the drain.
Check `KillMode` before you believe any drain.

This controller service is separate from your application's service. A
self-deploying harness starts through its release pointer and uses the installed
systemd driver with a separate supervisor unit; see
[targets and deployment](automatic-deployment.md). A fixed bootstrap path does not
become self-updating just because its source repository is managed.

A few host facts that are easy to get wrong:

- A long `deactivating` is the drain, not a hang. Restarting to "unstick" it cuts the
  drain short.
- A timer can be enabled and active with no next firing: `OnBootSec` plus
  `OnUnitActiveSec` has nothing to count from until it has run once. Use
  `OnCalendar`, and check `NextElapse` in `systemctl list-timers`, never
  `is-enabled`.
- Anything outside the harness that runs Git as root inside agent-owned storage —
  a monitor, a guard, an operator shell — can corrupt it. A root `git status`
  rewrites the index; a root-created `objects/xx` directory makes roughly one object
  write in 256 fail, which looks like random flakiness. Read as the agent identity,
  or with `git --no-optional-locks` and plumbing. Repository config can also run
  code (fsmonitor, hooks, filters), which is one more reason root never opens it.
- Scope any ownership repair. A `chown` must never reach controller-private paths;
  afterwards check that the agent still cannot read the state database. Task-lock
  files are controller-owned by construction.
- A paused steward looks exactly like a healthy idle one. When nothing is
  happening, check pause first.

See [automatic deployment](automatic-deployment.md#operating-the-installed-driver) for
the self-deploying driver.

## Prove the first useful task

Send a normal Telegram message and verify both the reply and the accepted world edit.
Then request a small authorized repository change. Watch the task's checkpoint, green
gate, published SHA and returned result. If the repository deploys, inspect the release
system's result and the running application too.

A checkpoint notice means saved work. `done` means landed work. They are different
claims and the harness is careful to distinguish them, so you should be too.

Before you depend on unattended repair, exercise an `ask`/answer continuation and a red
gate in a repository you are willing to break. For native host deployment, also prove
unhealthy-release rollback — a rollback path you have never run is a rollback path you
do not have. Record the revision, service identity, command or message, and observed
outcome, because a memory of a working journey is not evidence of one.

Then read [where it actually is](../README.md#where-it-actually-is). It lists the current
limits a new installation must not mistake for guarantees.

## Use the onboarding skill

The fork includes [skills/org-onboarding/SKILL.md](../skills/org-onboarding/SKILL.md).
Ask your setup agent to read that file and onboard the named organisation or
repositories. It is an operator-side setup skill: it writes controller config and
inspects release ownership, which is why it is kept separate from the native commit and
Git-reconciler skills loaded into untrusted task sessions.

Example request:

> Read skills/org-onboarding/SKILL.md and onboard our three repositories onto
> the new steward host. Keep the web app on Vercel, the API on its existing
> GitHub Actions release, and the worker on host systemd. Generate the config
> and verify each authorized path; report any missing grant or unsupported bridge.

The skill ships with the fork and uses that checkout's schema. If you install it in your
agent's personal skill directory, keep the harness checkout available and name it in the
request, so its documentation and schema can still be inspected rather than guessed.
