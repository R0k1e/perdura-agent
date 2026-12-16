# Code-act execution

## Responsibility boundary

This document is the detailed authority for the live committed-Step protocol,
Sandbox process ownership, Host/Sandbox ZMQ responsibility, and external-effect
idempotency. It does not own syscall operation catalogs, storage generations,
or provider-specific transport.

## Public contracts and authoritative state

Code-act execution is one committed-Step protocol owned by a
`PythonRuntimeActor`.

1. The owning `ContextActor` commits `step.started`, including exact ordered
   `inbox_message_ids` and admitted `wake_message_ids`.
2. Canonical Messages are transformed into the agent mailbox through their
   registered `MessagePresentation`; the projection contributes data only, the
   common pipeline adds canonical meta and one timestamp conversion, and an
   owner Guide contributes only a determined next call.
3. The PythonRuntimeActor invokes the model and executes the selected code in a
   low-privilege sandbox; Context-owned object requirements authorize the
   prepared effects dispatched to Host-owned executors.
   The sandbox reports the LLM Task Step outcome. Task return values cross the
   boundary as Python values admitted to the Job-owned Python value repository;
   canonical state retains their references. At the same live-value finish
   boundary the sandbox also records a validated public JSON projection for
   external execution output, so the Host never deserializes a Python value graph just
   to display or serialize it. Communication Handle bindings are
   private MessageId-keyed runtime records derived from canonical state and are
   never parsed back from rendered mailbox data.
4. Every external operation crosses the typed syscall boundary. The ContextActor
   first commits `syscall.requested`, records execution start, executes once,
   and settles the operation with one typed outcome. That outcome always
   arrives inside the Step that asked for it: a syscall is bounded by
   `min(its declared ceiling class, what the Step has left minus a reserve)`
   and is refused before dispatch when that is too little to run and report,
   so a slow operation raises a typed error the Agent's code can catch rather
   than ending its Step at the compute deadline.
5. After execution settles, PythonRuntimeActor samples the injected runtime
   clock once, freezes it in the prepared exit Command, and the ContextActor commits
   the terminal Step Message with that occurrence. Parent-write retry reuses the
   same Command and never resamples.
6. After a Step settles as completed, failed, or errored, the runtime may
   publish an immutable namespace generation and commit its reference; a
   cancelled Step publishes none. An unreferenced directory is an orphan and
   never a recovery input. A namespace the generation cannot hold whole never
   ends the execution: a buffer over the sandbox file-size limit or a value that
   cannot be pickled omits only the names that reach it, and any other
   value-related failure leaves the generation unavailable with a typed reason.

The Host treats execution-subprocess output as untrusted data. Namespace
handover frames a validated JSON metadata document beside opaque Python graph
bytes and buffers; the Host checks their sizes and checksums without
reconstructing objects. It reads Handle bindings and observations from that
metadata to release unreferenced resources and publish generations. Only the
receiving execution subprocess decodes the graph during restore. Shared-memory
Host consumption admits raw data explicitly and never selects an executable
decoder from a subprocess-authored encoding label.

Context arguments, return contracts, ordinary returned values and Event action
inputs follow the same boundary through persistence and later invocations.
The Host stores and forwards verified opaque graphs; the receiving subprocess
materializes and validates them. Returned Handle identities and public result
projections cross as validated structured data. Compression parses its string
from the model response without a subprocess or a Python return graph.
This boundary applies in every sandbox mode,
including a degraded or explicitly unisolated process.
Host-authored Context creation preparation uses validated JSON text in the
existing Python-value repository. Reopening that preparation parses its JSON
model; it does not deserialize an Agent-authored Python graph.

The runtime names an Agent sees (`me`, `man`, `comms`, `events`, the shims and
the failure classes) live in the namespace's kernel layer, which answers a
lookup only when no Agent variable of that name exists. An Agent assignment to
such a name therefore shadows it and `del` of that variable restores it; no
generation, observation or memory account ever holds a kernel object. Kernel plumbing names beginning with
an underscore remain kernel-first and unpublished; an Agent top-level binding,
including a name beginning with `_`, is not plumbing. A Step that leaves a
runtime name newly shadowed says so in its own text output, one line per name.

Agent-authored Python assertions are instrumented before execution. Reaching an
assertion sets a per-Step flag without evaluating its condition or message;
the original Python assertion still runs. The flag crosses the existing
sandbox result and Step execution record into the Step report, whose guide
asks the Agent to inspect content against the task's semantic requirements.
One continuing Step receives one reminder even when it executes many assertions.
Older execution records and reports without the flag decode as false and add
no reminder; recovery does not infer assertion execution from historical code.
This is execution evidence, not evidence of semantic correctness. Assertions in
subprocesses, imported modules or dynamically compiled strings are outside this
instrumentation boundary. A finished execution receives no extra Step or wake.

Whether a Task's Steps carry a namespace across one another at all is one
named configuration with two implementations, not a condition anything
evaluates. `StepNamespaceGenerations`
(`perdura.kernel.execution.step_namespace_generations`) owns the whole
lifecycle `CommittedStepExecutor` used to inline -- restore the newest usable
generation of the Context's namespace lineage before the residency's first
Step, dump and write one after each Step that recorded an execution, and diff
its observation against the predecessor it succeeds. The lineage is the
Context's, not the execution's: the head a later execution restores may have been written
by an earlier execution of the same Context. A generation is published into the
Context's namespace directory, because its commit makes it the head; when the
head moves, the generation it replaced waits in the Context's Instance cache
entry and anything older is removed. When no retained generation validates, or
the sandbox refuses the one that does, the first Step starts with an empty
namespace. Either way, and whenever the restore fell back to an older
generation, dropped or degraded a Handle, lost a value graph or found the
Context environment replaced, the first Step states it with typed values --
in its `[Namespace Recovery]` section with Step coordinates and, when the
presentation projects state, the public names that were not restored. An
ordinary transcript keeps the Step, interruption, environment and handle
facts and omits that name inventory. A restore that lost nothing carries none. An interrupted Step whose process
was replaced, and whose generation is not the namespace head, uses that same
section: the replacement residency's first Step names the snapshot Step whose
names were restored, or states that no saved user namespace exists when none
does, and states that the interrupted Step's memory changes were not retained
while side effects and committed operations may remain. An exact restore of
an older head carries that fact. An ordinary exception that leaves the
residency resident publishes its generation and carries none of that notice.
A fresh first Step of a never-interrupted Context carries none. `PublishedStepNamespaceGenerations` is that behaviour and is what
the complete runtime holds. `WithdrawnStepNamespaceGenerations` does neither:
no dump is requested, nothing reaches
`FilesystemNamespaceGenerationStore`, and the Step's terminal fact carries no
`namespace_manifest_sha256`, because there is no generation for one to name.
The executor calls one collaborator either way and compares nothing.
A carried namespace holds every Agent top-level binding, including names
beginning with `_`. Function locals are not bindings. Kernel plumbing `_`
names remain kernel-first and unpublished. Deleting the last public name of
an OPEN WorkItem cancels it; Host leftover inject of a kernel-open item with
no Python public binding remains; mint-on-`_`-bind is gone, so `_work` itself
is the public name.

Its partner behind the `LiveStepExecutionFactory` seam is
`FreshPerStepLiveExecution`
(`perdura.infra.runtime.execution.fresh_per_step_execution`), which builds one
execution residency for each Step and closes it in a `finally`, so a Step that
raised, timed out or was cancelled leaves none behind either. Discarding the
residency is chosen over resetting the interpreter inside a kept one: a reset
is a claim about which names were cleared, while a residency that no longer
exists carries nothing by construction. The two are selected together by
`step_namespace_residency` (`perdura.app.ablation_surfaces`), and neither is
reachable on its own -- `dump_namespace` and `restore_namespace` on the
fresh-per-Step runtime raise rather than return an empty namespace a publishing
collaborator would then write.

Holding no persistent namespace is the `minus_n` ablation configuration, and
its consequences are not configured separately. `[Functions]` and
`[Variables]` are absent, because `build_data_plane_sections` already emits
each only when its observation tuple is non-empty and an interpreter created
for this Step observed nothing carried in -- the renderer, the section kinds
and the `SectionPlacement` stamps are untouched, so the rendered prompt cannot
disagree with what the interpreter held. The prompt-cache routing prefix is
unchanged, because those sections are state sections that already travel
outside it. The static definition's passages that teach a binding outliving
its Step name the `runtime.namespace` surface, which this configuration
withdraws; one of them is replaced by the statement that each Step starts in a
fresh interpreter.

The work lifecycle does not depend on the namespace. An open WorkItem is
Context state. Before every Step the Host binds open WorkItems to public
names in the kernel layer, including under minus_n. The next interpreter can
start, complete or cancel the item through that binding without enumeration.

The sandbox mode and the approval policy are the one authority.
`read-only` and `workspace-write` read any file except the
protected paths and write the roots that mode names, including the current
context's package cache and `/tmp`. `full-access` has no filesystem boundary.
`on-request` asks for a leaving and waits. `never` refuses and states the
boundary, why, and what is still possible. Stored object rules do not decide
a leaving. Rules that name a leaving are migrated to Always-allow entries.
An account and a counterpart remain authorization objects: a grant of that
exact object authorizes it, a revocation refuses it, and a sandbox mode,
always-allow entry, or all-objects grant does not.

A leaving is the only thing the approval policy decides.
`resolve_context_permissions` allows every other non-messaging requirement that
is not an exact channel or exact MCP server revocation. An MCP server is
allowed by default; a stored none rule for its exact object refuses it, and a
remote server's own reconnects, streams and answers to server messages re-check
that object against the owning Context's current lineage before each request,
without prompting, so a revocation ends the connection. Under `on-request` a leaving is missing,
the Dashboard and any connected IM channel show one card, and the work waits.
Under `never` that leaving posts one card that does not wait, then is denied.
The refusal names the boundary, why, and what is still possible. An Always-allow
entry that covers the leaving permits it under both policies. Allow once
admits the pending call after its card is answered; the same call continues
without asking the Agent to retry it while its Step still has compute time. The
wait ends the syscall reserve before the Step's compute deadline: the call
settles as cancelled with `authorization_wait_deferred` and did not run, the
sandbox ends the Step as a suspend whose Run wait reason is `approval_pending`,
and the Context sleeps with the card pending. A call that asks when the Step
has no more than the reserve left defers at once, with no minimum wait: a floor
would run the wait past the point where the Step can still end as waiting, and a
person's answer does not arrive in that time. The card is still posted, the call
is not refused before it starts, and the same wake applies. The answer wakes the
Agent, which is told the grant or denial and that the call did not run; it is never replayed,
and a grant it can use is already held for the goal or stored as a rule. A
Host-owned temporary grant holds for
that Context's current goal, including later calls and timer wakes. A new goal
retires it. Independent Hosts and child Contexts do not inherit it. No
process-global grant table or persisted leaving rule supplies this authority.
Deny is not stored as a sandbox grant. A missing account or counterpart uses
that same card and continuation. An explicit none stays in force until the
operator changes the rule the card names. A task grant stays on the requesting
Context and current goal; a continuing object grant inherits through lineage.

`PermissionRequirement` still names a typed canonical object and a positive
level, `READ` or `READ_WRITE`. That object is how a provider names the target
it prepared. For a leaving it is not a second grant. For an account or
counterpart, the stored grant of that exact object is the authority.

Ownership is a Host-derived set of requirements for actual Context resources,
files, Channels or live resources. It can place a write inside
`workspace-write` when the path is an ownership root. It is not a Tool-name
exemption. Role, lifecycle, resource ownership, protected storage and
secret-confidentiality checks retain their structural boundaries. An
Always-allow entry cannot remove them.

The provider registration's `EffectPreparation` constructs a `PreparedEffect`
before the effect. Its provider input is a closed frozen model, paired with its
executor, canonical requirements, target evidence and ownership defaults.
Preparation resolves the real target and validates input; a prerequisite Host
read authorizes its own requirements before reading. It cannot send, upload,
install or execute the requested effect. Dispatch and live rechecks consume the
prepared requirements and the executor receives that frozen input, rather than
reinterpreting raw arguments after approval.

On approval the Host performs the I/O in the same step. The frozen OS profile
is not mutated. A denial under `never` fails the call and states the boundary.
`--non-interactive` does not answer a sandbox approval. Ordinary
non-interactive yes/no confirmation retains its policy auto-answer; it does
not authorize a leaving.

Strictly confined processes reach Agent-named external endpoints over a streaming
Unix bridge; Web and Browser adapters use the same endpoint admission. The
transport owner and its canonical object requirements remain distinct from
Host-configured destinations. Network egress ownership below assigns each path
and its actual target.

A strict Shell session owns one volatile process gateway inside its own network
namespace. That namespace has loopback and no external interface or route; an
nftables output redirect sends TCP streams to the gateway, while prerouting
TPROXY preserves UDP destinations in the loopback/local-route topology. The
root-owned installed constructor configures interception and inherits the TCP,
transparent UDP and DNS sockets into a gateway with zero effective and ambient
capabilities after exec. The gateway recovers the exact UDP destination from
ancillary data and binds unconnected reply sockets to that address and port.
Only the fresh session network namespace has its low-port threshold set to zero,
so replies preserve even port 53. A refused write or unsupported interception
makes the sandbox unavailable, with no DNAT or helper fallback. Host sysctls
remain unchanged; missing, ambiguous or truncated ancillary data fails closed. The
TCP redirect excludes link-local destinations, the gateway's own TCP listener
(an explicit proxy client keeps working) and the connections the gateway dials
from its reserved namespace address `127.0.0.2`; UDP interception excludes
every loopback and link-local destination, including the DNS stub, and the
filter rejects traffic that cannot name a host-and-port endpoint.

A TCP stream or HTTP request to loopback therefore reaches the gateway, which
serves it from the Task's own namespace when a socket listens there for the
address and port and otherwise forwards it to the Host's loopback. The gateway
reads its own `/proc/net/tcp` and `tcp6`, which are the namespace's listening
table, and never probes with a connection, so a one-shot Task server is not
consumed and a request body is never consumed by an attempt that is repeated.
The Task's own listener wins on a shared port for as long as it listens. The
namespace dial binds `127.0.0.2`, so a Task server sees that peer for a
connection another Task command made to it. The forward is admitted by
`TaskEgressAuthority` through a dedicated Unix endpoint (`HostLoopbackEgress`)
that dials only the Host's loopback, directly and never through the upstream
proxy. It needs no stored rule and requests no approval, and it follows the
network setting: network off or an explicit denial refuses it before any
connection, as a Seatbelt profile with network off carries no loopback rule. A
destination that neither the namespace nor the Host listens on is answered with
a reset, because the redirect accepts before the answer is known; a bare
connect probe such as `nc -z` cannot tell. UDP to loopback is not forwarded and
reaches only the Task's own namespace, and the IPv4 redirect leaves `::1` in the
namespace; a client that falls back from `::1` to `127.0.0.1` reaches the
Host. The Task's namespace is still a different namespace from the Host's, so a
server the Task starts is not reachable from outside it. A private DNS
stub answers with synthetic Task-local addresses and keeps a volatile
address-to-name map, so the Host authorizes the name the Task asked for rather
than a re-resolution. The gateway accepts transparent TCP and UDP plus HTTP
CONNECT, absolute-form HTTP, and SOCKS5 as transport negotiation forms rather
than permission kinds, and carries the bytes to `TaskEgressAuthority` over the
same Task bridge available to supported mediated clients. Ordinary Python
socket objects do not automatically use this framed bridge. It terminates no
TLS and creates no certificate authority.

When network is off, a process already entering this Host-owned controlled
gateway namespace keeps it: the gateway still checks each destination against
the live network policy and its applicable grants. The inner sandbox must not
replace that joined namespace with an empty one, which would also disconnect
approved traffic. Without a controlled joined namespace, network-off still
creates an empty network namespace and never admits the Host network.

The namespace belongs to the Shell session rather than to the Task. It is
acquired when that session opens, all-or-nothing with the session's other
namespaces, and released with it, so a Task holding two sessions holds two
network environments and a Host-side tool reaches the one most recently
published. Nothing about it survives a restart: it is a volatile projection of
permission state, like the composed child environment and the ephemeral DNS map.

Each process boundary advertises only the guarantees this Host proved at
startup. The operator's runtime check names the mode, the realization and each
resolved guarantee; the Agent's `[Execution Boundary]` states the same boundary
in plain words: what its code is confined in (files, processes, syscalls,
network, resources), whether the Task shares loopback with the Host, and every
residual gap, with no mechanism name. `host_filesystem` resolves from those probes: a boundary that proves a
copy-on-write Host home resolves to the read-only Host root, one that cannot
resolves to the runtime-minimal roots and records why, and a configuration that
demands what the platform cannot prove is refused with a typed error rather
than degraded. That copy-on-write home presents the ordinary Host home as a
read-only lower at its original path, with a Context-private writable upper.
Protected and scoped sources remain masked after mounting the view. The probe
proves ordinary reads and copy-up without changing the Host lower, including
the normal layout whose private upper and work directory live inside HOME.
A resolved boundary
that releases isolation (`ResolvedProcessBoundary.isolation_released`) does not assemble
it: `runtime_process_home` returns none, and the Task process sees the real Host
home. A resolved strict network boundary denies raw IP, ICMP, packet sockets
and unmediated external routes. Managed or released isolation does not inherit
those OS guarantees. Host-mediated TCP and UDP application protocols use the
same endpoint authority.

Linux publishes a bwrap boundary only after the complete launch, copy-on-write
home and Task gateway probes all pass. The first failed probe supplies one
typed unavailable reason. The Host waits on each child a probe launches for its
result or exit rather than a fixed figure, so a loaded machine does not mark
the sandbox unavailable; only the shared launch backstop stops a probe child
that hangs. Inside a probe child, and inside the runtime path probe, a wait
for an answer has no figure of its own either: the Host's backstop bounds the
whole child. A short window remains only where silence is the outcome under
test, such as a contained datagram that must get no reply, and it is marked
`# product-budget:` with its reason. When that probe cannot prove an OS sandbox, the
realization is a managed process: isolation is not released, the run
continues, and Perdura's own write-scope checks remain. The execution's sandbox launch
profile records the mode, realization and degradation beside its actual argv.

Sandbox availability is resolved once at Host startup. A complete bwrap or
Seatbelt probe permits the strict boundary to claim its resolved guarantees.
Successful Seatbelt proofs are reused only within the process, keyed by the
resolved sandbox executable and child interpreter with their file identities,
`kern.osversion`, and the normalized rendered profile digest. Any key change
probes again; failures and timeouts are never retained. bwrap is probed on each
boundary resolution because user-namespace and LSM policy may change.
The sandbox mode is resolved per Task activation from that single probe.
`read-only` and `workspace-write` use the probed boundary. When the probe
cannot prove an OS sandbox, the realization is a managed process: isolation
is not released, the run continues, and Perdura's own write-scope checks
remain. `full-access` skips platform filesystem and network sandbox rendering
plus the in-child Python process and syscall guards. It does not imply
non-interactive, and it does not require a capability token.

The approval policy is separate from isolation and from `--non-interactive`.
`--non-interactive` answers plain confirmations and input requests. It does
not answer a sandbox approval. `full-access` is the only mode that releases
isolation.

Every launch site reads `ResolvedProcessBoundary.isolation_released`. An
unavailable OS sandbox does not set that flag.

In a confined mode, seccomp on Linux and Seatbelt on macOS remain the syscall-level
process authority; the Python audit guard provides the corresponding public
Python API denial in strict and managed modes and is not a second
platform-sandbox policy. Beside
the mode and ownership syscalls it has always admitted, the Linux filter admits
the file-metadata syscalls an ordinary copy makes — timestamps and extended
attributes — on paths the boundary already governs; which paths are reachable
is still decided by bwrap's mounts and the Python confinement checker. It also
admits, as one class, the calls whose effect stays inside the caller's own
address space or on a descriptor it already holds: memory mapping, protection,
locking, residency and write-back (`msync`, `mincore`), protection keys, and
vectored, read-ahead, range-sync and in-kernel copy I/O on open descriptors.
Such a call reaches no path, process or resource the filter does not already
admit, so a mapped cache such as apt's can flush itself. One
builder states that policy. The Task Python process loads it in-process; for a
native Shell or one-shot command the Host exports its native variant once per
process and hands each launch a fresh descriptor of it, which bwrap loads with
`--seccomp` immediately before it execs the command, after setting
`no_new_privs`. No interpreter runs inside the sandbox ahead of the command, so
`cp -p`, `rsync -a`, and `tar -x` carry the policy by inheritance rather than by
a second policy, while the degraded managed-process lane renders no bwrap and
therefore carries no syscall filter at all. An elevated command keeps UID 0, so
bwrap cannot drop its bounding set; the system `setpriv` clears DAC override,
DAC read/search and system administration from it before exec. The command's
working directory is bound from the Host's held descriptor of the approved
directory, at the point its enclosing held binding mounts, and bwrap verifies
the mounted inode, so the command starts in that object by construction. That
directory is then a mount point: removing or renaming it from inside the command
reports `EBUSY`. The capability probe checks `no_new_privs`, the seccomp mode
and all five capability sets once when the boundary resolves. An unavailable probe, on Linux or Darwin, runs the approved
degraded availability class (the managed process, which is not a user option): ordinary Python and supported Host-mediated HTTP
remain available, while the runtime claims no filesystem, syscall, or network
isolation guarantee that was not resolved. A probe failure keeps this
availability behavior. A particular operation that explicitly requires a
missing guarantee can still fail with typed boundary evidence.

In managed degradation, Python file confinement is a monkeypatch check against
the admitted profile; the process guard covers supported Python launch APIs.
Neither is an OS security boundary: native extensions, ctypes and deliberately
bypassed Python wrappers can escape them. Raw Python sockets are not routed
through the Host endpoint permission gate, so they can use direct Host
networking that the outer runtime permits. The synchronous socket/SSL fd API
cannot transparently consume the existing asynchronous, framed egress stream;
there is no socket transport adapter bridging those lifecycles. Supported
Host-mediated Web, Browser and transport paths retain their endpoint object
authorization checks.

Supported Python file operations that miss their native profile use the existing
Host `file.python_io` service. Source preparation uses the compiler's Host
publication profile, rather than treating every OS protected-read exclusion as
unpublishable storage. Hard private stores, scoped Host storage, canonical
aliases, source liveness and protected writes remain checked. The exact operator
token source may be prepared but is not thereby readable: current File policy
must authorize the held source before content is read. Under on-request, a
protected typed read waits inside its original call; an answer resumes that call
or denies it without reading. Opaque native shell commands retain their actual
OS refusal; their argv is not parsed into File authority and they are not
automatically replayed. An absent path in a Task-private view does not select a
Host fallback.

The Host supplies the same protected-root spellings and resolved roots used by
the native compiler on each security/lineage read. The kernel consumes these
facts without resolving filesystem paths. A protected symlink and direct
access to its protected resolved target therefore use the same read-protected
classification, pending grant and continuation policy. Held requested aliases
remain part of read classification; these facts do not change write geometry.
The operator status and Agent execution-boundary projection state the resolved
mode, realization, degradation reason and these enforcement limits.

A confined mode whose OS sandbox is unavailable continues as a managed process.
Isolation is not released, so the Python confinement remains, and Perdura's own
write-scope checks remain. The run is not refused. `full-access` is the mode
that skips the platform sandbox and the in-child guards. It does not imply
non-interactive and does not require a capability token. Raw child networking
on that path is available to the extent the outer runtime provides it, unless
the network switch is off, which the Host then refuses or asks about.

The managed degraded lane does not apply Landlock. File-enforcement strength
is `STRICT` when `FILESYSTEM_ISOLATION` holds (bwrap or Seatbelt) and
`DEGRADED_PYTHON_ONLY` when `PYTHON_CONFINEMENT` holds without OS filesystem
isolation, including Linux managed degraded, and `UNCONFINED` when those Python
guards are released. Path
confinement is the one Python-layer concern this section's degraded-lane
framing applies to: it is genuinely redundant once bwrap or Seatbelt hold
`FILESYSTEM_ISOLATION`, so it alone stays conditional on the resolved
boundary. The installed interception surface's other two concerns,
write/read capture and pre-write grounding, are not boundary-conditional --
see "Python write grounding" below.

Every sandbox child runs on one sealed runtime: a read-only environment that
holds `perdura`, `perdura-abi` and the `sandbox-runtime` dependency group of
`packages/perdura/pyproject.toml` -- what the sandbox-reachable modules import,
and nothing else. Agent Python imports resolve from the Context's own
environment directory, `contexts/<context>/environment/.venv`, which starts
empty with the sealed runtime's Python and holds only what the Agent installed.
The child's interpreter is that venv's `bin/python`; its isolated bootstrap puts
the sealed runtime's `site-packages` first on the child's own path, ahead of the
venv's own, so a runtime module always loads from the runtime. No import path to
the runtime is exported in its environment: a process the Agent starts from
Python sees only its own interpreter's environment, so a package manager it
runs cannot reach the shared runtime. The published runtime is also sealed
without write permission on its directories and files, so no Task process
changes it in any sandbox mode, full-access and the managed-process fallback
included. A superuser is not bound by that permission, so the runtime is also
checked: the seed manifest records every distribution directory the build left,
and the proof of a runtime's on-disk fingerprint, which a change to
`site-packages` invalidates, confirms that each is present and that every file
its `RECORD` lists still exists, without reading or hashing content. A damaged
runtime is never handed to a Step, whose prepared-runtime lookup refuses it with
`SealedRuntimeDamaged`; the next Context that acquires the runtime discards the
damaged entry under the build lock and rebuilds it at the same path. A removal
below a package directory that leaves `site-packages` unchanged is not noticed
until the next Host starts.
A child that cannot find its bootstrap on that path exits with a dedicated
status, and the start fails as `TaskEnvironmentUnavailable` before any Step.

The sealed runtime is built once per seed identity. The build authority is
`SharedTaskEnvironmentCache`, which belongs to its instance: every Context of
the instance reuses one entry, and a Host writes only inside the instance it
was selected for. Its root is the selected instance's
`_instance/task-environments`, so each new instance builds once. Instances share
a build only through an explicit `PERDURA_TASK_ENVIRONMENT_CACHE_DIR`, which
replaces that root. Over either root, a per-identity
`fcntl.flock` admits one builder, which publishes by renaming a fully validated
staging directory into the entry's name only while that path is absent. A later
build of the same identity leaves the published tree in place and discards its
staging directory. A process that accepts the entry holds a shared lease on it
until it is finished with that path, including later imports through the same
path. The builder runs `uv sync
--only-group sandbox-runtime` and then installs the two workspace packages
without their dependencies, compiling bytecode. A Host installed from wheels
has no lock to sync from: its builder copies, file by file from each
distribution's `RECORD`, the two packages and the installed closure of the
group's requirements, which the perdura wheel carries, and nothing else of the
Host environment. Either builder creates the venv on the interpreter the Host
runs on, so a build never downloads a Python. It beats a progress file
beside the lock while its staging directory and uv cache keep changing and
cancels its own build, and so its uv, after a stall window with no change;
every other process polls the lock and waits for as long as the builder moves.
A builder that dies releases the lock through the operating system and a
waiter takes over, and a build that fails or stalls is reported once, as
`TaskEnvironmentUnavailable`, to the waiters queued behind it. That fault is
classified `SANDBOX_FAILED`, so the system-recovery restart replaces the
attempt.
After a build publishes or a Host first reuses a sealed runtime, an
Instance-owned root keeps the current identity and
the most recently used others up to `runtime.residency.task_environment_cache_keep`,
skipping an entry whose build lock or reader lease is held. Removal renames the
unused entry off its stable path and deletes it there while that lease is held
exclusively, so a path a reader still imports is never replaced by a different
tree. The uv cache and workspace wheel store share a build-input lease held
through installation. When their combined size exceeds
`runtime.residency.task_environment_uv_cache_max_bytes` (128 MiB by default),
the Host tries the lease exclusively, detaches both rebuildable trees and
removes the detached paths. A root shared through
`PERDURA_TASK_ENVIRONMENT_CACHE_DIR` is never evicted.
`SealedRuntime` proves an entry -- metadata refusals and a real import probe of
the bootstrap -- at most once per identity per process, and again only if its
seed manifest or site-packages directory changed on disk; the seed identity
itself is computed once per process. The sandbox profile declares the proven
entry, and nothing else in the cache, as a read-only runtime path, which
Seatbelt, bwrap and `sandbox_profile_allows` each enforce. Protected directories
exposed inside writable mounts are created by the Host before launch and bound
read-only with a required bwrap bind; files and ordinary read roots retain
optional binds.

On residency start the Host reuses a Context venv only when its Python minor
version, interpreter and Host-owned environment birth receipt still agree. The
receipt binds the actual Context and a Host-generated UUID to the device and
inode of the created environment directory. A missing, replaced, symlinked or
incompatible environment is replaced with an empty one through `uv venv`; its
new birth is a different permission object. Reclaim removes the birth receipt.
Packages the Agent installed survive reuse of that same birth. The Host does
not rebuild the environment per execution.

Python residency captures the shared and working-directory `.env` layers under
one current lineage admission hold. Host-held descriptors prove the actual
constructor directories; they do not attest a Task namespace. The Host checks
both exact files and their aliases as one READ bundle before reading either,
including current NONE and structural private-storage exclusions. Missing files
are frozen absence observations. Changed sources refuse capture. Startup has no
Step interaction source, so missing authority refuses without creating a card.
The immutable captured text feeds both Python launch and VFS environment
composition. Parsing preserves shared-then-working-directory precedence and
uses only the selected Host snapshot and earlier admitted layers for expansion;
it never reopens a path or reads the live Host environment.

An Agent install uses `me.packages.install(spec)`, with `remove(spec)` and
`list()` sharing the Context venv's interpreter selection. The Host selects
`find_venv_python`; callers do not supply an interpreter path. Preparation freezes
the package specification, explicit indexes and held local source targets without
running an installer, downloading packages or reading local package bytes. List
requires READ and install and remove READ_WRITE on the calling Context's own
environment, which the Context owns at both levels: none of them asks, and an
explicit NONE on it still refuses. Index and remote sources still need their
Network permission.
The prepared source lease transfers to the `PackageHandle`. Execution rechecks
current object permissions, including explicit NONE, and holds the same manager's
environment lease for the frozen birth. Only after authorization does it snapshot
local source bytes. Each command runs once through the managed process boundary
and reports through that Handle. It runs with `UV_CACHE_DIR` set to the
Context's own uv cache, `.uv-cache` inside the Context venv, and
`UV_LINK_MODE=hardlink`. Linux refuses a hard link between two bind mounts
even of one filesystem, and bwrap binds the venv as a mount of its own; inside
the venv the cache shares that mount. So on every platform an install
hard-links from the cache and a native library keeps the inode macOS already
assessed, with no writable root beyond the venv the install targets. The cache
leaves with the venv. The runtime package cache holds only the staged copy of
a local source. An install that names a distribution the sealed runtime holds
returns a `warning`: the runtime's module stays loaded. A not-yet-imported
package is importable after `get()` in the same Step. An installer that exits
non-zero or cannot fetch fails the Operation: `get()` raises `OperationFailed`
with the exit status and a bounded tail of its stderr, and a successful command
returns its output without an exit code. Shell argv containing
`uv pip install` or `uv pip uninstall` is refused and names `me.packages`.
Script content is not inspected. The Host does not refresh the tree per Step
or replay installation receipts.
Every uv command that builds the sealed runtime runs on the Host and uses
`SharedTaskEnvironmentCache.uv_cache`, which is `uv` beside the entries. It
never uses the uv cache the Host environment names or a Context's uv cache:
uv installs a cached wheel without re-hashing it, so only a cache no Task can
write keeps a Task from changing what the runtime holds.
`TaskEnvironmentRegistry` hands every consumer of a runtime root the one
`TaskEnvironmentManager`, and so the one lock, so provision of a root runs one
after another.
Process-boundary support mounts are limited to that environment and the selected
interpreter's system support roots; Host `sys.path`, checkout roots, and worktree
paths are never appended. A persistent Task Shell is a separate boundary: its
file roots come from the compiled filesystem ranges plus whatever Host
filesystem the execution policy exposes read-only, it receives no Task Python
runtime or runtime-artifact root, and its environment comes from the same single builder Python
runtimes use rather than a fixed minimal set. Consequently Python bootstrap support cannot become a
Shell File capability.

File refusals cross the sandbox boundary as compiled native-view ranges in
`SandboxProfile.file_refusals`. Each range names a lexically canonical absolute
path and an exact-object or directory extent. Backends consume this geometry;
they do not resolve permission levels or infer a filesystem source from the
path spelling. A directory refusal can exclude a properly contained range only
when the compiler identifies a distinct source bound there. A scoped grant does
not exempt a path from a refusal, and a separate refusal inside an excluded
range still applies.

Positive ranges use `SandboxProfile.file_grants` and retain the same extent and
distinct-source exclusions. An exact grant on a directory does not grant its
children. `CompiledRunSandboxProfile` carries these ranges, source placement and
the derived ownership requirements together; current permission decisions still
come from `CurrentFilePolicy`. Source placement records whether provisioning
selected an existing Host folder or constructed a Context directory. Workspace
role alone cannot turn a Host folder into a Task-owned source.

The child exports its initial filesystem view before loading Task code. The
Host binds that export to the owned process birth and verifies held source
descriptors before acknowledging startup. A live view belongs to that exact
Instance, Context and Run and is withdrawn with its owning process. Placement
metadata alone grants no read or mutation authority. Verified aliases participate
in explicit refusals through the same permission resolver; they do not provide
positive authority for the resolved target.

The Python confinement boundary checks both the requested spelling and its
resolved path against these ranges before granting runtime or temporary-directory
access. Seatbelt renders exact and directory ranges with their contained
exclusions and protects writable ancestors from rename, so moving a parent
cannot expose the refused object under a new path. The Linux renderer refuses
a construction it cannot enforce: a range
with source exclusions needing verified mount restoration, a symbolic-link
target without a resolved native binding, or an absent target without a safe
masking construction. Such a refusal reports unavailable isolation; it does not
grant the parent directory or silently discard the denied range.

A confined Task reads ordinary files under the Host home, including ordinary
CLI configuration. The protected paths are `~/.ssh`, `~/.aws`, `~/.gnupg`, system
keychains and Instance `_instance` storage; their source exclusions and scoped
storage boundaries remain in force under a broad read root. On a Linux Host
running as root, whose Task holds the Host's uid whether ordinary or elevated,
the system credential files that exist are also masked read-only in every Task
view: `/etc/shadow`, `/etc/gshadow`, their `-` backups, `/etc/sudoers`,
`/etc/sudoers.d` and the SSH host private keys `/etc/ssh/ssh_host_*_key`.
A symbolic link cannot convert protected Host bytes into an owned Task source. Runtime,
interpreter and CLI installation roots retain their explicit bindings; these
bindings do not replace the ordinary-home read policy.

On Linux the Host home is the read-only lower of the Context's existing
copy-on-write home. Its private upper and work directory retain the same Context
ownership and lifetime. Every Python and Shell process joins that owned view:
ordinary Host files are visible, while writes create or replace only upper
entries and leave the real Host home unchanged. Another Context has a different
upper. Mounting this lower does not bypass private storage, protected source
masks or scoped roots: the native compiler still masks them after mounting the
home, including names created later beneath a masked root. It cannot use the
old empty-home assumption to omit those masks. Before namespace construction,
the owned upper receives fixed lexical mask entries through no-follow directory
descriptors. A Host symlink retarget or a later Host directory cannot replace
those destinations. The renderer also retains the canonical source mask.
These trusted masking entries do not count as Agent-created upper data: typed
protected reads still select their Host source and wait on the existing card.

A private upper file and a miss inside an owned upper directory stay native.
Neither an absent upper entry nor a private `/tmp` miss authorizes an arbitrary
Host fallback. Typed reads and metadata retain their verified requested,
resolved and source-owner checks; native programs see only the compiled view.
Full access continues to release filesystem isolation and uses the real home.
The Host cache directories remain scoped Task roots; a macOS Task's
`XDG_CACHE_HOME` is `cache` in its `TMPDIR`, and a Linux Task's is `/tmp`.
A parent listing can show a protected root name; it does not authorize reading
that root's contents. Native protected-root masks and typed source permissions
keep protected entries and bytes unavailable until authorized.

The Seatbelt renderer states the machine's system software as one read-only
set, the counterpart of bwrap's base mounts of `/usr`, `/lib*`, `/bin`,
`/sbin`, `/opt`, and `/etc`: `/System`, `/usr`, `/bin`, `/sbin`, `/Library`,
`/Applications`, `/opt`, `/private/etc`, `/private/var/select`, and the zone
database and developer-directory link under `/private/var/db`. After every
grant it refuses `/System/Volumes` (except the operating-system cryptexes),
`/Library/Keychains`, `/Library/Application Support/com.apple.TCC`, and the
profile's excluded roots, so not even a `/` grant reaches them. A macOS Task's
`TMPDIR` is the kernel-resolved path of `/tmp/perdura-<uid>`, which the Host creates for its user, because
the developer tools treat `/tmp` as unset and fall back to a per-user
directory no Task may write. The shared temporary-directory authority creates
that per-user directory with mode 0700 and refuses symbolic links, wrong owners
and unsafe modes. Runtime Unix socket allocation uses its canonical short path,
independent of TMPDIR and Instance length; ordinary temporary data keeps its
existing root. Host CLI protocol connectors use the injected Host CLI process port;
they do not resolve an executable through live `os.environ` or launch a second
process lifecycle outside the broker.
MCP stdio explicitly requires a non-root Host principal through that port.
Ordinary Shell execution permits a stable root Host principal; all launches
retain the startup identity consistency check.

The sandbox communicates with the Host through ZMQ request/reply IPC. A
per-live-Task unguessable capability authenticates both the command routing
identity and the event envelope before the Hub resolves a Task handler; a
public Task ID cannot address another peer. Releasing the peer invalidates its
capability. The semantic Task identity remains separate from that transport
credential.

Blob transfers carry Task-owned namespaces. The Host checks ownership before
attaching, tracking, consuming or deleting a transferred blob. Strict macOS
shared-memory grants admit only that Task's POSIX name prefix. Linux uses
Task-private file-backed mmap storage and exposes only that directory as the
child's `/dev/shm`. These protocol and strict-platform controls do not claim
native same-UID memory isolation when OS isolation is absent.

ZMQ is stateless and cannot decide recovery, retry, Task lifecycle or
persistence.
Every `exec` produces one `exec_result`, including a message that fails
Step-runtime preparation: that fault is `exit=failure` rather than a missing
result the Host would wait out.

An exited subprocess is a terminal lifecycle state rather than a peer that has
stopped answering. The exit watcher transitions the process lifecycle to
`FAILED` once, idempotently under repeated observation, and every host-issued
command funnels through one send path that refuses a non-`CONNECTED` lifecycle
before writing to the socket, raising immediately with the subprocess return
code instead of awaiting a timeout it cannot meet. Because the precondition sits
on the shared path, every call site inherits it and none repeats it: a Step
dispatch and a control command against a dead sandbox fail the same way and in
the same time, and neither outcome depends on how large its own timeout is. The
two halves cover the whole interval — a request issued before the exit is failed
by the exit observation, one issued after it is refused by the precondition — so
no waiter races a reply against a death signal. Whether an exit was expected is
decided only by whether the Host requested it through `kill_process`; the exit
signal number is not evidence. The exit observation itself does not trust the
OS's own reap notification unboundedly: `broker_server.BrokerServer` re-arms a
bounded poll against it and falls back to an independent process-identity
check (`perdura.infra.process.process_liveness`) if that notification never
arrives, so a failure in the underlying child-watcher primitive under heavy
concurrent process-spawn load still resolves within a bounded window rather
than leaving the exit unobserved indefinitely.

A sandbox subprocess never outlives what owns it. It leads its own session, so
its descendants share its process group, and every path that ends its owners
ends that group: the broker kills each child's group when it stops for any
reason, one failed request about one child never stops the broker, the Host
kills every tracked child's group when it observes the broker lost and then
stops to be started again by `perdura start`, and the
bootstrap arms parent death before anything else -- through the kernel on Linux
and a kqueue exit watch on macOS -- so the death of the Host and the broker
together still ends it.

On macOS a launch usually binds a spare instead of starting a process. A spare
is a sandbox interpreter started from the sealed runtime with the Host-wide
sandbox environment and no Task data: it imports what the bootstrap imports
and waits on its private spawn endpoint, ending if its parent ends. A Host
keeps at most `security.sandbox_spare_processes` of them (default 1, 0
disables), starts one in the background after each launch, and ends them all
at stop before it takes the stop's release evidence, so a clean stop records
no spare as a shutdown debt. A `sandbox-exec -p` launch binds a live spare of exactly its command
and Host-wide environment: the binding closes every descriptor beyond the
standard streams, enters the Task's working directory and environment,
re-reads the time zone and temporary directory, and applies the Task's
Seatbelt profile to itself with `sandbox_init` before it exports its view or
runs any Task code. The Host accepts the view only after the kernel reports
the process sandboxed. A launch whose environment holds a Task's dotenv
variables, or that joins a Task namespace, starts its own process. bwrap builds
its namespaces before the interpreter starts, so no Linux launch binds a spare,
and a spare is never kept for a Context between its Runs.

A subprocess that has not exited but has stopped answering is the third state,
and the transport rather than elapsed time distinguishes it. ZMTP heartbeats on
both ends of the command channel are serviced by libzmq's I/O thread, so they
keep answering while the sandbox's reader loop is blocked dispatching a command
inline, and `ZMQ_ROUTER_MANDATORY` makes a send to a peer libzmq has dropped
fail with the routing identity, which is the Task. A control command unanswered
for `sandbox_silence_timeout` therefore reads the subprocess's liveness and its
peer's addressability rather than concluding from the clock: an exited
subprocess is reported by its return code, an unreachable one is killed and
named, and a running, addressable one is waited on until the caller's own
operation budget expires. A command taking long is never itself the reason a
subprocess is killed. Peer loss is attributed to one Task and never fails the
channel every sandbox shares.

Closing a sandbox is one operation with one entry, `SandboxProcess.aclose`, and
it terminates. It runs shielded, so signalling and reaping the subprocess still
happen when the owner is being cancelled, and it therefore carries its own
deadline: a shielded region admits no caller's timeout, and the PythonRuntimeActor
teardown that invokes it is shielded as well. Within that deadline the close
kills and reaps the child, releases the process home and the egress endpoint,
and only then drains the work it has already cancelled. Hub unregistration and
pending-waiter settlement happen whether or not the drain finishes. `CLOSED`
requires confirmed child exit and dependency release; unconfirmed or failed
release retains ownership and leaves a `FAILED` lifecycle. A completed release
whose drain spends the close budget remains closed and reports failed cleanup.
Releasing the egress endpoint ends the
connections it still holds instead of waiting for them, because the sandbox that
owned them is already gone. Closing a sandbox that is already closing waits for
that close rather than starting a second one.

Process-home leases and namespace destruction each retain one shared release
result across cancelled waiters. The registry retains a closing or failed
namespace until descriptor and scratch release completes, and a replacement
using the same upper layer joins that result first. Failed scratch removal
remains unreleased and prevents startup recovery from clearing its debt.
The destruction worker owns a thread-safe result indexed by canonical scratch
paths across Host lifetimes and event loops in one process. Startup reclaim
and a new registry join that actual worker result before deleting or reusing
the paths; ending the old loop cannot cancel the result or repeat descriptor
release.

Operation state is atomically materialized with Message history. A repeated
matching `OperationId` reuses its settled outcome. An operation left executing
across restart becomes `OUTCOME_UNKNOWN` before its interrupted Step is failed,
for both values of effect settlement. The off value omits that uncertainty
from the Agent's handle projection, unknown-outcome guide, and Step
interruption sentence. It does not rewrite a started operation as not
started. Historical Python and external operations are never executed
implicitly.

The live Agent, model client, strategy, and sandbox process are volatile
PythonRuntimeActor-owned resources. Restart creates a fresh attempt at a
committed Step boundary. This is one of two ways such a residency is replaced:
restart discards the attempt itself and is the bounded recovery for a
residency that failed *during* a Step (`max_system_recovery_restarts`,
`ErrorCategory.SANDBOX_FAILED`); the *same* attempt's idle residency can also
be unloaded and rebuilt between two Steps without incrementing the attempt --
see [Runtime model](runtime-model.md)'s `TaskRuntimeResidency` family, which
never touches an executing Step. A generation value graph is an optional restore input;
Handle bindings are reconciled on the host by declared lifecycle kind before
the sandbox installs them: against kernel state for a durable control object,
against the owning driver's host-resident runtime object for a resource, and
not restored at all for a derived logical view. The bounded observation is
an independent recovery surface.

What a Step changed is the difference between the observation it was shown and
the one it published, and `observation_deltas` is the one authority for that
difference. A Variable carries a `value_fingerprint` of its whole value beside
its bounded excerpt, so a change past the excerpt is listed and a rebinding to
an equal value is not. The Step's `namespace_change_counts` are written at
commit, from the same comparison, as the number of rows the Step lists per
class: added, changed and removed alike. The fingerprint is a record for this
comparison and is not rendered into the prompt.

An unexpected sandbox exit at the live Step boundary (`start`, `prepare_step`,
or `execute`) is an Agent-correctable `step.failed` with category
`SANDBOX_FAILED` and a stable location/summary that carries no returncode,
pending-future list, or stderr.
The same attempt continues; the dead process is closed and the idle residency
is replaced so the next Step does not talk to a dead peer. Repeated deaths
with one signature from the same attempt are repeated observations, so
they end the execution at the no-progress limit as `run.failed`, after which Task supervision may still
emit the bounded `run.restart` continuation until
`runtime.step_execution.max_system_recovery_restarts` is exhausted. A compute
deadline kill stays the typed `SandboxExecDeadlineExceeded` path
(`RESOURCE_EXHAUSTED`). A compute-ceiling crash and any executor exception
that still escapes the live Step boundary remain uncaught `step.errored`.
A sandbox exit caused by host shutdown is cleanup, not a request to restart the
whole backend; the Job owner boundary remains responsible for isolating any
unexpected owner exception.

Within one Step, Agent code has no concurrency primitive of its own. A Step
does not wait: importing `asyncio` in Agent code, and `sleep` on the sandbox
`time` module, raise one `NotAvailableInAStep` refusal that names the member
and says to end the Step with `await suspend(timeout=N)` and retry in the next.
Other blocking waits are not intercepted; the compute deadline bounds them.
A long call returns a Handle at once; a Handle read whose result is not ready
raises its `HandleNotReady`.

At its compute deadline a block's code is stopped inside the sandbox process,
not with it. The sandbox arms a real-time interval timer for the block's
deadline when the code starts and releases its timer when the code ends. A
nested timer scope restores the previous handler and interval timer, accounting
for time elapsed inside the nested scope. The Step deadline handler runs on the
main thread, which runs the code, and raises
`StepDeadlineExceeded`, a `BaseException`, where the nearest frame that is not
library code is the Agent's. Where that frame is the runtime's the stop is
pending, and the runtime delivers it at the line marker before the next
statement of the block body and by failing every call to the Host that is in
flight. The Step then fails as for any uncaught exception: its namespace is
published and the next Step runs in the same process. Code that catches the
stop has it raised again at every tick. The Host kills the process only when
no result has arrived `compute_stop_grace_seconds` after the deadline, which
is what a single call that does not return and code that keeps catching the
stop come to; that Step's process is replaced and the previous Step's
namespace restored.

The Host closes sessions the Context no longer references. Each host-resident
driver lists its held sessions through `RunResourceAuthority.held_by`, and
the Handle bindings of the Context namespace last dumped for publication or
restored name the sessions it references. A held session no binding of its own type and identity names
is closed: at each publication, at restore, and when a process is killed or
dies. Restoring a Handle observes the Context's existing held object through
`HeldObjectAuthority`; it does not reclaim that object for the new execution.
The sandbox releases nothing itself. A browser page is not listed,
because a session adopts pages no Handle named. An operation is never closed
this way: one whose Handle has no name runs on and delivers its
`handle.ready`, whatever became of the Step that started it. Every other member of the sandbox `time` module
and of `datetime` is the standard library's own, so a Step reads the real clock
and measures real elapsed time; nothing about a Step is re-executed, so no clock
value is recorded or replayed. Agent Python already runs inside the
persistent Perdura event loop: the native `execute_python(code=...)` body uses
top-level `await`, and Agent code does not call `asyncio.run()`,
`run_until_complete()`, manage event loops, or create unmanaged tasks. The sandbox keeps visible Tool and WorkItem attribution in
coroutine-local dynamic context; sibling coroutines do not share a mutable
stack or scalar, and that context is never persisted, restored, or replayed.

Each sandbox residency owns one shared-memory allocation domain under the
Instance's `_instance/shared-blob-owners` directory. Both peers record a
segment's name there before creating its backing memory; IPC notifications add
transfer metadata after allocation. Confirmed unlink or an already absent
segment removes its marker. A failed release retains ownership for cleanup.
Residency cleanup reclaims unannounced allocations once its child has exited;
Host startup reclaims prior allocation domains before serving and refuses to
serve if a release remains unresolved. Only the residency's own journal
directory receives internal sandbox write access. A successful terminal close
retires the domain after its child and Host producers stop; ordinary blob
cleanup leaves the store reusable. One process-local domain owner counts native
producers across cancellation and Host replacement. Startup refuses an active
domain and preserves its markers until that producer ends, so an earlier
worker cannot create a segment after recovery removed its ownership.

`await verify(label, fn, case)` calls `fn(*case["args"])` and compares the
result with `case["expected"]`. One call compares one case. The comparison
authority is `perdura.abi.execution.verification`, and the call is one
registered `@builtin_tool(module="")` primitive with `call_kind=LOCAL`
(`perdura.plugins.builtin.primitives.verify_tools`): it performs no syscall,
and every call records a Tool call in the Step's audit trail, passing or
failing. A failure raises `verify.CheckFailed`; the difference
stays on the report. A pass prints nothing, so a passing check never wakes a
parked Task; it instead hands the audit a bounded `VerifyPassReceipt`, which
the Host renders at Step exit into one `step.check_receipt` line delivered to
that Task's next Step. World calls stay outside `fn`. A WorkItem completion cites shown
mailbox items, not a complete-time Python runner; `verify`'s
report is not itself the verdict, and the check receipt is a receipt rather
than an observation, so citing one does not ground a WorkItem create.
Waiting or pausing ends the execution while retaining its Step report and
check receipts for the Context's continuation. A fresh execution's next Step
reads that evidence through the existing mailbox and conversation lineage.

The experimental native Runtime exposes the model's `code` submission and
can run registered timer code in a Context-owned Python process.
Legacy Step execution starts long-running isolated programs through
`shell.spawn(...)` (Python via `input=`). Such a process does not
see the Task environment; a program that needs packages runs with `uv run` in
a uv project or environment the Agent keeps in `me.workspace`. That Handle records
the same Operation request/start/terminal facts used by other asynchronous
Resources. Ordinary Task suspension does not stop it.
A Shell session runs its invocations one at a time in submission order. An
external command runs as a process group of its own, so an invocation's
timeout, which counts from when the command starts running, kills only that
group and completes only that Handle as timed out: the session, its shell state
and the invocations queued behind it carry on. A shell builtin runs in the
session itself and has no group to kill. Closing the session kills the running
invocation with it.
The Host keeps the queue and hands bash one invocation at a time, as one group
command, so bash's stdin holds nothing while a command runs. That leaves it
free for the one request the Host sends a running command: an empty line. A
reader the invocation starts beside its command takes that line and signals
the session's bash. On macOS the handler identifies the active job and waits
for the Host to terminate its observed process tree, including descendants
that moved to another group or session. The Host checks that the named job is
a child of the owned shell. Termination gives the processes a bounded SIGTERM
grace, then sends SIGKILL to survivors and waits for their exit. Bash also
cleans up the job group before reporting the end. On Linux bash sends SIGTERM
to the job group and escalates to SIGKILL after the grace. The reader is killed
and reaped before the invocation's end is reported. Control lines that arrive
after the command ended are read by bash as empty commands, and the Host
finishes writing those lines before sending the next invocation. A deadline and
`ShellInvocationHandle.cancel()` are that same request. Cancelling an
invocation that has not started removes it from the queue; cancelling a
builtin is refused, since only closing the session ends it; in neither case
is the session closed. bash's stdout and stderr are two pipes. Each
invocation's lines are framed on both by lines carrying a token of its own,
written to descriptors that keep the session's original pipes whatever a
sourced script redirects, and are recorded with the time the Host read them;
a result keeps `stdout` and `stderr` as two strings and, beside them, the order
their lines arrived in, which `history()` replays. Lines of different streams
that the Host reads in one pass are ordered by that read. While a command runs
as a process group of its own, only that group holds the session's stderr: the
session's bash hands the command its descriptor 2 and keeps `/dev/null` there
itself until the invocation's end is reported, and has job control on only to
fork the command and its reader, so what bash says for itself, a forked child's
lost `setpgid` race included, is no invocation's output. No line is cut: a
line of any length is part of the result. `shell.sudo` and `shell.external`
read their process's two pipes the same way, so `observe()` and `history()`
answer for a sessionless invocation while it runs.

On macOS, process inspection stays scoped to the same Seatbelt sandbox.
The setuid system `/bin/ps` is refused at launch. Shell failure reporting
identifies a Bash execution refusal from the exit status and diagnostic and
directs callers to the invocation Handle for observation and cancellation.

This lifecycle is not the ordinary information-shaping path. The current
Step's Python body parses, normalizes, deduplicates, filters, bounds, and
validates its own mailbox and Tool observations, retaining semantic results in
its public namespace or externalizing large material behind an Agent-visible
file, ref, or Handle. A Task selects `shell.spawn(...)` only
when an isolated program must execute independently of the current Step or
remain live across owner suspension. A spawned program never becomes a second
Task namespace or a preprocessing requirement for current-Step input.

## Python write grounding

For Agent-authored Python writes, `StepRuntimePreparation` carries a derived
set of canonical path/raw-byte-digest pairs. The Host/Kernel derives every known
version from this Context's committed successful Python read, `show()` and
captured-write Operations across executions; restored residency receives the
same projection. A successful captured read seeds it immediately in the current
Step, and resolved writes add their resulting versions. Returning to an earlier
known version is therefore allowed. Text captured for display and diffs does
not define byte identity.
Historical identities retain the canonical path recorded at observation time;
repointing an alias cannot transfer its observation to another target.

The installed Python interception surface compares the bounded current bytes
against any known version before calling `open`, `os.open`, `io.FileIO`,
`truncate`, `rename`, or `replace`. Unknown bytes raise at the Agent-code line
and leave the target untouched; genuine new-file creation remains allowed.
Deletion (`unlink`, `remove`, `rmdir`, `rmtree`) intercepts for confinement and
capture without comparing a grant. The existing write-capture threshold bounds
this check; non-UTF-8 bytes within it retain identity without fabricated text.
Read capture retains its current extent and does not prove complete consumption
or atomic snapshot I/O between capture and the eventual read.

This is a bounded Python-interpreter guarantee. It does not mediate subprocess
or native extension writes. Descriptor-based writes (`os.pwrite`, `os.writev`,
`os.sendfile`, `os.copy_file_range`, `mmap.mmap`) require a writable descriptor;
a patched path-based open grounds that acquisition and registers its capture.
Settlement records that capture without applying a second grounding classifier.
Operations remain the durable authority; there is no separate version ledger.

Grounding and write/read capture install on every resolved process boundary
and every `SandboxMode`; only path confinement, the one concern an OS
filesystem namespace already replaces, stays conditional on the boundary
(`install_patches`, `perdura.infra.runtime.sandbox.patches`). A Task running
under bwrap or Seatbelt is therefore refused on the same terms as one running
on the managed-process degraded lane, and a successful write produces a
`CapturedFileWrite` outside that degraded lane as well.

## A workspace write requires no WorkItem

A Python write into the workspace is checked against content grounding alone
(above); no WorkItem, active or otherwise, is a precondition of it, and the Step
runtime preparation carries no commitment fact for the interception points to
ask. A WorkItem is an optional commitment the Agent chooses to track.

`work.create` takes `refs` as a required keyword argument. Omitting it is a
signature error before any Operation exists. The list the caller passes,
including an empty one, is committed as cited. A create is not refused because
a ref is the Requester's instruction, a check receipt, or absent.
`decide_create_work_item` stays pure and does not read a referenced Message.
`WorkItemOrigin.RUNTIME` names the runtime's own creates -- the greeting
WorkItem at Job open.

## Goal return and valueless completion

The Context owns the optional Python type or TypeAdapter return contract.
A typed finishing Step ends with a top-level `return` as its last statement.
A name may be returned directly, including one bound or changed in the same
Step, unless this Step took its value directly from an awaited call: a binding
whose value, after stripping subscripts and attribute accesses, is an `await`
or an already unseen name (`x = await f()`, `y = x['a']`, `a, b = await f()`,
an `async for` target). Such a name is unseen and its return is not taken with
reason `unseen_value`; the Agent returns it in a later Step. A synchronous
call (`n = len(items)`), a container, f-string, comprehension or arithmetic
composing values, a `with` target, a call adding to a receiver and an
augmented assignment leave the name seen. Where flow is ambiguous any unseen
binding in the body makes the name unseen, and a later seen rebinding does not
clear it. Composed pure expressions retain their existing held-name rule.
Calls, awaits, lambdas, comprehensions, yields and assignment expressions in
that return expression are producing expressions and do not complete the goal.
Returns inside functions and classes belong to those helpers.

Canonical-code analysis records each reached return's verdict once. A rejected
return does not roll back effects that preceded it: the Step fails at that line
with structured `ReturnNotTaken` evidence and the goal remains pending. The
sandbox's recorded verdict, rather than a second parse by the Host, supplies
failure location and cause. Where available its value is shown as a canonical
observation through the ordinary show syscall. A value that passes shape rules
is validated against the Context's contract before the current goal outcome
commits. Repeated reads through `child.result()` observe that same outcome.

A bare `return` or `return None` as the body's last top-level statement may
follow any other statements. Without a return shape it commits the goal as
completed with no value, and a non-None value is refused with its own
sentence. Under a return contract a `return None` is refused, and the Agent
reads that the Context returns a JSON value. Each not-taken condition has its
own developer summary, which names the condition and never a construct or a
value. Suspension, pause and cancellation do not complete a
pending goal. New actionable messages and operator goal revisions reopen settled goals to
pending through one transition. Each completion remains immutable history.
A reopened typed goal retains its creation return shape and completes by the
same typed-return rules. Ended executions remain ended.

Every return still waits for local output to be observed. Text written to the
Step stdout/stderr accumulator or a `file.show`/`observation.show` issued by
that block makes return not taken, so the next Step can read it. A reply is a
Channel effect and is not unread stdout/show. Syntax warnings written before
`begin_block` do not hold return. Unread incoming messages are reservations and
never hold return; ending releases every unread reservation to the dispatcher.
Open WorkItems must be completed or cancelled before goal completion; the
contract itself does not require a completed WorkItem.

A typed return must contain the usable finished value. If some requested parts
are done, return those parts and describe missing parts as the declared shape
allows. A schema-valid placeholder naming only what is missing is not a usable
return. `raise RunFailed('reason')` records goal failure, for when the creator
would have nothing usable, when it leaves the Step uncaught from any position;
one the Step's own code catches fails nothing. Tool/helper returns and internal Maintenance/Compression result
carriers keep their own semantics.

## Network egress ownership

Every outbound connection this Host opens has one transport owner. The
question that assigns a path is whether an Agent constructs the destination.
`TaskEgressAuthority` owns Agent-named destinations reached by Web, Browser,
Shell's process gateway and supported Python transports through the Unix bridge.
A command App also uses Shell egress under the using Context's current
authority. A destination fixed in its script is Agent-selected.
It derives a `NetworkEndpointPermissionObject` from the actual namespace,
scheme, normalized host and concrete port and requires its declared level through
the common resolver before routing or connecting. With network enabled this is
inside the sandbox; with network disabled it is a network leaving subject to the
approval policy and the exact task or Always-allow grants. Legacy endpoint object
rules do not decide that leaving. HTTP heads carry the declared observation or action level; arbitrary TCP or UDP
transport requires `READ_WRITE`. The endpoint decision does not interpret
encrypted application traffic.

`HostConfiguredEgress` owns destinations closed by operator configuration: mail
profiles, IM gateways and model inference. It carries only
its configured endpoint, validates that endpoint when configuration is parsed,
and frames streams with `NetworkStreamPolicy`. Opening this fixed transport does
not perform a second Agent-named endpoint decision. The provider still prepares
its canonical service and opaque-binding identities and checks their live source.
Account and counterpart use separately requires its exact domain authorization;
configuration alone is not that object grant.

Web search uses a fixed configured service rather than letting the query select
a transport endpoint. Its service and credential-binding read requirements pass
through the same resolver without introducing an additional sandbox approval or
restoring retired service rules. `web.request`, `web.download`, Browser destinations,
Shell and Python destinations remain Agent-named egress with endpoint object
requirements. A search result URL grants no authority to request that URL.

A native Web transfer is admitted once at its call boundary: the Host resolves
the endpoint's permission there and grants an `AdmittedEgress` for exactly that
requirement under the permission revision it read, through the same grant entry
point family as a filesystem route. The transfer's transport and the transfer's
filesystem effects carry the capability and do not resolve the endpoint again
while the revision holds. A redirect to another endpoint, or a revision that
moved, is a named new boundary and resolves in full, so a revocation or a switch
to network off still stops the next hop. A download's read wrapper adds no
admission of its own; its hop is admitted once by the transport.

A long-lived Host-managed resource's own background activity is not an
execution's. A Browser page keeps requesting while the Agent is between Steps,
and a process a Shell session spawned keeps its connections after the Step that
started it ends. That activity is authorized by the resource still being open
and by its owning Context's current permissions, read live: revocation denies
it and it never asks a person. No Step, Run phase, attempt, pause,
cancellation, goal outcome or goal epoch gates it, so a paused Context's page
keeps its network. The resource ends by its lifecycle: the Agent closes it, it
is released as unreferenced at publication, its Context is released, or it
crashes. An Agent action on the resource keeps its own per-Step checks and may
ask. The Browser proxy uses the Context's authority outside an action and the
call's own during one; the Shell session's route answers with the Context's
authority once its call is not live, for as long as any invocation of the
session still runs. A Shell session shares one network namespace across its
commands, so that gate is the session's running invocations, not one command's.

The browser admits HTTP(S) navigation and external requests. Direct non-HTTP
navigation is refused before dispatch; scheme-targeted request routes abort
local-file requests. Same-page data/blob subresources and inline srcdoc subframes
rooted in an admitted HTTP(S) main page remain available; srcdoc inherits its
parent's origin. Other in-memory
documents that produce no request event are closed on their navigation event,
after commitment, so this does not promise to prevent their momentary execution.
WebSocket sessions are refused and Chromium disables non-proxied WebRTC UDP.
Ordinary HTTP(S) requests retain their existing proxy route without a new
Python interception hop. Playwright's existing Plugin UI route already uses
its Node driver's browser interception; scheme filtering adds no new HTTP hop.

`web.search` is an asynchronous Handle operation: the submitting Step calls
`web.search_start`, receives a `WebSearchHandle` and ends, while the search runs
under the Host driver against its own `timeout` deadline (the default is
declared by `plugins/builtin/web/driver.py`, covering the one selected route
including same-provider retries)
and commits its result
under the durable operation name `web.search`.

`web.request` is an asynchronous Handle operation: the submitting Step calls
`web.request_start`, receives a `WebRequestHandle` and ends, while HTTP runs
under the Host driver against the Agent's `timeout` (whose default is
declared by `plugins/builtin/web/http_request.py`)
and commits a snapshot dict under the durable operation name `web.request`.
It takes the data arguments `requests` takes. `timeout` is a number, the one
deadline of the request, or a `(connect, read)` pair whose sum is that
deadline; `web.download` and `web.search` name their deadline `timeout` too.
The request is sent once and never retried, and any HTTP status is a snapshot.
The snapshot carries what a `requests.Response` holds as data, and the body
always arrives with it: text or JSON up to `INLINE_BODY_BYTES`
(`perdura.plugins.builtin.web.http_request`) is in the value, and a binary or
larger body is streamed to the Task's download directory and named by
`content_path`. With `markdown=True` and an HTML body of at most
`MARKDOWN_INPUT_BYTES`, the Host extracts the page's main content once, in a
worker thread, into `markdown` and `title`; both stay `None` otherwise, and the
raw body is delivered as above and never cut. The Mailbox row of a response
states its status, sizes and names and never its body; a long `markdown` is a
digest there.

A plugin receives its owner and never imports one.
`HostConfiguredEgressFactory` is the ABI seam and `HostConfiguredEgressPort` is
what it yields; the composition root binds the single runtime implementation and
delivers the factory on `PluginRuntimeContext`, beside `secrets` and
`shell_runtime`, when acquiring the runtime implementation.
A trusted Plugin can allocate a client for an endpoint. The resulting client
enforces that endpoint. Command Apps receive no Host egress factory. The prepared provider effect authorizes its canonical objects
before using that owner; Agent-named endpoint requirements remain the
responsibility of `TaskEgressAuthority`. A provider cannot turn its fixed Host
transport into an arbitrary destination.

The Shell process gateway and the Browser-owned loopback proxy share one HTTP
proxy/CONNECT parser and one backpressured duplex pump. Their composition remains
different: the process gateway owns namespace redirect, DNS and nftables state,
while the Browser proxy is a volatile child of one Browser resource. Neither
mechanism owns endpoint policy; each supplies its parsed destination to the
`NetworkEgressPort` selected by its composition root.

Each owner keeps the environment it belongs to, and neither reads the other's.
The Host network environment matches the machine, so `HostConfiguredEgress`
honours the Host process proxy and trust configuration and an operator behind a
proxy or a TLS-inspecting gateway keeps working. `TaskEgressAuthority` does
not read live Host environment variables at request time and validates against
the Task's own declared trust anchors, or against the packaged public bundle
where a Task declares none. An Instance's restart-required
`SecurityConfig.task_egress_proxy` defaults to `auto`, which resolves one
HTTP, SOCKS5 or SOCKS5h proxy, with optional `user:password@`, from the
immutable Host startup snapshot's standard `HTTPS_PROXY`, `HTTP_PROXY`, or
`ALL_PROXY` values, first one set wins. `NO_PROXY` entries name destinations
reached directly under the same authorization. An explicit `direct` value
disables that route, while a fixed endpoint selects one without consulting the
proxy variables. SOCKS5 resolves a name on the Host and hands the proxy an
address; SOCKS5h hands it the name. The resolved Host-side route carries authorized external HTTP and
TCP streams through HTTP proxying while permission remains the final Task
destination. The resolved process boundary's `isolation_released` selects the
connection plan shared by HTTP, TCP and the Host browser projection: released
isolation sends the original hostname in CONNECT and lets the proxy resolve it,
without local target DNS. This mode makes no local guarantee about the final IP
the proxy resolves. Constrained boundaries resolve and authorize the address
class locally and CONNECT only to the pinned addresses. HTTP Host, TLS SNI and
certificate verification retain the original hostname in either mode. A proxy
failure never falls back to a direct connection. The endpoint is not copied into a Task
environment: conventional proxy names remain runtime-owned session-gateway
values. Credentials never reach a record or log.
Task-local routes, controlled Host routes, and UDP keep their existing owners.
An operator-configured connection keeps whatever certificate authority its own
configuration names.

The canonical endpoint object is its network namespace, host and port. It
names no scheme or protocol, so one grant for an endpoint covers every
protocol a Task, package preparation or the gateway uses to reach it. Within the Task namespace, `localhost`, `ip6-localhost`,
`ip6-loopback` and loopback IP literals name the Task's own network environment.
`network_endpoint_requirement` maps those spellings to the one Task-local host
identity for every Task endpoint, including package indexes and remote package
sources. The underlying `NetworkDestinationRequirement` retains the normalized
literal for transport routing; a Host-configured `127.0.0.1` destination still
means the Host's service, not the Task's environment.

Link-local addresses are `unaddressable_from_a_task` and fail structurally before
an object request can be offered. For locally pinned connections the same restriction applies to DNS answers,
so an approved public name cannot become a route to an instance metadata
service or to the Task's own environment through an outside spelling.

A mediated Task-local destination passes current network admission before
routing, with ownership identifying the actual Task environment. Legacy endpoint
rules are not a second sandbox authority. `TaskNetworkEnvironment` determines where an allowed destination
goes and `TaskLoopbackEgress` serves it from inside that environment. This is
separate from one Shell command directly reaching another service in their own
network namespace, without a Host-mediated connection.

Where the boundary isolates the Task network, that inside is the namespace, so
the environment has to publish a route the Host can reach it by. The gateway
process already runs in the namespace, and it serves a second Unix endpoint from
its own `TaskLoopbackEgress`, which also answers whether a Task socket listens
for a destination; the Host connects to it with `UnixEgressClient`, the same
bridge client the gateway uses in the outbound direction against the same
`UnixEgressServer`. Both directions are therefore one client against one
server, differing only in which side listens and which owner that server carries
— outbound it is `TaskEgressAuthority`, inbound `TaskLoopbackEgress`. Web and
Host-side tools such as Web consequently write `http://localhost:PORT`
and `LoopbackRouting` asks the published route whether the Task listens on the
port: the Task's service when it does, the Host's loopback when it does not.
The question is asked before a request is sent, so a request body is never
consumed by an attempt that is then repeated. While no session holds a
published route there is no Task namespace and so nothing of the Task's own can
listen, and the call reaches the Host's loopback directly. The session that
published a route withdraws it when it closes. A Shell command's own `localhost`
goes through the gateway's own `LoopbackRouting`, whose Host side is the
dedicated admitted endpoint described above. The Browser opens its endpoints in
the Host namespace and does not use this route.

The opposite direction uses one volatile `TaskSessionNetworkRoutes` bundle. Its
composition-root `TaskSessionNetworkRouteResolver` resolves the complete route
set for `(job_id, activation)`. Reserved internal injections bind Host
`127.0.0.1|PORT` to the Task-facing `host.perdura.internal|PORT`, remain outside
Agent-named endpoint object identity, and fail closed without a requestable permission.
Controlled routes instead name an ordinary external Task destination: the
shared `TaskEgressAuthority` must authorize that canonical endpoint object before
`TaskSessionEgressRouter` transforms the connection target to the configured
Host-loopback source. The Host source never enters grant identity. Shell and
Python sessions consume the same bundle and router; routes are live-session
state and disappear when the session closes.

Linux Shell sessions realize that router behind the transparent TCP/UDP
gateway. Seatbelt cannot provide the same transparent packet boundary, so a
macOS Shell exposes the same router only as a session-owned HTTP/HTTPS proxy to
proxy-aware commands such as Homebrew. Seatbelt continues to deny unmediated
network access, and the runtime does not advertise `ALL_PROXY`: raw TCP and UDP
remain unavailable on that realization rather than silently acquiring a second
approval path. An approved endpoint updates the authority held by the existing
session router before its next operation; it does not rebuild the session,
gateway, route bundle, or permission identity.

Authorization is deny-by-default over the exact host and port, and
no HTTP method changes the question. `TaskEgressAuthority` owns destination
validation and authorization, connect and idle timeouts, and one maximum
transport block size; there is no cumulative byte ceiling on any request,
response, or stream. Connect and idle limits remain transport-progress
guardrails, not a second total operation budget; when an operation deadline is
available, their effective limit is capped by its remaining time.
The internal HTTP request head carries optional typed caller caps for connect,
read, write and pool phases. The stream owner applies the narrower of each
caller cap and its administrator bound. Waiting for response headers after
connection uses the read limit; an HTTP client adapter does not wrap the whole
exchange opening in another connect deadline.
It follows no redirect of its own: a 3xx is returned to the consumer, which
re-enters authorization for the redirected endpoint. A refusal carries the one
exact authority that would have admitted the connection, or carries none where
no permission can express it.

A name is connected in the class it was admitted in. Resolution happens after
admission and inside the authority, which then connects on the addresses that
one resolution produced, so no transport below it resolves the name a second
time and the address connected to is the address that was authorized. An
endpoint answering with several addresses is attempted in turn within that set,
and an HTTP exchange still carries the name in `Host` and as the TLS server
name, so a certificate is verified against the name rather than against the
address the connection happens to use. A name that answers in a different
address class is refused with no requestable permission: an answer in the
link-local class is the metadata-service escape, and an answer in the loopback
class would carry an outside name into the Task's own network environment, which
a Task addresses by naming it and never through a name that points into it.
Development names that resolve to loopback are therefore refused rather than
silently arriving there.

Whether a Task's network environment is separate from the Host's is a platform
fact the resolved boundary reports rather than an assumption.
`ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK` carries it, and
`ResolvedProcessBoundary.isolates_the_task_network` is its one reading: it says
the Task's loopback is a namespace of its own, so a server the Task starts is
not reachable from outside it, and it is what the operator and Agent notices
report. It does not decide where a loopback connection goes: that is the
listener choice above, on every platform. It is strictly stronger than
`NETWORK_ISOLATION`, which states only that no external route exists, and a
platform can prove that one without proving this one. Linux claims it only after
the gateway probe passes — one probe answers two questions, because the
redirect carrying every connect to a Task-owned gateway is
`TRANSPARENT_NETWORK_GATEWAY` while the Host's own loopback banner reaching the
Task only through the Host authority's admission (the probe holds none, so it
stays unreachable) is this guarantee. Startup records which answer this
Host gave, with the realization stated in words rather than as a flag, and its
absence is stated as the reachability it leaves in place.

macOS never proves it. Seatbelt can allow or deny a socket operation but can
neither translate an address nor create a second loopback, so a process admitted
into the Task network environment there — a Shell command or a compute
subprocess, never the Python bootstrap — receives four rules over the loopback
it shares with the Host:

```
(allow network-bind     (local  ip "localhost:*"))
(allow network-inbound  (local  ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(allow file-read* (literal "/private/etc/hosts"))
```

`localhost` is a distinct address class in the profile language and is not
covered by the `*:*` wildcard, so admitting it opens nothing external, and
external names stay unresolvable because no resolver service is looked up. The
hosts file is what `getaddrinfo("localhost")` reads; without it the name fails
while a literal loopback address still works, which would make the meaning of
`localhost` depend on how a command spelled it. The language has no subtraction
— a `deny` after an `allow` collapses the whole allow — so these rules admit
every loopback service on the machine, this runtime's own HTTP planes included.
The Task and the Host share one loopback there, and a Task reaches everything on
it. That is accepted exposure rather than isolation, and it is exactly why the
boundary does not report `ISOLATED_TASK_NETWORK`. Because there is no second
process inside that environment, the Task's own environment is served from the
Host process itself and needs no published route. Withholding these rules from
the Python bootstrap is what keeps Task Python without a raw socket of its own:
it reaches the network only through the typed boundary, over the Unix bridge the
profile admits separately as an outbound Unix socket. A Shell command whose
socket the kernel refuses is explained to the Agent by naming the address class
the resolved boundary does admit, which is that boundary's answer and not a
platform written into the message.

Sandbox startup imports only the contracts needed by the execution process.
Process termination vocabulary lives in `perdura.abi.execution.agent_signal`,
independently of the Host execution context. Annotation-only Host dependencies
in execution and Plugin Protocols, namespace return diagnostics and Context
layout are imported only for type checking; runtime model validation keeps
its concrete imports.

## Composition and implementation entrypoints

- [`perdura.infra.runtime.execution.live_step_execution`](../../packages/perdura/src/perdura/infra/runtime/execution/live_step_execution.py)
  owns one live Step attempt and generation restore, composing sandbox startup,
  runtime and namespace preparation, decision, parsing, execution and settlement.
- [`perdura.infra.runtime.execution.recorded_syscall_dispatcher`](../../packages/perdura/src/perdura/infra/runtime/execution/recorded_syscall_dispatcher.py)
  brackets external effects with committed Messages.
- [`perdura.infra.runtime.sandbox.process`](../../packages/perdura/src/perdura/infra/runtime/sandbox/process.py)
  owns the Sandbox subprocess. Named startup stages share its one boot deadline
  and preserve acquisition, handshake and cleanup order.
- [`perdura.infra.runtime.sandbox.patches`](../../packages/perdura/src/perdura/infra/runtime/sandbox/patches.py)
  builds the file-operation interceptors and installs them in one ordered scope.
- [`perdura.infra.runtime.sandbox.zmq_hub`](../../packages/perdura/src/perdura/infra/runtime/sandbox/zmq_hub.py)
  owns stateless Host/Sandbox IPC.
- [`perdura.infra.runtime.sandbox.network_egress`](../../packages/perdura/src/perdura/infra/runtime/sandbox/network_egress.py)
  owns the egress owners, the Task network environment, and the transport they
  share.
- [`perdura.infra.runtime.sandbox.network_egress_transport`](../../packages/perdura/src/perdura/infra/runtime/sandbox/network_egress_transport.py)
  owns the one Unix bridge client and server both directions use.
- [`perdura.infra.runtime.sandbox.network_gateway`](../../packages/perdura/src/perdura/infra/runtime/sandbox/network_gateway.py)
  owns the Host side of a session's gateway and publishes its route back in.
- [`perdura.infra.runtime.sandbox.network_gateway_server`](../../packages/perdura/src/perdura/infra/runtime/sandbox/network_gateway_server.py)
  is the gateway process that runs inside the namespace and serves both
  endpoints.
- [`perdura.abi.execution.process_boundary`](../../packages/perdura-abi/src/perdura/abi/execution/process_boundary.py)
  declares the guarantees a boundary may prove and the single reading of each.
- [`perdura.abi.plugin.host_egress`](../../packages/perdura-abi/src/perdura/abi/plugin/host_egress.py)
  declares the seam a plugin reaches an operator-configured endpoint through.

## Dependencies and downstream consumers

Execution consumes Task activation, provider completion, Tool/Handle contracts,
the VFS dispatcher, MessageLog-backed syscall recording, and confined runtime
resources. Task state, mailbox projection, diagnostics, and recovery consume the
committed results.

## Decisions, specifications, and active plans

[Tool execution](tool-kernel-execution-model.md) owns dispatch and capability
checks. [Current state and recovery](current-state-and-recovery.md) owns recovery
consequences. Active Sandbox plans cannot override this current protocol before
delivery.

A Python write is grounded before it mutates, by the bounded mutation check
described above. No isolated completion check or probe runner exists: a WorkItem
completion cites shown mailbox items.

## Validation entrypoints

- `packages/perdura/tests/integration/runtime/test_tool_shell_lifecycle.py`
- `packages/perdura/tests/unit/host/sandbox/test_cross_platform_isolation_contract.py`
- `packages/perdura/tests/unit/infra/runtime/sandbox/test_network_egress_authority.py`
- `packages/perdura/tests/integration/runtime/test_task_network_gateway.py`
- `packages/perdura/tests/integration/runtime/test_task_network_environment_seatbelt.py`
- `packages/perdura/tests/unit/infra/runtime/sandbox/test_task_network_environment.py`
- `packages/perdura/tests/unit/host/sandbox/test_process_boundary_resolution.py`
- `packages/perdura/tests/unit/host/sandbox/test_active_work_item_write_gate.py`

## Operations

Sandbox startup, execution, cancellation, stderr capture, and shutdown remain
inside the Task attempt's resource scope. A missing terminal effect result
becomes `OUTCOME_UNKNOWN` state and blocks automatic re-execution; operator
reconciliation uses committed evidence rather than retrying the effect.
Effect settlement chooses whether the Agent is shown that uncertainty. It
does not choose a second durable outcome.
