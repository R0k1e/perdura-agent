# Agent-Visible Tool Surfaces

Agent-visible tool behavior is not one document or one return value. It is the
composition of five surfaces, each with one owner. A change that crosses these
surfaces must update the owning contract or projection, not duplicate the same
knowledge in prose.

The rendered [Capabilities] projection is the one statement of which callables
the Agent sees: the folded block prints a signature only for a primitive and
for a call its declaration signs, read from `project_callable_capabilities`
rather than listed in a separate document.

Tool knowledge is disclosed through four content layers across those surfaces.
The universal base instruction owns only cross-Tool invariants required before
selection. Capabilities names each effective module, its Tools and the Handle types it
introduces with their method names; a signature is read with `man()`. It opens
with one short reading rule -- a name shown with its signature is called as
shown, and a name shown without one is read with `man()` of it, its Handle type
or its module before its first call. The variable observation in the current-state
section shows each Handle bound in the namespace; `await handle.state()` is the
explicit read. The capability instruction states that `state()` returns the
Handle's current snapshot as a plain dict and never waits; Handle lines omit
this universal observation method.
Frequent standard-path teaching belongs in the instruction or is omitted when
already stated. Tool-specific facts stay visible in the effective module
summary or expanded method description when used frequently and needed to avoid misuse. Rare setup,
secret collection, webhook, plugin authoring and Agent control flows retain a
short purpose summary and callable names; their details live in manuals.
Rare exceptions
are explained by the text that reports them, even if the explanation repeats on
every occurrence of that exception. It states the case and applicable options without
choosing for the Agent. Manuals provide depth, complete parameters and examples;
they are not the sole location of a prerequisite for correct use.

A callable remains discoverable before its exact name is known because its
capability family is named by a visible module and each module lists the exact
Handle types reachable through its effective Tool, Handle-method return and declared pure Handle-attribute edges.
A hint in a result cannot be the sole discovery route for a callable that may be
the first action. Capabilities and `man()` both reuse the same effective
`ToolDocsSnapshot`; none owns a copied signature or return schema.

Every call these surfaces teach resolves against what the sandbox actually
binds:
a call or dotted path in rendered text names a root the sandbox namespace
binds, a registered module or module tool, a `me` attribute, a Handle method,
or a browser member, and every keyword it writes is a parameter of
that callable's signature. A module path segment is never a receiver.
Documentation pointers use `await man(target)`. Async method examples use
`await` on a Handle the Agent holds; prose may name the method without call
syntax. Canonical `async def` declarations and synchronous constructors and
properties retain their declared form.


This page owns only the agent-visible contract. It does not define how a
callable is executed by the sandbox, dispatcher, driver, kernel op, or
OpenResourceTable. Execution backing is defined by
[`tool-runtime-backing-contract.md`](tool-runtime-backing-contract.md); kernel
mechanics are defined by
[`tool-kernel-execution-model.md`](tool-kernel-execution-model.md).

**Every agent-visible callable is one of two execution kinds**
(`perdura.abi.tool.specification.CallableExecutionKind`): a `PURE_CONSTRUCTOR` that
builds a value with no host effect, or a `KERNEL_CALL` that crosses the kernel
boundary through a declared-and-installed kernel op. There is no third kind — a
visible callable is never an arbitrary sandbox-local helper. Which kind a
callable is, and how the routing is validated at startup, is owned by
[`tool-kernel-execution-model.md`](tool-kernel-execution-model.md).

## Surface 1: static prompt entrypoints

**Owner:** `ToolDocsSnapshot` as the effective projection of
`ModuleDocs`, `ToolSpec`, `HandleSpec`, and `HandleMethodSpec`, rendered by
`perdura.kernel.execution.agent_prompt`.

**Purpose:** name what this role can call, in a folded index. The same pure
projection of the role-filtered ToolDocsSnapshot
(`perdura.abi.tool.catalog.project_callable_capabilities`) and the one
rendering of it (`render_capability_catalog`) supply the static instruction
and the unqualified info index. The projection keeps every signature; the
rendering prints names, and `man()` prints each signature and description,
except for the calls their declarations sign.

A native inference's catalog is the same projection over every Tool the Context
offers, except the ones code does not have yet. One list names those, each with
what the Agent does instead (`perdura.app.plugin_host.code_run_tool_surface`).
The catalog, `me.tools` and `man()` all read it, so they name the same Tools. An
absent name raises an error with that sentence, and `man(name)` states it. The
catalog leaves out each sentence that names an absent one.

A primitive (`man`, `show`) is its description and its
signature. A module Tool its tier signs (`ToolTier.SIGNED`, or every Tool of a
`ModuleTier.CONTRACT` module) and a Handle method its type names in
`HandleSpec.catalog_signed_methods` are written beneath their owner as the
signature, with the complete description indented under it.
The signed set is the calls Agents make without looking them up: `work.create`
and `WorkItemHandle`'s `complete`, `reopen`, `cancel` and `update`;
`wiki.read`, `wiki.search` and `wiki.write`; `mcp.connect`, `mcp.list`,
`MCPHandle.call` and `MCPHandle.list`;
`send` and `reply` on `ChannelHandle`; `web.request`, `web.search`
and `web.download`; `shell.spawn` and `shell.new_session`;
`agents.create` when `subagents_enabled` is true; and `AgentHandle.send` and
`AgentHandle.delegate` either way.
`ChannelHandle` also signs `request_confirmation`, `request_input`,
`request_secret`, `request_choice` and `request_choices`. A Handle type whose
printed signature names its state Shape states that Shape once above its methods.
Each signature is written once: a signed method whose signature and
description an earlier entry already wrote stays a name, as
`IMSessionHandle.request_choice` does after `ChannelHandle.request_choice`. Every
other entry is a name. A module is one line, `module <name>: <summary>`, then
the comma-separated names of its available unsigned Tools, then its signed
Tools, then its nested submodules, then one `<HandleType>: m1, m2, ...` line
for each Handle type it introduces, naming its available unsigned methods and
attributes, with its signed methods beneath. The catalog starts with primitives, then `me`
bindings pointing to their module's types: `me.dashboard` to
`comms.ChannelHandle`, `me.parent` (when set) to `comms.ChannelHandle`,
and `me.packages` to `packages.PackagesHandle`; `me.context` is the editable
context (`standing`, `history`, `tail` and `state` as plain lists), and
`me.get(id)` returns the Handle for an object id. Bindings do not repeat methods. The Channel family
belongs to `comms`; the receiver-only `packages` module has no module-level
functions and is entered through `me.packages`. Each Handle type is stated once.
A type declaring `contract_shared_with` names the shared methods by reference,
the ones it lacks after `except`, and its own additions.
Exclusions compare available names, including locally redeclared methods.
The Capabilities preamble teaches `await handle.state()` once for all Handles;
individual method-name lists omit it.
No call is admitted merely because its name is rendered. A later admission
whose catalog no longer signs a contract the retained front still prints
renders that capabilities block from the admitted catalog: the dropped
signature and description leave, and the admission does not add a paragraph
that restates the catalog or prohibits the call. The rebuilt front absorbs the current catalog together. An addition without
a withdrawal is still reported as a definition change until the retained
window rebuilds the front. Hiding a rendered name does not refuse the call.

The module tree is a folded index: parent summary, owned Tool names, reachable
receivers and nested namespace groups. Workspace groups settings, plugins and
secrets; open/list appear only for Personal. `workspace.plugins` holds the
Plugin Catalog calls (`list`, `search`, `install`, `install_remote`, `remove`),
the binding calls (`enable`, `configure`, `disable`) and `workspace.plugins.dev`
(`new`, `checkout`, `pack`). Every call that changes the Catalog or a space's
bindings (`install`, `install_remote`, `remove`, `enable`, `configure`,
`disable`) is available only to a role that owns a space, Personal and a
workspace; a child sees `workspace.plugins` with `list`, `search` and
`workspace.plugins.dev`, which read the Catalog or write only below the
caller's own Task-private root. Python
distributions are `me.packages` (`install`, `list`, `remove`); there is no
`runtime` namespace. CallableAvailability is the single membership/admission
condition. Filtering precedes projection; a parent index remains when an
available child needs it.

The fixed order is primitives, me bindings, then the declared module order
with alphabetic fallback and children. Reachability follows declared method and
attribute return edges. Result and notice state remain separate
surfaces. Tests protect membership, the folded structure and `man()` signatures;
prose stays editable. This names the available surface before code is written
while keeping signatures and long instructions out of the static index.

**Current IM Email namespace:** Email is an IM provider in the Agent-visible
surface. Its public module is `comms.email`, with `comms.email.connect` as the
signed connection entry and `comms.email.EmailConnectHandle`/
`comms.email.EmailHandle`/`comms.email.EmailMessageHandle` as the reachable handle
types. `comms.email.connect` is a `HANDLE_FACTORY` that returns an
`EmailConnectHandle` before any network exchange; awaiting that Handle returns
the connected `EmailHandle`, so a pending or failed `EmailHandle` does not exist. Provider
setup is the child module `comms.email.setup`, whose `begin`, `state` and
`refresh` tools delegate to the shared IM setup lifecycle; `begin` and
`refresh` each return an `IMSetupHandle`, which is also how a session is
cancelled. The old public
`email` module is not an alias. Kernel operation identifiers such as
`email.connect` remain execution-layer names and are not public Tool targets.

`comms.list_configured()` projects effective configured profiles for the calling
Context from canonical lineage configuration. Same-platform, same-name entries
use the nearer Context declaration while differently named inherited profiles
remain visible. Gateway session state contributes runtime readiness and is not
the inventory authority. Each row is one
`IMConfiguredProfileRow`, which the provider constructs and the tool validates:
identity and scope come from that configuration merge, status and failure
detail from the committed profile runtime, ingress mechanisms and capability
flags from the platform's `IMSetupContract`, and `requires_user_first_message`
from whether a session has been discovered for the profile. The handle carries
those fields and no others. `profile.sessions()` rows are `IMDiscoveredSession`:
each states its binding to the calling Context (`discovered`, or `attached` with
its channel and owner) from Context communication state, so an attached session's
handle sends without a second `attach()`. A setup state is `IMSetupState`, which
declares exactly what the setup projection states. Provider setup prose
uses one credential rule: already-held caller-supplied fields go directly to
that provider's setup boundary, missing caller-supplied secrets use
`request_secret`, and provider-generated QR/link credentials are never manually
injected.

`IMConfiguredProfileHandle.activate_for_context()` is a Handle factory: it
returns an `IMActivationHandle`; awaiting it returns the `IMActivationResult`
once a session of the profile is attached to the calling Context. A discovered session is attached and greeted in the call itself; a
provider whose adapter can greet the person who completed setup opens that
conversation and attaches it in the call; otherwise the Handle stays pending
with no deadline of its own until the profile's first inbound message attaches
its session at ingress (see [Communication topology](communication-topology.md)).
The Agent awaits it and may declare it with
`await item.update(waiting_for=activation)`; leaving the wait early, by
`asyncio.timeout` or cancellation, does not end the activation.
`await activation.cancel()` ends a pending activation.
`request_input` and `request_secret` always admit a decline; an empty
`submit_label` means each surface states its own localized submit label.
Awaiting a request Handle returns a result whose `status` states what the person did:
`answered` for an explicit submit, `declined` for the card's decline. A
declined form returns no values or secret references, so a field's prefilled
`default` is never read as accepted, and a decline that carries answers is
refused. A confirmation answered no is `declined` with `confirmed` false.
Choice cards have no decline. A card nobody answers stays pending; once its
Context closes it is `unanswerable`.
An approval whose code no longer waits states that in `asker`: `code_ended` on
a card that is still open means that an approval carries the call out without
that code; on an `unanswerable` card it means that only that code could use the
call, and `taken_back` that the Agent cancelled it. The Dashboard shows either.

An Agent's already-started provider setup session is continued through its
Context-owned Handle. The setup driver proves exact live session ownership by
the caller Context and contributes that ownership to the object resolver for
challenge reads, refresh and settlement. Explicit NONE can still refuse access;
knowing another Context's session identity grants nothing. Setup ownership does
not authorize an external message or another account.
Each round is the Handle work of its own call. The login session has one more
Operation, which several rounds wait for: the commit that configures its account
completes it, and it ends without success when no account came of it.

`mcp.list()` projects the complete effective MCP server inventory for its
calling Task, including ownerless configured servers and servers contributed by
effective Plugin bindings. Each returned `connect_id` is the exact value for
`mcp.connect()`. The root `mcp.list()` inventory is distinct from
`MCPHandle.list()`, which lists remote Tools after a session is connected; the
two surfaces use separate callable and Kernel operation identities. Inventory
does not expose launch commands, environment values, or credentials, and a
remote server missing its operator grant remains visible with a typed
`needs_authorization` status.

Effective inventory reads name the Context revision used by their resolver.
`me.capabilities()` projects `plugins`, `disabled_plugins`, lineage,
and the same `ToolDocsSnapshot` used by execution. Each Plugin row carries its
exact version/digest and origin. Configuration rows name their field, optional
entry key and exact origin; `disclose_config_value` withholds opaque secret
references and provider-declared credential-bearing members. Partial disclosure
names withheld members. `workspace.plugins.list()` is a shared immutable Catalog
read and cannot substitute for this effective projection.

`skill.list()` and `mcp.list()` use effective Plugin/configuration resolution.
Package MCP servers retain package-owned launch facts; configuration does not
expose launch commands, environment values or credentials. Instance Catalog and
provider administration remain separate operator surfaces.

Activating or deactivating a Skill commits `run.skill_activated` or
`run.skill_deactivated`. The CodeRun that made the change states it in its
settlement, and the next inference's [Instructions] carry the Skill.

## Surface 2: `man()` module detail

**Owner:** `perdura.abi.tool.catalog.render_module_catalog` plus the module's
`ModuleDocs` prose provider, consuming the same effective `ToolDocsSnapshot` as
the static prompt.

**Purpose:** expand the callable surface on demand when the agent needs the
module contract. This is the right place for full signatures, descriptions, and
reachable handle methods.

**Content:**

- module prose that cannot be expressed as a contract
- tool signatures and descriptions derived from `ToolSpec`
- reachable handle-method signatures and descriptions derived
  from `HandleMethodSpec`
- per-field prose for a module-owned public payload, carried by a `ShapeDoc`;
  the corresponding callable signature still expands the returned object or
  list item fields inline so the Agent can use the value without a second type
  lookup
- a Mailbox item kind an available module delivers, carried by that module's
  `ModuleDocs.items` and reached by the item's own `meta['name']`, such as
  `man('event.fired')`
- for a live function object, the CodeRun that defined it and (if different)
  the CodeRun that last redefined it, with its title, plus that CodeRun's
  `canonical_code` fetched via the `task.canonical_code` syscall; the defining
  CodeRun is rendered as a reference only, never fetched a second time

**Reached by name, read in the settlement.** A string `man()` resolves against
the documentation snapshot first, so every folded module name answers with its
documented page although the sandbox also binds that name as a module proxy
object; only a name the snapshot does not document is resolved in the Agent's
namespace, where an Agent's own function keeps its provenance rendering, and
the object itself is still reached by passing it. A direct call needs no
`print` and no `show`: the page is something the Agent asked to see, so `man`
writes `str(doc)` to the CodeRun's own stdout and declares
`ToolResultEmission.SUPPRESS`, minting no Inbox row. The page therefore
reaches the model in that CodeRun's settlement, bounded by the
`AGENT_TEXT_DISPLAY_POLICY` that bounds everything printed, and is the same
characters `print(str(doc))` would show.

**Forbids:**

- `ModuleDocs` copying signatures or return schemas
- hiding a returned object or list item behind a bare Shape name in any
  return position: the signature is the immediate usage contract, and the
  module `ShapeDoc` supplies field descriptions and examples
- prose becoming a second source of truth for effect kind, return kind, handle
  type, or projection mode

## Surface 3: runtime bindings and handles

**Owner:** runtime binding providers and handle contracts.

Runtime bindings are live data-plane state surfaces. They are not mailbox
notices and do not travel through notice projection. Handles are durable or
reconnectable control surfaces whose methods are declared by
`HandleMethodSpec`.

Communication destination selection keeps the canonical identity boundary
visible to the Agent. An Endpoint is one sender or recipient address; a
Channel is one conversation whose membership determines its
participants. Every Channel capability is one `ChannelHandle` whose two
capability flags, both part of its identity, decide which methods it admits.
`reply_to_message_id` names the received Message the Handle answers: `reply()`
is admitted only when it is set, keeps that MessageId fixed and accepts no
replacement `reply_to`, and `thread()` defaults to it. `person_present` says a
person reads the Channel: `send(alert=True)`, which marks the posted Message as
an alert for its Dashboard reader, and the `request_*` cards are admitted only
then. A method the flags do not admit raises `PermissionError` naming the flag.
`me.dashboard` and the Handle of a Message a person sent through an IM or
Dashboard session carry `person_present`; `me.parent` and the Handle of a
Message another Agent sent do not. A communication mailbox item exposes the
anchored Handle's `reply()` and bounded Channel history, and a person's item
also its `request_*` methods; it does not expose `send()`. A new communication
selects a destination Handle such as `ChannelHandle`, `EmailHandle`, or
`IMSessionHandle`. Stored data that names a retired channel Handle type
(`ChannelReplyHandle`, `UserChannelHandle`, `UserChannelReplyHandle`) decodes
as a `ChannelHandle` with the flags that type stood for. This distinction is
provider-independent: Email, Telegram,
Feishu, Weixin, Dashboard, and future IM ingress use the same mailbox reply
capability boundary.

**Content:**

- injected `me` with `get(id)`, `history(...)`, `capabilities()`, the editable
  `context`, `dashboard`, `parent` when that Channel is open, `settings` and
  the filesystem roots `workspace`, `agentdir` and `userdir`. One `me` serves every
  CodeRun of the Agent's process; the Host sends the Context's binding with
  each CodeRun start, so a parent Channel opened between two CodeRuns is
  present in the second.
- visible handle paths produced by tool return values, mailbox projections, or
  data-plane state
- `await handle.state()` views for current handle identity and state: the
  Handle's current snapshot, read without waiting. For a native result Handle
  that names an Operation, the flat dict includes its recorded `outcome`,
  `elapsed_seconds`, `deadline_seconds` and `read` (whether the Context read
  the terminal result). The same Operation projection supplies the retained
  historical Handle rows. An AgentHandle or a WorkItemHandle, the Agent's own
  or one it delegated, reads its committed state through the Host's `me.get`
  before projecting. Where the authority that owns such an object cannot
  answer, the dict says `current=False` and holds the fields the Handle last
  received.

**Forbids:**

- reconstructing handle identity from transcript text
- treating a handle projection as an exhaustive directory of all backend state
- adding uncontracted methods to a handle object

A sandbox module refuses a name it does not own with the module as the Agent
spells it (`work`) and `Available tools` listing only its registered
tool keys. When the name is a method of a Handle type reachable from that
module, the refusal names that type and the call that yields it. The type
comes from `reachable_handle_specs`, the catalog's own return-edge walk, run
over the declared Handle-class registry. A failed import whose missing
top-level name the runtime already binds says to use that name directly,
without import.

### Agent imports and asynchronous calls

Each CodeRun is an asyncio task on the Agent's one resident event loop,
compiled with top-level `await` against the Agent's shared namespace. Agent
code imports and uses the real `asyncio`: `await`, `TaskGroup`,
`asyncio.timeout`, `gather`, `wait`, `as_completed` and `to_thread`. There is
no Agent asyncio facade and no Perdura waiting protocol. Switching happens only
at `await`; CPU-bound or blocking synchronous work goes through
`await asyncio.to_thread(...)` or a shell process. Tasks a CodeRun creates
belong to its scope and the CodeRun settles when all of them end.

A visible Tool or Handle method call submits its work when it is called, as
`asyncio.create_task` does: the request is recorded durably before the call
returns its Handle. Awaiting the Handle at once returns its terminal value or
raises; keeping it unawaited lets the work run while the code continues, and a
Handle stored in a top-level name can be awaited by another CodeRun of the
same Agent. Cancelling the awaiting coroutine or an `asyncio.timeout` expiry
stops only the wait; `await handle.cancel()` stops the work. A call that waits
for a person's approval has no Handle yet, and its `state` and `cancel` answer
by its Operation without waiting for the decision. After a process
rebuild, a Handle restored from the namespace snapshot is rebound by id and
awaits as before; an object already ended returns its terminal value at once.
Runtime and provider concurrency keep their existing coroutine-local
attribution and structured ownership. Host code outside the sandbox context
still receives a coroutine. A CodeRun's code is rendered in the context tail as
its title line plus canonical code, with no XML wrapper.

### Browser Locator, Page and session surface

The Agent-visible Locator is Playwright's own `Locator`: the same member names,
parameters, defaults, return types and error text, and nothing per member is
written by hand. A Playwright `Locator` never enters the sandbox. A locator is
the recorded chain of the Agent's own calls -- `page.get_by_role("button",
name="Go").nth(0)` -- held by `LocatorHandle` as canonical JSON, so equal calls
are one identity. Building one is local and makes no syscall. Any other member
is one kernel operation, `browser.locator.<member>`, that sends the chain and
the arguments to the Host, which replays them with `getattr` on the real
Playwright Page or Frame and calls the member.

The callable members are exactly the classification rows in
`perdura.plugins.builtin.browser.locator_classification`,
`page_classification` and `input_classification`: each states whether a member is
exposed as a chain step, read, action, navigation, script, screenshot, page
action or state with an effect and a permission class, or why it is excluded.
`locator_surface` reads signatures, return types and prose from the installed
Playwright when it loads, so no per-member record is stored, and a Playwright
member without a row is not offered. Playwright is installed on demand and the
sandbox never needs it: there a handle forwards a call by parameter name (the
positional names are stated beside the rows), records chain steps without a
syscall, and the Host binds the arguments against Playwright's signature, so an
unknown or missing parameter is refused by the Host. The release is pinned to one
exact version by `packages/perdura/pyproject.toml` and `uv.lock`; tests require
one row for every public member, the stated positional names to be Playwright's
and `PLAYWRIGHT_VERSION` to be the installed release. The launch path makes no
second comparison. A call that acts, runs script or
waits is gated under its own name (a grant for `click` does not cover
`evaluate`); a read of the Task's own page is exempt.

The differences that the boundary forces are stated, closed and tested. A
`re.Pattern` crosses as source and flags and is rebuilt on the Host, so a flag
JavaScript lacks fails with Playwright's message. A locator passed as an
argument (`filter(has=...)`, `and_`, `or_`, `drag_to`) crosses as a nested chain
and only when it belongs to the same page or frame. `all()` returns the
`LocatorHandle` for each match, and `screenshot()` saves the image and returns
its path: at Playwright's `path` when one is given, written by the Task's own
process, and below `me.agentdir/screenshots/` otherwise. Members that return a live object or take a callback or a Host file
are excluded. The four Playwright properties that build a locator from the
selector alone -- `first`, `last`, `visible` and `content_frame` -- are
attributes, as in Playwright, and reading one makes no Host call. Playwright
builds the first three exactly as `nth(0)`, `nth(-1)` and
`filter(visible=True)` build theirs, so reading one records that call and is
the same Handle; no chain call builds `content_frame` that way, so it is
recorded as its own step and the Host reads Playwright's own property. A Handle
method is a declared call, so the Handle's description, not its method list,
states each attribute.
A read answers with Playwright's own type. A `str` is passed through unchanged,
including when it is longer than `BROWSER_READ_CHAR_BUDGET`; the caller can
retain it and use the one `show(value, offset=..., limit=...)` page model when
display context is needed. A list, dict or other structured value whose JSON
encoding is longer than the budget raises `ValueError` naming its size, the
budget and a narrower call, because structured data is never silently cut. No
script text is inspected: `evaluate()` returns what its script returns, DOM
reads included.
A locator or page member's timeout is the call's own operation timeout:
`timeout=` in Playwright's milliseconds, else the Agent's `operation_timeout`
setting; the Host always passes Playwright an explicit timeout, resolved in
`plugins/builtin/browser/operation_budget.py`. When Playwright stops a call at
that timeout, the `TimeoutError` raised in the Agent's code says what did not
happen -- how many elements the locator matched, counted once right after, or
that the page did not reach its state -- and keeps Playwright's call log. A
wait returns a `BrowserWaitHandle` immediately. A wait's `timeout` is
Playwright's milliseconds and reaches Playwright as the Agent wrote it;
`operation_budget.durable_timeout` is the one place that admits it. An omitted
durable `timeout` is the pinned Playwright's own default, which the
`operation_budget` states as `PLAYWRIGHT_DEFAULT_TIMEOUT_MS`; a
named `timeout` (milliseconds, at least 1) is used as named; either fails the
wait as an Operation outcome whose deadline is that many milliseconds after it
was requested, and that timeout failure is the result its readiness delivers.
`timeout=0` is Playwright's no-limit: the wait runs until its condition holds,
its page or browser closes, or its owning Context is released.

`page.wait_for_event(event, timeout=...)`, `page.wait_for_url(...)`,
`page.wait_for_load_state(...)`, `locator.wait_for(state=..., timeout=...)`
and the two condition waits `page.wait_for_function(expression, *, arg=...,
polling=..., timeout=...)` and `locator.wait_for_function(expression, *,
arg=..., timeout=...)` are the bounded exception: they return a durable
`BrowserWaitHandle` immediately. The Page `predicate` is withheld, callback
members remain excluded, and only lifecycle events whose result is serializable
are supported. A condition's expression is JavaScript source and `arg` is wire
data. The Page condition uses the default and minimum polling intervals declared in
`plugins/builtin/browser/operation_budget.py`; `polling` also accepts `'raf'`.
It re-runs in the new document after a navigation, and its
result's `value` is the truthy result read once as JSON, bounded by
`BROWSER_READ_CHAR_BUDGET`, with its JSHandle disposed in the Host; a DOM node,
a non-JSON or over-budget value, or a throwing expression fails the wait. The
Locator condition is called with the element the locator resolves to on each
check, so a re-render does not end it, and its result's `value` is null. The Host
completes the Handle through the existing Operation ledger; `await handle`
returns `BrowserWaitResultDict` `{wait_kind, value, held_at_start}`, and a
settlement no coroutine awaits reaches the Agent's Inbox with the same result,
with a large `value` stated as its shape. `value` is null for
every wait but a Page condition.
`held_at_start` is a boolean for the condition waits -- `wait_for_function` on
a Page or Locator, `locator.wait_for`, `wait_for_url` and
`wait_for_load_state` -- set by one check the Host makes of the wait's own
condition inside the factory call, before the wait starts, and null when that
check gave no answer and for `wait_for_event`; a delivered result whose `held_at_start` is true was no new
event, which `man()` says. No live Playwright event,
element, JSHandle, or callback crosses the Agent boundary.

The Page and the session are the same mechanism applied to Playwright's `Page`
and `BrowserContext`, with one more table each. `PageHandle` offers every exposed
`Page` member -- `goto`, `reload`, `go_back`, `go_forward`, `aria_snapshot`,
`title`, `evaluate`, `screenshot`, the waits, `set_viewport_size`, `close` --
each one kernel operation `browser.page.<member>` gated or exempt by its row: an
action, a navigation, a script or a wait is gated under its own name, and a read
or a change to the Agent's own page is exempt. An element is addressed through a Locator: the `Page` members that take a
selector string and then do what the Locator's own member does are excluded
rows whose reason names that member, except `inner_text`, which is Playwright's
own `page.inner_text(selector)` and is offered as INTERIOR (`info_entry=False`;
`man('PageHandle')` lists it under Also). Apart from the chain constructors
`page.locator(selector)` and `page.frame_locator(selector)`, `inner_text` is
the only exposed `Page` member with a leading `selector`.
`BrowserSession` is `BrowserContext`:
`new_page()`, `pages` and `close()`. `browser.create()` has no Playwright
counterpart because the Host launches the process. Its differences are the
closed list a test states one by one. `url`, `viewport_size`, `is_closed()` and
`session.pages` are synchronous in Playwright and cannot make a call, so each
Host answer for a page carries their current values and the sandbox refreshes the
handles from it -- also for an answer to a call on a locator of that page: they
are current as of the last operation, and `wait_for_url()` makes `url` current
after a page navigates itself. A Playwright property cannot be declared as a
`HandleMethodSpec`, so the two attributes and `pages` are stated in their
handle's description, and `is_closed()`, which Playwright declares as a
synchronous call, is one. `console_messages()`, `page_errors()` and `requests()`
return plain dicts without headers or bodies. `goto()`, `reload()`, `go_back()`
and `go_forward()` return what Playwright's navigation returns: `None` when it
returns `None`, and otherwise a plain dict of the `Response`'s `url`, `status`,
`status_text` and `ok`, with no headers and no body.
`close()` of a page or a session returns the control status rather than
Playwright's `None`, and on any session Handle a `close()` of a session already
closed dispatches nothing and returns `already_ended`.
`screenshot()` returns a path; the Host never receives its `path` argument and
refuses one. A
navigation retries once when the proxy resets the connection.

These differences are taught where a Playwright-fluent Agent would otherwise
write from memory, not patched into errors. The `browser` module row says the
surface follows Playwright's names while its returns and waits differ, and
sends the Agent to `man('PageHandle')` before first use. The `PageHandle`
description opens that page with the navigation dicts, the screenshot path,
the plain-dict reads, every `wait_for_*` returning a `BrowserWaitHandle` at
once, the millisecond `timeout` and the `AttributeError` of a member not
offered; the `LocatorHandle` description states its screenshot path and its
waits the same way. Each member whose result or wait differs is an entry
(`info_entry=True`) printed with its signature on its Handle's page, not left
under Also, so one `man()` read gives the call form; `BrowserSession` says it
offers only `new_page()`, `close()` and `pages`.

The input devices `page.keyboard`, `page.mouse` and `page.touchscreen` are
pure synchronous properties returning KeyboardHandle, MouseHandle and
TouchscreenHandle. Their declarations become `HandleSpec.attributes`
(`HandleAttributeSpec`), distinct from callable methods. Registration checks
property descriptors, unique/disjoint names and registered concrete targets;
the shared catalog closure follows these attribute edges for documentation,
Capabilities and sandbox binding. Selected snapshots remove unavailable edges,
and reading a withdrawn attribute is refused locally.

Each input device is a logical page view carrying browser_id/page_id. Reading
it has no syscall, invocation or external effect. The pinned method
surfaces use the existing page lock, exact Context/execution ownership, object authorization,
operation evidence and state reports. Delays remain milliseconds; there is no
Agent timeout parameter. An input command without native timeout uses the
Agent's operation timeout. On timeout the Host closes only the owning page before reporting
an unknown outcome; it never retries input. Page close removes held input state
without affecting subsequent input on sibling pages. `has_touch` is an explicit
browser configuration field defaulting to false and applies to new contexts.
Pure attribute-produced logical views restore immutable identity without input
replay or resource acquisition.

### A Plugin UI is reached through the browser

`me.capabilities()` exposes effective Plugin rows with an optional
`ui` descriptor containing its `app_link` and declared ports. The `app_link` is
the Host-issued Dashboard link to the app's own page in the workspace that
enables it, built on the Host's Dashboard address with the Dashboard's own URL
state; it is what the Agent gives the person. `workspace.plugins.install()`
and `workspace.plugins.enable()` return the same link for an app they enable.
The app frame's internal document address and its Bridge token are never
Agent-visible. `workspace.plugins.list()` lists Catalog artifacts. The effective
application projection must match the exact binding version, digest and
declaring Context.

Open `http://plugin-ui.perdura.invalid/<plugin-name>/<version>` in the Agent
browser to see the exact enabled app with the Dashboard frame and theme.
`page.frame_locator("iframe.dashboard-frame")` selects the app's document.
The Host answers requests in that browser, under its owning Context and
current execution. The reserved origin serves the app's assets, descriptor,
theme and authorized declared ports together with the shared Dashboard bundle.
The reserved location opens only in the Agent's own browser and is never a
link for the person; the `app_link` is the person's.

`browser` is declared only when the Chromium executable the pinned Playwright
release names passes the Host launch-readiness probe. Successful probe reuse
is keyed by runtime identity as described in
[Startup and configuration](startup-and-configuration.md). An unavailable
browser is withdrawn through `withdrawn_tool_modules` before catalog
publication; dispatch, info and man consume that same set, so no browser Tool,
Handle or signature is declared. The same composition records the module in
`absent_tool_modules` with a typed `AbsentModuleReason` (`not_installed`) and
its installation command, carried on `ToolDocsSnapshot.absent_modules`. The
one capability projection then lists `browser` as an unavailable module (state
`unavailable`, no members), and `man("browser")` states the same fact: the
browser is not installed on this Host and the person installs it with
`./scripts/install.sh --with-browser`. The text states the fact only; it
chooses nothing for the Agent, teaches no permission rule and adds nothing to
the static instruction body. Web search and request are unaffected. Diagnostics
name the cause and installation command.

## Surface 4: tool result and mailbox notices

**Owner:** the tool-result notice owner registered for the concrete tool or
handle method, gated by `ToolSpec.result_emission` or
`HandleMethodSpec.result_emission`.

Every callable also declares `result_authority` on its spec, with no
default: `RUNTIME` for the runtime's own record (shell and Python output,
receipts, Context, Work, Plugin, Skill and events results) or `EXTERNAL` for
content read from outside it (web search and request, browser members, file
reads, email reads, MCP calls, Channel history, `me.context.search`,
`workspace.plugins.search`). Protocol defaults state theirs: an
`AsyncResultProtocol` declares the authority of its `get`, `messages` and
`thread` are `EXTERNAL`, and every other default is `RUNTIME`. The dispatcher
captures the declaration on the syscall request, so the notice and the
Operation's settlement resolve to it.

Tool-result notices are the agent's control-plane breadcrumb for a completed
tool invocation. With `ToolResultEmission.EMIT`, one visible invocation
produces exactly one such notice, whatever number of syscalls its body raises.
`ToolResultEmission.SUPPRESS` produces no tool-result notice while retaining
the canonical lifecycle fact. The notice data is the invocation's own outcome:
the gist the tool authored, projected once at the invocation boundary by
`project_agent_json`. Each callable declares its gist form on its spec
(`ToolGist`): `value`, the gist is the return value, or `digest`, the callable
returns a `ToolCallOutcome` whose gist it built with `perdura.abi.tool.gist`.
A callable whose result is what the Agent called it to see declares `value`,
and one whose result is optional to look at declares `digest`.
An emitting spec that declares neither is refused at construction, and the
boundary refuses a `digest` callable that hands back a plain value; no gist
defaults to the return value.
A digest uses one vocabulary -- `chars`, `lines`, `items`, `keys`, `head`
and `tail`, with their limits declared in `perdura.abi.tool.gist` -- beside the callable's own decision
fields, and a result that is small is its own gist. A browser member, being
generated, takes its form from the one classification in
`plugins/builtin/browser/browser_gists.py`, which refuses a read it does not
name. A Handle answers with its own projection wherever it appears in a gist,
and that is the only reshaping the projection or the presentation applies.
A result Handle states the digest of its awaited value once, as
`ResultCapability.result_digest`; the row of an awaited result and an Operation
settlement delivered to the Inbox both state `result_gist` of the same value.
No advice is attached beside a result: a call's return value and the text of its
error are all the Agent reads of it. An answered interaction's reply states
the answer as the value awaiting its request Handle returns; every interaction
request,
browser wait factory, `spawn`, `shell.sudo` and `shell.external` declares
`ToolReturnKind.ASYNC_HANDLE`, which `ContractRegistry` accepts only for a
target whose `HandleSpec.result_read_later` registration derived.
A successful call whose fact another Agent-visible item already carries is not
admitted as a second notice: the registration narrows admission (`admit=`) and
the tool-result fact is still minted and recorded. A successful `show` of an
image, a PDF, text, or a Python value is carried by `observation.show` or
`plugin.tool-file.shown`. A successful `show` of a type the active model cannot
attach publishes no shown fact, so its tool result is admitted; that text says
the active model cannot attach the type and that no content from the file is
included, and it does not count as a show for a later write. A directory is
not an unattachable type and not a listed modality; `show(path=)` of a
directory returns a one-level listing as text, publishes no shown fact, grants
no grounded write, and does not count as a show.
A successful
`reply()` or `send()` is carried by the sender's own
`communication.message_posted` receipt; a failure is always admitted. Which of
the two a call mints is decided by the
argument: `show(path=...)`, raw bytes, and a positional `str` or path object
naming an existing file inspect a file, and every other positional argument is a
Python value that mints `observation.show` with one contiguous page. Both value and text-file pages
expose `text`, zero-based `offset`, effective `limit`, full `total`,
`truncated`, and explicit `next_offset`; the same top-level `show` entry reads
the next page. `mime` and `page` remain file/media arguments, while value
`offset` and `limit` are the continuation controls.

One CodeRun's observation text -- stdout and every show together -- is bounded by
one constant, `perdura.primitive.text.OBSERVATION_TEXT_CHAR_LIMIT`, which the
output display policy and the observation section both read. A text page
is built to `SHOW_TEXT_WINDOW_CHARS`, that constant minus the reserve one
label, one trailer and the section header need, so a window the model is shown
is never cut a second time on its way to it. After stdout, the shows of a CodeRun
are displayed in call order, each whole while it fits in what the section has
left; the first that does not fit, and every show after it, is listed under its
own label with the call that reads it. Each displayed text show is labelled
`[show] <filename> offset a-b of T`, and a page that ends before the end of
its file states the remaining range and the exact next call,
`await show(path='<path>', offset=<next_offset>, limit=<limit>)`. The rule is applied once, when the
CodeRun's settlement first reaches the model, and the rendered bytes are then fixed;
The prompt contract is declared in `kernel/execution/agent_prompt.py`.
Stdout is the display
`render_step_output_text` folded once when the CodeRun's output was recorded, its
head and tail within the limit declared by `perdura.primitive.text`, around
one omission marker that names
`whole at` the Agent path `me.agentdir / 'stdout/<CodeRun id>.txt'`, where the
Host wrote the whole UTF-8 body; the observation section emits that display as
it stands. An omission marker names `whole at` a mailbox gist or that stdout
file. A shown window still grounds a
write to the whole file, because the recorded hash is of the full file,
and a show listed as not shown grounds it
too. A visible callable that changes something returns the state it
left as a plain
dict, which is what the Agent's own code receives; a memory mutation returns
its Handle's state and this notice's `gist` adds `content_chars`, the body's
length after the call. Only an `OBSERVE` callable or a `SUPPRESS` Tool may
return `None`.
A projection returns data only; the common
MessageTransformPipeline attaches the canonical envelope meta. `meta.at` is converted from the canonical timestamp exactly once using
the recorded timezone policy.

The full projection — how a canonical Message becomes agent-visible through
the registered projection, the `meta`/`data` boundary definitions, and the exactly-one-owner rule per tool — is owned by
[`fact-to-mailbox-notice-pipeline.md`](fact-to-mailbox-notice-pipeline.md). In
short: `meta` is kernel-owned envelope/routing state and `data` is
owner-projected payload. The callable
contract derives the public tool identity and binds the owner at registration;
startup validation probes each producer through the same transform. Rendering
is the downstream LLM-adapter boundary and is not a Transform stage.

**Forbids:**

- treating `result_emission` as a value projection strategy
- unowned success fallbacks
- default notice transforms that infer owner semantics after the fact
- splitting one raw payload into `meta` and `data` without an owner declaring
  the boundary
- putting routing, resource, or mailbox binding identifiers into visible
  communication data; those are private runtime bindings keyed by canonical
  `MessageId`
- generic success guidance that does not identify a concrete next operation
- repeating a provider catalog already present in the static module summary

## Surface 5: data-plane state

**Owner:** data-plane section providers and source-backed reducers.

The data plane is the current-state section of the prompt, rendered from
snapshots: pending Inbox inputs, WorkItems, running code with each CodeRun's
title, wait and written names, the variable observation, and for Personal the
Workspace directory. The Agent may delete or edit its entries; an entry the
Runtime pins (the instructions, the Agent's own open WorkItems, running code,
unanswered cards and questions, pending `NeedsDecision`) is restored.

**Content:**

- durable state summaries
- current public handles and stable owner paths
- the four absolute filesystem roots bound on `me`
- the effective user timezone for the current inference, at
  `me.settings.user_timezone`
- state that should be trusted over transcript summaries

**Forbids:**

- treating control-plane transcript text as the authority when live state is
  available
- hiding mutable business state only in a tool-result notice
- adding data-plane sections without an owner-specific provider

## Time values

An Agent meets an absolute instant as one of two kinds, and every duration it
writes is seconds. What an Agent can read it can write back, so an instant read
from the runtime is a valid input wherever an instant is accepted.

| Surface | Direction | Kind |
| --- | --- | --- |
| `item.meta["at"]` | read | ISO-8601 string carrying the Agent's UTC offset |
| `me.started_at` | read | ISO-8601 string carrying the Agent's UTC offset, byte-identical between its printed line and its live binding; in a CodeRun, when that CodeRun started |
| Inbox header `at=` | read (comment) | the same wall-clock time without the offset; the zone is stated once in `me.settings.user_timezone` |
| `timestamp` on task history, shell and browser records | read | epoch seconds, `float` |
| `IMSetupState.expire_at` | read | epoch seconds, `float` (the gateway and Dashboard statuses keep the provider's milliseconds) |
| `events.source.timer.at(fire_at)` | write | an instant: epoch seconds, an ISO-8601 string with a UTC offset, or an aware `datetime` |
| memory `stale_after` | write | an instant of the accepted family, or a calendar date `YYYY-MM-DD`, which is the start of that day in UTC; stored, returned and compared as an instant |
| `events.source.timer.after/every(seconds)`, shell `timeout`, web `timeout` (a number, or `(connect, read)` on `web.request`) | write | seconds |
| a browser member's or browser wait's `timeout`, and `page.wait_for_function(polling=)` | write | **milliseconds**: the named exception to "durations are seconds", Playwright's own unit; a wait's `timeout=0` is Playwright's no-limit |

`perdura.abi.temporal.admit_instant_epoch_seconds` is the sole admission of an
Agent-written instant, and `perdura.abi.temporal.admit_duration_seconds` of a
duration; a naive value (no UTC offset) names no instant and is refused with a
`ValueError` that names the accepted forms, never read in a guessed timezone.
The tool edge normalises before a value reaches a payload, so durable models,
the public HTTP contract and the Dashboard keep epoch seconds. A relative
`timeout` is resolved on the Host against the command's own clock, not from a
clock read in the sandbox, and the recorded operation carries the absolute expiry.
`perdura.abi.temporal.render_iso_timestamp` is the sole conversion from epoch
seconds to the aware string.

## Return value boundary

The Python return value is what the caller receives in the executing code. A
tool-result notice is what later inferences can observe. A data-plane section is what
the next prompt receives as pinned state. The first two are two views of one
value and are read at different moments; the third is different state:

- return values are call-local program data
- tool-result notices are the JSON projection of that same value, observable
  from the next inference
- data-plane sections are current durable state

Perdura-owned callable results use frozen Pydantic models at this boundary
(`HandleStateResult`, `ChannelMessageView`, interaction results, shell/file
results, and the other catalogued public result models). A result model is
call-local data; the mailbox carries its projection rather than a second value
derived from somewhere else, and it is not persisted as a second authority. The nominal model is an implementation/type-checking aid,
not the Agent-facing return annotation: `ToolSpec.signature` and
`HandleMethodSpec.signature` expose the expanded fields directly. Handle names
remain allowed for capability returns because they are the next callable
surface; value and collection results do not require the Agent to discover a
model name before reading their fields.

When one tool needs more than one of these, the owner must define each surface
explicitly.

## Failure boundary

A tool call that does not produce a value raises; it never returns a status the
Agent could forget to inspect. Which exception it raises is selected from the
operation's recorded `OperationOutcome`, so the Agent branches on a type rather
than on message text:

| `OperationOutcome` | Agent-facing exception | external effect |
| --- | --- | --- |
| `failed` | `OperationFailed` | did not apply |
| `cancelled` | `OperationCancelled` | may have applied if it had started, else did not |
| `timed_out` | `OperationTimedOut`, also a standard `TimeoutError` | may have applied if it had started, else did not |
| `outcome_unknown` | `OperationOutcomeUnknown` | may have applied |

An ending names what ended the call, not whether the call ran. Whether it had
started is the recorded `started_at` of its row, and `OperationOutcomeCertainty`
is derived from that: `not_started`, `may_have_run` or `terminal_result`. A
command, server call or web request that its own limit or a cancel stopped while
it ran is `may_have_run`, and its sentence says so.

`OperationFailure` is the common base. The set is bound into the Agent
namespace by name, so `except OperationOutcomeUnknown:` needs no import. Every
raised instance carries the originating `SyscallError` as `.error`, whose
`category` and `code` are typed fields. Its text is the error's
`agent_sentence`; the developer text stays on `.error.developer`.

### Failure sentences

Every Agent-visible error carries two texts of separate types: the
`agent_sentence` the Agent reads and a `developer` diagnostic that logs and the
Dashboard read. Every producer assigns the sentence where it builds the error;
none defaults it to the developer text. Every Agent-visible path -- the CodeRun
settlement, the context tail, the tool result row and a delegated WorkItem's
failure read by its delegator -- states it through one renderer, `agent_error_text` in
`perdura.abi.execution.agent_failure`, and the prompt-assembly modules may not
import or read the developer diagnostic (an import contract and the
`agent-text-reads-no-developer-diagnostic` architecture rule). A producer
without a domain sentence takes one from the same module. A sentence never
states an internal model, class, module, file or function name, an identifier
or a pydantic rendering.

- A malformed call receives up to two corrections before the inference fails. Its parser states
  how to supply a valid `code` call, including a non-empty code
  string; constructing the refusal never substitutes an empty sentence for
  an exception without its own wording. Empty or whitespace-only exception
  text uses the shared failure sentence at the producer, including Plugin
  activation failures.
- A refused argument -- a Host provider's argument model refused a value, or
  the call did not bind to the callable -- is stated as the tool by the name
  `man()` resolves (`web.request`, `ShellSessionHandle.spawn`), each refused
  public parameter with the type its signature declares and the type that was
  given (never the value), and `See man('<tool>')`. Its code is
  `tool_argument_invalid`. A provider may declare a hint for a parameter
  through `validate_tool_arguments`; spawn's `command` hint says that command
  is an argv list such as `["curl", "-s", url]`, that shell syntax is
  `["bash", "-lc", "<script>"]` and that a multi-line script is
  `input='''...'''`. A string command is not split.
- An exception of no recognised kind is given its sentence where its error is
  built: its own plain text, such as the Playwright error text the browser
  surface forwards, or, when that text is developer text -- a file or function
  location, a `key=value` diagnostic tail, a model or Python callable name --
  `<tool> failed: <clause>. See man('<tool>').`, where the clause follows the
  exception's kind (arguments not accepted, not found, refused, did not finish
  in time, did not complete). The recorded syscall dispatcher does this for a
  Host provider failure and the sandbox for a tool's own exception; a runtime
  failure outside the Agent's code is given its sentence the same way where
  its CodeRun failure is built. An exception in the Agent's own code keeps its
  line, type and message.
- An outcome-unknown result says the call may or may not have taken effect and
  to check before retrying. The recorded outcome stays `outcome_unknown`, a later result read
  still raises `OperationOutcomeUnknown`, and an operation that never began
  still reports that it did not start.

Secret values still pass exact redaction, but a value shorter than
`MINIMUM_SUBSTRING_REDACTION_LENGTH` replaces only a whole text, never a
substring of other text.

The same mapping answers both crossings: the inline reply to a `sys_call` and
the durable result an awaited Handle reads back through `operation.result.read`.
Awaiting a Handle waits for its Operation's terminal record and then returns
the value or raises the mapped exception; an unsettled Operation is never read
as a value, and there is no not-ready exception. Cancelling a waiter does not
request cancellation of the shared Operation; `await handle.cancel()` does. The
failure types are injected into the sandbox globals with
`AGENT_OPERATION_FAILURES` and bind without import, as does the standard
`TimeoutError` an operation's own timeout raises. `KernelError` is not injected
as a catch-all.

`NeedsDecision` and `StaleSource` are injected with them.
`raise NeedsDecision(reason, evidence=...)` settles the CodeRun
`needs_decision`, commits the namespace and wakes the Agent's own model once
for that settlement; it never wakes another Agent. `StaleSource` is raised into
the code when an effect or `item.complete` that declared `based_on=[refs]`
finds a source version changed since it was read; it is an `OperationFailed`,
so code that handles that failure handles this one too. Work that cannot be done is
settled with `await item.cancel(result="failed", note=...)`, and the
delegator's `await item` raises with that note. A completed result that
contains the finished parts is a legal completion when one required part
cannot be produced; `complete` does not judge what the result says. A CodeRun's last expression value is shown to the model and
settles nothing; there is no top-level `return`.

`OperationOutcome` is also the vocabulary of an Operation's settlement status.
An Operation has one outcome: a completion that carries a result is a success,
the kernel refuses a result paired with any other status, and the settlement,
the variable observation and shell `observe()` all state the outcome the
Operation recorded. A shell invocation's exit status decides its outcome. One that exits
0 is a succeeded result, even when the sandbox refused it something along the
way, such as the version check or audit request an installer makes; the result
lists those refusals in `refusals`, one sentence each naming what was refused.
Without a refusal, a non-zero exit is also a succeeded result carrying
`exit_code`. One that met a refusal and did not exit 0 is a failure: awaiting it
raises `ShellBoundaryDenied`, which keeps its output and the refusal. A
`me.packages` command whose installer exits non-zero or cannot fetch is a
failed Operation: awaiting it raises `OperationFailed`
(`runtime_package_failed`) naming the call, its spec, the exit status and the
end of the installer's stderr.

**Forbids:**

- deciding what to do next by matching text in the exception message
- treating a `code` value as the Python class name of whatever raised it
- returning a failure as a value instead of raising

## Permission approval boundary

The sandbox mode and the approval policy are the one authority. The static
definition, the `[Capabilities]` lead and the always-listed module text teach
no permission or approval rule. The Host withdraws the
`communication.permissions` pseudo-module: guidance appears only on a refusal.
A refusal names the boundary crossed, why, and what is still possible. Under
`on-request` the work waits for Allow once, Always allow, or Deny. Under
`never` the leaving shows one card that does not wait, then is refused.
Network egress and shell boundary refusals carry the same sentence from their
canonical `PermissionRefusal`. A missing account or counterpart waits on that
same card. The card names an explicit revocation and the rule that holds it.
The Agent does not restate the buttons or send the person to settings.

A permission request names one canonical typed object, a required `READ` or
`READ_WRITE` level and a reason. Filesystem objects retain their Instance,
namespace, owner, path and explicit exact or directory extent; endpoint objects
retain their network namespace and protocol identity. Callable names and
selectors identify execution, not authority. The object algebra and its single
resolver are described in [Tool and kernel execution](tool-kernel-execution-model.md).

Each provider prepares its actual targets and immutable validated input before
requesting authorization. Browser targets come from Host-held pages and frames,
message recipients from prepared account and counterpart facts, and Plugin or
MCP targets from the actual selected binding or server. Preparation cannot
perform the requested effect. Prerequisite reads authorize their own targets.
Structural role, lifecycle, source integrity and resource-owner checks remain
mandatory. An Always-allow entry cannot remove them.

A leaving under `on-request` posts or reuses one card and the work waits.
The card names the one action and its exact object: a `shell.external` or
`shell.sudo` request carries its frozen argv, cwd, the identity it runs as,
its justification and the script it pipes on standard input or passes as an
interpreter's inline program (a secret on standard input is named, not shown),
a web request its method and URL, and a file watch its
folder. Allow once admits only the item shown, for the one Operation that
takes it. Allow for this workspace records the chosen scope on the requesting
Context, where it covers every later call, CodeRun and subscription firing of
that Context until the Context closes, across Host restarts. A child Agent
starts with its parent's workspace grants as they stand at its creation; a
child's later answers stay on that child.
The original call continues after the answer; the Agent does not retry it. Always allow is
stored on the instance. A scope is the item itself or one the Host offered: a
containing folder matched by whole path components, never home, a root or
protected storage; a host for every port; or a leading argv of at least two
arguments matched by whole arguments in the same directory. A command item
includes the digest of its standard input, so a grant of one piped script does
not cover another. A program that runs any code it is given is allowed once or
for that exact command and input within the workspace. A `shell.sudo`
command is allowed only once.
Requests that arrive while a card of the same CodeRun is unanswered join it as a
checklist. Deny is not stored as a sandbox grant. Under
`never` the same leaving shows one card that does not wait, then is refused.
A domain grant is an object rule on the requesting Context. A workspace rule
stays on that Context; a child created later starts with it, and it reaches no
parent, sibling or already existing child. A continuing rule
inherits through lineage and is not copied into a child. An explicit none remains until the operator changes it.

`ChannelHandle.request_approval(permissions)` remains an explicit typed
request on a Channel the caller belongs to and a person reads. The same
interaction protocol serves IM session handles. Code that awaits the request
holds the answer and goes on with it. Requests already decided by current policy receive the
policy answer; pending equivalent requirements reuse their existing request.
A folder, a deletion or an instance change is asked on its own card and is
answered for that one use only.
The returned `ApprovalRequestHandle` exposes that request's recorded decision.
Reasons explain canonical requirements; command output and private boundary
facts remain execution evidence rather than a second approval authority.

A workspace answer is durable state of the requesting Context for its later
calls and wakes, whatever its instructions say, until the Context closes. An
Allow once answer is held until one Operation takes it and is never copied. Always allow is the instance list.
A refusal answers the work that asked: it holds until that code has settled and
an Inference that could read its result has ended. After that, the same thing
may be asked again.
An Agent cannot edit the sandbox mode, the approval
policy, the network switch, or an always-allow entry, and a textual reply is
not authorization.

`--non-interactive` does not answer a sandbox approval. Ordinary
non-interactive confirmation retains its automatic affirmative answer; that
answer grants no leaving. Private model-search configuration is
shown only to the operator: Agent-facing failures disclose the model identity
and canonical request references without exposing endpoint or credential facts.

Owned Contexts, Channels and live resources contribute defaults to the same
resolver. A successful earlier operation or a historical admission cannot
authorize a different resource. Stored object rules do not decide a sandbox
leaving. An account and a counterpart are authorized by a grant of that exact
object, or by the requesting Context's current authenticated setup of that
same object. An all-objects grant does not authorize them. A stale login, an
ambiguous identity, or a closed Context is refused without a card.
Every continuing effect rechecks current authority on its frozen targets before
its actual I/O boundary. Secret read authority permits opaque Host substitution,
not plaintext export.

`shell.sudo` and `shell.external` prepare the actual execution environment,
working directory, frozen dotenv input, credential selection and secret
bindings. They require `READ_WRITE` on the real environment plus the independent
file, endpoint and secret requirements their effect reaches. `shell.sudo` uses
the Task's filesystem and network boundary, or none under `full-access`, as the
Host's account: on a root Host that is root, without the capabilities that would
undo the boundary, and on any other Host it adds no right;
`shell.external` runs as the Host identity, root on a root Host, through the
ProcessBroker, outside the Task's Seatbelt or bwrap boundary and namespaces, in its admitted
working directory, so the command may establish its own sandbox. Its required
environment principal is that Host identity on every boundary, and each command
is approved on its own, on a root Host as on any other. Neither creates an
ambient root session, receives a sudo password or serves as
an automatic fallback from an ordinary Shell failure. Native confinement and
protected filesystem paths remain structural boundaries. The Task's view mounts the
Host's system tree read-only for the ordinary Shell and `shell.sudo` alike, so
neither installs system software: a write refused there settles as a refusal of
kind `read_only_system_path` whose route is `shell.external`, which installs
system packages as the Host identity. A command stopped at a protected key or
credential path settles as kind `protected_path` with the same route.

Browser observation uses `READ` on its actual held resource and endpoints;
actions and arbitrary execution require `READ_WRITE`. The Host derives current
page, frame and navigation targets rather than trusting an Agent-reported URL.
A Plugin UI route retains its exact enabled package and Context ownership.
Web requests and downloads recheck each real redirect destination under current
authority. Configured search instead uses its frozen service and opaque binding
identities. Network route, DNS pinning and cross-origin credential protections
remain independent structural constraints.

Native creation, when the admitted `subagents_enabled` preference is true (the
default), uses `agents.create(instructions)` to provision a child with an
independent context and namespace sharing the caller workspace, its directory
and memory, and the caller's authority; a child that needs more requests it
through the ordinary approval card, and the grant stays on that child. It
returns an AgentHandle. Creation makes an Agent and carries no work: work
reaches it by `item = await child.delegate(task, done_when=[...],
returns=..., inputs=..., parent=...)`, which creates the child's WorkItem when
the child receives the delegation, and `await item` returns the completed
`result` or raises with a failed cancellation's note, when it has one. `parent` names the
delegator's own WorkItem that the delegation serves. Delegate substantial,
separable work with bounded scope, relevant inputs and a clear result; batch
short mechanical work directly. Share filtered search findings once, and do not
duplicate an active owner unless explicitly replacing it. Children normally
complete their assigned scope directly and further delegate only substantial
independent parts. Verified files from a failed delegation remain reusable
without establishing that it succeeded. WorkItem results, shared file writes
and messages are distinct outcomes. A child closes itself once it is idle with
no open WorkItem; a message or a delegation to it, or `await child.reopen()`,
opens it again with its namespace and context restored from snapshots. When the
admitted preference is false, that entrance, its signature and description,
and the agents-module creation teaching are omitted from the effective catalog
and manuals. AgentHandle methods and Personal `workspace.open` remain. Role
availability still governs call admission.
Only Personal has `workspace.open(instructions, folder=None, model=None)`,
creating a direct child with its own workspace directory and memory, isolated
from sibling workspaces, or on an existing
Host folder: the Host admits the folder by the Dashboard folder rule, then a
card in Personal's conversation names it as an exact workspace-folder object
that only the person's answer authorizes, never the sandbox mode or an
always-allow entry; a refused folder or a denied card opens nothing. model is a
configured model id that runs the workspace from its first inference; an
unknown id is refused with the configured ids. A workspace persists until the
person archives or deletes it; idleness reclaims only its process. Personal
also has `workspace.list(*, include_archived=False)`, which lists open
workspaces unless closing and closed ones are asked for; the Workspace
directory in Personal's current-state section shows each one's instructions,
status and open delegations.
`AgentHandle` offers `send`, `delegate`, `history`, `cancel` and `reopen`.
`deliveries()` and `fetch(delivery, *, to=None)` read what the work of an Agent
delivered, whoever gave that work, and only the Agent that opened it may call
them. fetch copies the stored version, not the live file, through the Host
download authority: by default into `me.agentdir/downloads`, with a numbered
suffix when the name is taken. The other Agent's directories stay closed.
`capabilities()` answers what `me.capabilities()` tells that Agent itself, also
only for the Agent that opened it. In Personal, `cancel_subscription(id)` ends
an active subscription of a workspace; `state()` lists the ids.
Its `search`, which `me.context.search` uses, reads the Context's recorded
history, including native Inferences and CodeRuns and retained historical
Step records, through the Context's history query authority.
On a workspace's AgentHandle Personal also operates it as the person does:
pause() and resume() hold and release its input, close() closes it,
reopen() restores any closed workspace, the person's included, exactly as the
operator restore does; rename(title) and revise(instructions) submit the
person's metadata change, with Personal as a title source, and the revised
instructions reach the workspace as an Inbox input; delete() deletes a closed
workspace once the person approves a card naming it as an exact
workspace-deletion object, and a denied card leaves it intact. Workspace Agents
and their children lack Personal's workspace rename, revise, delete and
workspace.open/list operations. They may close or reopen a strict descendant
under the same lifecycle authority. `cancel()` addresses a strict descendant
and is refused on the caller's own Context; an Agent ends its work by settling its WorkItems.
Delegation cannot widen access: what a delegator reads of the work is the
WorkItem's result and its published files.
Controls need no revision and act on current work when the target Actor
processes the command; operator compare-and-set controls are unchanged.
`await child.state()` reads the child's snapshot: instructions, status, open
WorkItems, active subscriptions with next fire and latest result. history()
reads recorded evidence on the held Handle, paged, with `refs=` for exact
items.

Each catalog callable has one availability condition, projected before
Capabilities/man and checked during structural admission before object authorization. Personal lacks ordinary child creation, the timer, file and webhook
event sources, browser automation and persistent shell sessions. Settings/plugins/secrets are grouped under workspace.settings, workspace.plugins
and workspace.secrets and implicitly target the caller space. Personal/workspace Agents write execution
settings, manage Plugins in their own space and list/store/delete their own
secrets; children read settings and list/use refs. The instance module is
Personal's: instance.secrets.delete, instance.plugins.enable, configure,
disable and remove, and instance.settings.write. Each names its exact change on
a card as a person-answered object that only the person's answer authorizes;
preparation refuses a change that cannot apply before any card, and
instance.settings.write admits only Instance settings that neither decide a
permission nor carry a credential. All may submit. Resource access and operator security inputs
retain their existing authorities. Work settles only on WorkItems; a Context's
instructions never settle. Prior result versions remain immutable history.


`events.subscribe` accepts an optional `name`: a short label in the person's
language. The name is recorded on the subscription and does not change its
source, action, schedule, or firing. It requires `READ` on its actual watched filesystem directory
and `READ_WRITE` on the owning Context. The Task expands `~` using its own
logical environment; the Host retains the prepared physical source and its
canonical namespace, owner and alias evidence. Registration starts no watcher
before authorization. Each observation and firing rechecks current authority;
replacing a source never redirects a live watch. File events name entries
relative to that retained source. Reading bytes and writing action outputs
require their own authorization.

Plugin install and enable authorize the actual Catalog or Context binding;
authoring also authorizes every prepared filesystem target. Installation does
not grant unrelated invocation. MCP acquisition and calls retain their frozen
server and credential selection and recheck them at the actual transport
boundary. Attribution continues to use the registered callable's module path,
including for Handle methods; the variable the Agent binds is not that path.

## Secret boundary

`await workspace.secrets.list()` lists effective secret names, opaque references
and declaring Context revisions; plaintext is never returned. The canonical
lineage resolver supplies both the names and their origins. An explicitly
disabled binding may have no reference.

`await workspace.secrets.store(name, secret_value)` accepts a value already held
and returns its `OpaqueSecretRef`. The native operation validates the recorded
caller and READ_WRITE target access, then uses the prepared-secret transaction
and canonical Context command. `await workspace.secrets.delete(name)` removes a
secret the caller's own Context stores, without a card; an inherited binding
stays with its declaring Context. Storing instance credentials remains the
person's; Personal deletes one with `instance.secrets.delete` on the person's
card. A reference composes into supported configuration values;
`workspace.plugins.configure(secret_args=...)` also accepts already-held
plaintext and lifts it to the existing secret backend before durable values are
assembled.

**Forbids:**

- reading stored plaintext through an Agent callable
- persisting plaintext credentials in configuration or package files
- treating a reference's string form as its credential

## Example: Context work

`work.create` returns a `WorkItemHandle` to the current code and may
project a tool-result breadcrumb into the tail. The handle is the operable
surface; the notice is evidence that the create call happened; the WorkItem
snapshot is the durable current state. A later CodeRun continues on the handle
held in a top-level name, or on `me.get(id)`, rather than reselecting by text.
A local `work.create` item has no parent; items cite each other through `refs`.

`refs` is a required argument. The list the caller passes, including an
empty one, is committed as cited; a create is not refused for which objects
those refs name. A ref is an object id, such as a Message's `m_` id, or the
Handle that holds it. The Handle's `refs` attribute preserves the cited ids in
order. Nothing is attached from the current CodeRun or its input.

`item.complete(result=..., files=[...])` completes one active WorkItem. When the
delegator declared `returns`, `result` is validated against it at completion: a
value that does not match raises in the owner's code and the item stays active. Without `returns`, `result` may be omitted or be any
serializable value. It makes no model inference call, for a WorkItem with any
`done_when` list, and returns the WorkItem's after-state -- the one
`work_item_state(handle)` builder every WorkItem mutation returns -- with no
verdict key. The call asserts every current `done_when` clause; it does not
evaluate them.

`item.cancel(result='abandoned' | 'failed' = 'abandoned', note=None)` is the
other exit, and it states how the work ended. The default, `abandoned`, means
the work is no longer wanted. `failed` says it was attempted and not done, and
it requires `note`, the Agent's own short account of what it tried and where it
got stuck, bounded and committed on the `work.cancelled` fact beside the
cancellation; a `failed` cancel without one is refused before any Operation
exists. Work that may only be done later -- something the Agent is waiting on,
or a condition someone else must meet -- is not `failed`: it stays active with
its wait declared by `await item.update(waiting_for=handle)`. The outcome is
orthogonal to `reason`, which records who cancelled, and it is the Agent's
statement rather than an adjudicated fact. A delegator cancels a delegated item
by `await item.cancel()`, which reaches the owner as an Inbox input; the
owner's model decides which code to cancel and settles the item `cancelled`.
A `failed` cancel reaches the same phase through the same transition an
abandoned one reaches, so the handle's after-state is identical for the two.

### Waiting

All waiting is native asyncio `await`. An object with an end -- an Operation,
a WorkItem, a sent message (ended once sent), a card (ended once answered) --
is awaitable: `await handle` returns its terminal value or raises, and it can
be passed to `gather`, `TaskGroup`, `asyncio.timeout` and `as_completed`. A
persistent object -- an Agent, a Channel, a subscription, a browser or shell
session -- is not awaitable; its methods return awaitable objects, and things
that keep arriving are received through a subscription. There is no `wait()`,
`suspend()`, waiting `get()` or not-ready exception.

A reply is awaited on the message that asked for it:
`m = await me.parent.send(...)`, then `answer = await m.response()`. A card is
awaited directly: `card = me.dashboard.request_choice(...)` submits it and
`await card` returns that intent's result dict. A card a CodeRun asks belongs
to its Context rather than to a Run. Its answer goes to the first live code
awaiting the card and wakes no model; with no code awaiting it the answer
reaches the model as an Inbox input, and a later `await card` still returns it. Each interaction intent returns its own
Handle type -- `ApprovalRequestHandle`, `ConfirmationRequestHandle`,
`InputRequestHandle`, `SecretRequestHandle`, `ChooseOneRequestHandle`, or
`ChooseManyRequestHandle` -- read with mapping keys. A WorkItem that waits on
such an object declares it with `await item.update(waiting_for=handle)`; the
WorkItem snapshot then shows what it waits for and that object's current state,
and the declaration clears itself when the object ends.

A waiting coroutine holds no inference and keeps its process resident. A Host
restart interrupts it; when the awaited object then ends, its settlement goes
to the next consumer in the claim order -- a matching message subscription,
then the wake table -- so the model reads that the original code was
interrupted and decides how to continue. A wait that must continue across
restarts by itself is a subscription:
`await events.subscribe(messages(reply_to=card.id), action=on_answer)`.
A time is a timer source (`events.source.timer.at`, `after` or `every`) or
`asyncio.sleep` inside running code.

`events.subscribe(source, action=None, *, notify="on_failure", name=None)` is
the one subscription primitive. `source` is a timer, a file watch, a webhook,
the end of a WorkItem (`events.source.work_item(id)`) or, for messages this
Agent receives, `messages(channel=..., sender=..., reply_to=...)` matched by
equality. `action` is a top-level `async def` function taking the event or
message; a lambda, a plain function or a function whose source cannot be read
is refused: each firing submits a `subscription` CodeRun running
`await action(event)` against the current namespace, and the registration keeps
the function's name and source so a rebuilt process can define it again. With
`action=None` the firing wakes the model through the wake table. A message a
subscription claims does not wake the model; `raise NeedsDecision` in its
action hands the message and the reason to the model. `notify` decides when the
settlement wakes the model: `always`, `on_failure` (the default for
subscriptions) or `never`. Personal subscribes only to its own messages and the
end of its own WorkItems; timer, file and webhook sources belong to workspaces
and their children. There are no message, spawn or program action builders:
`handle.resume()` after a pause, `handle.unsubscribe()` and
`events.list_subscriptions()` are the rest of the surface; a listed row's
`me.get(subscription_id)` returns its Handle.

Every communication `send` returns
`CommunicationMessageHandle(message_id=...)`, not a receipt value. That Handle
and each interaction request Handle declare the zero-method `ReplyAnchorProtocol`;
their sole public reply identity is `message_id`. `response()` and the
`messages(reply_to=...)` source accept those Handles, a communication Inbox
item or a Message id, then persist only the canonical MessageId.
Dictionaries, unrelated Handles, and noncommunication facts are rejected.

## Verification

- Contract rendering tests must prove signatures are rendered from
  `ToolSpec`/`HandleMethodSpec`, not `ModuleDocs`.
- Handle result declaration tests must prove every awaitable Handle names a
  concrete result shape rather than inheriting the abstract protocol default,
  and that the declared shape still matches what the implementation returns.
- Return-dict contract tests must prove every Shape name ends `Dict` and that
  the real return annotation behind a Shape-named return is a dict, so a Shape
  cannot read like a class while the value is one.
- Declared signature default tests must prove every default a signature states
  is the default the implementation applies, so a value the Agent reads out of
  a signature cannot be a second copy of the constant that actually runs.
- Tool-result closure validation must reject visible tools without an
  owner-specific notice owner.
- Prompt rendering tests protect the folded index: each Handle type stated
  once, the signed calls printed with the signature `man()` returns and a
  description, every other call a name, and `man()` of a listed name
  returning its signature.
- Runtime backing tests must prove every visible tool/handle method resolves
  one execution backing, but they must not expose private syscall names or
  installer-owner inventories as agent-visible contracts.
- Plugin UI behavior tests must prove `workspace.plugins.list()` carries the reserved URL, a
  navigation renders the app in the owning Agent browser, declared port calls
  use the owning Context, and unrelated requests are refused. Browser
  availability tests cover a Host without the pinned Chromium executable.
- Role catalog tests prove every available Tool and Handle method is named and
  has a signature in `man()`, unavailable methods are absent, and native
  admission refuses them.
  Rendering evidence uses the real static prompt and info index, without pinning
  descriptive prose.

## A surface states the act it performs

A tool description is the contract the Agent plans against, so it names the act
the implementation performs and not the act its author intended. A surface that
commits says it commits; a surface that files something for a human to decide
says that, and one that does neither must not describe a reply that will never
arrive. An Agent that waits on an approval no code creates does not fail; it
stops, which is worse.

`AgentHandle.cancel()` issues its native operation. The application handler
refuses any target that is not a descendant of the caller's Context (its own
Context, an ancestor, a sibling, an unrelated one) before it reads anything,
then requires the control grant and submits the canonical command; it returns
without waiting. Direct-child messages and delegations also require the current
control grant, checked under the admission hold before restoring the target.
A message or a delegation to a closed child Agent opens it again; delivery to
a Context that cannot be opened is refused with
`context_not_open`, naming that Context and its lifecycle, distinct from
`ancestor_not_open`.

`workspace.settings.configure` commits a local preference patch through the native
Context settings authority. `workspace.settings.read()` reads effective settings
with their declaring Context revision; `settings_schema()` exposes the same
`SETTINGS_FIELDS` inventory and writer restrictions. Schema and reads do not
maintain independent lists.

`ContextAgentSettings.agent_settings_patch` judges both assigned and reset
fields against that inventory's Agent writers and stated scopes. Operator-owned
security inputs are refused. A released local preference resumes Context
inheritance; a declaration update does not rewrite an already admitted execution's
frozen authority. Instance settings remain explicit operator administration.

The scope-write mechanism uses `ContextPrincipal` and `OwnerScopeKind` rather
than a Task/Job/Home identity ladder. AgentHandle calls use their registered
`ContextHostOperation`, actual recorded caller, target access and shared
application writer. Permission bypass cannot make an operator-owned statement
Agent-writable.

WorkItemHandle declares start, complete, update and cancel, and `await item`
waits for its terminal state. `complete(result=None, files=[], title=None)`
completes active work and records the exact result version of each file it
publishes. With no files it records fulfilment alone. Its result state has
version, title, result, files, at and attachment selectors. A delegator that
awaited the item reads there, in place of the selectors, the path of its own
copy of each file.
The waiting CodeRun receives the first terminal fact after its recorded
request position, or the already-terminal WorkItem's current result. Waiting
on another Agent's WorkItem uses its owner's Context position. A delegator's
wait takes the exact terminal received in its own delegation ledger, even if
the owner reopens the item before it can observe the completion. The returned
value and publication attachment references are those of that terminal.
A send attaches
files with `files=`. Pass the completed result's attachment selectors to
`files=` to announce the delivery with its exact versions. `reopen()` also
reopens completed work. Cancelled work stays final. `update()` edits ready or
active fields only: `progress=` reaches the delegator's snapshot and the
Dashboard without waking anyone, and `waiting_for=` declares the object the
work waits on. Create the item before starting the work it covers. Time and
cost follow the CodeRuns that called the item's methods. `me` has no goal: the
Agent's instructions describe what it is responsible for, and no root item is
implicit. An Agent that becomes idle -- no running code, no pending input, no
declared wait -- while a WorkItem it owns is open is reminded once, with those
items listed. No reminder follows a released Run that does not go on after the
upgrade.

Handle state reads return the declared flat fields. Messages include their text,
reply count and delivery state; subscriptions include their status, firing count,
source, action and notify. A native subscription Handle's state reads the retained
record in its owning Context's snapshot, including cancelled and exhausted
subscriptions. Rendered Handle rows retain the same declared fields before
and after settlement. Session close is idempotent after either closure or loss.
Agent calls expose public operation failures, `TimeoutError`, `StaleSource`,
or built-in argument errors;
developer exception classes remain in recorded diagnostics.

Personal follow-up messages to its workspace are ordinary messages to that
workspace. They retain Agent authority and grant neither permission nor
approval.

`await work.create(...)`, which starts the item, and
`await item.complete(...)` on the same WorkItem Handle record the ordinary
WorkItem transitions from whichever CodeRun calls them; `await item.reopen()`
reopens a completed item.
`await item.complete(files=[...])` resolves relative paths in the Agent
process's working directory. The Host opens each source through the same
process's held filesystem view and the current Context file policy before
publishing an immutable result version.

A delegation creates its WorkItem in the receiver's receiving transaction,
recording the delegation identity and its anchor: the original user message for
a delegation Personal makes for the person, or the delegator's `parent` item.
The receiver's prompt states which WorkItem each received delegation is. The
terminal state is delivered back once, keyed by the delegation identity and
the terminal identity across Host restarts: a coroutine awaiting `item`
receives it; otherwise the delegator is woken (Personal for a person's
request), and the Dashboard shows the receipt under the original request.
The delegator's ledger records its own copy of each delivered file with that
state, so code opens the files whatever the task was delegated for, and the
input that wakes the delegator names their paths.
Follow-ups on the reply chain from the anchor reach the owning workspace
without a Personal inference. Published attachments retain the bytes of the
completion's exact version.

Permission approval cards are runtime requests in the Agent's Inbox. Their
preview states the public call, target and level; native object identities and
button wording remain on the canonical operator card. Sender headers resolve
current Handle names from the same namespace observation that renders Handles;
they carry no second sender field in Message metadata.
