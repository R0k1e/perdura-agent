# Tool execution model

## Responsibility boundary

This document owns visible callable declaration, permission enforcement,
operation dispatch, and Tool/Handle execution backing. Resident process and
CodeRun ownership remain in [Code-act execution](code-act-execution.md).

## Public contracts and authoritative state

An agent-visible callable is declared by one `ToolSpec` or `HandleSpec`. Its
execution provider is registered on the same plugin tool surface, so the public
contract and executable implementation cannot drift into separate registries.

The Dashboard user channel uses the native `ChannelHandle` declared by
primitives, with `person_present` set. Its identity is the actual channel and owning Context; the Host
checks the execution's responsible endpoint and channel membership when executing a
send or interaction. Sandbox bootstrap resolves that declared Handle through
the same registry as other native Handles. It does not require an optional IM
session type or synthesize IM transport metadata for the native channel.
Recorded execution contexts retain their existing snapshot shape; constructing the
native Handle consumes only its channel and owner identity. Changing an
ephemeral bootstrap class parameter does not authorize changing recorded data.

Tool calls cross the sandbox boundary as typed syscall requests. Every Plugin
contribution — a kernel operation as much as a provider spec — is stored against
the owner scope that contributed it, so host dispatch resolves the requested
name along the caller Context lineage, then Instance, and selects the operation
of the nearest owner that provides it. Inference resolves the same way: an
Inference and a model tool reach the provider package their Context lineage selects, and
the
inference service cache is keyed by the registration that answered rather than
by the model id. Instance configuration surfaces — the Catalog, the options
catalog, setup, diagnostics and account usage — resolve at Instance scope
because they describe the Backend itself. That is
the same order that resolves a Plugin binding, so the version a scope bound is
the version its syscalls reach. Dispatch selects the operation's typed preparation before entering its provider.
`VFSDispatcher` requires a registered `EffectPreparation`; raw arguments must be a
JSON object and the preparation produces a `PreparedEffectPort`. Structural
admission runs before preparation. The prepared effect retains a closed frozen
provider-input model, its executor, canonical object requirements, target evidence
and Host-derived ownership defaults. The dispatcher authorizes those requirements
through the kernel context's `require_permissions` before acquiring the provider limiter
and invoking the packed effect under its declared deadline. Owned preparation
resources are released when dispatch ends.

Object permissions have one implementation. `perdura.infra.runtime.object_grant`
resolves the requirements of an account, counterpart, channel, MCP server or
browser workspace once through `grant_objects` and returns a `GrantedObject` or a
closed `Refusal` that carries the original refusal; `grant_with_approval` is the
single wait loop that ends the hold, waits for a card's decision and grants
again. The kernel context's `require_permissions`, the recorded call, network
admission and the Web transfer operation all return that capability. A driver
that acts on a connection takes it as a required argument rather than resolving
again; later checks are named boundaries: delivery execution, setup completion,
the MCP session lock and background traffic, and a browser page whose URL
changed.

`resolve_context_permissions` resolves admission and live rechecks against the
instance sandbox mode, approval policy and network switch, with any explicit run
override. Requirements retain their actual typed target and access level. The
resolver classifies the five sandbox leavings; ordinary allowed work needs no
object-rule grant. Stored filesystem, service and endpoint rules are not a second
sandbox authority. Account and counterpart authorization remains separate: an
exact operator grant or the requesting Context's current authenticated-setup
proof authorizes that object, and an explicit revocation refuses it and names
the writer. Neither full access, an Always-allow entry nor an all-objects rule
grants an account or counterpart. A missing account, counterpart, or other
requestable domain object uses the same approval card and original-operation
continuation. It does not become another sandbox leaving.
[Code-act execution](code-act-execution.md) describes the resolver, filesystem
projection and transport boundaries.

Providers prepare the actual target from Host-owned state before requesting its
requirements. For example, a held reply retains canonical mailbox sender and
Channel provenance; messaging prepares the actual account and counterparts;
Browser operations derive targets from the Host's held page/frame state; and
Plugin and MCP operations retain their selected binding or server identity.
Input preparation cannot perform the requested send, upload, install or command.
Any prerequisite Host read authorizes its own object requirement before reading.
After authorization the executor consumes the prepared input, with structural
and current-source checks at its effect boundary, rather than selecting another
target from mutable raw arguments.

Owned-resource requirements retain their exact source identities; callable and
module names do not confer authority. Secret materialization still derives the
actual binding at preparation and execution, and resource-owner checks remain
structural. The Context's Python environment is writable within its approved
roots, so `me.packages` lists, installs and removes there without a filesystem
leaving. Agent-selected index and source endpoints still obey the network switch.
Independent role, lifecycle, capability and exact resource-owner checks remain
structural refusals. Personal opens workspaces; workspace Agents and their
children create children and register their own subscriptions. A subscription
can deliver input only to its owner. Its action runs as a `subscription`
CodeRun whose calls check current object authority at the effect boundary.
The native Operations it issues belong to the subscription. Creating
an object does not grant access to a different object.

Ordinary persistent-session spawn records the invocation request and commits
the execution-start claim before admitting its argv to the shell queue.
Both `shell.spawn` and `session.spawn` default to 30 seconds. A caller may
state another duration or `timeout=None` for no limit. The shell measures the
command timeout from its Bash start frame.
The persistent receiver constructor accepts an explicit launch owner. A CodeRun
uses the source observation held at its claim. A subscription firing
holds Host source descriptors for its Context's workspace and Agent
directories. Both paths resolve workspace and dotenv access through the same
current file policy, compile the same native filesystem plan, and use the
same managed Bash launcher and invocation outcome recorder.

For an askable caller, an on-request sandbox leaving or missing requestable object records
or reuses one pending card of the same call, waits outside the coordinator lock, and continues
the original call after approval. Publishing the card and recording the wait
are one admission. Recovery resumes that operation only when the note is
present and the effect has not started. An unlinked request is treated as
never started. A `subscription` CodeRun has no askable caller. Its ordinary
permission decision settles any uncovered requirement as a typed refusal.
A later exact requirement replaces the note; a recorded grant
does not stand in for a different card. Two operations that ask for the same
authority each run once. A second dispatcher cannot pass the effect-start
barrier. A denied missing grant is reconsidered in place for later work and
does not reopen the stopped operation. The requirements are checked twice: with
the effect start, and again in the hold the prepared effect commits in. A
requirement that the start was granted and the commit finds missing was taken
back in between: the call is refused without a card, because nobody waits for
one, and a new call asks again. A card keeps every current blocker,
refreshes a moved revision, and refuses a conflicting object until the
operator checks the current rule and decides on the facts it shows then. The wait is
recorded on that operation before
its effect starts, so recovery can resume it without repeating an effect that
already entered its provider. Human waiting consumes neither the provider's
timeout nor any bound on the CodeRun, which has no absolute deadline: the code
awaiting the call simply stays at its `await`. A decision continues the same
call; no call is replayed and no model retry is needed. The operation is
durable: cancelling or interrupting the code that awaits it stops only the
waiting, and a later decision continues the operation, whose settlement goes
to a live awaiter or else becomes an Inbox input. Deny, keep-blocked, or cancel
ends that operation, raising in any code awaiting it, and that operation is
not asked again. A paused, cancelled or closed Context does not resume it. An operation already
executing stays unknown. Host shutdown stops the live waiter without
inventing an answer or settling a pre-effect wait; the restarted Host resumes
that same operation while its Context stays open. Recovery and execution share one authorization-source predicate; a
started or unknown effect in the interrupted CodeRun prevents this
continuation. The never policy refuses an uncovered leaving without creating a pending
approval or waiting. Its blocked card explains the refusal and offers explicit
operator review for future calls; it is not an automatic approval request. Plain non-interactive confirmation retains its own
auto-answer policy and grants no effect authority.

The non-waiting card uses the future-only permission review endpoint. An
explicit review changes the existing authority without inventing an approval
answer or restarting the refused operation. Interaction mode does not prevent
a real on-request permission decision or hide a non-waiting refusal.

A leaving's item is exact: a path, a `host:port`, a package, or a one-shot
command's argv in its cwd. Allow once admits that item for the one
Operation whose call waits on the card. On a subscription card it covers
the same access for that subscription until cancellation. A subscription's
observations and actions also read the Context's workspace grants.
A workspace answer records the chosen scope (and grant timestamp) on the
requesting Context. It covers that Context's later calls, inferences, CodeRuns
and subscription firings, whatever its instructions say, across Host restarts
until the Context closes or the entry is revoked. The Context's row is its only
authority: every decision reads it with the Context's lineage, and the Host
keeps no copy. The Host holds only an Allow once whose call has not taken it,
together with its recorded answer. Listing
active task permissions reads only the `CONTEXT` and `WORKSPACE_GRANTS` rows of
each open Context without loading full state or history, naming any unreadable
Context separately without failing the list. A Context Command revokes one
exact workspace grant entry idempotently on commit, advances the Context's
permission revision, reconciles file watches,
and stops running code and closes the resident process when held file or
network authority narrows, also while no code runs, matching always-allow
revocation. The next CodeRun opens a new process from the committed namespace.
A grant given and taken back between two reads of the authority still counts,
because the revocation is a recorded fact. The Host judges each connection it
holds open for a Context again when that authority changes, and closes one
whose destination is no longer allowed. This includes a request, download or
page that goes on after its code; work whose destination stays allowed runs on,
and so does work a person allowed once. A connection is also closed when the
Context's authority cannot be read to judge it. A `shell.external` command that
already runs is not stopped by a revocation: it runs as the Host identity
outside the Task's boundary, on its own approval. A child Agent
starts with its parent's workspace grants as they stand at its creation, at
every level; a child's later answers stay on that child and reach no parent or
sibling, and revoking a parent's grant does not remove the independent copy
held by an already-created child. Always allow updates the
instance's revocable list of leaving grants and applies under either approval
policy. Deny stores no grant: it answers later identical requests of the same
work, and ends when a Run of the Context returns or finally fails, or when its
instructions change; after that the same request posts a new card. The scope is the item or one the Host offered on
the card: an existing containing folder that is not home, a filesystem root, or
overlapping protected storage, matched by whole path components; the host of an
endpoint, for every port; or a leading argv of at least two arguments in the
same cwd, matched by whole arguments. A command item also names the digest of
its standard input, so an exact grant covers only that input. A program that
runs any code it is given is offered no wider scope and no Always allow. A
`shell.sudo` command is offered only Allow once. The answer can
select only a scope shown on that card. The pending operation retains its
original target for rechecking and execution.
Object answers update the existing object-rule authority on the requesting
Context: workspace lifetime for a workspace answer, continuing lifetime for
Always allow. Allow once on a card of code stores no rule. It admits the call
whose card it is; an approval code asked for with `request_approval` admits the
first later call that needs it. A call of running code may ask before its
effect or while it is in flight, such as the traffic of a command it spawned.
Before the effect, the wait is the call's pre-effect note. In flight, the effect
has begun, so no note is written: the card itself names the call, and the
call's next check finds the answer through that card. Either way the card
expires when the call settles. The interaction mode the call's Inference was
admitted under decides whether it may wait; a Run that states none is
interactive. A retained card of an earlier Step still leaves a
workspace-lifetime rule. A child never inherits a rule an Allow once left.
Changing a recorded NONE is a separate, explicit continuing operator edit of
the rule on its actual writer. That card does not offer a workspace replacement:
expiry must not accidentally remove the original refusal. Wider rule scope
requires an explicit acknowledgment. Rule identity includes its writer Context.
Native approval buttons preserve those facts: a shown-rule review action derives
exact canonical edits from the original card; ordinary Always allow does not
become that action.

A connected text-only carrier cannot collect an approval through free text.
It delivers the exact permission facts and request identity, with a link to the
owning Dashboard workspace when the Host has a published base address. The
canonical card and operation wait still commit together; the lack of native
buttons cannot refuse the request before that commit. The Dashboard decision
continues the same operation.

An immutable positive answer also owns each ancestor permission command. If
application stops after that answer or after one writer, recovery derives the
remaining edits from this active operation's linked cards and decision receipts.
It neither asks for a second answer nor scans unrelated historical approvals.
The recovered communication effect retains its original operation provenance;
its actor admits a business post only after that granted operation has crossed
the exclusive EXECUTING barrier. Ordinary CodeRun provenance still requires a
live CodeRun.
Allow once is never copied; workspace grants pass only to a child at its creation; continuing rules follow the existing lineage rules.
Neither sandbox nor object answers silently override an explicit none.
Changing a block is a version-checked edit of the actual writer;
an ancestor or blanket rule says that its effect is broader.

The same resolver is the entry point for every typed object. Filesystem,
network, Plugin binding, and execution-environment objects are the five sandbox
leavings, which no stored rule decides. A none on a Context or on an Agent's
own running work is refused when it is stored. For every other object, a stored none that names it
refuses it, whatever else allows it. An
all-objects none refuses what work reaches outside its Context: accounts,
counterparts, channels, MCP servers, services, secret bindings and requests a
person answers. It leaves what the Context itself runs on. A use that no call
asks for, such as a webhook delivery, a send or a token renewal, meets the same
decision through `require_not_forbidden`. The model an Agent thinks with is
refused only by a rule that names its service or its key, and the inference
then ends with that reason. When a Context's stored rules change, its open
messaging accounts are asked again: one whose account or secret is forbidden
disconnects, states the reason where its state is shown, and connects again once
the rule is gone. Messaging
accounts and counterparts are requestable unless a current none blocks them.
A fresh authenticated setup proves only that Context's exact account and
setup-person conversation: the selected enabled profile, the admitted
credential mapping, and the current credential revisions. Email
configuration, a profile name, credential bytes, and an operator-written
profile do not. Retained email acquisitions and native queued deliveries prove
only the effect and target they still hold. Context, browser, MCP, Plugin
catalog, Python environment, secret binding, webhook, runtime resource, and
service uses inside the sandbox are otherwise allowed. Role, lifecycle, ambiguous
identity, and a stale or unrelated source stay structural refusals. A durable
pre-effect operation whose recorded request is a complete Host effect resumes
while its Context is open, including after
the CodeRun that issued it has settled. A Python file handle does not. Its
descriptor lives with the caller, and the bytes of a write are a later action,
so opening or truncating that path after the caller CodeRun has settled is
cancelled before any provider entry. A dead socket, a superseded instructions
revision and a closed Context cannot resume either. Startup does not invent an
inference or a CodeRun in order to ask.

Every check asks one rule whether the origin of an Operation is live
(`validate_live_operation_permission_origin`). The Context must be open and not
paused, its goal epoch unchanged, and the Operation requested or executing. A
retained Operation of an earlier Step proves itself with its Run. A CodeRun proves itself with its running
claim, the current instructions revision and no requested cancellation. A call
that waited for an approval when its code ended proves itself with the settled
claim (`calling_code`), under the same instructions revision and goal epoch. An
origin that proves none of these is refused; it never falls back to the
authority of its Context. A card that a CodeRun's call raises names the CodeRun and no Run,
and is admitted only with that live Operation. Two calls of code that ask for
the same authority share one card, and code never waits on the card of a Run.

The run loop of an open Context continues a call that its ended code left
waiting. It starts when a person answers, and once more when the Host starts.
The call runs through the same recorded dispatcher, without a process: the Host
reads the files it names under the current policy. Every check runs again under
the lock just before the effect, including the sources in `based_on`. Nobody
awaits such a call, so one that lacks something then fails with that cause
instead of asking again. Its terminal record is an Inbox input that names the
call, its outcome and the CodeRun, and says that the code has ended. A call
that ends because a person cancelled the Context's work tells the model
nothing. A pause, a Context cancel, a close and an instructions revision end the
call, and its card can no longer be answered.

A native channel send, card and history read check the external account and the
person through the same requirements earlier Step calls used
(`channel_target_requirements`). A message from code to a Channel with an
external member commits only with a delivery target bound to the checked
account. Delivery refuses an account whose use was revoked; a send or a card
from code therefore checks that revocation itself and fails, rather than
report a message that never leaves.

`web.request` prepares the actual endpoint and declared HTTP access level; its
redirects and concrete transport connections re-enter endpoint object admission.
A request carrying secret references follows a cross-origin redirect with its
credentials stripped: from the first hop to another origin onward, including a
later hop back to the original origin, the Host removes the Authorization,
Proxy-Authorization and Cookie headers and every header whose value carried a
secret. Only hops that never left the original origin keep them. `web.download`
follows the same rule. Configured Web search prepares its fixed service and opaque
credential bindings through Host-configured egress; it adds no Agent-selected
endpoint decision. Neither a GET name, a returned URL nor a preceding successful
request releases another destination's sandbox boundary. Transport requirements
continue to state the actual target and access level.

Durable bytes are registered as Resources, and a Message carrying them references
their ResourceIds. An Agent receives the absolute materialized path under its
capability. Materialization does not authorize unrelated files or destinations.

Plugins may register tools dynamically, and each operation retains its declaring
module and contribution owner for dispatch and attribution. Tool providers do
not receive an application container, Instance root, MessageLog writer or generic
Kernel object. Host composition installs providers and exact operation handlers
before execution begins. The module path names the callable; it is not an
operation-selector permission rule.

An agent-visible Handle names its methods under the path it occupies in the
module tree: `HandleSpec.visible_prefix` is the module the handle is registered
in, or that module extended by the handle's own concept segment, and startup
refuses a prefix that is not. That path plus the method name is the one name a
call is recorded, catalogued and rendered under; no field overrides it.

Tool results become agent-visible only when the callable's
`result_emission=ToolResultEmission.EMIT` permits the registered
`MessagePresentation` for their Message name to run. `SUPPRESS` removes that
visible notice without removing the canonical lifecycle fact. Python return
values remain call-local values and do not bypass the Message pipeline; their JSON shape is produced separately by `project_agent_json`.

The static catalog exposes every role-available module callable and Handle
method with its declared signature. Namespace groups form a folded index.
The visible `man(target: str) -> str` capability index uses the same projection;
its detailed entries render descriptions alongside complete signatures. Failure
recovery facts live on the matching `ToolSpec.description` or
`HandleMethodSpec.description`, so no generic failure Guide is emitted.

The Browser driver replays a recorded Locator chain on the Playwright Page or
Frame its identity names, so one operation per Locator member serves a
page-bound and a nested locator, under that page's lock. A navigation to the reserved Plugin UI host is fulfilled in-process by
the browser route. It binds the page to the owning Context and exact app
artifact. The route rechecks the binding and current execution authority for
every permitted app request. The reserved origin has no network service.

How long one call may run is its operation's own timeout: the call's
`timeout=` argument, else the Agent's `operation_timeout` setting (resolved by
the ordinary nearest-wins settings rule), else the default the tool declares.
No CodeRun deadline and no uniform syscall ceiling exist. Work of the Host
itself carries no wall clock: a call that reads or commits runtime-owned state,
copies or renders a file, hands a value to the secret store, spawns a local
process and returns, or returns a Handle. How long it takes is the machine's,
and a number would stop correct work with an unknown outcome; the code can
bound its own wait with `asyncio.timeout`. The five second class (`SETTLE`) is
for a wait that may never end, such as one for an element of a page, and only
where the provider ends the wait itself and says what did not happen. Awaiting
other work counts against no limit of the await: it ends when the work ends, at the work's own timeout, or when the
awaiting code stops, and only reading the finished result is timed. An expired timeout raises the standard
`TimeoutError` in the Agent's code, which its own `except` can catch; an
operation whose result is not known raises `OperationOutcomeUnknown`. A call
stopped in flight is recorded `outcome_unknown`, because a cancelled provider
has not been shown to have done nothing; a call refused or cut before its
start was committed is recorded `timed_out`. Work under a Handle that reaches
its limit while it runs is `timed_out` too, with its output so far; the start in
its row says that it ran and may have taken effect. A limit the Agent stated bounds
the call's admission as well as its provider, and counts again from the
committed start, so what the Host needed before is not taken from the work and
does not turn work that never began into an unknown outcome. Work that returns
a Handle waits for its admission no longer than its `timeout=`, and has that
time whole once it started. The default a tool declares, or gets when it declares none, counts
the provider's own work alone, so a loaded Host that starts a call late does
not refuse it. Leaving an `await` early, by `asyncio.timeout` or
by cancelling the awaiting coroutine, stops only that wait; the Operation
continues until `await h.cancel()` stops it. An MCP tool call queues its
request in its session and waits for the answer as the work of its own call;
the queue has no wall clock and the remote call has its own completion timeout.
A timeout bounds the provider's own work: while a provider waits for runtime
Command admission or an Actor's reply (a Handle driver recording its Handle
operation, a local state commit), or for the runtime to read the rows of a
Context, that wait is excluded and its time is added back afterwards. A wait for a person's approval is excluded the same way and
bounds nothing while it lasts, so a call approved after its limit still has
its whole limit. The shared admission coordinator, Actor ask mechanism, row
reads and approval wait exclude their waits, so no provider states the
exclusion. The error of a stopped call records how long it took
(`elapsed_seconds`) and how much of that was excluded (`runtime_seconds`).
`syscall_budget.operation_limit_seconds` is the one function that chooses
the limit from `timeout=`, `operation_timeout` and the tool's default; it
raises a stated limit to one second and lowers none.

Every Browser call that can wait passes Playwright an explicit timeout, because
Playwright stops a wait inside its own driver and cancelling the Python
awaitable does not. Browser members read the same operation timeout as every
other call, in Playwright's milliseconds when given as `timeout=`;
`operation_budget.member_ceiling` is the one place a browser member's bound is
resolved, read by the kernel registration and by every Host-side bound of the
call, so they cannot disagree. A driver that never answers is stopped one
second after that bound. A call Playwright stops at its timeout raises
`TimeoutError` in the Agent's code with Playwright's call log. The browser
waits (`page.wait_for_event()` and the other `wait_for_*` members) return a
`BrowserWaitHandle`: an omitted `timeout` is Playwright's default and 0 is no
limit, and the wait runs until its condition holds or its page or owner ends.

Each live Browser resource also owns one loopback streaming proxy lease. Chromium
uses that proxy for ordinary HTTP and CONNECT traffic, and the proxy forwards
blocks through the resource's existing `NetworkEgressPort`; the driver does not
intercept or assemble response bodies. The lease owns every accepted connection,
so Browser close first stops and drains those connections before closing the
Browser and Playwright. Long-lived responses such as Dashboard SSE therefore
remain live without outliving the hidden Browser that opened them. Playwright
gives closing a page, a Browser or itself no timeout, so Browser close waits at
most `CLOSE_BOUND_MS`, Playwright's own default timeout. A close not answered by
then kills the Browser's process group and its Playwright driver through the
process identities the launch recorded, still releases the session, and logs one
warning naming the step that did not answer.

A session that nothing in the resident process reaches when a CodeRun settles
is released by the process. It keeps the `SessionHandle` objects themselves --
each one a visible call returned -- and at each settlement issues the Handle's
declared close operation for every session whose identity no namespace name
and no running CodeRun reaches and whose Handle still says it is live.
Liveness is read from the Handle then, not from a copy made when it was
returned, so a session the Agent closed in the CodeRun that opened it, or in a
later one, is ended once. Ending a session ends the sessions under it in the Handles too: a closed
`BrowserSession` marks its pages closed, and a closed page leaves its session's
`pages`. The release is best-effort; releasing a Context's resources when its
process is reclaimed remains the backstop.

The sandbox also records each agent-visible invocation as one frozen
`ToolCallRecord` with its invocation key, the Agent statement line that issued
it in the CodeRun's code, JSON arguments and result, duration, error,
and the optional `work_item_id` active in the Work scope. The execution adapter
carries the tuple into the CodeRun settlement record; that record is the
authority for CodeRun detail tool-call display and WorkItem execution
attribution. A null `work_item_id` is an exact
unattributed call, not an inferred relationship. Internal syscall records remain
available to syscall and diagnostic projections and must not be used as a
substitute for visible invocations.

The runtime alone owns the volatile invocation context. It is a frozen
coroutine-local value installed for the full visible call and reset with its
scope token on success, failure, control-flow unwind, or cancellation. A syscall
copies the current qualified Tool name at the point it is emitted, so an
awaiting sibling cannot change hook selection or persisted attribution. Top-level
siblings have no parent; a Tool invoked through another registered Tool inherits
the enclosing invocation key. WorkItem identity is captured when the visible
call begins, while one Work scope may safely fan out to sibling calls and
different sibling scopes remain isolated.

## Composition and implementation entrypoints

- [`perdura.abi.tool`](../../packages/perdura-abi/src/perdura/abi/tool/) owns portable
  callable and handle contracts.
- [`perdura.kernel.syscall`](../../packages/perdura/src/perdura/kernel/syscall/) owns
  dispatch-independent syscall contracts.
- [`perdura.infra.runtime.registration`](../../packages/perdura/src/perdura/infra/runtime/registration.py)
  installs Runtime drivers and builds the VFS dispatcher.
- [`perdura.infra.runtime.execution.recorded_call`](../../packages/perdura/src/perdura/infra/runtime/execution/recorded_call.py)
  holds what one recorded call of code is and may do: its caller, its
  permissions, its sources and its commits. It knows no capability.
- [`perdura.infra.runtime.execution.run_owned_operations`](../../packages/perdura/src/perdura/infra/runtime/execution/run_owned_operations.py)
  is what a provider is handed for that call. Each capability is a part built
  from the call and the services it needs.
- [`perdura.infra.runtime.execution.web_transfer_operation`](../../packages/perdura/src/perdura/infra/runtime/execution/web_transfer_operation.py)
  rechecks the current permission lineage for the registered transfer's network and write effects.
  Every CodeRun-owned transfer uses the same effect admission.
- [`perdura.infra.runtime.plugin_ui`](../../packages/perdura/src/perdura/infra/runtime/plugin_ui.py)
  serves the exact app descriptor, assets and declared ports to the browser
  route under the owning Context and current execution.

## Dependencies and downstream consumers

Dispatch consumes installed Plugin declarations, prepared frozen effect inputs,
canonical object requirements, current Context permission lineage, ownership
defaults and Resource scopes.
A CodeRun can await a WorkItem in a Context it is authorized to read. A
delegation authorizes the delegator to observe the WorkItem the receiver
created for it; this authority is scoped to that item. Other cross-Context
WorkItem reads require a control grant. `agent.delegate` posts through the
target's parent channel, publishing any attached files under the target. `await item`
reads the owner's committed completion or cancellation from the WorkItem
snapshot and rechecks its own and the target's authority when either Context
advances.

Agent-visible catalogs, Sandbox bindings, and Message presentations consume the
same contracts without owning execution or minting permission.

Secret-capable Tool arguments use one `SecretArg` contract: known plaintext is
explicitly accepted where the Tool allows it, while stored material is an
`OpaqueSecretRef`. The recorded syscall and Handle completion boundaries apply
exact-value redaction to success, failure, timeout, reflected provider data,
and persisted operation facts before they become Agent-visible or durable.
At the sandbox visible-call boundary the exact-value list is registered only
from the call's own arguments and applied to that call's recorded arguments,
receipt, raised message and reported outcome; a returned field the Agent did
not supply is never registered because its name resembles a credential.

## Decisions, specifications, and active plans

[Agent-visible tool surfaces](agent-visible-tool-surfaces.md) owns disclosure.
[Tool provider backing](tool-runtime-backing-contract.md) owns provider closure.
[Plugin system](plugin-system.md) owns admission and lifecycle.

## Validation entrypoints

- `packages/perdura/tests/unit/plugins/test_plugin_abi_enforcement.py`
- `packages/perdura/tests/unit/subsystem/kernel/test_syscall_capability_seam.py`
- `packages/perdura/tests/integration/runtime/test_tool_catalog_lifecycle_programs.py`
- `packages/perdura/tests/unit/plugins/tool/test_tool_handle_identity.py`
- `packages/perdura/tests/integration/runtime/test_browser_scope_public_contract.py`
- `packages/perdura/tests/integration/runtime/test_tool_browser_lifecycle.py`
- `packages/perdura/tests/unit/plugins/builtin/test_browser_locator_surface.py`

## Operations

Startup validation rejects undeclared, duplicate, or unbacked operations before
Agent execution. Duplication is judged within one owner scope: two packages
contributing the same operation name at the same scope remain a hard conflict,
while the same name contributed by an Instance and by a workspace is the per-scope
version override the binding model promises. A scope holds one binding per
Plugin name, so activating that name at a scope first releases every operation
the slot already holds, and deactivating it releases the same slot. A denied permission fails before
the side effect. Operation diagnostics identify the declared public tool,
module, and owning Plugin.

A registrar is recorded once, against its owner, and the runtime derives two
views of that one record. The dispatcher index is one. The other answers Handle
recovery: when a Python runtime is replaced, a `RESOURCE` Handle resolves to
the nearest bound owner on the contribution chain whose registrar declares
its type in `held_handle_types`. That registrar's existing
`HeldObjectAuthority.holds(identity, context_id=...)` reads whether the Context
still holds the object. Restore and live observation use that same
authority; neither transfers ownership to an execution nor calls the external
process, browser or server. If the selected driver no longer holds the object,
recovery reads `recorded_end` for its session state; an unrecorded session end
is crashed and a non-session reference is gone. No bound driver means an
unknown reference. Resolution does not fall through to another owner when the
selected driver has lost an object. Current grants and callable ownership
continue to authorize each later use. Releasing the scope slot removes its
dispatcher and Handle-authority views together.

A webhook endpoint's permission identity includes its actual Instance or Context
owner and endpoint identity. Instance configuration uses an absent Context owner
to denote an Instance-owned endpoint; it never becomes the calling Context's
endpoint. The same object-rule resolver distinguishes these namespaces for READ,
RW and explicit NONE. Representing an Instance endpoint does not authorize an
Agent to administer Instance state or inherit an implicit secret-name fallback.

An explicitly configured service likewise retains its original Instance or
Context declaring owner. A Context selecting a service does not become its
owner. Credential references resolve in that declaring namespace, while
permission decisions still use the full caller lineage and current NONE rules.

## Source versions

An Operation that reads an external source records which version it read, in
the `sources` of its ledger record. The Operation ledger is the only record of
a read; there is no source registry beside it.

| Source | Version | Recorded on |
| --- | --- | --- |
| A file Agent code opened in the resident process | Digest of the bytes read | One `file.read` Operation in the commit that settles the CodeRun; reads made before a call that declares `based_on` are committed before that call |
| A page fetched by `web.download` | Its `ETag`, else its `Last-Modified`, else none | The download |
| The file a download wrote | Digest of its bytes; not recorded when a secret was masked in it | The download |
| The Context's instructions | Their revision | The CodeRun that ran under them |

A page that states no version, or that was requested with headers or secrets a
later check would not repeat, is recorded with no version. The Runtime never
derives one.

A mutating call and `item.complete` accept `based_on=[...]`, at most 64 paths,
URLs, Handles, context entries or object ids. A path or URL stands for the
version this CodeRun read last, else the one its Context read last. An `r_` id
stands for everything that CodeRun read and the instructions it ran under, a
`w_` id for the sources its completion declared, and an `e_` id for the
versions stored with the entry. A conclusion drawn by an earlier CodeRun is
therefore cited by its `r_` or `e_` id, since the path may have been read again
since. A source never read, or read without a version, is refused, because
nothing could be compared.

The Runtime compares under the Host's mutation hold immediately before the
effect is submitted. A call that prepares something before its commit, such as
opening an Agent, starting a download or registering files, is also compared
before it prepares anything. An opening that a person approves on a card is
compared before the card and again after the answer. Each comparison reads
every named file once. A
difference fails the Operation and raises `StaleSource` with `.reference`,
`.read` and `.current` (None when the source is gone). A source that cannot be
checked also stops the effect, as `OperationFailed`. The comparison calls no
model. The versions a WorkItem's completion rested on are stored with it.

Two windows remain, because these sources are not the Runtime's to lock. A
page is asked once, with a conditional request of at most 10 seconds before the
hold, and may change after it answered. Another program may write a file
between the comparison and the commit. Revisions the Runtime owns have
no window. A file that this CodeRun wrote itself counts as read in the version
it wrote.
