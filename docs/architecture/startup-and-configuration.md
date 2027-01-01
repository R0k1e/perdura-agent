# Startup and configuration

## Responsibility boundary

This boundary turns checked-in defaults, user configuration, environment
references, and durable instance settings into one validated application host.
It owns startup ordering and refusal before mutable runtime services are
published. It does not own domain decisions, provider transport, Plugin policy,
or recovery semantics.

Startup opens and validates the Host process broker before resolving the
process boundary or starting the services that use it. The start waits for the
broker child's readiness line or its exit, never for a figure of how long a
start takes: a slow child on a loaded machine is still starting, a child that
exits fails at once with its status, and only the launch backstop
(`LAUNCH_BACKSTOP_SECONDS`) stops a child that is alive and silent. Each
failure is one `ProcessBrokerStartFailed` naming the child's pid, what it
awaited and why. Broker readiness failure refuses startup; the Host never
starts a replacement broker. A broker lost later
stops the Host to be started again ([Runtime model](runtime-model.md)).
Shutdown drains `ProcessRegistry` before closing the broker.

`perdura start` is a single-threaded supervisor
([`perdura.cli.host_supervisor`](../../apps/perdura-cli/src/perdura/cli/host_supervisor.py)).
It refuses a missing `uv` or a lifeline that is not a pipe and attaches to a
running Host itself, then runs the Host as its child (`perdura start
--host-launch`, a hidden option) in the supervisor's process group, which a
terminal's Ctrl-C and a service manager's group stop also reach.
`--check-and-stop` is one start of this version's Host in the `perdura start`
process, never supervised and never restarted.

The child reports readiness by writing one byte to a pipe the supervisor
hands it (`--host-ready-fd`, hidden) right before its ready line, so a Host
that wrote the line counts as ready however soon it ends. A child that ends
before that byte failed to start: a new process cannot fix it, so its end and
its error are the end of `perdura start`, and nothing is recorded. The
supervisor starts a child that had been ready again whenever it ended other
than by an ordinary stop: with `HOST_RESTART_EXIT_STATUS`, any other failing
status, or a signal such as an out-of-memory kill. A child that exits with
status 0 stopped ordinarily and ends `perdura start`; so do SIGINT and SIGTERM, which reach the
child as SIGTERM. An end the Host did not ask for is recorded by the
supervisor with how it ended (`host_ended`, its exit status). A Host that ran
five minutes or more starts again at once; quicker ends wait 1, 2, 4, 8 and
16 seconds, and the next quick end stops supervision. That stop is added to
the record and stated on standard error. The child's standard input is its
lifeline: a supervisor given `--stop-on-stdin-eof` hands its own on,
otherwise it holds a pipe's write end, so the Host stops however its
supervisor ends. The end of a lifeline handed on is also a stop asked of the
supervisor: it starts no other Host, whatever the child reported, also during
a wait before a restart. On the first stop request the supervisor gives the
child the full Host shutdown budget, even before readiness. If the child is
still running at the deadline, the supervisor reports this, kills only that
child and waits for its exit. A slow start alone does not start the stop clock.
Only the child writes the Host log; it holds the Instance
lock, so the lock holder's pid is the Host's. Only the first start opens a
browser.

A command that asks who holds the Instance takes the lock as a reader for an
instant. Readers never take each other for a holder. A Host that meets one
waits for it, for at most five seconds, and is refused at once when another
process owns the Instance.

From the first moment of a stop that no new Host follows, the Host's lock
record says that it is stopping. A later start does not attach to that Host:
it waits for the supervisor lock and the Instance lock, within the Host's stop
limit, and then starts. A Host still holding them after the limit is named,
with its pid, in the refusal.

`perdura --instance <path> stop` requests a graceful stop from the selected
Instance's live CLI supervisor. The supervisor holds a separate sidecar lock
for its whole lifetime, including startup and restart backoff. The command
checks the supervisor's process identity, waits for its exit, and verifies
that the supervisor lock and the Host's Instance lock are released. A
running Host from an older build may require stopping it from its original
launcher.

A restarted Host stamps its process identity on the record, and so does the
first supervised Host started after supervision stopped. `perdura status` and
the Host health report (`runtime.restart`) state the record while that process
holds the Instance; while no Host runs, `perdura status` states a stop of
supervision no Host has taken yet.

After acquiring the cache, process scratch and broker, Builtin declaration
preparation runs alongside browser readiness and process-boundary resolution.
The browser readiness probe waits for its Chromium launch child under the
same launch backstop, and the child sets no launch figure of its own; a child
silent past the backstop fails the probe with a reason naming the probe and
the wait.
Preparation reads each shipped Builtin document by package and generator
sources. A key with no valid shipped document runs an admission child, in a
bounded pool, and keeps its document in the Instance cache. When documents
shipped but some package was admitted, startup logs one `WARNING` with the
number admitted. A restart finds those documents in the Instance cache and logs
nothing. Those three phases are named on the Host startup trace. HTTP login
and serve observations progress independently. Startup joins these
results before publishing the catalog and Host readiness.

Startup is bound by one interpreter's CPU work, not by waiting: imports,
route registration, Builtin source canonicalization and package extraction
together outweigh the browser and process-boundary probes, which are child
processes already hidden behind declaration preparation. A thread added for
such CPU work competes for the same interpreter and measured no faster, so
independent units are overlapped only when one of them waits on a child
process or the disk. Cyclic garbage collection is paused from the CLI entry
point until the Host is ready (or, for any other command, until its Instance
is selected), because the objects built meanwhile live as long as the process
and a collection only rescans them; a ready Host then freezes what startup
built so no request waits for the first full collection. The process-boundary
capability probe is not persisted across processes: a proven Seatbelt result
lives in one process, because a persisted result would be a file another
process could write, and the probe is off the start path.

The CLI root reads one command declaration table. Selecting a command, its
nested help or its completion imports the module that defines it; root help constructs no command implementation
or SDK client. Remote SDK transport resolves when a command connects.
The supervisor and Dashboard attachment use the CLI startup composition alone. The HTTP serving composition loads in the Host process and when
`--check-and-stop` opens an Instance directly.
Local CLI connections acquire the Instance operator token from its owner-only
file; an explicit remote connection requires `--api-token-file`. The owner can
locate that file with `perdura api-token path` and replace its credential with
`perdura api-token rotate`, which calls the running Host's authenticated rotation
operation and prints the path rather than the value. `perdura plugin-deps install <plugin>` installs a Builtin Plugin's on-demand
Python dependencies into the Instance, and `perdura plugin-deps status` reports them. Normal request checks use
the Host's resident credential without file I/O or thread/IPC hops.
Host startup ensures this token exists before authenticated API admission.
Once the Host is ready, however long a conversion takes, `perdura start` obtains and prints a single-use Dashboard
sign-in URL and opens it unless `--no-open`. `perdura dashboard` obtains a new
URL for the selected running Host. Both use the same Bearer-authenticated code
issuance operation. Browser sessions persist through a Dashboard-only HttpOnly
cookie and token rotation invalidates them. A missing session directs the user
to the dashboard command, without asking for a token.

Before workers or Plugin modules start, bootstrap fixes the SDK import inputs
once for the process: LiteLLM production mode, its local model-cost map and the
tokenizer cache directories. The Host execution environment snapshot includes
those fixed values and supplies child-process composition. Imports do not
change or temporarily restore process environment names. HTTP composition passes
the selected bind host and dashboard port explicitly through the listener and
application factories.

Host metadata reads stored, digest-bound Plugin declaration documents. Builtin
documents are a build output of the installed code; startup reads a matching
shipped document in place and does not generate one. Startup
imports no provider implementation. Once a serving Host is ready, a thread of its
own loads what each provider declares in `implementations`, for LiteLLM its
library, whatever models or prices the settings hold. Neither ready nor a stop
waits for that thread, and a request that needs the library meanwhile joins the
same loading. Composition records `config_load`,
plugin-declaration admission, `store_open`, `store_recover`, `provider_init`
(`load_plugins`), and on the HTTP path `http_ready`, as cheap in-memory
intervals that the telemetry boundary emits after capture opens.
First provider demand resolves its
package-local reference in a worker through the process-wide digest loader;
concurrent demand joins the same completed module or failure, and independent
modules progress independently. A failed load remains retryable at later demand.
The requesting resource scope waits for its worker before releasing package
roots. [Plugin system](plugin-system.md) owns declaration admission and runtime
factory scope.

Host browser readiness still precedes catalog publication. The Playwright
package, installed on demand into the Instance from the Plugin's page or with
`perdura plugin-deps install tool-browser`, discovers its Chromium path; a Host without the package starts,
withdraws the browser module and logs that command. Only successful launch results
may be reused within the process, after rechecking the executable, interpreter,
package, platform and launch environment identities. Changes, missing files
and failed probes are checked again; explicit diagnosis always launches afresh.
Concurrent probes for the same identity join one in-flight result or failure;
independent identities launch independently. The launch timeout bounds only the
probe attempt, excluding a caller's wait to join it. The key covers the installed
Playwright version/package, resolved interpreter, OS/architecture, Chromium path
and file identity, browser selection and launch environment: the variables that
steer Playwright (`PLAYWRIGHT_*`) or the dynamic loader (`LD_*`, `DYLD_*`), so a
later Host of the process with another `HOME` or `TMPDIR` reuses the launch. Content identity is
checked when stat identity cannot prove replacement. Failures, timeouts and malformed
results are not cached; there is no disk result or time-based reuse window.
Probe processes release their resources on every path. Optional sandbox
readiness failures preserve the declared degraded execution path.

## Public contracts and authoritative state

Static restart-required input is validated into the immutable bootstrap
configuration owned under
[`perdura.app.config`](../../packages/perdura/src/perdura/app/config/). Runtime-mutable
instance and scoped settings are canonical Messages, not edits to `config.yml`.
Programmatic bootstrap accepts `FinalBootstrapConfig` or `None`, which reads
the checked file input. `ExperimentConfig` is a disposable inference/wiring
carrier, requires an explicit observation ceiling, and is not a bootstrap input.
Secrets remain opaque references in durable Actor/configuration state and are
resolved only at their owning boundary. Secret-capable consumers accept an
explicit plaintext `SecretArg` or an `OpaqueSecretRef`; no consumer infers
Context credentials for main model inference. During startup, the configured
secret operation journal is reconciled against structural Actor command receipts
before execution opens: pending operation identities are captured, and their
uncommitted prepared revisions are aborted or committed revisions finalized
once each owner's receipts are readable. Instance receipts are read while
capabilities open; Context receipts are read when that owner becomes available.
Later activity advances exclude writes prepared during the current Host
lifetime from interrupted-write recovery; see
[Current state and recovery](current-state-and-recovery.md).

At startup, interrupted operator creations share a five-second opening window.
If a saved profile is still waiting for its credential, the Host serves other
work while the same attempt continues under Host supervision. A retry of that
creation joins its activation gate. The owner must still be open when the
credential arrives, and the workspace cannot start inference before its
activation is committed. Host stop cancels pending recovery before releasing
its services. A later Host resumes any unfinished creation from its intent.

A settings field no scope set explicitly holds its built-in default in the same
`InstanceSettingsState` the runtime executes from, and the scoped settings
document reports that value with source `builtin`. There is no second built-in
layer. One of those defaults comes from the host rather than from a literal:
`perdura.app.config.host_environment_defaults` reads the host IANA timezone once,
at the composition root that assembles instance state, and an instance that never
set one runs in the host's zone. A stored value is the operator's and is left
untouched. Discovery that finds nothing yields `UTC` rather than absence, so
startup never fails on it. The host contributes no language, and there is no
Agent language setting: Agents answer in the person's language, and
Perdura-generated Context titles are written in the language of
the person's request. A Host's language is the machine's: desktop shells,
services and test Hosts commonly run in English or the C locale whatever the
person writes, and an English Host-filled language setting once named
everything for a Chinese-writing person in English and told its Agents to
answer in English.

Interaction-arrival popup and sound preferences are the two global-only
runtime-mutable Instance settings. The popup preference's built-in value is
`true` and the sound preference's is `false`. Both are persisted through the
canonical Instance settings Message and `settings`
row, and the Dashboard scoped Settings document reads the same state.
The popup control and its allowed on/off note use one value: the scope's local
value when one is set, otherwise the effective value, including an inherited
built-in default and an unsaved edit. Browser and Tauri notification permission
and Web Audio availability are device-local capabilities. They may prevent one
client from realizing an enabled preference, but they are never written into
Instance settings or used to overwrite them. The page does not observe the
operating system's notification master switch or Focus state. In particular,
the desktop notification plugin reports its API as granted without inspecting
those operating-system controls. The on/off note states the Perdura preference,
not an observed system switch.

The packaged macOS shell offers a fixed, argument-free settings command that
opens the system Notifications pane. The person selects Perdura there; opening
settings neither grants permission nor changes the shared preference. Browser,
mobile and other desktop clients show platform instructions and an explicit
permission recheck instead of a link that pretends to open system settings.
The macOS entry remains available when the notification API reports granted.
Launch failures preserve the preference and expose the same recovery guide.
The existing focus refresh and manual recheck read the platform API again;
there is no polling or additional lifecycle protocol.

The host-discovered timezone field remains unset when the host
supplied it. `explicit_fields` is the authority on what a scope set, so a
commit records a profile field only when that field is in it; persisting the
discovered value instead would pin the instance to the host it first ran on
while `explicit_fields` still reported that nothing had been set.

User memory in the native model belongs to ordinary Contexts, including the
root, rather than an Instance administration store. The admitted Context Plugin
configuration selects its provider through
`perdura.infra.runtime.execution.memory_runtimes.MemoryRuntimes`. Execution,
recall and Dashboard reads use that same bound provider. An execution gets a memory
root only when its admitted provider is available; the Context layout builder
owns its path. `perdura.infra.runtime.context_memory_reads.LocalContextMemoryReads`
uses the same runtime and explicit access boundary. Startup does not move or
import files from a prior fixed-scope deployment root.

The runtime exposes Instance defaults through the pure
`instance_execution_settings` projection. `kernel/context/resolution.py`
applies local preference declarations in root-to-leaf order, replacing only the
fields each Context may state. An inference or CodeRun claim freezes that
coherent result; it does not add a per-execution settings scope. Prompt, Data Plane, model/tool and sandbox
consumers use that admitted value.

No
field of the projection bounds a whole CodeRun: a CodeRun has no absolute
deadline. `ExecutionContextSettingsPatch` carries `progress_reminder`, the
first interval of the long-running reminder (10 minutes by default, doubling),
and `operation_timeout`, the default timeout of one external operation; both
resolve nearest-wins like every other field, and the Runtime enforces only a
lower bound. The sandbox mode, approval policy, and network
switch are instance settings. A value in the instance's explicit fields wins
over `config.yml`. A context declaration cannot override the pair. A
`perdura run` flag or an authenticated public creation request can override
`sandbox` and `approval` for the created Context's first admission only. The
operator creation's activation proof, initial instructions revision and
absence of a prior admission identify that admission; merely finding security
fields in Context declarations does not. The admission freezes the selected
values and their recorded source. Explicit system recovery carries only the
preceding admission's explicit flags while its instructions revision is
unchanged. A later independent admission, or instructions revised before the
first admission, uses Instance controls again. No workspace setting or Agent patch can
establish or renew these flags. The admitted snapshot records the values and
sources at admission; only explicit creation flags override current Instance controls
during effect authorization. Instance network changes, grants and revocations
remain live, including for a browser retained by a live CodeRun. The same explicit
flags reach native process compilation and typed effect authorization.

`SETTINGS_FIELDS` (`perdura.abi.execution.settings_fields`) is the one list of
the settings that exist: each declaration states a field's type, its
description, the scopes that may state it and whether an Agent writes it.
`workspace.settings.schema()` returns that list with the target Context's
identity and the selectable model ids; `workspace.settings.read()` returns every
declared field as its value and the scope that states it, taken from the same
resolution (native Context lineage resolution and
`instance_execution_settings_with_origin`), with no scope for a field that
holds its built-in or host-discovered default; the Agent's settings patch
carries exactly the fields the list marks Agent-writable; and the Dashboard
settings document takes each setting's supported scopes from it, adding
presentation only. The generated table is
[Settings fields](settings-fields.md). `perdura settings set` takes one option
per field the Instance settings plane writes and submits one patch through the
same path the Dashboard uses. `--subagents-enabled` / `--no-subagents-enabled`
states whether workers see the `agents.create` entrance and its creation teaching.
The Dashboard writes the same value as `execution.subagents_enabled`, on the
instance execution surface and on a context execution surface. The built-in
value is true. A context declaration replaces it by ordinary nearest-wins
resolution and is frozen with the next claim; a running CodeRun keeps its
committed snapshot, and a child already running is not cancelled. When the
admitted value is false, the effective catalog and manuals omit `agents.create`,
its signature and description, and the agents-module creation teaching.
`AgentHandle` send, delegate, history, cancel and reopen stay, as does
Personal `workspace.open`. `workspace.settings.read()` records the effective
value. The preference is not a sandbox, approval, or network control, and an
Agent patch cannot write it. The sandbox mode, the approval policy and the network switch are instance
settings. A context declaration and an Agent patch cannot select them. A
trusted CLI or public creation flag can override the pair for its first
admission as described above. A committed Instance settings
Message notifies the live native runtime supervisors, which reconcile idle resident
attempts through their existing unload/queue path; a workspace or Agent policy Message
uses the same boundary, and a running CodeRun keeps its committed snapshot.

`perdura.infra.config.host_environment` is the single declaration of every
environment variable the `perdura` package reads, each named with the boundary that
owns it, and the single spelling those names have wherever they are written or
read. The vocabulary a Task child process is composed from — the reserved-name
classifier, the Host startup snapshot, and the pure composition function — lives
in `perdura.abi.execution.process_environment`, because Python runtimes and Shell
sessions must build children from one authority rather than two.

`RuntimeConfig.security` carries one frozen `HostExecutionPolicy`, applied at
process start and therefore restart-required. It selects what a child inherits
(`core`, the default, or `none`), ordered filters and explicit values, and
whether the Host root is exposed read-only. `core` is an allowlist: `PATH`,
`HOME`, `USER`, `LOGNAME`, `LANG`, every `LC_*` name, `TZ`, `TMPDIR`, `TEMP`,
`TMP` and the TLS trust-anchor names. Any other Host variable reaches a child
only through an include filter, `set` or a secret bound to the Task; nothing is
inherited because its name does not look secret. After the policy resolves the
Host logs `[task-environment] forwarded=` with the exact Host names a Task
receives, computed by the same selection that builds every Task environment. The Host environment is snapshotted once after SDK input setup; the
child builder is pure over that snapshot and never mutates the Host `os.environ`.
Model, Provider and Dashboard clients use those fixed process values. Host-only
control names and runtime-owned identity and gateway names are refused before
spawn rather than merged, while TLS trust inputs are validated and passed to the
child alone. The composition root records one structured observation of the inherited
environment — the declared names present with their boundaries, the
`PERDURA_`-prefixed names this build does not declare, and any operating-system
outbound TLS trust path in effect — into the startup log, and the diagnostic
bundle carries the same observation. The observation reports; it admits and
refuses nothing, so an undeclared `PERDURA_` name is named rather than fatal and
the operating system's own trust variables stay honoured for the whole process.
A field Perdura owns has one runtime source: typed configuration and the
owner-scoped secret store. An environment variable becomes Perdura configuration
only where an operator names it at a boundary that converts it immediately, as
`perdura provider set --api-key-env` does.

`RuntimeConfig.security.task_egress_proxy` is a separate frozen Instance route
for authorized external Task HTTP/TCP transport. Its default `auto` value
resolves one HTTP, SOCKS5 or SOCKS5h proxy, optionally with credentials, from
the Host startup snapshot's standard `HTTPS_PROXY`, `HTTP_PROXY`, or `ALL_PROXY`
values (first one set wins) and carries `NO_PROXY`. `direct` disables
that route explicitly, and a fixed endpoint selects one without consulting the
proxy variables. The resolved route remains below
final-destination permission. Constrained process boundaries retain local address
pinning; a boundary that releases isolation sends the original destination to
the proxy for remote DNS and does not claim local final-IP enforcement. The
route is never copied into a
Task environment: conventional proxy names remain runtime-owned
session-gateway values. Unsupported schemes, credentials, paths, queries, and
fragments are rejected during startup validation; conflicting standard proxy
values refuse startup rather than choosing silently.

`RuntimeConfig.security.sandbox`, `approval` and `network` are the config.yml
defaults for the instance pair: `workspace-write`, `on-request` and network on.
Startup passes them to the instance lifecycle, which uses a default only while
the Dashboard has not stated that field; the Context runtime queries state the
resulting sandbox mode, approval policy and network switch on every lineage
they read. The `communication.permissions` teaching module is always withdrawn
from Agent-visible teaching, and `request_approval` stays callable. A changed
default takes effect at the next Host start. A stored `permissions` key under
`runtime.security` is migrated once with one notice, and any other value
outside the enums refuses startup.

The Dashboard settings surface and `perdura provider set` both write the same
canonical model entries. The CLI command is a field-aware upsert: omitted
fields preserve an existing entry, while explicit false, zero, empty, and null
values remain writes. `perdura provider list` projects the provider capability
catalog together with the redacted configured model registry and its default
model ID.
`perdura.app.config.derive.project_model_settings_view` is the single redacted
projection from canonical Instance settings. Settings, Dashboard scoped
settings, setup, and CLI provider listing all reuse it.
`runtime.syscall_limits` maps an operation name such as `shell.spawn` to
`max_concurrent` and `rate` per sliding `window_secs` (60 seconds by default).
Zero disables the corresponding limit. Calls across the Host reserve their
places before admission. A concurrent place stays occupied until the provider's
work ends. A rate window starts when the call's start commits, including for
queued work that has just left the queue. A call that never starts returns its
reservation immediately.

The Host's `runtime.execution.maintenance_idle_seconds` configuration
defaults to 1800 seconds. It measures from the latest committed inference or
CodeRun settlement to the idle Maintenance trigger using the Host wall clock.
Without a recorded request, idle Maintenance starts only when the tail holds
at least `runtime.execution.maintenance_idle_min_tail_chars` characters
(default 16000). What an Agent did in a released build counts toward it only once
an Inference of this build has read it, so an upgrade starts none by itself.
Idle Maintenance is a maintenance-mode inference and preserves the reported
status of the Context's WorkItems.

The static configuration reader recognizes the former `runtime.step_execution`
block and `max_steps_without_progress` field as their canonical `runtime.execution`
and `max_code_runs_without_progress` names. It normalizes each source before
merging the base and instance overlay, so the overlay keeps its precedence under
either spelling. A source that states both spellings is refused. Configuration
files remain unchanged, and the resolved configuration contains the canonical
names.


## Composition and implementation entrypoints

- [`perdura.bootstrap.http_server`](../../packages/perdura/src/perdura/bootstrap/http_server.py)
  opens the Host HTTP state.
- [`perdura.bootstrap.application_host`](../../packages/perdura/src/perdura/bootstrap/application_host.py)
  is the final in-process composition root. It retains provider preparation,
  publication and shutdown order while composing named capability families.
- [`perdura.bootstrap.host_services`](../../packages/perdura/src/perdura/bootstrap/host_services.py)
  states `HostServices`, the one value every composition function takes for what
  the open Host shares.
- [`perdura.bootstrap.host_runtime_services`](../../packages/perdura/src/perdura/bootstrap/host_runtime_services.py)
  prepares Host process, browser, Plugin and security services.
- [`perdura.bootstrap.context_services`](../../packages/perdura/src/perdura/bootstrap/context_services.py)
  composes Context packages, owners, reads and execution authorities.
- [`perdura.bootstrap.instance_plugin_services`](../../packages/perdura/src/perdura/bootstrap/instance_plugin_services.py)
  composes Instance Plugin configuration and activation.
- [`perdura.bootstrap.context_transport_services`](../../packages/perdura/src/perdura/bootstrap/context_transport_services.py)
  composes Email, IM and delivery callbacks.
- [`perdura.bootstrap.context_execution_composition`](../../packages/perdura/src/perdura/bootstrap/context_execution_composition.py)
  composes Python execution, continuation, supervision and observation.
- [`perdura.bootstrap.context_background_services`](../../packages/perdura/src/perdura/bootstrap/context_background_services.py)
  composes Context closing, residency, deletion and webhook services.
- [`perdura.bootstrap.settings_command`](../../packages/perdura/src/perdura/bootstrap/settings_command.py)
  is the settings-command composition: one Instance settings Command with no
  resident runtime. The Host composition delegates its settings path to it.
- [`perdura.infra.config`](../../packages/perdura/src/perdura/infra/config/) reads static
  bootstrap input.
- [`perdura.infra.config.host_environment`](../../packages/perdura/src/perdura/infra/config/host_environment.py)
  declares the host process environment contract and observes it at startup.
- [`perdura.infra.runtime.config`](../../packages/perdura/src/perdura/infra/runtime/config/)
  projects live configuration and diagnostics.
- [`perdura.kernel.instance.settings`](../../packages/perdura/src/perdura/kernel/instance/settings.py)
  projects the Instance execution authority for downstream Job and Task
  consumers; the Job settings projection owns only local override merging.
- [`perdura.cli.composition.host`](../../apps/perdura-cli/src/perdura/cli/composition/host.py)
  selects local Runtime composition or the remote SDK path. A command that runs
  a local operation is defined beside it in `perdura.cli.composition`; one that
  works through the application services or the SDK is in `perdura.cli.commands`.
  A command composes at one of three weights: one that opens a Host loads
  `perdura.bootstrap.application_host`; a provider or settings write loads only
  `perdura.bootstrap.settings_command`; every other command but `update`, which
  reads the installed Dashboard's contract, loads neither. Provider listing and testing construct provider dependencies only
  when their command dispatches. They share the committed current-state snapshot
  reader with settings inspection through the store-readiness boundary.
  These reads remain available while a resident Host
  owns the Instance lock only when a bounded exact-current read-only snapshot
  succeeds; a missing, non-current, or unreadable store preserves the original
  resident-holder failure. Provider set delegates directly to the existing
  Application factory and does not pre-read a bootstrap or Instance
  snapshot.
- [`perdura.app.provider_configuration_service`](../../packages/perdura/src/perdura/app/provider_configuration_service.py)
  validates provider capabilities and merges CLI model patches before delegating
  persistence and secret binding to the settings application boundary.

## Dependencies and downstream consumers

Startup consumes validated paths, security configuration, provider declarations,
Plugin packages, MessageLog generation inspection, and the secret backend.
It publishes application services and HTTP dependencies only after the complete
resource scope opens. Domain layers never receive the dependency container.

Persistence readiness holds the Instance lock, creates the Instance root and its
fixed directories (`_instance`, `_instance/db`, `contexts`), inspects canonical Instance and
Context stores (the format identity and the `context` row of each Context,
never its other rows), plans registered upgrades for the complete set, and
validates the resulting current stores before opening services. Unknown
revisions are refused before any upgrade. Damage is not a format: a Context
store that SQLite cannot read, or whose root or metadata does not decode, is
logged, left as it is and kept out of the upgrade set, and only its Context is
unavailable. `perdura status` says how many workspaces and other Agents cannot
open and what to do next, and `--json` carries both in `unavailable_contexts`.
It exits 0, as for a refused store. It counts from the stores alone: a damaged
or missing one, and, while a Host serves, one still in an earlier format.

The opened Host holds an Instance-root lease on the validated directory. Once
the root path names another directory or none, every later read of Instance
state fails, the lease's invalidation releases the Host's resources, and the
Host stops to be started again on whatever directory the path then names.
Where
the kernel reports vnode changes (kqueue), the lease holds the root and every
directory on its path, and checks the path's identity again only when one of
them reports a deletion, rename, revocation or (for a directory on the path)
an entry change; reads do not state the path. Elsewhere every read states it.

Only Instance creation and that Host start validation create the Instance
root and its fixed directories, through
`perdura.infra.persistence.instance.store_layout.create_instance_layout`.
Every other writer creates directories through `make_directories` or
`ensure_directory` in `perdura.primitive.durable_io`, one level at a time.
While the lease is open it holds the root and its fixed directories there:
a creation that would bring one of them back fails with `FileNotFoundError`.
A write that runs after the root was removed, including one the lease has not
yet observed, therefore fails instead of recreating the root. The
observation databases at the root never create a directory.

CLI settings and provider reads share
`perdura.cli.composition.state_snapshot`, which assembles committed Instance
state without resident machinery. Settings writes alone use the settings-command
composition. A held Instance produces a concise offline-command refusal with
Dashboard configuration and explicit Context connection guidance.

The short-lived snapshot has an exclusive-or-resident boundary. It
first attempts the same exclusive readiness scope used by an Instance-owning
operation, including the registered generation upgrade chain. If another Host
owns the lock, the CLI may inspect only an exact-current SQLite snapshot opened
with ordinary `mode=ro` locking and a bounded read transaction; it never
migrates, creates, or fabricates empty state on that path. A missing store is
empty only after the snapshot reader itself acquired the Instance lock.

Every cache of the Instance lives under `instance_cache_root(instance_root)`,
`<instance>/_instance/cache/` (`infra/runtime/instance_cache.py`). A cache is
anything re-derivable from canonical state plus an immutable identity; no
canonical state lives there, so deleting the whole root while no Host runs
loses nothing and the next start rebuilds what it uses. The root holds named
areas including `plugin-packages` (Plugin package roots), `plugin-declarations`
(digest-bound admitted declaration documents), `external-catalog` (marketplace
manifest records the Host and settings Command keep across opens) and
`process-scratch` (one private lease per process); an entry is
`<area>/<key>/` beside `<area>/<key>.lock`. A process using an entry holds its
lock shared, once per key however many Contexts or callers use the entry at
the same time (the first holder takes it, the last release drops it), so a
Host's descriptors do not grow with Contexts times packages; any entry whose lock can be taken exclusively without waiting may
be deleted, and every `InstanceCache.open` reclaims every area that way. Every
process that opens the cache retains the whole `plugin-declarations` area
through `retained_declaration_keys`, so a Host start, settings Command,
trajectory export, provider command or runtime check never deletes a document
another process would regenerate. Each
Host, settings Command and trajectory export opens the cache and one process
scratch lease and injects the lease into everything that needs a directory for
the life of the process: catalog sources, Plugin validation, leased MessageLog
generation copies, the Task resolver directory and the sandbox and
process-home probes. No scratch is created under the process temporary
directory or the home directory. The store generation gate does not descend
into the cache root.

Whole-tree discard uses `InstanceCache.discard` through `TreeDiscard`: one rename on the
Instance filesystem releases the original path, then bounded background work
removes the cache entry without delaying the delivering caller. A source
outside the Instance root is refused rather than copied. Interrupted deletion
is reclaimed by the cache's ordinary next open; shutdown does not wait for
pending deletion and no separate age-based sweep owns it.

Builtin package snapshots and Instance bindings converge before that second
phase restores resident workspaces. The Host validates every current Builtin package,
commits a changed `(name, version, content_digest)` binding when necessary, and
only then settles recovered CodeRuns as interrupted. Agent admission and
workspace observers remain closed until the binding convergence and all
workspace runtime artifact provisioning have completed; a failed digest
transition therefore refuses startup instead of running a workspace against
stale package bytes.

Context writer recovery refuses per owner, not per Instance: an unreadable
Context store is quarantined by `ContextSupervisor` and answered through the
typed unavailable boundary while siblings and Instance administration remain
available. This includes the reads Host start makes before any owner opens, so
a damaged record of one Context, such as the configuration of an unfinished
Inference or historical Run, never stops the Host. Exact package artifacts are retained for live bindings and
nonterminal execution snapshots; settled history is read through its raw-history
contract. This is independent of process liveness and diagnostics.


Current gateway configuration and owner-scoped secret references are the only
runtime authorities. Startup has no legacy configuration import or conversion.

The CLI starts without an executable-presence precheck for optional sandbox
programs. The shared process-boundary resolver owns capability and degradation
for both CLI execution and the resident Host.

Process-boundary resolution may publish a strict OS boundary or the accepted
managed degraded lane. The latter is explicit runtime evidence and does not
claim guarantees that the startup probe did not prove. Operations requiring a
missing guarantee remain rejected at their existing isolation seam. Resolution
also records whether this Host isolates the Task network environment, stating
the realization in words rather than as a flag; where it does not, the record is
an information line naming the reachability — a Task reaches the services on
this computer's loopback, this runtime's own HTTP planes included, which is
intended. See
[Code Act execution](code-act-execution.md) for what each answer realizes.

The canonical instance setup phase gates the Dashboard: while setup is not
complete, the mandatory setup surface covers it, and browser URL state is not a
second setup authority. Completing setup lands on Home.

Saving model settings does not complete setup, whichever surface saved them. The
Dashboard calls the setup completion operation explicitly; the server resolves the persisted default
model and its saved authentication, runs one bounded inference request through
the provider registry, and commits COMPLETE only if that request succeeds and
the configuration did not change during the probe. The setup surface calls it
once on entry when setup is incomplete and a default model is already saved, as
`perdura provider set` leaves it, and otherwise for a connect.
A connect is one call of that operation carrying the models it saves: the server
tests their default with one request, saves them as the default only if that
passes, then completes over exactly what it tested without asking the provider
again, whether it began from a detected subscription or from the API key form.
A failure keeps the surface open with the reason, a refused completion returns the
failed test, and a failed test leaves the configuration unwritten. A failed test states its category and the next step it suggests, and offers the provider's answer, collapsed; an endpoint that refused or never opened a connection is unreachable, not an HTTP error.
On the API key form, an unavailable subscription login is not a message beside Connect:
the form keeps one quiet control to check subscriptions again, and the reason an
unavailable login gives is stated, in the page language, only after that check.
Advanced model fields live only in Settings, and
reading a Context during its opening waits for the opening instead of refusing. The setup overlay remains
mandatory while status is unknown, unreadable, not started, or incomplete.

## Decisions, specifications, and active plans

Current storage and recovery constraints are owned by
[Event log and storage](event-log-and-storage.md). Secrets are owned by
[Secrets and credentials](secrets-and-credentials.md). Active plans may refine
those capabilities but do not override this current composition path.

## Validation entrypoints

- `packages/perdura/tests/unit/bootstrap/`
- `packages/perdura/tests/unit/config/`
- `packages/perdura/tests/unit/infra/runtime/test_instance_runtime_composition.py`
- `packages/perdura/tests/integration/api/test_dashboard_setup_and_message_location.py`
- `apps/perdura-cli/tests/unit/test_cli_import_contract.py`
- `apps/perdura-cli/tests/unit/test_cli_instance_store_readiness.py`
- `apps/perdura-cli/tests/unit/test_cli_public_commands.py`
- `apps/perdura-cli/tests/integration/test_external_run_contract.py`
- `packages/perdura/tests/unit/kernel/instance/test_provider_settings_replay.py`

Use `uv run python tools/perdura_development/scripts/validation/test_gate.py changed <paths>` for an
implementation change and the repository final gate when required.

## Operations

The supported local entrypoint is the installed `perdura` command. Process health
is exposed by the Host health plane described in
[Diagnostics, telemetry, and health](diagnostics-telemetry-and-health.md).
Generation, legacy-state, configuration, or dependency validation failures stop
startup before the affected authority is opened writable.

Configure a complete model with `perdura provider set --help`. Subsequent commands
may update one field, for example
`perdura provider set --model-id primary --effort high`, without re-entering the
model identity or same-provider credential. Use `--effort default` to persist
the provider-default null value. `perdura run` has no effort override because
effort belongs to the configured model entry.

The Dashboard Uvicorn listener is always bound to loopback before the resident
services open, and the bound socket is what the server serves. A port that cannot be bound stops startup
at that point, so no resident service is opened and torn down. Availability is
answered by the bind itself and never by identifying the occupying process: an
occupant owned by another user cannot be identified without privilege, and the
refusal must not depend on it. Identification is nonetheless expected wherever
the host permits it, which includes every occupant owned by the calling user on
every supported host; the refusal names that occupant. An occupant that stays
unidentified is reported as such, together with the privileged command that
names it and the port override.

Remote Dashboard access is not another listener. The installed Tailscale CLI
configures one exact HTTPS Funnel mapping on port 8443 from
`http://127.0.0.1:<port>` after a bounded status observation. One port constant
owns commands, status parsing and the remote origin used by Dashboard and QR.
Status inspects only 8443; Serve mappings on 443 stay untouched. A different
target on 8443 reports a conflict naming its target and port, without fallback
or takeover. The last choice wins: "Local only" is recorded in the Instance
before anything is waited for, stops every opening that was asked for earlier,
and stays recorded until Tailscale confirms that the mapping is gone. The Host
repeats the closing when the request that asked for it ends early, and the next
Host ends one that was left. The process broker starts the commands of a
serving Host, so a start does not hold the event loop. Requests of the page that
arrive while a check runs take its answer; nothing stands after it has ended.
The command that opens access may wait for an approval and is recorded while it
runs:
the next Host ends one that is left, then a recorded closing, and only then
serves. Until the mapping is confirmed gone the status says that the computer may
still be public. Tailscale owns the external Funnel state and TLS
termination; its identity headers confer no Perdura identity. Funnel admits
Dashboard and Host UI only. Public `/api/v1` stays on loopback. Perdura never
binds a Tailscale or wildcard address, or resets unrelated Funnel mappings.
The HTTP composition root passes that same live Funnel controller, together with
its bound loopback URL, through the read-only transport-authority protocol.
Request admission therefore reads current external Funnel state directly; it
does not persist or reconstruct a second hostname authority.

## External prerequisites

The selected secret backend, configured provider endpoints, filesystem
permissions, and optional gateway services must be available as required by the
enabled configuration. Credentials and production topology are never stored in
this document.

An effective Codex App declaration additionally requires a compatible `codex`
CLI on the Host `PATH` and a usable connector link owned by that same Host user.
The requirement is evaluated only when a Task connects to that App: ordinary
Host startup and package admission do not start Codex or contact the connector.
An absent executable, incompatible experimental App Server protocol, inaccessible
AppID, or unusable link is a bounded connector failure and never falls back to a
cache path, copied credential, private HTTP endpoint, or Perdura MCP OAuth grant.

## Sandbox availability and recheck

The Host freezes one `ResolvedProcessBoundary` at startup. On Linux, the
complete launch, copy-on-write home and Task gateway probes must all pass for
a bwrap boundary. A missing prerequisite or the first failed probe supplies
one typed reason. While that boundary is unavailable, `read-only` and
`workspace-write` continue as a managed process without an OS sandbox, and
Perdura's own write-scope checks remain; canonical object authorization,
structural process admission and interaction mode keep their existing
authorities. Darwin takes the same managed lane when Seatbelt cannot be proved.

Runtime checks record that reason, the absence of an OS sandbox and the
`./scripts/install.sh --prepare-system` guide. CLI status reads that same
record; Setup and Instance Settings project the same health check. System
preparation is marked as requiring sudo. A fresh Recheck that proves a sandbox
while the Host's in-force boundary releases isolation reports
`restart_required`. A restart adopts the new capability result.
