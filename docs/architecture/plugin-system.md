# Plugin system

## Responsibility boundary

This document owns Plugin package inputs, admission, Instance Catalog state,
activation, bindings, removal, ABI surfaces, files, ports, UI, and Skill package
convergence. It does not own provider transport, HTTP plane policy, or Agent
prompt rendering.

## Public contracts and authoritative state

A plugin is an immutable Agent Plugins v1.0.0 package with a root `plugin.json`
manifest. Perdura-private declarations live under `extensions.dev.perdura`; the
package-local `register(ctx)` function for trusted Plugins is named by
`extensions.dev.perdura.entrypoint`.
Runtime-owned Builtins and deterministic portable ZIPs admitted to the Instance
Catalog are the complete Plugin artifact authority and pass through the same
validation, ownership, activation, and unload mechanisms. Declared Python
dependencies are validated against the installed Host environment during
admission.

A package's admitted declarations are a revision-1, digest-bound document (its
format revision and migration baseline are both 1, with no steps).
For trusted executable Plugins, the admission child executes `register(ctx)` once and captures tool and Handle
contracts, docs, configuration schemas, hooks and runtime factory descriptors. It
also keeps any Message payload schemas, presentations and message guides a package
still declares: the Plugin page lists them, and the Host runs only the guides whose
Message an Agent is given. A
`MessageDefinition` still names a `reducer`, which admission validates and
stores; the runtime does not call it. Every callable
leaf names a package-local `module:attribute` reference; initializer values are
JSON data. The Instance cache's `plugin-declarations` area stores the
completed document beside the package's digest identity, under a key derived from that
digest, a digest of the generator sources (the `perdura-abi` package, the Plugin
declaration generator and the Plugin Host validation rules) and the document format
revision, so editing any of them or raising the revision
regenerates the document. Builtin packages also
ship that document with the installed code, keyed the same way, as a
gitignored build output of checkout preparation, source install, and Runtime
packaging; `PluginDeclarationStore` reads a matching shipped document where it
is installed and does not run the admission child. Every other document is
admitted once per Instance. Concurrent readers join
one admission attempt. A rejected or interrupted
attempt publishes no document and later demand may retry. A missing, unsupported
or mismatched cached or shipped document is regenerated through that same admission
path, subject to the cache's held-corruption rule. Admission does not write the
shipped root. Host start does not run the generator. Builtin documents that miss
every source are admitted concurrently, at most
`ADMISSION_WORKER_CEILING` (eight, or the processor count when lower) at a time,
each in its own isolated child; the first failure in package order refuses the
start and publishes nothing for its Plugin. Admission
runs outside the Host event loop. Its spawned child communicates through anonymous pipes and acknowledges
readiness before registration starts. Each phase, startup and registration, is
waited for while the child keeps using CPU and is refused when it uses none for
a stall window or spends the phase's CPU budget, so a contended machine slows
admission without failing it.
The document is a regenerable projection of canonical package bytes; durable
Catalog entries and exact bindings remain the Instance state authority.

Stored declaration shape depends only on the exact package digest. Python and
currently available Plugin dependencies are checked on every source admission
and activation, outside that stored result. Regenerating an admitted digest's
missing document therefore requires no ambient Catalog snapshot.

Each process captures and canonicalizes every shipped Builtin source directory
once, off the Host's event loop, like the Builtin modules it imports; its Host
starts, settings commands and checks use that one result, and a failed attempt
is not kept.
Its canonical package includes the implementation and shared Plugin helper
source members it uses. The same canonical package objects select cache keep
keys, supply snapshot holds and obtain their declaration documents; holding
never resamples mutable source. Builtins use the shipped document when the
digest matches. Catalog packages and a missing Instance-cache document use the
admission path, except for the [core capabilities](#core-capabilities), whose
document is only the shipped one.
`PluginUseCases.reconcile_builtin_bindings` converges the
exact Instance binding before Context/runtime capabilities are published.

Each registration carries the manifest, canonical bytes, content digest, held
root and admitted declaration document. Host startup, Context view creation,
Instance activation, Catalog detail, `man()`, Message metadata, Skill resolution,
guides and UI inventories read those values without executing Plugin modules
or `register(ctx)`. Editing Builtin source cannot change a running Host; one
restart adopts a coherent snapshot and persists any changed binding digest
before recovered Contexts can admit executions. A Builtin name bound to other
content keeps the Instance configuration saved for it, with its secret
references, its credential admissions and the Message that set it, once the
shipped content accepts every saved value. A saved value that content would
drop, change or reject is a refusal: the binding still moves, the saved values
move to `refused_configurations` with the cause, and the Plugin is shown as
needing configuration. They return to effect when a later release accepts them
and are dropped when the Plugin is configured again or unbound. Only a Builtin
hands its configuration on: an installed package keeps its exact digest, and
other content of it inherits nothing. The same start re-pins Context
Builtin bindings and revalidates their saved configuration through one canonical
Context Command before any owner opens. A Context that inherits a re-pinned
binding keeps its own declaration and credential admission under the new
digest, including while its workspace is reclaimed. Closing and closed
Contexts retain the revision that identifies their close cascade. A Context
configuration the shipped content refuses stays stored under the digest it was
saved for; a configuration whose digest is not the bound one is in effect
nowhere, so the Context works without it and its Plugin view states the cause.
The same
Command releases a local binding nothing in the running Host answers, a removed
Builtin or a refused package, as a recorded fact. Old
Builtins never enter the Catalog and history is not rewritten.

The Catalog package record and its `instance.plugin_admitted` Message hold the
manifest exactly as admitted. A stored manifest the running build's manifest
model rejects refuses only its package: Instance Plugin state holds it in
`refused_packages` with the validation reason, its record and history stay
unchanged, it is never loaded, bound, offered or activated, the start
reconciliations release bindings to it, and the Catalog view lists it with
`refusal` set. The ordinary removal authority removes it, and the same
identity can then be admitted again. No field of a refused manifest is
interpreted or rewritten. See
[Current state and recovery](current-state-and-recovery.md).

A stored Catalog package whose content the Instance Resource store cannot give
back, because the bytes are missing or do not match their digest, makes only
that package unavailable. The Host starts. The Catalog view lists the package
with `refusal` set to the store's cause, and a binding to it reports a failed
`package` load with the same cause. Its bindings are kept, and the ordinary removal authority removes it
once nothing holds it. A Builtin always runs from the content this Host ships,
never from the Instance store, so a stored package of a Builtin's name that
lost its content leaves the shipped Builtin bound.

One store holds every package root that code is imported or served from:
Builtins, Context-pinned packages and Instance activations. Its `open` is the
one method that checks a package's bytes against its digest and manifest, holds
its root and reads or admits its document. A Context view opens no Builtin: it
registers the package the Host already holds. An entry,
`<content_digest>/`, is written into a staging directory by
`materialize_plugin_package_contents`, made read-only file by file, and
renamed into place; the first publisher wins. Every use first proves that the
entry holds exactly the canonical members of its digest and no other file; an
entry that fails is rebuilt when no other process holds it and otherwise
refused with `CacheEntryCorrupt`. Holding and reclamation are the Instance
cache's one rule (see [Startup and configuration](startup-and-configuration.md)).
At first module execution the shared loader takes
its own process lease, so cached code retains its source across Host lifetimes.

`infra/plugin/module_loader.py` is the single loader for Plugin entrypoints,
implementations, tools, hooks and kernel operations. It loads
source without bytecode and resolves names relative to the exact package's
admitted members. Module identity is the content digest and package-local module
name, shared by all Contexts and Hosts in the process. Concurrent first callers
join one in-flight attempt. A module is published only after successful
execution; a failed attempt publishes nothing and a later use can retry. The
loader changes neither the process import search path nor its importer cache or
environment. Every reference uses this owner; there is no Context-specific module copy
or installed-module fallback.

Public Handle classes consumed nominally by multiple packages have one ABI type
authority. `abi/tool/context_handle.py` owns `AgentHandle`, whose contract and
methods depend only on existing ABI syscall/context values and primitives.
Context, Events and Memory packages import that class; the Context entrypoint
declares its named local alias. Admission stores the derived ABI identity and
the package-local alias, so Events keeps its nominal type check across package
digests. `WorkItemHandle` retains its package ownership; a
matching Handle name or a copied `context_id` never grants nominal identity.

Reading a package's bytes is the same kind of fact one level down.
`read_plugin_package_contents` (`infra/plugin/package_archive.py`) is the one
owner of what an already-claimed digest contains, for the Inference that renders an
Agent's capabilities and active Skill bodies and for every cold caller alike. It
hashes the bytes it is given against the digest they are presented with on
every single call, whatever it already holds, and only then derives the archive
parse, the required members, the canonical-encoding equality and the Skill and
MCP declarations -- once per digest for the life of the process, keyed by that
confirmed digest, within a bound on retained member bytes that any admissible
package fits into. There is no invalidation, because a digest names exactly one
byte string. Deriving once is never a substitute for the per-call hash: bytes
that are not the package a binding names are refused at the same place they
were always refused, and only a successful read, and a successful discovery, is
kept. Admission -- where bytes nobody has vouched for first become a digest --
is a separate path and does not read through this owner.

Builtin archive reuse must prove exact canonical bytes against the captured
source snapshot through `infra/plugin/package_archive.py`, including its strict
recompression check. Matching members, ZIP metadata and a saved digest alone
do not authenticate the canonical compressed stream. A source fingerprint
includes framed member names/bytes and canonicalization/compressor identity;
it selects an optimization entry, while `PluginContentDigest` remains the
package identity. Any retained entry follows the Instance cache lease rule,
atomic publication and held-corruption refusal.

Public Catalog projections derive only `artifact_location=builtin|catalog`.
Source-directory and ZIP inputs both become the same canonical Catalog package;
their parser path is not provenance and is absent from Commands, Messages,
current state, materializations, and install results. Persisted payloads obey their closed schema. Artifact location comes only
from Builtin-root or Instance-Catalog membership, without aliases or
path-shape reinterpretation.

Catalog admission and activation are separate lifecycle facts. Admission has
three entry points and one body: an Agent's own `workspace.plugins.install`,
`POST /ui-api/v1/plugins/package` (an uploaded ZIP whose identity is read from
its canonical or approved Claude Code/Codex foreign members), and a package
declared in `ContextCreateSpec.plugins` at Context creation. Admission authority follows the
origin of the bytes and the reach of the effect, not package identity: an Agent's
`workspace.plugins.install` publishes to the shared Instance Catalog, enables the package
in the caller's own space in the same call, and acts on a plugin object: the package
name and that Context. Its preparation only reads bytes the Agent holds and is an
owned effect; its admission is gated over the package identity, the Context and the
facts the Host rereads from the bytes (purpose, UI, UI ports, required configuration
and dependencies), never the path, and its enablement shares that decision, so one
call asks once. Always writes the plugin rule, which covers installing and enabling
every later version of that package in that Context, because the person decides
about a package in a place, not about one Tool or one build; another Context is
another object. A one-time approval covers that one call's Operation. It is
available to the Personal and workspace roles. `workspace.plugins.install_remote` is
gated over its `candidate_id` at both of its kernel operations. The authoring tools
`workspace.plugins.dev.new`, `checkout` and `pack` are owned effects. The Dashboard upload
and a `ContextCreateSpec.plugins` entry require no Tool permission, because no agent is
acting in either case, and the Dashboard's authority is instead the operator plane itself.
`content_digest` remains part of package identity — `workspace.plugins.install` still
derives the exact identity and digest, rereads the path, and refuses any
substitution before admission — but it is never an authorization dimension.
From a validated canonical package onward every entry point runs the same
admission: the full source-validation gate, refusal to shadow a Built-in name,
the immutable-version digest conflict check, and one `AdmitInstancePlugin`
Command. Admission creates no Context or Instance binding, so a newly
admitted package is inactive by default, and admitting a package the Instance
already holds at the same digest is reported as `already_installed` rather
than refused.

Resource preparation precedes the Catalog commit. On initial Instance or
Context owner admission, before accepting writes, the Resource store reconciles
exact temporary and digest paths against recovered canonical Resource records.
Interrupted, unregistered preparation is removed; registered bytes remain
retained state. This pass neither hashes retained content nor sweeps live
preparation, and it never follows symlinks or removes unknown paths.

Every admitted package retains `PluginCatalogPackage.admitted_for: ContextId | None`
as historical admission provenance for current and retained Message records.
It is not a Catalog visibility or binding authority. The shared Instance Catalog
lets authorized Contexts discover admitted immutable packages without exposing
another Context's source files, configuration, credentials, or runtime state.

Context binding is a separate declaration. `ContextPluginUseCases` implements
three distinct decisions: BIND selects an admitted exact version and digest,
RELEASE removes the local decision to resume inheritance, and DISABLE records a
local family disablement. `workspace.plugins.enable(name, version)` exposes
BIND, acting on the same plugin object as an install, and `disable_plugin(name)`
exposes DISABLE; there is no Agent release method, so a package an Agent installed
stays bound until the operator releases it, and only then can it be removed.
Authenticated operator routes own Instance administration and the explicit
Context RELEASE operation. An admitted execution retains its frozen configuration.

A core plugin is a Builtin in the [core capability set](#core-capabilities) or
one whose manifest declares `core` under `extensions.dev.perdura`; only a
Builtin's declaration counts, and `primitives`, `tool-context`, `tool-file` and
`plugin` declare it. A core plugin is never disabled: the
Context DISABLE decision (the operator route and `workspace.plugins.disable`)
and the Instance deactivation refuse it with `PluginDisableRefused`, whose
sentence states that the plugin is core and stays enabled. DISABLE also refuses
a plugin that an enabled plugin lists as a required dependency, naming the
dependents; disabling the dependent first allows it. Instance deactivation of
any Builtin is refused as well, because every Host start binds each Builtin
(`reconcile_builtin_bindings`); the Context decision is the switch for a
Builtin. The Catalog view carries `core` per version, and the Dashboard shows a
core plugin with a Core label and no switch.

`ContextPluginRuntime` keys a materialized view by its contribution construction
inputs: Context and owner chain, exact Plugin bindings, configurations and
secret bindings. A lineage or origin revision change, or a permission change
with those inputs unchanged, reuses the same view and driver owners. A real
binding, configuration, package pin or secret change selects a distinct view.
View reuse grants no authority: every operation still checks the current
execution's effective permissions and contribution ownership.

### Core capabilities

Work, events, Context (`me`, agents, workspace and communication), the
primitives and file are Host code, not packages a Context admits.
[`CORE_PLUGINS`](../../packages/perdura/src/perdura/kernel/core_plugins.py)
names them: `tool-work`, `tool-events`, `tool-context`, `primitives` and
`tool-file`. `shell`, `skill`, `plugin`, `web` and every other Builtin are
ordinary packages.

- Their declarations are the documents shipped with the installed code. A
  missing one is a build error that refuses the Host start; no cache or
  admission child supplies it.
- A disable of one stored before it was core has no effect on what a Context
  resolves; the record stays. Where that disable removed the only binding in the
  lineage, the Instance's shipped binding stands in.
- A Context retains no definition pin for them. Pins stored by an earlier
  release stay as identity evidence of its records.

Their bindings still name a version and digest, which a Host start re-pins like
any Builtin's, so after a release an unfinished execution goes on with the new
code, as with the rest of the kernel.

`ContextCreateSpec.plugins` accepts absolute package-source or canonical ZIP paths from
an authenticated external caller. The native external bootstrap described below
admits and binds those packages to its explicit Context before execution admission.
These host inputs do not become Agent filesystem capabilities.

A standard `SKILL.md` directory is a Plugin package input kind, not a second
installation system. The package archive authority discovers Skills from
`skills/*/SKILL.md` frontmatter and normalizes direct directory or canonical ZIP
input into the same immutable package;
the Instance Plugin Catalog remains the sole installed package authority. Skill
metadata is not duplicated in `plugin.json`.

The MCP component is `mcp.json`. A package-owned server is identified as
`<plugin>/<server-key>` and owns its transport, URL or command, arguments, cwd,
timeouts, and package roots. Owner configuration can bind only opaque
credentials. The Host supports `stdio`, `streamable-http`, and `sse`; it
creates `PLUGIN_DATA` for each Context and injects `PLUGIN_ROOT` and `PLUGIN_DATA`
only at launch. No owner configuration can override package launch facts.
Native code resolves those launch facts from its Context's exact effective
package configuration. An inherited package retains the declaring Context's
authority and uses the invoking Context's data root.

A Codex foreign package's `.app.json` is the other package-owned dynamic tool
input. Admission validates each app key and opaque `asdk_app_...` identity,
removes the foreign member, and retains the frozen declarations only under
`extensions.dev.perdura.codex_apps`; those declarations are covered by the
canonical package digest. An effective declaration projects the same qualified
`<plugin>/<app-key>` connection identity consumed by `mcp.connect`, so App tools
reuse MCP discovery, call Handles, Tool permission, Operation settlement, and
Dashboard recording rather than creating a second Agent tool registry.

Codex App authentication and connector routing remain owned by the Host user's
Codex CLI. Perdura starts one bounded `codex app-server` process per live MCP
session, passes only the package AppID, validates and filters the returned tool
catalog by that exact identity, and persists neither Codex credentials nor
thread, link, profile, or catalog state. There is no fallback between this path
and Perdura's OAuth client for a package-declared remote MCP URL.

Claude Code and Codex layouts are admission inputs, not runtime formats. Their
components are classified and normalized into `plugin.json`, `skills/`, and
`mcp.json`; Codex App identities normalize into the typed Perdura manifest
extension described above. After admission, no foreign file or runtime layout
survives. The archive authority reports unsupported foreign-only components as
admission warnings. The Dashboard never accepts a browser path or directory.

One Host-owned composite external Plugin catalog fans out to two
independent, concurrently-probed adapters and merges their candidates and
per-source health into one view; a source that times out or errors reports
`unavailable` health without blanking the candidates a healthy adapter already
returned. `InstalledCliCatalogSource` validates `claude plugin list --json`
and `codex plugin list --json`, redacts vendor roots, and reports only what
the vendor CLI itself lists — a CLI-absent Host makes this adapter report that
source unavailable, with no marketplace fallback of its own.
`GithubMarketplaceCatalogSource` is a second, independent adapter that always
reads the configured official GitHub marketplace manifests (`openai/plugins`
for Codex, `anthropics/claude-code` for Claude Code), regardless of whether the
vendor CLI is installed. `InstalledCliCatalogSource` and
`GithubMarketplaceCatalogSource` legitimately own the same `CLAUDE_CODE`/
`CODEX` source values at once; the composite catalog merges their per-source
health into one status view rather than returning two. A `marketplace.json`
entry is read from a path under the pinned repository root or from a
credential-free GitHub HTTPS repository the entry names (`git-subdir`, `url`
or `github`, at its ref or pinned commit); the archive comes from GitHub's
archive endpoint, is bounded while it streams, may not redirect out of GitHub
or out of the named repository, must carry a pinned commit when the entry pins
one, and only the entry's package directory is extracted. Any other entry (another
host, a non-HTTPS or credentialed URL, an npm or unknown kind, an escaping path,
an incomplete source) is still surfaced as a candidate carrying an
`unsupported` status and a typed reason (`unsupported_source_kind`,
`unsupported_source_host`, `unsafe_source_path`, `invalid_source`) instead of
being silently dropped; a vendor-disabled installed plugin carries
`disabled_in_vendor`. Only an entry with no usable identity is malformed and
dropped. Candidates carry the author, homepage, repository, source directory,
category and display name their source declares. Marketplace import does not
invoke a vendor installer, execute package code, accept URLs outside GitHub, or
retain marketplace state. These two adapters are the
whole catalog: there is no built-in remote MCP connector source. A remote MCP
service reaches the runtime through an ownerless `tool-mcp` server, an execution's
`mcp_servers`, or a package that declares it in its own `mcp.json`.

A marketplace search reads only each manifest. A repository-local entry becomes
a `checked_at_import` candidate carrying its entry's name, description and
declared version, or no version, and no content digest; such a candidate is
never reported `already_imported`. Each manifest request carries the stored
`ETag` and `Last-Modified` validators, and a `304` reuses the stored body. The
bodies, validators and body digests live in the Instance cache area
`external-catalog`, in one entry retained by Host, settings, CLI provider and
runtime-check cache opens, so administration preserves it and a restarted Host
revalidates instead of refetching. A
record whose digest does not match its body is a miss, the area holds at most one
record per configured manifest within the manifest size limit, and removing it
loses no state.

The Dashboard candidates route accepts `partial`: the composite then bounds the
whole fan-out by a short budget, cancels an adapter still running when it
expires and reports that adapter's sources `pending`. The panel shows the partial
result and, while any source is pending, requests the complete one and replaces
it. Agent search is always complete.

Every candidate's `candidate_id` is a Host-signed, bounded-lived opaque token
encoding its source, kind, identity, revision, and content digest when search
read the package — not a lookup key into a cached snapshot. Resolving a selected
candidate for import verifies that signature and expiry, then re-runs a live
composite search and accepts the candidate only if the freshly observed revision
still matches, so concurrent Agent and Dashboard searches share no mutable state
and cannot invalidate each other's candidates. A `checked_at_import` candidate is
then materialized by the adapter that found it: under one lock per archive the
marketplace adapter conditionally fetches the archive, extracts the entry's
package directory in a worker thread into a process-scratch directory named by
the archive's digest, builds the
package in a worker thread and refuses a package whose name or declared version
differs from its entry. Only the resulting READY candidate reaches the same pack
and canonical admission authority, which still compares its digest; the Agent's
install also compares the identity prepare returned. Marketplace extraction
rechecks its composition owner's storage guard after HTTP completion and before
publishing extracted files or manifest records. Pinned Context artifact copies
receive the same owner's guard, checked inside their worker and before namespace
and marker publication. Host composition uses its existing Instance root lease;
settings commands use their existing Instance lifecycle lease. No candidate
snapshot is persisted and the catalog is not a second Catalog.

The Dashboard's contents check resolves a signed candidate the same way and
judges its package with the admission checks of the import. A package the import
would refuse gets that same refusal. The check never runs package code, so only
the import can report a failing `register()`. For any other package it reports the Skills, commands and MCP servers an
import keeps (a Claude Code command is kept as a Skill) and the foreign
components it drops, classified from the archive authority's drop warnings. It
admits nothing and leaves the Catalog untouched.

The public ABI lives under `perdura.abi.plugin`. Plugins may declare tool, gateway,
hook, provider configuration, port, filesystem, data plane and UI surfaces. Tool callables and their execution
providers are declared together. A tool surface declares how it presents
itself in the static `[Capabilities]` block where it is registered: a root
module's `PluginModuleDocsDeclaration.tier` (`ModuleTier.CONTRACT`,
`OVERVIEW` or `STANDARD`), taken by each child module that declares none, and
each Tool's `tool_contract(tier=ToolTier.SIGNED | ToolTier.NAMED)`, which
decides only in a standard module, and each Handle's
`HandleSpec.catalog_signed_methods`. A signed Tool or method is printed with
its signature and description; every other one is a name whose contract
`man()` holds. The registry resolves the module tier into the docs snapshot,
and the catalog projection reads nothing else.

A package states the plugin ABI it targets as `extensions.dev.perdura.abi`.
The loader admits only the range `abi_validation` declares, ending at
`perdura.abi.__abi__`; a package stating an ABI outside that range
is refused before any of its code registers.

A kernel operation whose registration omits its time class
(`kernel_op(ceiling=...)`) has one second. Every operation of the runtime, the
builtin plugins and the example plugins states its class; the
`operations-state-their-class` rule of `check_architecture_boundaries.py`
refuses one that does not.

Declared hooks bind the `tool.pre_use` and `tool.post_use` phases and name the
tools they select. The registry answers one selection question per phase and
returns each hook with the plugin that owns it, ordered by plugin name then hook
name. The recorded syscall dispatcher runs those hooks around each agent tool
call, in the Host process: a `tool.pre_use` refusal becomes that operation's
recorded policy failure and the effect never runs, while `tool.post_use`
observes an outcome it cannot change. A refusal from `tool.post_use` is a
contract violation: the sandbox still receives the operation's recorded
terminal outcome, and the CodeRun then fails naming the offending plugin and
hook, while other code of the Agent runs on. The hook input names the code that makes the call: `run_id` is the Inference that submitted
it, or the CodeRun itself where no Inference did, `step_id` the CodeRun, and
`step_seq` its number in the Context. A syscall that no Tool made is a Kernel operation and consults no hook.

The names and arguments a hook reads belong to the Plugin interface of a release.
A Tool, or a method of a Handle, that took over the work of a released call states
that call in its own declaration (`released_as`, a `ReleasedCall`): its name, for a
Handle that joined several the identity fields that tell them apart, and what
became of its arguments. A hook that selects the released name acts on the present
call and is given the released name and arguments beside the present ones. A hook
that selects no name is given the released name where the call has one, and one
that selects the present name is given that, unless the release had other calls
under that name: then it keeps to those. Awaiting a Handle is known as
`<prefix>.get`, the method that read its result. A selected name that no Tool has
is a warning of admission, and the package is accepted. The Plugin detail page
shows the same for a catalogued package, also for one an
earlier version admitted.

No name, member or parameter that a release published in `perdura.abi.plugin`
disappears from it. `.github/ci/checks/released_plugin_interface.json` is the
reading of the release's own source, written by
`read_released_plugin_interface.py` and never by hand.
`test_released_plugin_interface.py` compares the present modules with it, and
the two checks for unused public code leave every name of the reading alone.

An operation name belongs to Perdura when a package it ships declares it. The
nearest owner of a name answers its calls, so another package that declares such
a name would do the work of Perdura in its place without anyone being told.
Admission refuses it. A Context that holds one from an earlier version works on
without the code of that package: its Skills and MCP servers stay, and the Plugin
detail page says why. An operation of a package reads in its context the `run_id`
and the `step_id` its hooks read; the operations Perdura ships read none, because
what they hold belongs to the Context.

A Tool whose signature begins with `await` returns its Handle once the submission
is committed, and one without returns the Handle at once, whatever the class
inherits. The method a Handle declares for its result reads it, or the `get` of the
class where the contract names none; a Handle that declares a result nothing reads
is refused. A guide runs only on a Message that enters a model input. The end
of a background call can reach the Agent as an input, but it never emits a
`handle.ready` Message. Admission and the Plugin detail page name each guide
on that retired Message. Its advice belongs in the result the Tool or its
Handle returns, or in the description of the Tool.

A name the Plugin interface had and a decision removed, `SuspendSignal` and
`HandleNotReady`, raises an `ImportError` that says what to write instead. The
Plugin then fails at admission and not in the middle of the work.

A repeated matching settled operation short-circuits before any hook.

Each selected hook invocation runs in its own AnyIO cancellation scope, bounded
by `HOOK_TIMEOUT_SECONDS` in `perdura.abi.execution.syscall_budget`. The bound
starts when the hook is invoked. Scope exit finishes cancellation before the
next hook or tool continues. A timeout or exception emits `plugin.hook_error`
in the existing Host log diagnostic path, naming plugin, hook, phase, failure
classification and Context/CodeRun/Operation identities; hook inputs and raw
exception text are excluded. A failed pre-use hook records a policy refusal
with code `pre_use_hook_failed`. The tool and remaining hooks do not run.
A failed post-use hook leaves the recorded outcome in place and the remaining
post-use hooks run. Caller cancellation still propagates. Only an explicit
post-use refusal is a contract violation. Calls without selected hooks create
no hook cancellation scope or diagnostic record.

The registry separately answers a per-owner enumeration question — every hook
binding a given plugin registered, across every phase — for the Dashboard
Plugin detail page (`RuntimeHookRegistry.bindings_for_owner`). This is a
distinct read path from the phase-scoped selection above; it does not change
which hooks a `tool.pre_use`/`tool.post_use` call consults.

Plugin code imports Host contracts through ABI modules. Runtime implementation
modules may import their SDK dependencies; the registration import closure does
not. The Host owns composition, path resolution, package extraction, Actor Command
dispatch and provider installation.

`PluginContext` in the admission child exposes declaration methods only. The
registration import closure contains names, docs, signatures, Shapes, specs and
configuration schemas; it imports no SDK and constructs no live client, adapter,
driver or gateway. A runtime descriptor names a package-local factory, and the
Host supplies `PluginRuntimeContext` when that factory is acquired. Secrets,
egress, shell runtime and runtime registries are available through that runtime
context, never through registration.

First runtime demand resolves the factory through the shared digest loader.
Provider acquisition runs in a worker at first demand; gateway connection,
verification, kernel execution and driver acquisition retain their existing
scope boundaries. Modules keep imports at top level. Context- and execution-owned
mutable state belongs to the returned objects and is released through their
existing scope brackets. Module globals may hold immutable declaration data;
they never hold Context or execution mutable state. Unused declarations allocate no
live client or driver. Import or contract failure fails the requesting use,
leaves other owners running and remains retryable at later demand.

Trusted executable Plugins run Host-side behaviors at their declared runtime
boundaries. Their admission child validates declarations. A workspace-authored
App supplies no Host-side code. Its closed profile allows a trusted page kind
or bounded page files, manifest configuration and fixed command ports. Admission and materialization verify
the exact package before registration. The package cannot contribute Host
callables, dependencies, definitions or alternate runtime surfaces. An enabled
binding selects the artifact and supplies no file, Network or credential grant.
Local Agent installation also refuses executable packages with no UI
declaration. A retained workspace-origin Catalog record is subject to the
same check when its bytes are used. Authenticated operator provisioning
remains the route for executable general Plugins. The manifest owns the
Catalog App inventory.

Sandbox tool declarations carry their registered ToolSpec, coroutine identity,
context calling convention and any root exception binding. Module inventory and
Handle declarations are installed without constructing tools; a successful
implementation is acquired once per sandbox on invocation. Root primitives keep
their synchronous or asynchronous calling convention. Handle restoration resolves
its admitted class from the same registry.
A Context-returned Resource Handle carries its admitted type, immutable identity
and exact owner/source Operation provenance through the existing namespace
transport. The receiving sandbox rebuilds it through its selected registry;
the sender's private module name and a copied class establish no receiver type
identity. Ordinary Python value graphs retain their existing transport. Frozen `man()`
documentation values and their nested members use the shared pure ABI types,
so a fresh namespace restores them without importing the sender's private
Plugin module. Documentation rendering remains admitted package code; this
does not make private package modules ordinary import targets.

Web operations register their class-owned operation declarations immediately.
Their existing driver registry holds a deferred factory rather than a live driver;
first operation acquisition opens every active Context scope before dispatch.
Unused declarations allocate no web client or driver. A driver holds no running
work: the runtime owns each search, request and download, so their Handles are
read from the Operation and need no driver.

Web configuration views use the shared pure ABI schema, including defaults and
readiness projected from scoped secrets. Runtime credential names come from the
exact admitted manifest and explicit opaque references; values resolve only from
the frozen Context's bound revisions. A configuration editor writes to its
displayed owner and carries secret-write revisions into its final save.

Agent-facing Plugin authoring inputs and outputs use the single Agent path
form: an absolute path under any declared Context filesystem capability
(`me.userdir`, `me.workspace`, or `me.agentdir`), resolved through `ContextFilesystemProjection.resolve`, the
same authority every other
Agent-facing file API uses.
`workspace.plugins.install(path)` accepts either a source directory or a canonical ZIP
under any of those capabilities, derives its exact identity and digest, and
rereads the bytes before admission, under the plugin object approval.
`workspace.plugins.dev.pack(path)` is a
separate transport-artifact operation: it requires a source directory and
emits an absolute canonical ZIP path under `me.agentdir/packages` when that
artifact is requested.
The Context's private directory is
the capability itself, not a hidden workspace projection, and may retain
admitted Resource bytes and runtime artifacts.

The same rule binds every Plugin's Agent-facing shapes: a tool signature, a
shape document, a tool return value, and a Handle field name a file by an
explicit absolute capability path, never by a ResourceId. A Plugin that states
`{resource_id}` on an Agent-facing shape is non-conforming. Identifiers stay on
the surfaces that can resolve them — the syscall protocol, provider contracts
such as `EmailOutboundIntent`, and the Dashboard read models.

Dashboard text follows the reader's language (PLUGIN-DISPLAY-TEXT-001). The
portable top-level `description` stays one string and is what Agents read,
including `workspace.plugins.list()`. `extensions.dev.perdura.description` is an
optional locale map of the display description, and a configuration field's
`label` and `description` are each a plain string or a non-empty locale map
(`LocalizedText` in `perdura.abi.plugin.localized_text`). IM profile setup fields
use the same type for `label`, `helper` and `validation_hint`; Agent-facing
setup guidance resolves English while the Dashboard resolves the reader's locale. The UI API passes them
as declared: the Dashboard catalog version carries `display_description`, with
the top-level description as its `en` text when the map has none, and the
configuration view carries each field's text. The Dashboard shows the reader's
locale, else `en`, else the first value. The top-level field stays a string
because Agent Plugins defines it as one and leaves client data to the
reverse-domain extension; the API carries every declared language because the
Dashboard's language is chosen in the browser.

Catalog/config/setup operations exist only on the Dashboard plane. Plugin port
calls and static assets exist only on the Bridge plane. Neither surface is a
Public SDK capability.

A Plugin UI is an app: the page a workspace that binds the Plugin shows on its
Applications page and the Apps center opens. The closed manifest `ui`
declares its asset path, icon, bridge ports and optional command App
configuration. Trusted widgets render command
results using Host-owned code and design tokens. An App may declare
`ui.command_app.page_files` in place of a widget. The closed profile accepts up
to 32 declared files under `dashboard/`, at most 256 KiB each and 1 MiB in
total. They include `dashboard/index.html`, UTF-8 styles and scripts, and
raster images. The Host packages these bytes into the exact frame document.

The own-page frame has an opaque origin and permits scripts only. It cannot
read the Dashboard's cookies, storage or DOM. A trusted renderer projects
ordinary HTML elements from inert markup. It embeds declared styles and
images without loading network resources. The CSP denies network connections,
forms, nested frames and external resources. App JavaScript runs in a blob
worker that inherits this policy and has no DOM or Window navigation
capabilities. The renderer accepts bounded markup updates and command calls
from that worker. Only a trusted click on a fixed HTTP(S) link can ask the
Dashboard to open a new context. The Dashboard checks the source frame
window and opaque origin, sends no Dashboard context metadata, and forwards
only the declared ports to the existing command dispatcher. Trusted legacy
Plugin UI uses its existing frame surface.

`workspace.plugins.dev.new(..., template=...)` scaffolds list, glance, manage
and tool with trusted widgets. The `own-page` template includes HTML, CSS and
worker JavaScript that calls its status port and renders the result.

`await me.capabilities()` is the Agent inventory for exact effective
Plugin bindings. Each `plugins` row carries name, version, digest, declaring
Context revision, disclosed configuration origins, and an optional `ui` with
its `app_link` and granted ports. The `app_link` opens the app's page in the
Dashboard of the workspace that enables it; install and enable results carry
the same link. `workspace.plugins.list()` reads the shared artifact Catalog and
does not answer effective UI or configuration.

`project_context_applications` requires the loaded registration to match the
resolved declaring Context, exact version and digest. It creates an explicit
`PluginPortBinding` for the requested Context and optional `inference_id`; assets
and an inherited binding alone do not grant a Bridge call. Application
descriptors carry their Context, optional Inference address, package identity, asset source,
and exact Bridge token and ports.

The Host answers `http://plugin-ui.perdura.invalid/<name>/<version>` inside
the owning Agent browser using the shared Dashboard bundle in single-app mode.
The page binds to the exact enabled artifact. Requests serve only the bundle,
app descriptor and declared port capabilities, shared theme, app assets and
authorized port calls under the owning Context and current execution. Each
request rechecks the binding. The route has no listener or credential. The
Agent reaches the app through the rendered single-App page.

Context configuration uses the native routes:

```text
GET|PATCH /ui-api/v1/contexts/{context_id}/plugins/{name}/config
PATCH /ui-api/v1/contexts/{context_id}/plugins/{name}/binding
```

A read resolves the actual effective binding to its exact Catalog version and
digest. Optional `inference_id` reads the admitted execution's frozen configuration and is
read-only. A live PATCH carries `expected_revision` and writes a local Context
declaration. Instance versioned Catalog/provider configuration remains a separate
operator surface; a Context route does not guess a latest version or substitute
a loaded registry package.

A config provider normalizes the submitted payload and declares valid fields,
credential-bearing members, and inheritance units. Manifest config supplies the
shape when no editor is registered. Flat fields replace a declared value;
addressable lists merge on the provider's identity key, with explicit removals
for inherited entries. Effective values retain the Context revision that
supplied each field or entry. Binding decisions and configuration inheritance
are separate: configuration introduces no enablement switch.

`workspace.plugins.configure` reuses that writer and its secret-lifting
mechanism. Already-held plaintext and explicit `OpaqueSecretRef` inputs are
accepted at their declared boundaries. Plaintext reaches the canonical secret
backend before durable configuration is assembled; committed values contain
references rather than credentials. IM setup remains the provider's
`comms.<provider>.setup.begin` workflow and writes the same canonical profile
configuration, not an independent transport-identity store.

The builtin `llm_wiki` provider serves ordinary Context-owned memory in two
stores. A write names `scope="workspace"` (the default: the workspace root's
store, which is Personal's own for Personal) or `scope="personal"` (the
Personal Context's store); the Host resolves the scope from the writer's
lineage, and `wiki.write` takes no Context Handle.
Search may name one Context; without one it searches the memory owners the execution
is allowed to read, including its workspace root's store by default. Personal
and sibling-workspace stores require explicit source grants. A hit
carries `context_id` and `path` and can be passed directly to `wiki.read`;
an absolute file Path must remain under its actual authorized memory root.

`context_memory_root` is the layout authority. `MemoryRuntimes` binds the
provider for the effective Context configuration, and `LocalContextMemoryReads`
uses that same resident provider for Dashboard reads. The sandbox exposes
workspace memory at `me.workspace / "memory"` and readable user memory at
`me.userdir / "memory"`. Explicit source grants can add another store. There is no separate compatibility
Instance memory store or Job/Task store selector. Plugin packages contribute
the provider, not the durable documents; the one Memory surface remains
registration-validated.

Trusted Plugin ports invoke their typed providers. A workspace App port uses
one native shell invocation in the using Context's workspace. The Host
verifies the exact binding and declared port and passes bounded JSON to stdin.
The shell uses current Context authority. A missing permission returns a
typed refusal and a later click uses then-current authority. A click has no
Inference or CodeRun. Without the required shell confinement the command is unavailable.

App data belongs to the invoking Context at
`me.agentdir/apps/<plugin name>/`, including for inherited bindings. The
shell file plan governs access to that directory. Data survives Host restarts,
package upgrades and removal. Reinstalling under the same name reuses it.

`ArtifactCopyScope.CONTEXT` and `ArtifactCopyScope.RUN` files use
package-relative sources and confined owner-relative targets.

Agent-visible plugin data that answers a request is the value the tool call
returns. The Host writes every Message; a Plugin emits none.

Resident content is the other case, and the `data_plane` surface is the single
way a Plugin contributes it: content the Agent Data Plane carries in every Inference
without the Agent asking for it. One declaration names the section kind it
contributes, a title, and exactly one content source — either declared paths,
each relative to the declared Context or execution filesystem root and never
escaping it, or a provider the Host invokes with the admitted execution context.
Both source kinds are resident and neither is privileged;
whether the content is a file on disk or computed per Inference is an
implementation detail of one contributor. Each contribution is attributed to
the owner that declared it. The host declares AGENTS.md and the Memory index
snapshot through this same surface under its own owner — the Memory runtime
keeps its one memory-surface declaration and gains no second lifecycle — so a
built-in carries authorship here rather than privilege. The section kinds the
runtime owns for itself stay a closed enum, and a declaration may contribute a
kind outside that set, so the Data Plane's section vocabulary as a whole is
open.

Skill availability comes from effective Plugin bindings. Context-owned Skill state
has exactly two FSM states, ACTIVE and INACTIVE. The [Agent] part of every
Inference's prompt lists the effective Skills that are not active: the name and
when to use it, or else the description, in one line of at most 320 characters.
It lists 24, ordered by name, and states how many more `skill.list()` returns.
The list changes only with the installed or active Skills. Each complete ACTIVE
`SKILL.md` body is an entry of [Instructions]: a Skill that a CodeRun activates
arrives with that CodeRun's result and is an entry from the next Inference on,
and a deactivated Skill is a removed entry there. `skill.list()` remains the
explicit inventory and lifecycle surface for both states, and [Capabilities]
names no Skill and no MCP server. Beside `[Skills not active]`, the `[Agent]`
part also lists effective MCP servers from `tool-mcp` and enabled Plugin
packages (connect id, description, and `(waiting for authorization)` when a
credential or authorization is missing), bounded at 24 lines of at most 320
characters ordered by connect id, omitting callable servers already listed under
`[MCP servers connected ahead]`. When a new name displaces an item from
either list, the update marks it `unlisted` and the full inventory still
includes it. Removing a listed item produces a `withdrawn` update. An item
that returns to the list shows its line again. An ACTIVE binding pins the exact
package version, digest, Resource, and member. `skill://` resolves only that
binding through a verified immutable Sandbox binding snapshot and never exposes source
or Catalog Host paths.

A caller declaring a Skill directory or package ZIP through `ContextCreateSpec.plugins` is
the primary provisioning route: the package is admitted and bound at its Context scope
at Context creation, with no Tool permission and no access request, and its Skills
are ordinary effective Skills from the first Inference — `skill.list()` reports
them INACTIVE, and `skill.activate(name)` pins one directly, with no prior
Agent-driven install.

External execution bootstrap delegates package admission to `PluginUseCases`, exact
binding and configuration to `ContextPluginUseCases`. It uses authenticated operator authority before
execution admission. The effective `tool-mcp` pin receives the complete requested
server list and eager flag; existing entry removals suppress inherited servers
absent from that list. IM profile configuration belongs to its actual platform
package, whose normalizer lifts credentials through the canonical secret backend.
Requested eager Skills are resolved only through `PluginUseCases.effective_skills`
after package binding, before an execution is admitted or started.
Eager MCP servers connect and list when the Context's resident process
starts. A configuration-shape failure is stated in the first Inference's
current state; a server whose connection or listing fails binds no Handle, and
that state names it with its reason and states that `mcp.connect(<server>)`
tries it again.

Bootstrap subcommands derive stable keys from the principal, external operation
key, Context, and substep. An interrupted retry reads the original revision from
that command's canonical fact and receipt.

An Agent that authors or otherwise holds a standard Skill directory under any
of its Context/execution filesystem capabilities installs it itself with
`workspace.plugins.install(path)`, which binds the returned identity in its own space
under one approval of that package there, then uses a
subsequent execution admitted with that Plugin selection to activate the exact Skill
and follow its injected body. The current execution’s frozen authority is unchanged.
Direct directory installation consumes the source directory itself and creates
no transport artifact.

See [plugin authoring](../../packages/perdura/src/perdura/plugins/authoring.md) and
[tool providers](tool-runtime-backing-contract.md).

The Builtin `plugin` Plugin declares `workspace.plugins`
(`list`, `search`, `install`, `install_remote`, `remove`, beside the
`enable`, `configure` and `disable` the `tool-context` Plugin registers there)
and `workspace.plugins.dev` (`new`, `pack`, `checkout`). The shared Catalog and
authoring inputs are separate from `me.packages` (`install`, `list`, `remove`),
which manages Python environment packages. Kernel operation identifiers are execution-layer names.

### Who writes a declaration

Statement mutations prepare their actual target through `ContextHostOperation`
or the provider that owns the statement. The prepared effect carries canonical
object requirements to the current resolver, while its owner validates the
caller's structural identity and permitted fields. IM setup requires a profile
owned by the calling Context; Instance administration remains on the operator's
planes. A capability reference does not bypass either target authorization or
those structural checks.

The current Instance settings provide field-level defaults for Context
resolution. A Context declaration overrides the Instance value for that field;
an admitted execution records the effective value and is not changed by later
Instance edits. Default inheritance does not change which identity may write a
field.

An Instance Plugin configuration is the layer under every Context scope in
`effective_context_plugin_configuration`, for the package bytes the Context has
bound. A Context entry of the same identity replaces it, a Context removal drops
it for that subtree, and an execution's explicit `mcp_servers` stays the complete
set. A stored-secret reference in that layer resolves only through a Context
binding; without one the server reports `needs_authorization` and is not launched.

`workspace.settings`, `workspace.plugins`, and `workspace.secrets` expose role-authorized
configuration and resource operations. `AgentHandle` exposes capabilities and
references. `WorkItemHandle.complete` records the versions that fulfil its
WorkItem. Channel and email sends attach files to the message. The Context
application authority resolves the authorized file inputs to immutable Resources. Instance administration remains on authenticated
operator planes. The scope policy and each setting/provider's writer declaration
remain distinct from Tool permission resolution; an operator-owned field cannot
be made Agent-writable by a permission bypass.

`mcp.register(name, url)` is the one Agent path that adds an MCP server. The MCP
driver delegates it to `ContextPluginUseCases.register_agent_mcp_server`, which
writes one `streamable-http` entry at an http(s) URL into the caller's own
Context and refuses a name already effective in its lineage. It writes no stdio
launch field and changes no entry; the Agent configure plane still refuses every
operator-owned field. An admitted execution keeps its frozen configuration, so
the result states `available_from: next_execution`, and `mcp.list()` and
`mcp.connect` see the server from the caller's next execution without a Host
restart; a connect to it in the registering execution is told so instead of
being asked for approval.

## Composition and implementation entrypoints

- [`perdura.abi.plugin`](../../packages/perdura-abi/src/perdura/abi/plugin/) owns the
  portable Plugin ABI.
- [`perdura.infra.plugin`](../../packages/perdura/src/perdura/infra/plugin/) owns package
  validation, archive, installation, materialization, and runtime artifacts.
- [`perdura.infra.plugin.declaration_store`](../../packages/perdura/src/perdura/infra/plugin/declaration_store.py)
  owns digest-bound declaration artifacts and joined admission attempts.
- [`perdura.infra.plugin.module_loader`](../../packages/perdura/src/perdura/infra/plugin/module_loader.py)
  owns every package-relative executable module load in the process.
- [`perdura.app.plugin_host`](../../packages/perdura/src/perdura/app/plugin_host/) owns
  registration, dependency topology, provider/capability registries, and host
  ports.
- [`perdura.kernel.instance.plugins`](../../packages/perdura/src/perdura/kernel/instance/plugins.py)
  owns durable instance Plugin state.
- [`perdura.bootstrap.application_host`](../../packages/perdura/src/perdura/bootstrap/application_host.py)
  composes builtin and admitted packages into the Host.
- [`perdura.infra.runtime.plugin_ui`](../../packages/perdura/src/perdura/infra/runtime/plugin_ui.py)
  resolves exact Context applications and Bridge grants into the reserved
  browser locations and Dashboard application target.

## Dependencies and downstream consumers

Admission consumes immutable package bytes, manifest/ABI validation, installed
dependency evidence, Resource storage, and confined paths. Runtime composition,
Contexts, executions, Bridge HTTP, Dashboard, providers, gateways, and Agent tools
consume effective Plugin state.

Agent Plugin configuration accepts `secret_args` values as either known
plaintext or explicit `OpaqueSecretRef`; a bare stored-name map is not a
credential contract. A supplied plaintext reaches the owner-scoped secret store
before the payload is assembled, so a committed configuration value carries the
reference and never the credential. Email setup starts at
`comms.email.setup.begin`. For password-based mailboxes, setup fills omitted
server settings and usernames from the address domain using the built-in
provider defaults and then the shipped Thunderbird ISPDB snapshot. The
lookup is local. Unrecognized domains require explicit server settings.
Microsoft addresses and mail hosts use a Microsoft verification page and user
code. The first device challenge requests Outlook IMAP with `offline_access`,
`openid`, and `profile`. Setup redeems the refresh grant for Graph `Mail.Send`.
When Graph requires consent, the same session issues a second device challenge
for `Mail.Send` with `offline_access` and then redeems the Outlook account's
grant again. Setup commits one refresh grant after proving access to both
resources. An interrupted session needs a fresh sign-in. The provider redeems
the stored grant separately for Outlook and Graph and caches access tokens per
resource. IMAP uses XOAUTH2 over TLS, defaults to
`outlook.office365.com:993`, and honors an explicit Microsoft IMAP host. IMAP
authenticates with the ID token's preferred username when it is a valid address,
or with the mailbox address otherwise. The provider verifies IMAP before
committing the profile. Connect also proves that the grant yields a Graph token
with `Mail.Send`. A profile from an earlier Microsoft sign-in needs a new
sign-in for the same name to grant that permission. The mailbox address
identifies the profile and provides the sender address. IMAP sessions send the
package name and version after authentication when the server advertises ID.

The saved sign-in kind selects Graph for Microsoft send attempts and SMTP
for password-based accounts. Microsoft login (`login.microsoftonline.com:443`)
and Graph mail submission (`graph.microsoft.com:443`) use Host-configured
HTTPS egress. Mail sockets also use Host-configured egress.
The Handle it returns records only the session address (`IMSetupIdentity`), so
no field value reaches the operation ledger.
The completed setup result names the profile to pass to
`comms.email.connect(name=...)`. Email operations project current Context
profile declarations and their owner provenance through the exact Email Plugin
binding admitted by the execution. A committed setup is visible to a subsequent
Email call in that execution, and credential materialization checks the same
current account and binding authority.
All IM providers use the shared `comms.<provider>.setup.begin` boundary. It
returns an `IMSetupHandle` as soon as the session is registered and its
background work is started: the provider round trip never runs inside the call,
the state that needs the user arrives through `get()` with a challenge.
A credential submission missing required provider fields ends with those field
names in `missing_fields`. The Handle from `settle()` returns the next browser
challenge or the session ending.
Its owner scope is an explicit top-level `scope` value (`instance` or `context`); provider fields remain under `fields` and `fields.scope` is not a
fallback. The Backend parses that value into the canonical `OwnerScopeKind`
before the existing setup coordinator persists the owner-scoped profile.
The shared challenge/settlement round completion rules and timeout calculation
live in `perdura.abi.plugin.gateway_setup_rounds`, consumed by both the builtin
driver and Host session registry without reversing the layer dependency.

Package-owned remote MCP servers keep their immutable URL and transport in the
package declaration. An operator Dashboard action may bind only opaque
credential references to the qualified server identity; it cannot replace the
package launch shape. The MCP driver consumes the effective package declaration
and the owner-scoped secret projection, so a missing or revoked grant is a
named authorization state rather than an unauthenticated connection. OAuth
discovery, callback, and refresh are Host application behavior and are not
Agent tools or Plugin package capabilities.

The OAuth application exposes one typed seam at this boundary:
`PackageMcpOAuthServerPort` resolves a qualified package identity from the
package declaration authority and accepts only an `OpaqueSecretRef` for the
`tool-mcp` credential binding, never its plaintext. The concrete `perdura.infra.plugin.mcp_oauth.InstalledPackageMcpOAuthAdapter` is
the only production implementation allowed to map `McpPackageServer` into the
OAuth descriptor. The composition root attaches it with the canonical archive,
Plugin registry, and instance configuration authorities; tests may inject an
explicit protocol fake. The ownerless `tool-mcp` configuration is never used
as a package declaration.

The MCP driver consumes `perdura.abi.plugin.mcp_oauth.McpOAuthTransportAuthorization`
at the transport boundary. The guard is an ABI contract rather than an
application export, so the transport adapter and the OAuth application share one
credential question without the plugin layer depending on the application layer.
Stdio bypasses OAuth. A package's Streamable HTTP or SSE server owes a credential:
without the Bearer header materialized by the builtin `tool-mcp` credential
resolver it reports `needs_authorization` and no request is sent. An ownerless
HTTP server owes one only when its configuration states an `Authorization`
header, which must then be a usable Bearer value; one that states none is
connected to as configured, under the same Tool permission, and the server's
answer decides. On every HTTP server an HTTP 401 is normalized to the public
`needs_authorization` failure, which names the server and the next action,
before it can become an unauthenticated session. The D transport keeps ownership
of actual HTTP/SSE session opening and must call this guard without introducing
a second credential or session authority.

On Streamable HTTP close the SDK sends a session DELETE before cancelling its
streams. Its connect, pool, write and read timeouts are each capped at two
seconds and keep a shorter configured timeout. A server that never replies
cannot keep the streams open for the ordinary connection timeout. This cleanup
uses the current session credential without renewing it or asking for new authority.

## Decisions, specifications, and active plans

[Tool execution](tool-kernel-execution-model.md) owns callable dispatch.
[Provider capability](provider-capability-and-inference.md) owns inference
provider declaration. [HTTP planes](http-planes.md) owns Dashboard and Bridge
routing. Active authoring or lifecycle plans are not current authority.

## Validation entrypoints

- `packages/perdura/tests/unit/plugins/test_plugin_validation.py`
- `packages/perdura/tests/unit/plugins/test_plugin_abi_enforcement.py`
- `packages/perdura/tests/unit/infra/plugin/test_package_archive.py`
- `packages/perdura/tests/integration/runtime/`
- `packages/perdura/tests/property/test_plugin_package_archive.py`
- `packages/perdura/tests/integration/runtime/test_plugin_authoring_approval_closure.py`

## Operations

Admission validates before catalog mutation. Activation resolves one exact
version and its dependency order. Removal checks the exact package digest
against current Instance bindings, effective bindings resolved for every live
Context, and nonterminal execution configurations. A refusal names the owning
Contexts and each `context_id/inference_id`; it tells the caller to disable or close
the listed Contexts, wait for listed executions to settle, unbind the Instance when
listed, and retry. It does not release a binding or cancel an execution on the caller's
behalf. Closing a Context requests cancellation through the existing lifecycle,
and an execution remains a blocker until its settlement is recorded.

After those live references are gone, removal deletes the exact Catalog package
and owned Resource. Context definition pins and settled execution configurations
remain as immutable identity evidence but do not retain executable bytes.
A missing exact package remains a failure for current
execution; the Host does not load a substitute from history. Settled Plugin
Messages remain available through definition-independent raw history after
removal and restart.

Diagnosis starts from catalog, binding, registration, and validation evidence
exposed by existing Plugin surfaces.

## External prerequisites

Declared Python dependencies are checked, never installed, by Plugin admission,
which never reads a private package manager credential from the manifest.
A dependency Perdura does not ship (Playwright for `tool-browser`, `lark-oapi`
for `feishu`) is declared `optional`: the Plugin registers and the Host starts
without it, and the missing dependency is reported where it is needed. The
browser module is withdrawn and named absent to the Agent; loading the
Feishu adapter fails and names the install command; admission warnings name the fix. One
installer (`perdura.infra.plugin.python_dependencies`) serves both entrances:
the Plugin's page in the Dashboard and `perdura plugin-deps install <plugin>`. It runs `uv pip install --target`
into the Instance directory `_instance/plugin-python` with the Host's
interpreter, then provisions what the package needs beyond Python files
(Chromium for Playwright). `perdura plugin-deps status` shows which declared
dependencies import. Every CLI invocation and Host start appends that
directory after the shipped site-packages (a shipped package always wins) and
publishes it through `PYTHONPATH` to the Host's own child interpreters, so the
shipped runtime, including the sealed desktop one, is never written. Tool
modules and Plugin registrations are resolved at startup, so a Host uses what
was installed after it starts again. A command-line installation leaves that
start to the person.

A Dashboard installation belongs to the running Host
(`perdura.infra.plugin.dependency_installation`). The Plugin's page states
which packages are missing and offers one action; the read answers `ready`,
`missing`, `installing` with its stage, `restarting` or `failed` with the
installer's own message, and a failed installation can be started again. The
Host runs one installation at a time, joins a repeated request to the one
underway and refuses another Plugin's, naming the one it waits for. After the
packages are in place it checks that the Plugin can use them, the browser by
launching it, waits until no open Context has running code or an active
Inference (for at most 10 minutes, after which it logs which Contexts are still
running and restarts so the Agent is told what stopped), and then restarts
itself with the reason `plugin_dependencies_installed`. An installation that
changes nothing usable fails instead. Each installation is one Operation of the
Personal Context, asked of the Host itself, recording the requested
requirements. It alone states whether an installation runs and why the last one
failed, and a person can cancel it; only the stage is kept in memory.
At normal Host start (excluding `--check-and-stop`), when an optional dependency
that the Instance factually uses is missing — a configured, enabled, unretired
IM account for a gateway Plugin, or saved browser configuration, a granted
browser permission or recorded browser calls for `tool-browser` — the Host
checks the latest installation record for that Plugin first: a `cancelled`
attempt for the same requirements is not retried automatically; a `succeeded`
attempt for the same requirements whose packages are still missing emits one
warning and does not restart-loop; a `failed` or `outcome_unknown` attempt, or
an attempt whose recorded requirements differ (including older records without
requirements), gets one attempt per Host start. Usage is decided only at Host
start (a person who configures an IM account later on a running Host without
the SDK sees the missing-dependency guide in Connections and installs from the
Plugin page), and a damaged row in one Context never stops the search or Host
start.
The installer, also the one of `perdura plugin-deps install`, works on a copy of
the installed packages under the Instance cache that replaces them once it is
whole, and one lock of the operating system admits one installer in an Instance.
So a Host that dies midway leaves the packages as they were and an Operation
whose outcome is unknown, removes any replaced directory on the next start, and
re-tries once automatically only when the Instance uses that Plugin. Registration
import closures of these Plugins never import the SDK at module level.

## Authority a package contributes, and configuration that carries it

Two package-owned surfaces can reach past what a binding decides, and each is
bounded where it is declared rather than by a rule about package identity.

A package declaring the Tool surface may contribute kernel operations, which run
in the Host process rather than in the execution sandbox. An operation can omit
object requirements only when its prepared effect has no protected object;
registration alone does not establish this fact. At instance scope activation
is an operator decision. A Context-scoped contribution can register without
declaring authority for every operation: registration makes it available but
does not authorize its Agent-visible effects. Typed preparation freezes the
actual subjects and requirements before the canonical resolver decides them.
Interactive missing authority creates or reuses approval cards and fails the
current call. The same card is where an operator grants a denied missing
object for later work, or edits the blocking rule, without leaving the card.
A Plugin install approval carries the package's display facts on its request,
stated by the Host from the prepared package when the request is created:
action, display name, description, version, source and content digest. The
card and the decision line are worded from them, so neither reads the Plugin
library; the binding object, package name and Context stay in a collapsed
technical detail.
`request_approval` can recover the existing request Handles for
those same requirements; it is not a second permission question the Agent must
post after every failure. Approval does not replay a failed invocation: a new
call must pass current authorization. Non-interactive
refusals create no card; the card for an explicit `none` names that rule and
can change it. Tool names, argument selectors and source tags grant
no authority over the resulting objects.

A configuration provider additionally declares which of its fields are the
operator's. Most configuration expresses a preference and is Agent-writable at
Context scope; some decides what a later permission resolves to. The MCP
editor names an ownerless server entry's launch fields — command, arguments,
environment, working directory, URL and transport — because a Tool permission
over `mcp.connect` authorises a connect id while a scoped entry replaces the
parent entry of that name, so an Agent able to rewrite the launch would keep an
approval it was never granted. Credential bindings stay Agent-writable: placing
a credential inside a structured value is what that plane exists for, and a
binding names a package server whose launch the package itself declares. The
declaration lives with the provider that owns the shape, so no second place
states which of a package's fields carry authority.

IM setup fields declare `system_written` (false by default) in the provider
declaration document and UI setup contract. The connection editor preserves
these login results without inputs, and summarizes authentication from the
profile's public `account_identity`. Weixin marks `account_id`, `token` and
`auth_dir`; Feishu marks `app_id` and `app_secret`. Other advanced settings are
collapsed initially. The marker controls presentation; credential storage and
configuration admission remain independent.
