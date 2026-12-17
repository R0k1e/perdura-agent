# Tool execution model

## Responsibility boundary

This document owns visible callable declaration, permission enforcement,
operation dispatch, and Tool/Handle execution backing. Sandbox process and Step
ownership remain in [Code-act execution](code-act-execution.md).

## Public contracts and authoritative state

An agent-visible callable is declared by one `ToolSpec` or `HandleSpec`. Its
execution provider is registered on the same plugin tool surface, so the public
contract and executable implementation cannot drift into separate registries.

The Dashboard user channel uses the native `UserChannelHandle` declared by
primitives. Its identity is the actual channel and owning Context; the Host
checks the execution's responsible endpoint and channel membership when executing a
send or interaction. Sandbox bootstrap resolves that declared Handle through
the same registry as other native Handles. It does not require an optional IM
session type or synthesize IM transport metadata for the native channel.
Recorded Step contexts retain their existing snapshot shape; constructing the
native Handle consumes only its channel and owner identity. Changing an
ephemeral bootstrap class parameter does not authorize changing recorded data.

Tool calls cross the sandbox boundary as typed syscall requests. Every Plugin
contribution — a kernel operation as much as a provider spec — is stored against
the owner scope that contributed it, so host dispatch resolves the requested
name along the caller Context lineage, then Instance, and selects the operation
of the nearest owner that provides it. Inference resolves the same way: a Step
and a model tool reach the provider package their Context lineage selects, and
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
through `StepKernelCtx.require_permissions` before acquiring the provider limiter
and invoking the packed effect under its declared deadline. Owned preparation
resources are released when dispatch ends.

Object permissions have one implementation. `perdura.infra.runtime.object_grant`
resolves the requirements of an account, counterpart, channel, MCP server or
browser workspace once through `grant_objects` and returns a `GrantedObject` or a
closed `Refusal` that carries the original refusal; `grant_with_approval` is the
single wait loop that ends the hold, waits for a card's decision and grants
again. `StepKernelCtx.require_permissions`, the Run-owned executor, network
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
can deliver input only to its owner. Its approved deferred Shell action uses
the registered spawn contract and checks current object authority at the
effect boundary. The native Operation belongs to the subscription. Creating
an object does not grant access to a different object.

Ordinary persistent-session spawn records the invocation request and commits
the execution-start claim before admitting its argv to the shell queue.
The shell still measures the command timeout from its Bash start frame.
The persistent receiver constructor accepts an explicit launch owner. A Step
uses the held source observation of its admitted Run. A subscription firing
holds Host source descriptors for its Context's workspace and Agent
directories. Both paths resolve workspace and dotenv access through the same
current file policy, compile the same native filesystem plan, and use the
same managed Bash launcher and invocation outcome recorder.

For an askable caller, an on-request sandbox leaving or missing requestable object records
or reuses one pending card, waits outside the coordinator lock, and continues
the original call after approval. Publishing the card and recording the wait
are one admission. Recovery resumes that operation only when the note is
present and the effect has not started. An unlinked request is treated as
never started. A subscription-owned Spawn has no askable caller. Its ordinary
permission decision settles any uncovered requirement as a typed refusal.
A later exact requirement replaces the note; a recorded grant
does not stand in for a different card. Two operations that ask for the same
authority each run once. A second dispatcher cannot pass the effect-start
barrier. A denied missing grant is reconsidered in place for later work and
does not reopen the stopped operation. A card keeps every current blocker,
refreshes a moved revision, and refuses a conflicting object until the
operator checks the current rule and decides on the facts it shows then. The wait is
recorded on that operation before
its effect starts, so recovery can resume it without repeating an effect that
already entered its provider. Human waiting does not consume the provider
deadline, but the Step's compute deadline still bounds the code that waits on
the call. A call made by a Step waits until the syscall reserve before that
deadline and then stops, so the Step ends as waiting for approval rather than
at the deadline. The call settles as cancelled with
`authorization_wait_deferred` and did not run, its card stays pending, and the
Context sleeps like any wait. A decision wakes the Agent through the Context
mailbox; no call is replayed. Host shutdown keeps its separate suspension. A
decision inside the Step's budget continues the same call and does not first
fail and require a model retry. Deny, keep-blocked,
or cancel ends that operation and is not asked again on the same goal. A dead,
paused, cancelled, closed, or replaced goal is not resumed. An operation already
executing stays unknown. Host shutdown stops the live waiter without
inventing an answer or settling a pre-effect wait; a still-live goal resumes
that same operation. Recovery and execution share the Run authorization-source
predicate. If shutdown also starts a later empty Step, recovery still retains
the earlier wait in that same live Run; a started or unknown effect in the
interrupted Step still prevents this continuation. The never policy refuses an uncovered leaving without creating a pending
approval or waiting. Its blocked card explains the refusal and offers explicit
operator review for future calls; it is not an automatic approval request. Plain non-interactive confirmation retains its own
auto-answer policy and grants no effect authority.

The non-waiting card uses the future-only permission review endpoint. An
explicit review changes the existing authority without inventing an approval
answer or restarting the refused operation. Interaction mode does not prevent
a real on-request permission decision or hide a non-waiting refusal.

A leaving's item is exact: a path, a `host:port`, a package, or a one-shot
command's argv in its cwd. Allow once admits that item for the Step that
takes it: the Step whose call waits on the card, or the next Step that needs
it after the wait ended. Later calls of that Step read it, since one Python
action such as a file write reaches the Host as several calls; no other Step
does. When the card was raised by a subscription's registration, the
subscription holds that Allow once too: its observations and actions read it
while it is active in the current goal, and a cancelled subscription or a newer
goal holds nothing. A subscription's observations also read the goal's task
grants. A
task answer records the chosen scope in the Host-owned ephemeral task grant
store. It covers the same Context goal across calls, Steps, Runs and timer
wakes, ends when that goal settles or changes, and does not inherit to
children. It is not a persisted object rule. Always allow updates the
instance's revocable list of leaving grants and applies under either approval
policy. Deny stores no grant. The scope is the item or one the Host offered on
the card: an existing containing folder that is not home, a filesystem root, or
overlapping protected storage, matched by whole path components; the host of an
endpoint, for every port; or a leading argv of at least two arguments in the
same cwd, matched by whole arguments. A command item also names the digest of
its standard input, so an exact grant covers only that input. A program that
runs any code it is given is offered no wider scope and no Always allow. A
command run as root is offered only Allow once. The answer can
select only a scope shown on that card. The pending operation retains its
original target for rechecking and execution.
Object answers update the existing object-rule authority on the requesting
Context: task lifetime for Allow once and a task answer, continuing lifetime
for Always allow.
Changing a recorded NONE is a separate, explicit continuing operator edit of
the rule on its actual writer. That card does not offer a task replacement:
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
the exclusive EXECUTING barrier. Ordinary Step provenance still requires a
live Step.
Task rules do not inherit; continuing rules follow the existing lineage rules.
Neither sandbox nor object answers silently override an explicit none.
Changing a block is a version-checked edit of the actual writer;
an ancestor or blanket rule says that its effect is broader.

The same resolver is the entry point for every typed object. Filesystem,
network, Plugin binding, and execution-environment objects are the five sandbox
leavings. An exact channel none revokes that channel; any other channel use
stays allowed, and an all-objects none does not revoke a channel. Messaging
accounts and counterparts are requestable unless a current none blocks them.
A fresh authenticated setup proves only that Context's exact account and
setup-person conversation: the selected enabled profile, the admitted
credential mapping, and the current credential revisions. Email
configuration, a profile name, credential bytes, and an operator-written
profile do not. Retained email acquisitions and native queued deliveries prove
only the effect and target they still hold. Context, browser, MCP, Plugin
catalog, Python environment, secret binding, webhook, runtime resource, and
service uses inside the sandbox stay allowed. Role, lifecycle, ambiguous
identity, and a stale or unrelated source stay structural refusals. A durable
pre-effect operation whose recorded request is a complete Host effect resumes
while its Context goal and Run remain live, including after its Step has ended.
A Python file handle does not. Its descriptor lives with the caller, and the
bytes of a write are a later action, so opening or truncating that path after
the caller Step has ended is cancelled before any provider entry. A dead
socket, a cancelled or settled goal, and a closed Context cannot resume
either. Startup does not invent a Run in order to ask.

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
values remain call-local values and do not bypass the next-Step Message
pipeline; their JSON shape is produced separately by `project_agent_json`.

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

How long any one syscall may run inside its Step is stated once, by
`perdura.abi.execution.syscall_budget`: `allowed = min(the operation's declared
ceiling class, what the Step has left minus a reserve)`, and a syscall whose
`allowed` falls below a minimum is refused before its provider is invoked.
The classes are `LOCAL` (no ceiling of its own: whatever the Step allows, for a
call that only reads or commits runtime-owned state, spawns a local process and
returns, or returns a Handle), `INLINE` (one second, the default a registration
keeps when it declares nothing, and the class of a short call that waits on a
process, session or provider the runtime does not own, such as closing one),
`SETTLE` (five), `EXTERNAL` (twenty) and `STEP` (whatever the Step allows), and a
registration declares the one it needs beside its name. Host event-loop
scheduling under load is not the operation's work, so local work carries no
wall clock that would measure it. MCP call admission queues the request and
returns its Handle under `LOCAL`; the queued remote call retains its own
completion deadline. A queued MCP call's Operation stays `request_committed`
(`HandleOperationSubmission.defer_start`) until the session worker takes it off
the queue and starts sending it; only then does the driver record `executing`
through `record_handle_operation_started`. A restart therefore reads a call
that was never sent as not started, which the Agent may issue again, and a call
that had left as `outcome_unknown`; a queued call cancelled or lost with its
session settles `cancelled` or `failed`, never `outcome_unknown`. No
configuration key holds any of these numbers: they are computed from the Step
deadline `StepKernelCtx.deadline` carries. The guard runs before the rate
limiter and the provider, so a syscall stopped at its ceiling raises a typed
error the Agent's own `except` can catch, with the reserve left for the terminal
commit and the reply — the Step continues instead of being killed at its compute
deadline. A call stopped in flight is recorded `outcome_unknown`, because a
cancelled provider has not been shown to have done nothing; a refused one is
recorded `timed_out`, because nothing ran.
A ceiling bounds the provider's own work: while a provider waits for runtime
Command admission or an Actor's reply (a Handle driver recording its Handle
operation, a local state commit), the guard is bounded by what the Step has
available instead, and the wait's time is added back to the ceiling afterwards.
The guard opens a `SyscallCeilingScope`; the shared admission coordinator and
Actor ask mechanism exclude their waits, so no provider states the exclusion.

Every Browser call that can wait passes Playwright an explicit timeout, because
Playwright stops a wait inside its own driver and cancelling the Python
awaitable does not. The Browser is therefore the one surface registered
`SyscallEnforcement.PROVIDER`: the kernel still refuses a call the Step has too
little left for, and otherwise hands the call its `SyscallBudget` and keeps only
the outer Step-deadline scope. In-Step Browser members share `SETTLE` (five
seconds) and have no Agent-visible `timeout`: Playwright receives that bound, or
what the Step has left after the reserve, and a driver that never answers is
stopped one second later. `operation_budget.member_ceiling` is the one place the
class is named, read by the kernel registration and by every Host-side bound of
the call.
A wait that must last
longer returns a `BrowserWaitHandle`, which has no default timeout: omitted is
Playwright's default, and 0 is no-limit; the wait runs until its condition holds
or its page or owner ends. A durable wait's Agent-facing `timeout` is Playwright's
milliseconds. An in-Step call Playwright stops at its timeout raises inside the
Step a refusal that says what did not happen and which durable call to use, with
Playwright's call log, so it is the Agent's exception to catch rather than the
Step's compute deadline ending the Step.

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

A session no name reaches when its Step ends is released by the sandbox. It
keeps the `SessionHandle` objects themselves -- each one a visible call returned,
and each one the namespace reached when the last Step ended -- and at the Step's
end issues the Handle's declared close operation for every session whose
identity no name reaches and whose Handle still says it is live. Liveness is
read from the Handle then, not from a copy made when it was returned, so a
session the Agent closed in the Step that opened it, or in a later one, is ended
once. Ending a session ends the sessions under it in the Handles too: a closed
`BrowserSession` marks its pages closed, and a closed page leaves its session's
`pages`. The release is best-effort; releasing a Task's resources when it
detaches remains the backstop.

The sandbox also records each agent-visible invocation as one frozen
`ToolCallRecord` with its invocation key, the Agent statement line that issued
it when the Step had tracked code, JSON arguments and result, duration, error,
and the optional `work_item_id` active in the Task Work scope. The execution adapter carries the tuple into the canonical
`StepExecutionRecord`; this record is the authority for Step Detail tool-call
display and WorkItem execution attribution. A null `work_item_id` is an exact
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
- [`perdura.infra.runtime.execution.run_owned_operation_executor`](../../packages/perdura/src/perdura/infra/runtime/execution/run_owned_operation_executor.py)
  executes admitted execution operations through the canonical Context writer.
- [`perdura.infra.runtime.execution.web_transfer_operation`](../../packages/perdura/src/perdura/infra/runtime/execution/web_transfer_operation.py)
  rechecks the current permission lineage for the registered transfer's network and write effects.
  Run-owned and CodeRun-owned transfers use the same effect admission.
- [`perdura.infra.runtime.plugin_ui`](../../packages/perdura/src/perdura/infra/runtime/plugin_ui.py)
  serves the exact app descriptor, assets and declared ports to the browser
  route under the owning Context and current execution.

## Dependencies and downstream consumers

Dispatch consumes installed Plugin declarations, prepared frozen effect inputs,
canonical object requirements, current Context permission lineage, ownership
defaults and Resource scopes.
A CodeRun can await a WorkItem in a Context it is authorized to read. The
recorded Workspace handoff and the WorkItem's citation authorize the sending
Personal Context to observe that delegated item. This authority is scoped to
the cited item. Other cross-Context WorkItem reads require a control grant.
For an anchored Personal request, `AgentHandle.send` posts through the owned
Workspace's parent channel, publishing any attachments under that Workspace.
Awaiting the outgoing message Handle in the sending CodeRun
resolves the WorkItem cited by that request, with its identity and current phase.
The waiting CodeRun reads the Workspace's committed completion or cancellation
and rechecks its own and the target's authority when either Context advances.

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
- `tools/perdura_development/scripts/generation/generate_browser_locator_surface.py --check`

## Operations

Startup validation rejects undeclared, duplicate, or unbacked operations before
Agent execution. Duplication is judged within one owner scope: two packages
contributing the same operation name at the same scope remain a hard conflict,
while the same name contributed by an Instance and by a Job is the per-scope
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
still holds the object. Restore and live-Step observation use that same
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
