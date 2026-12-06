# Perdura architecture

Perdura is a single-host, event-driven personal Agent runtime. Instance
administration, durable user Context and replaceable Agent execution have
separate authorities. An accepted Command appends immutable Messages and
atomically materializes its writer's frozen current state in scoped SQLite.

This page is the discovery map. Responsibility pages own detailed contracts.
Durable state is separated into an Instance and Contexts. Runs and Steps are
execution records within a Context.

## Ownership and runtime

| Concept | Owns | Does not own |
| --- | --- | --- |
| Instance | Host administration, artifact Catalog, credentials, provider configuration and Context provisioning directory | A user task or execution namespace |
| Context | The Agent: one goal, arguments and optional Python return shape, its current goal outcome, declarations, messages, references, Work, submitted results, execution records, conversation and Step sequence, namespace, private directory, cache and Python environment | A process, or a conversation, namespace or environment a child or reference inherits |
| Message | Directed text/files and their canonical sender, Channel, reply edge, delivery and input-consumption evidence | A replacement goal or an Agent reply schema |
| Execution | Internal evidence from one actionable wake to one stop: wake provenance, frozen authority, Step links and ending | A caller-visible object, goal, arguments, return shape or function result |
| Step | One recorded Agent/code execution transition and its evidence, numbered by its place in the Context's conversation | Another progress ledger |
| Python residency | Replaceable Agent/model/sandbox and live execution handles | Durable identity, history or recovery authority |

Contexts use one local declaration representation at every depth. Single-parent
containment supplies lineage, not runtime placement or a required tree-shaped
user interface. Each direct child of Personal is a user workspace root; its
subtree shares that root's directory and memory by default. A workspace created from
the Dashboard or through public Context creation may record an existing Host
folder as that directory, with its memory
in the folder's `.perdura/memory/`; deleting the workspace leaves the folder.
Personal has no workspace, and sibling workspaces remain isolated. Each Context
records its layer (personal, workspace or child) at creation, and every role and
workspace reading uses that record, never the Context's depth. Context namespaces and
conversations stay independent. A shallow explicit reference names exported content; it does
not import policy, transcripts, mutable residency or implicit read permission.
The Context's arguments and optional return shape are fixed at creation. The
operator may revise the goal text; an explicit return or `RunFailed` settles the
current goal; a later revision or actionable message makes it pending again. The open
Context can still receive messages and reply.
Each execution reads and extends the same conversation. Every return, suspend,
pause, failure or cancellation ends that execution; the next actionable wake
freezes current authority. Execution names are automatic Dashboard metadata,
and people rename Context titles. Neither is prompt input. Closing a Context
still closes every open Context below it, and a Context is CLOSED only once all
of them are; no open Context has a non-open ancestor. People archive and restore
workspaces: those operations close and reopen the workspace and the agents that
archive closed.

`InstanceActor` serializes Instance writes. `ContextActor` serializes one
Context's writes. Both use the same stateless command processor and storage
transaction. `ContextSupervisor` opens writers lazily and independently
quarantines unavailable owners. `ContextExecutionSupervisor` owns independent
execution loops, each of which dispatches committed Steps into replaceable
`PythonRuntimeActor` residency. A Context admits at most one mutating execution;
different Contexts can execute independently.

An ordinary Context writer fault preserves its store and does not fault
siblings or Instance administration. Explicit recovery opens a new Host and
supervisor lifetime; there is no automatic writer-retry loop. An Instance writer fault
makes administration unavailable for the process lifetime, while process
liveness and diagnostics remain separate. See [Runtime model](architecture/runtime-model.md).

## Canonical state and storage

Cross-layer identities live in `perdura.primitive.identities`. Immutable
Message and MessageDefinition contracts live in `perdura.abi.notice`;
execution and syscall boundary values live in `perdura.abi.execution`.
There is no parallel event envelope, task-event database or chat database.

The Instance directory records provisioning intent. Creating and acknowledging
its Context store is an idempotent recoverable protocol, not an atomic
transaction across databases. Physical layout is independent of containment:

```text
<instance>/_instance/db/domain.db
<instance>/contexts/<sha256(context_id)>/domain.db
<instance>/contexts/<sha256(context_id)>/shared/        # me.agentdir
<instance>/contexts/<sha256(context_id)>/media-inputs/
<instance>/contexts/<sha256(context_id)>/runtime-state/       # Plugin artifact markers, never Agent-visible
<instance>/_instance/cache/context-runtime/<sha256(context_id)>/...
```

A Context's bytes are of two classes. State lives under its Context root (log,
executions, Steps, workspace, private directory, media inputs, memory and its Python
environment) and only explicit operator deletion removes it: ordinary deletion
requires a CLOSED subtree; damaged-workspace deletion requires confirmed
quiescence, complete reference checks and a verified retained backup. The directory then keeps an
identity tombstone and the provisioning Message becomes one. Cache lives under
the Instance cache root and is reclaimed by its one lease rule, at store open
and when a closing Context releases its residency. See
[Workspace archive, restore, and retained reads](architecture/archive-retention-and-restore.md).

Only the owning writer changes canonical records. Observation reads may update
the bounded derived execution projection table in the Instance store through its
serialized connection; it is excluded from history and Actor recovery.
Append, receipt, changed current-state
records and state-root advance commit together. Recovery validates materialized
current state and its high-water position; it never rebuilds state by replaying
history. Context state retains exact Plugin definition pins as immutable
identity evidence for committed records. Those historical pins do
not retain executable package artifacts: recovery loads exact packages only for
current live bindings and nonterminal execution snapshots. Settled Plugin Message
history remains readable through the definition-independent raw-history path.

Each persisted format carries an explicit revision. Revision 1 is the first release format: the current SQLite revision and upgrade baseline are both 1, with no registered
upgrade steps. Exact current shape validation refuses incompatible
sources even at the same revision; a Catalog package whose stored manifest the
running build rejects refuses only that package. The adjacent-step framework remains for
future upgrades; unsupported revisions are refused without modifying source. A release
ships the format of its exported tree. Incompatible changes after publication require
an explicit decision with a migration.
Layout builders are the only path authority. Only Instance creation and Host
start validation create the Instance root and its fixed directories; while a
Host holds them no writer recreates one, so a removed root stays removed and
the write fails. See
[Startup and configuration](architecture/startup-and-configuration.md),
[Event log and storage](architecture/event-log-and-storage.md) and
[Current state and recovery](architecture/current-state-and-recovery.md).

## Declarations, capabilities and authorization

The lineage resolver starts with the current Instance settings as defaults and
applies Context declarations in root-to-leaf order. The nearest Context
declaration wins for each field; an execution freezes the resulting values at
admission, and later Instance edits affect later admissions only. Context
origins retain their exact Context/revision. Local settings, Plugin bindings and
disablements, secret references and permissions have typed
representations. Permission decisions retain their own algebra; inheritance is
not a generic dictionary merge. An execution receives an admitted snapshot and
capabilities, not a new configuration layer. See
[Startup and configuration](architecture/startup-and-configuration.md).

Object requirements use READ or READ_WRITE. A sandbox leaving is decided by
the sandbox mode and the approval policy. An account and a counterpart are
authorization objects on the same approval card, not a sixth leaving: an
explicit revocation wins and names its writer, then a positive grant of that
exact object or the requesting Context's current authenticated-setup proof
authorizes it. Absence asks and the original operation waits. The card and
that wait are one admission. A request that has not started, and is not linked
to a card, is not resumed. A later exact requirement replaces the recorded
wait before the provider runs. Distinct operations are not replacements.
Two dispatchers cannot both enter the provider for one operation. A denied or
cancelled missing grant can be reconsidered on that card for later work only;
the stopped attempt stays stopped. Every blocker stays visible. A conflicting
object is shown and is not applied; checking the current rule decides on the
facts it shows then. Authenticated ownership
is the selected enabled profile, the admitted credential mapping, and the
current revisions of this Context. A sandbox mode,
an always-allow entry, and an all-objects grant do not authorize an account.
Continuing grants inherit through lineage; task grants stay on their requesting
Context and current goal. A leaving under on-request records or reuses one
approval and the work waits. A call made by a Step's code waits until the
syscall reserve before that Step's compute deadline; then its Step ends as
waiting for approval, the Context sleeps and the card stays pending, and the
answer wakes the Agent without replaying the call. Never posts one card that does not wait, then
refuses. A changed provider proof, an ambiguous identity, a closed Context,
or a non-delegable role is a structural refusal, not a card. Providers freeze
actual targets before authorization, and native admission records preserve
source evidence rather than granting ownership. See
[Tool execution](architecture/tool-kernel-execution-model.md).

Instance admission owns Plugin artifact bytes and credential material. A Context
owns its bindings and authorized local declarations. Effective Plugin resolution
uses admitted immutable artifacts and explicit lineage; removal waits for all
live Context bindings and nonterminal executions to release the exact package, while
settled history does not retain its bytes. Agent principals cannot write
operator-owned security inputs. Export references never grant access by
themselves. See [Plugin system](architecture/plugin-system.md),
[Secrets and credentials](architecture/secrets-and-credentials.md), and
[Agent-visible tool surfaces](architecture/agent-visible-tool-surfaces.md).

## Agent interaction and execution evidence

`workspace.open(goal, *, files=None, folder=None, model=None)` opens a direct
child of Personal for a distinct continuing or coordinated project goal, on an
existing Host folder the person approves on a card and with a configured model
when asked. Personal delegates the
requested goal and its purpose. The workspace decides how to reach it.
Personal handles bounded
requests through delivery; output format does not determine ownership.
Anything kept going beyond the current exchange, a reminder, a recurring brief
or a watch included, is its own workspace: Personal subscribes no events, and
subscriptions belong to workspaces and their children.
Only Personal has workspace.open/list and operates its workspaces as the
person does: reopen, rename, revise, cancel a subscription and, on the
person's card, delete. The instance module, each change on the person's
card, is Personal's too. An
Agent ends its goal with return or `RunFailed` and never closes itself; close,
cancel and pause act on descendants. Perdura reclaims a workspace whose goal
returned once nothing in it runs, holds open work, subscribes, listens, waits
on the person or serves an app; an open browser does not keep it, and the reclaim closes it.
A message reopens a reclaimed workspace without its pages. Personal's goal never settles: its
return ends a turn.
workspace.settings, workspace.plugins and
workspace.secrets expose role-filtered management of the caller space. Worker Agents use
`agents.create(goal, *, args=None, returns=None, files=None)` to create a child
sharing their workspace while `subagents_enabled` is true, which is the default;
`await child.result()` reads its typed goal outcome. `perdura settings set --subagents-enabled`
/ `--no-subagents-enabled` and the Dashboard execution field `execution.subagents_enabled`
state the instance value. A context declaration replaces it by ordinary nearest-wins
resolution. The admitted value is frozen with the run. When it is false, the effective
catalog and manuals omit `agents.create`, its signature and description, and the
agents-module creation teaching. `AgentHandle` send, result, deliveries, fetch, cancel, pause, resume,
close and history stay, as does Personal `workspace.open`. A running child is not
cancelled. A new function call creates a new Context. One catalog availability condition controls
both prompt membership and call admission by role and implicit caller scope. `agent.send(message)` addresses an existing
Context, and the received message's `reply(text, files=...)` answers through its
Channel. Agent Context controls act on the work current when the owning Actor processes the command. Operator controls retain explicit revision protection.
Executions have no Agent, Public HTTP or SDK creation/control surface; opaque
execution keys occur only in Dashboard read-only evidence. Instance
administration remains explicit.

Communication and execution are distinct projections of the same canonical
state. Endpoint, Channel and Message identities are distinct. Durable Context
endpoints preserve parent/child communication after an execution settles. Reply edges,
sender attribution, inbox delivery and exact Step input remain canonical facts,
not UI deductions. External transcripts can be imported as ambient Channel
history without becoming a wake-up, namespace or prompt history automatically.

A typed `return value` validates and completes the Context goal once;
`raise RunFailed(reason)` fails it and the creator's result read raises.
A Context without a return shape ends current work with valueless `return`;
that return completes its goal without a value. It may reply then return in
one block. Unread local print/show output still
holds return, while unread message reservations do not. Goal outcomes are
separate from text/file replies and execution endings. WorkItem
completion with files records an immutable deliverable version atomically with
its phase change, independently of a Channel. Versions belong to WorkItems;
reopening through start keeps earlier versions. A generated file or successful
Step is not automatically a result. A normally completed Step ending in a bare
variable expression records that its value was discarded and that it did not
return; the guide neither reads the value again nor completes the goal. Dashboard workspace results aggregate the
latest WorkItem versions from the root and descendants, preserving each owner
and source cursor without copying facts. Work records Agent-authored progress and completion,
including ordinary progress. Without a return shape, reports tell the
Requester what they need to know or decide: a usable result and how to open
it, a change that affects them, an unresolved problem, a decision only they
can make with its background and options, or a requested reminder. Everything
else stays in the Agent's records. WorkItem
completion records the Agent's claim that the acceptance conditions are met
without independently verifying them.

Prompt context is a projection of committed inputs, admitted declarations and
recorded Python observations. Retained Provider turns replay their recorded
content; compaction never becomes another durable task-state authority. The
Capabilities catalog and `man()` derive from the same registered tool contracts.
Code, mailbox and observation history remain cursor-paged reads.

Steps record executed code, tool calls, Operation evidence, prompt snapshots and
namespace-generation references. Step Detail reads those records; it does not
infer completion, code or timing from streamed prose. A hard-cancelled Step
records Host-derived execution evidence without requesting another executor
report. Restart settles interrupted Steps and restores referenced values and
Handles without executing historical Python.

Filesystem mutation capture and grounded-write checks retain their declared
Python interception boundary and configured capture limit. They do not cover
subprocess or C-extension writes. External effects use canonical Operation
identity and receipts; an unknown outcome is not silently retried as a new
effect. Deadlines, cancellation, process ownership and settlement remain
independent of UI progress. See the responsibility pages below.

## HTTP, UI and live observation

| Plane | Prefix | Authority |
| --- | --- | --- |
| Public | `/api/v1` | Programming protocol and generated Remote SDK |
| Dashboard | `/ui-api/v1` | Generated GUI client |
| Ingress | `/ingress/v1` | Authenticated provider callbacks |
| Bridge | `/bridge/v1` | Capability-bound Plugin ports and assets |
| Host | `/dashboard/*`, `/health` | Packaged assets and process liveness |

A DTO, router and generated client belongs to exactly one plane. Public and
Dashboard requests authenticate through the same resident Instance credential
authority on loopback and Serve alike. Public requires Bearer; Dashboard also
accepts its persistent browser session cookie, bound to the current token.
Host routing and origin admission confer no identity;
Ingress and Bridge retain their provider and capability credentials. The
same-origin and packaged-native-origin rules remain enforced at their owning
boundary. Token possession grants no dangerous sandbox capability.

The backend exposes Context-owned reads and writes, goal results and messages,
Step evidence, canonical request responses and explicit Plugin application ownership.
Only the Dashboard exposes internal execution records and their opaque keys.
An embedded application is bound to an authorized Context; its assets or visual
location do not grant authority. Workspace Apps use trusted page kinds or bounded
page files in an opaque frame. Both use the same declared command ports and
workspace shell boundary. The frontend renders backend projections and
keeps navigation/preferences separate from canonical domain state. Generated
contracts are produced from the backend schema authority, never edited to hide
an integration mismatch.

The personal product shell presents Context work independently of Instance
administration and execution records. Home groups current state and pending
decisions by workspace. Receipts reads Work items by recorded dates across
workspaces, and a workspace's Overview reads its own Work items. Dated reads
use kept Context receipt facts. Receipt events and Step activity select
the rows. Step settlement, measured active intervals and inference
settlement determine the displayed figures. Channel read positions
track unread messages, and viewed result and receipt versions track unread
deliveries. Activity exposes paged records and execution/Step references.
Search groups workspaces, Work items, the person's conversations with an
Agent and files, newest first, from current state and kept receipt facts; it
reads no history.
Event subscriptions show their continuation conditions, optional names and
next timer firing time.
Context events use the shared `eventsQueries.ts` readers and `EventFireRow` for committed firings;
navigation carries the recorded event, Context, execution and Step identities.
A delivered file's result belongs to its delivering Context and canonical
actual path. WorkItem completion records result versions, which Overview and
Receipts link from the owning Work item. Messages carry immutable Resource
attachments. A delivery announcement attaches the Resources of its exact
completed versions.

WorkItem dialogs show plan conditions, prerequisites, results and recorded Step links. Canonical code, tool attribution and cited Message evidence remain in Step detail. See
[Work review](architecture/context-work-review.md) for rendered ownership.

Log-advance notifications and invalidation streams are disposable live hints.
Clients read canonical projections with their recorded cursors and identities.
Neither an open stream nor a browser cache owns recovery or proves an execution ended.
Dashboard source and packaged assets follow the checkout-bound build authority;
a copied bundle cannot stand in for genuine frontend/backend acceptance.

## Responsibility index

Start with this map, follow the page owning the affected boundary, then trace
its production and test implementations.

| Responsibility | Detailed authority |
| --- | --- |
| Startup and Instance configuration | [Startup and configuration](architecture/startup-and-configuration.md) |
| Actor ownership, quarantine and residency | [Runtime model](architecture/runtime-model.md) |
| Concurrent initialization, resource ownership and stability evidence | [Concurrency and stability](architecture/concurrency-and-stability.md) |
| Storage transactions and generation admission | [Event log and storage](architecture/event-log-and-storage.md) |
| Restart and current-state recovery | [Current state and recovery](architecture/current-state-and-recovery.md) |
| Execution lifecycle | [Context execution](architecture/context-execution-model.md) |
| Sandbox execution, effects and namespace generations | [Code-act execution](architecture/code-act-execution.md) |
| Syscall admission and tool dispatch | [Tool execution](architecture/tool-kernel-execution-model.md) |
| Agent prompt and retained observations | [Context lifecycle and data plane](architecture/context-lifecycle-and-data-plane.md) |
| Fact visibility and mailbox transformation | [Fact-to-mailbox pipeline](architecture/fact-to-mailbox-notice-pipeline.md) |
| Agent tools and provider backing | [Tool surfaces](architecture/agent-visible-tool-surfaces.md), [Backing contracts](architecture/tool-runtime-backing-contract.md) |
| Plugin admission, bindings and removal | [Plugin system](architecture/plugin-system.md) |
| Provider/gateway onboarding and reconnection | [Communication topology](architecture/communication-topology.md) |
| Channel delivery and replies | [Messaging and delivery](architecture/messaging-and-delivery.md) |
| Model capabilities and inference | [Provider capability](architecture/provider-capability-and-inference.md) |
| Events and schedules | [Event system](architecture/event-system.md) |
| Files and workspaces | [Files and workspaces](architecture/files-and-workspaces.md) |
| Public, Dashboard, Ingress, Bridge and Host | [HTTP planes](architecture/http-planes.md) |
| Dashboard source and served assets | [Dashboard build and delivery](architecture/dashboard-build-and-delivery.md) |
| Dashboard navigation and browser-local state | [Dashboard state model](architecture/dashboard-state-model.md) |
| Work review and Step evidence | [Context work review](architecture/context-work-review.md) |
| Credentials | [Secrets and credentials](architecture/secrets-and-credentials.md) |
| Diagnostics, telemetry and health | [Diagnostics, telemetry and health](architecture/diagnostics-telemetry-and-health.md) |
| Retention, archive and restore | [Archive, retention and restore](architecture/archive-retention-and-restore.md) |
| Installation, release and rollback | [Installation, release, upgrade and rollback](architecture/installation-release-upgrade-and-rollback.md) |
| Selection, validation and receipt reuse | [Validation and receipts](architecture/validation-and-receipts.md) |
| Public contributions and integration | [Contribution workflow](architecture/delivery-protocol.md) |

## Repository and contribution authorities

`packages/perdura-abi` owns boundary contracts, `packages/perdura` owns the
runtime, and application packages compose clients and entrypoints. Dependency
direction is declared by the exact direct-import contracts in `pyproject.toml`
and enforced by `lint-imports` in the shared static gate:

| Namespace | Permitted direct Perdura dependencies |
| --- | --- |
| `primitive` | None |
| `abi` | `primitive` |
| `contracts` | `primitive`, `abi` |
| `kernel` | `primitive`, `abi` |
| `app` | `primitive`, `abi`, `contracts`, `kernel` |
| `infra` | `primitive`, `abi`, `contracts`, `kernel`, `app` |
| `plugins` | `primitive`, `abi` |
| `sdk` | None; generated wire contracts are independent of runtime imports |
| `api.http` | `primitive`, `abi`, `contracts`, `app` |
| `cli` | `primitive`, `abi`, `contracts`, `app`, `sdk` |
| `bootstrap` | `primitive`, `abi`, `kernel`, `app`, `api.http`, `infra`, `plugins` |
| `cli.composition` and `__main__` | All listed owners except `api.http` |

Infrastructure implements application-owned ports and consumes their boundary
values, so `infra` may import `app`; `app` cannot import `infra`. The outer
bootstrap and CLI composition roots construct services and bind adapters.
Infrastructure does not construct application use-case authorities. The
`cli` row names the non-composition CLI modules enumerated by the contracts;
the composition row has its own wider boundary. Indirect imports are allowed
through the declared direct edges. The table describes those contracts and
does not introduce a second dependency checker.

There is one Host, storage implementation, test execution and delivery
authority.

- [Decision constraints](architecture/decision-constraints.md): durable don'ts
  and the rule that reopens one.
- [Contribution workflow](architecture/delivery-protocol.md): fork pull
  requests against `main`, focused validation and maintainer review.
- [Decisions](decisions/README.md): decision records, where present, and
  discovery of the log.
- [Agent entry](../AGENTS.md): what an Agent reads before changing the
  repository, and the `docs/development/` page for each kind of change.
- `tools/perdura_development/config/test-gates.toml`: test sections and the
  declared validation script authorities.
- `Justfile`: targeted validation and static-check recipes.
- `mise.toml`: contributor and CI toolchain.

Passing a component test or writing an architecture page is not evidence of
completed integration. Hosted CI validates the complete proposed tree.
