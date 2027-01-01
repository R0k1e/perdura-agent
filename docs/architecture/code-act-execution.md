# Code-act execution

## Responsibility boundary

This document is the detailed authority for the CodeRun protocol, the
Agent's resident process, Host/Sandbox channel responsibility, and external-effect
idempotency. It does not own syscall operation catalogs, storage generations,
or provider-specific transport.

## Public contracts and authoritative state

The Host always dispatches Inferences and CodeRuns, including Maintenance.
Earlier Step and Run records remain readable as retained execution evidence.

A CodeRun is one Python program submitted to the Agent's resident process,
from submission to settlement. Its `origin` is `inference`, `subscription` or
`maintenance`; the protocol is the same for every origin.

1. The model submits code through the `code` tool. The owning `ContextActor`
   records the CodeRun before returning its receipt. The receipt names the
   CodeRun's `r_` id and any top-level names it shares with running CodeRuns.
2. The resident process compiles the code with top-level `await` against the
   Agent's one shared namespace and runs it as an asyncio task on its event
   loop, concurrently with other CodeRuns. A contextvar holds the CodeRun id;
   child tasks, syscalls and output are attributed to it.
3. Every external operation crosses the typed syscall boundary. The ContextActor
   first commits `syscall.requested`, records execution start, executes once,
   and settles the operation with one typed outcome. The Operation row holds the
   request and the outcome; the facts and the Inbox entry of an end name it. A
   tool call submits its Operation at once and returns a Handle; `await` on the
   Handle returns the result or raises the business exception. An operation's own timeout raises
   `TimeoutError` in the awaiting code; an unknown outcome raises
   `OperationOutcomeUnknown`. Context-owned object requirements authorize the
   prepared effects dispatched to Host-owned executors.
4. A CodeRun settles when every task in its scope has ended. A submitted call
   that then still waits for a person's approval belongs to the Context: it does
   not hold the CodeRun, and stays open with its card. The settlement is one row,
   named by one `code_run.settled` fact, with state `succeeded`, `failed`,
   `cancelled`, `interrupted` or `needs_decision`, the value summary, the stdout
   and stderr tails, the traceback on failure, and the Operations it committed with their
   terminal states, unknown outcomes included. The Host samples the injected
   runtime clock once for that fact; a parent-write retry reuses the same
   Command and never resamples. The model reads the settlement's rendering.
   When a task raises, the sandbox checks its registered completion callbacks
   before asyncio clears them. A waiter other than the Runtime suppresses the
   live reminder. If nobody waits and the CodeRun still runs, a
   `code_run.still_running` reminder gives the count, first traceback and
   distinct lines for the failures in that turn while the other coroutines
   continue, subject to `notify`. The first batch is told immediately. Failures
   during the next 30 seconds share a reminder at the end of that interval.
   Each such reminder doubles the next interval. An empty interval resets
   the wait, so the next failure is told immediately. A later read can
   still take the exception. At settlement the first task failure still unread
   fails an otherwise successful CodeRun with its traceback. Cancellation of
   a task alone adds no failure.
5. The resident process commits the namespace at every settlement and before
   reclaim, and the Context commits the head reference. An unreferenced
   directory is an orphan and never a recovery input. A namespace a commit
   cannot hold whole never fails the CodeRun: a buffer over the sandbox
   file-size limit or a value that cannot be pickled omits only the names that
   reach it, and any other value-related failure leaves the commit unavailable
   with a typed reason.

Returned values cross the boundary as Python values admitted to the Context's
content-addressed value store; canonical state retains their references. At
the same live-value finish boundary the sandbox records a validated public
JSON projection, so the Host never deserializes a Python value graph just to
display or serialize it.

### The `code` tool

The `code` tool behaves like a shell tool: it waits for the CodeRun to settle
and returns the settlement as the tool result, and the model continues in the
same inference. Its parameters are `title` (one sentence naming what the code
does), `notify` (`"always"`, `"on_failure"` or `"never"`), `wait` (the wait
window, 30 seconds by default; 0 returns at submission), `cancel` (CodeRun
ids to cancel first; `code` may then be omitted) and `progress_reminder`. A
cancel that names a CodeRun no longer running is reported in the tool result
and the code still runs. Past the wait window, or earlier once a message from
someone else arrives, the tool returns "still running" (naming that message)
and the code continues in the background; it is never interrupted or
re-run. A
settlement returned inline counts as claimed and does not wake the model
again; a background CodeRun's settlement wakes it according to `notify`. The
model cancels CodeRuns by listing their `r_` ids in a call's `cancel`
parameter; each is cancelled before that call's code runs, and an id that
names no unsettled CodeRun of this Agent rejects the call without running its
code. The CodeRun id is for the model side only: Agent Python cannot address a
CodeRun.

### Values

Code compiles as a module, like a `.py` file or a notebook cell: top-level
`return` does not exist. When the last statement is an expression its value is
the CodeRun's value, written into the settlement and rendered to the model;
a large value is stored by reference. Without one the value is `None`. A
`return` inside a function is ordinary Python. The value is shown to the model
only; no Python caller receives it, and it settles no work. Work results are
delivered with `item.complete(...)`, and messages are sent by code.

### Timeouts, reminders and cancellation

| Case | Behaviour |
| --- | --- |
| One external operation exceeds its timeout | A standard `TimeoutError` is raised in the awaiting code and can be caught. The timeout comes from the tool's `timeout=`, `asyncio.timeout`, or the Agent's `operation_timeout` setting. An unknown result raises `OperationOutcomeUnknown`. Uncaught, the CodeRun fails with its traceback |
| A CodeRun runs long | There is no absolute deadline. A CodeRun with no progress for an interval (no Operation settled, no output, no await completed) sends the model a long-running reminder with its recent activity. The interval starts at 10 minutes and doubles |
| A person or Agent cancels a CodeRun | `CancelledError` is raised in its tasks, so cleanup can run. Code not yet sent to the process is never sent, and code being sent is cancelled once the process has it. Only past the grace period is it treated as a resource breach |
| A resource breach (memory, or an event loop blocked past cancellation) | The whole process is killed. Every running CodeRun of the Agent settles `interrupted` with the reason, and the namespace returns to the latest commit |

An Operation that already executes does not belong to the code that started it.
A download keeps running when that code fails, is cancelled or stops waiting,
and while the idle process is reclaimed; the Host that runs it records its
outcome, and later code can await it. Only a Host restart ends it. A wait
inside a Host call, for a WorkItem or for an approval, ends as soon as its code
is cancelled, so the process stays. The end of a wait for an approval does not
end the call: however its code ended, the call and its card stay open across
Host restarts, a later approval carries it out once, and the model reads its
outcome as an Inbox input. A call whose result only that code could use is the
exception, and it says so where it is prepared (`PreparedEffect.needs_its_code`):
an open file and the entry a deletion or rename holds, a shell session, an MCP
connection, a browser and its page. It ends in the commit that ends its code,
its card is withdrawn, and the settlement tells the model that nothing was done
and why. While a person decides, `state` of the submitted
call answers at once with `waits_for_approval`, and `cancel` takes the call
back: its card can no longer be answered, and nothing starts. Both work from
the code that made the call, from later code and after a Host restart. A
person's cancel of the Agent's work ends every
call of its code that has not started, also one the code asks for before its
process hears of the cancel, and no later Pause or Resume revives one. Code
taken after the cancel is not touched: each claim keeps the control revision
it was taken under.

Every call of code is answered. A new call refused before anything of it was
written, or whose earlier file writes or reads could not be recorded, reads
that it did not start.

A CodeRun that settles after its Context's instructions changed is cancelled,
and its settlement names that change as the cause, whether its next call was
refused or the Host cancelled it first.
Code that a person or the model cancelled settles the same way when it ends
with an error: the refusal of a call can reach it before the cancellation
does, and its cleanup can raise. Code that succeeded first stays `succeeded`.

A CodeRun runs under the security flags of the Inference that submitted
it. A subscription records the flags of the request that registered it,
and its code runs under them; it needs that request no longer. A message from a person, or from the parent Agent, starts a
request under its own flags. Every other input continues work, so its Inference
keeps the flags of the request that started that work, until the goal changes:

| Input | Flags of |
| --- | --- |
| A CodeRun result, a decision, a long-running reminder or a full inference | The Inference that submitted the code |
| The end of a call that outlived its code | The Inference whose code made the call |
| A subscription event (a timer, a file or a webhook) or a missed timer | The flags the subscription recorded; an older one names the Inference or Run that registered it |
| A delegation result | The Inference whose code delegated |
| A message from an Agent below in the same Workspace | The Inference whose work it answers, else its own request; never wider than the work that sent it |
| A message from an Agent in another Workspace | The Inference whose work it answers, else its own request |
| A delivery report of a message | The Inference whose work posted it |
| A file shown, a result delivered or another fact that names a call | The Inference that made the call |
| An idle or cancelled WorkItem | The latest Inference that worked on it, else the request for it |
| The answer to a card | The Inference that posted the card |
| A recovery or a retry | The Inference it goes on from |
| The health of a connection or of the file watch, and an older record that names no source | The narrowest of the Instance's, the latest Inference's and those of unfinished work |

Each Inference records its flags in its admission, and each message between
Agents records those of the work that sent it. Retained history may name a Run
instead; an ended Run's configuration is read only when its record is older
than Runs recording their flags. The payload of an input states which request
its work goes on from (`InputFact` in `kernel/inbox/request_source.py`), and
the input's row keeps it: a fact that states none cannot be recorded as one.

A child Agent that narrowed work creates, writes to or delegates to works under
the narrowed flags for that work. A delegation to another Workspace uses that
Workspace's own settings.

Code never waits for code of a request with other flags, so a person's question
is answered while background code runs. One process runs all of an Agent's code:

- Beside running code with narrower flags, new code starts under the narrower
  ones. A refusal or a card names that CodeRun. Code submitted after it has
  ended is not limited by it.
- Beside running code with wider flags, new code starts under its own. The Host
  applies them to each call, and the process applies them to Python's file
  functions. That second check is guidance, not a boundary: code inside a
  Python process can always find a way round a check in that process. The
  boundary is the process's OS sandbox, which stays the wider one until no code
  runs in it. A thread or subprocess
  the code starts, and native code that opens files itself, meet only that
  sandbox.

Running code is never cancelled or widened for either case. A CodeRun with
other sandbox flags gets a process of its own once nothing runs.

A change of the Context or the Instance while code runs stops the code only when
it takes back something its process holds in itself and no later check can take
back: a narrower sandbox mode, changed file roots, the network switched off, or a
revoked grant of a file or an endpoint. It does not matter who made the change.
Every call to the Host is checked under the permissions of that moment, so a
changed time zone, model, Plugin, secret, account grant or approval policy stops
nothing. The code goes on with the Tools its process started with, and a call to
one that is gone fails and says so. The next code gets a process with the new
Tools and time zone, unless other code still runs in the old one.

A killed coroutine cannot report where it stopped, so the Runtime records it.
A monitor thread in the process periodically records the line each CodeRun's
coroutine is suspended at and what it awaits (a suspended coroutine's stack is
static and safe to read). Before a kill the Host triggers `faulthandler` to
write the stack of the code holding the event loop. Committed and unknown
Operations come from the ledger, not the process. Each interrupted settlement
therefore states the last line, the awaited operation, the completed and
unknown Operations and the time of the latest namespace commit. A Host
restart is handled the same way.

The same monitor watches the event loop itself: the loop marks each turn, and
when synchronous code holds it longer than `CODE_LOOP_BLOCKED_SECONDS` the
monitor reads the loop thread's frames and records the CodeRun and line that
hold it. The Host then commits one progress reminder for that blocking episode
with `blocked_loop_seconds` set, which wakes the model while the code still
runs and names the line, `asyncio.to_thread` and `cancel`.

The `code` tool's `progress_reminder`, a tool's `timeout=` or
`asyncio.timeout(...)`, and the Agent's `progress_reminder` and
`operation_timeout` settings change these values. The Runtime sets lower bounds
only. No timeout applies to waiting itself: `await handle` waits until the
Operation ends, and an `asyncio.timeout` around it ends only the wait.

### NeedsDecision

`raise NeedsDecision(reason, evidence=...)` settles the CodeRun as
`needs_decision`, commits the namespace and wakes one inference, once per
settlement. It wakes only the Agent whose code raised it. In a subscription
action it hands the triggering message and the reason to the model.

The Host treats execution-subprocess output as untrusted data. Namespace
handover frames a validated JSON metadata document beside opaque Python graph
bytes and buffers; the Host checks their sizes and checksums without
reconstructing objects. It reads Handle bindings and observations from that
metadata to release unreferenced resources and publish generations. Only the
receiving execution subprocess decodes the graph during restore. The channel
carries no label that could choose a decoder: an attachment is bytes to the Host.

WorkItem inputs and results, ordinary returned values and subscription action
inputs follow the same boundary through persistence and later invocations.
The Host stores and forwards verified opaque graphs; the receiving subprocess
materializes and validates them. Returned Handle identities and public result
projections cross as validated structured data.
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
including a name beginning with `_`, is not plumbing. A CodeRun that leaves a
runtime name newly shadowed says so in its settlement, one line per name.

Agent-authored Python assertions are instrumented before execution. Reaching an
assertion sets a per-CodeRun flag without evaluating its condition or message;
the original Python assertion still runs. The flag crosses the existing
sandbox result into the settlement, whose guide asks the Agent to inspect
content against the task's semantic requirements. One CodeRun receives one
reminder even when it executes many assertions. Older records without the
flag decode as false and add no reminder; recovery does not infer assertion execution from historical code.
This is execution evidence, not evidence of semantic correctness. Assertions in
subprocesses, imported modules or dynamically compiled strings are outside this
instrumentation boundary. A settled CodeRun receives no extra wake.

The namespace belongs to the Context, not to a CodeRun. Each Agent has one
resident process whose global namespace every CodeRun reads and writes
directly. A commit is published into the Context's namespace directory,
because its commit makes it the head; when the head moves, the generation it
replaced waits in the Context's Instance cache entry and anything older is
removed. When no retained generation validates, or the sandbox refuses the one
that does, the process starts with an empty namespace. Either way, and
whenever the restore fell back to an older generation, dropped or degraded a
Handle, lost a value graph or found the Context environment replaced, the
first inference after the restore reads it with typed values in the variable
observation. An ordinary exception that leaves the process resident commits
its namespace and carries none of that notice.
A namespace holds every Agent top-level binding, including names beginning
with `_`. Function locals are not bindings. Kernel plumbing `_` names remain
kernel-first and unpublished.

Two concurrent CodeRuns share the namespace without isolation: a top-level
write is visible to the other at once and mutable objects are shared by
reference. Switching happens only at `await`, so code between two awaits is
never interleaved. The execution protocol teaches keeping intermediate values
in functions and assigning only kept results at top level, writing to a local
and assigning once when a shared variable changes across an `await`, and
moving CPU-bound or blocking calls to `await asyncio.to_thread(...)`.

The work lifecycle does not depend on the namespace. An open WorkItem is
Context state. Code holds it in a variable or retrieves it with
`me.get("w_...")`, and can start, update, complete or cancel it through that
Handle.

The sandbox mode and the approval policy are the one authority.
`read-only` and `workspace-write` read any file except the
protected paths and write the roots that mode names, including the current
context's package cache and `/tmp`. `full-access` has no filesystem boundary.
`on-request` asks for a leaving and waits. `never` refuses and states the
boundary, why, and what is still possible. Stored object rules do not decide
a leaving, and a rule on a file, a network address, a Plugin change or a
command is refused.
An account and a counterpart remain authorization objects: a grant of that
exact object authorizes it, a revocation refuses it, and a sandbox mode,
always-allow entry, or all-objects grant does not.

A leaving is the only thing the approval policy decides.
`resolve_context_permissions` allows every other non-messaging requirement that
no stored none rule refuses. An MCP server is
allowed by default; a stored none rule for its exact object refuses it, and a
remote server's own reconnects, streams and answers to server messages re-check
that object against the owning Context's current lineage before each request,
without prompting, so a revocation ends the connection. Under `on-request` a leaving is missing,
the Dashboard and any connected IM channel show one card, and the work waits.
Under `never` that leaving posts one card that does not wait, then is denied.
The refusal names the boundary, why, and what is still possible. An Always-allow
entry that covers the leaving permits it under both policies. Allow once
admits the pending call after its card is answered; the awaiting code
continues in the same call without retrying it. The waiting call occupies no
inference, and other CodeRuns and inferences proceed. Allow once covers that
one Operation. For a file watch that Operation is its registration: the card
names the watch, and the watch records the Allow once with itself, so it
covers that watch's observations, across Host restarts, until it is
cancelled, and no other read. A download or a workspace folder that waits for its card is still
carried out when the answer arrives after its code ended or the Host restarted.
A workspace grant is durable state of the requesting
Context, recorded through its normal records and read from its snapshot. It
covers the Context's later calls, CodeRuns and subscription firings across
Host restarts and ends when the Context closes. A child Agent starts with its
parent's workspace grants as they stand at its creation, at every level;
grants made later on a child stay on that child. No process-global grant
table supplies this authority.
Deny is not stored as a sandbox grant. A missing account or counterpart uses
that same card and continuation. An explicit none stays in force until the
operator changes the rule the card names. A workspace grant made after a
child's creation stays on the Context that received it; a continuing object
grant inherits through lineage.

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

On approval the Host performs the I/O in the same call. The frozen OS profile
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
gateway ends when the standard input it inherits closes, which is when its Host
ends, also when the Host and its process broker are both killed. The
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
runtime is never handed to a process, whose prepared-runtime lookup refuses it with
`SealedRuntimeDamaged`; the next Context that acquires the runtime discards the
damaged entry under the build lock and rebuilds it at the same path. A removal
below a package directory that leaves `site-packages` unchanged is not noticed
until the next Host starts.
A child that cannot find its bootstrap on that path exits with a dedicated
status, and the start fails as `TaskEnvironmentUnavailable` before any CodeRun.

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
A Host that stops cancels its build at the stop request, or its wait for one,
and records no failure: a waiter in another Host builds, and so does its own
next start.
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

Before its installer starts, an install or a removal writes the same record of
the environment that eviction writes, and removes it when the installer has
ended by itself. A record beside a venv at residency start belongs to a command
that was stopped: by a killed Host, a cancel or its deadline. The venv is then
replaced and reinstalled from it. A reinstall that was itself cut off is done
again from the same record.
A distribution that came from a local file which is gone cannot come back; the
others still do. What uv could not install again stays listed in the new birth
receipt: a later record includes it, and the next residency start installs it
into the venv there is. The first code on an environment that was built anew,
or that still lacks packages, is told that packages and files code put there may
be missing. A receipt, record or venv that is there and cannot be read replaces
nothing: the code does not start, its Agent reads why, and the next start tries
again.

Python residency captures the shared and working-directory `.env` layers under
one current lineage admission hold. Host-held descriptors prove the actual
constructor directories; they do not attest a Task namespace. The Host checks
both exact files and their aliases as one READ bundle before reading either,
including current NONE and structural private-storage exclusions. Missing files
are frozen absence observations. Changed sources refuse capture. Startup has no
interaction source, so missing authority refuses without creating a card.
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
Each command is the Handle work of its own call: one Operation, whose start and
one end the runtime records. `cancel()` on the `PackageHandle` stops the
installer. A Host lost while it runs leaves the outcome unknown and runs nothing
again. The prepared source lease lasts until that work ends. Execution rechecks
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
package is importable once its Handle is awaited, in the same CodeRun. An installer that exits
non-zero or cannot fetch fails the Operation: `await` raises `OperationFailed`
with the exit status and a bounded tail of its stderr, and a successful command
returns its output without an exit code. Shell argv containing
`uv pip install` or `uv pip uninstall` is refused and names `me.packages`.
Script content is not inspected. The Host does not refresh the tree per CodeRun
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
Instance, Context and process and is withdrawn with its owning process. Placement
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
keychains, Instance `_instance` storage and the credential files listed in
[Files and workspaces](files-and-workspaces.md); their source exclusions and scoped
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
protected reads and writes still select their Host source and wait on the
existing card.

The credential files are hidden in a layer of their own between the Host home
and the upper: an empty file for each one the Host has, an overlay whiteout for
each one it lacks. The Task's upper therefore holds no trace of them, and a name
the Task creates and removes there uncovers nothing. A Task that could change
that layer would uncover Host files, so the layer lies directly in the
Context's runtime root, is a hard exclusion of the profile, and is itself a
mount point in the sandbox that no process can rename. Home construction refuses
a profile that does not exclude it. It is built with each view and removed when
the view is released.

The kernel stacks two filesystems at most. A Host home that is itself on an
overlay, as in a container, leaves no room for the extra layer. There the upper
holds an empty file for each credential file, a mask covers it, and a command
meets a file that cannot be opened also where the Host has none.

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

The sandbox communicates with the Host over one connected Unix socketpair that
its process inherits at spawn. The pair has no address, so no other process can
connect to it, and holding the endpoint is the only credential. It first
carries the bootstrap view and its acknowledgement; the same connection then
carries length-prefixed JSON messages both ways, each followed by the raw bytes
of its attachments. The sandbox keeps its end out of every program it starts.
The Host queues a command for the sandbox, and a sender waits only while about
a mebibyte is still unread there; the sandbox sends from a thread of its own.
Neither side's work holds the other's event loop.

A namespace, CodeRun arguments, a returned value and an Operation's Python
result cross as such attachments. The message lists their sizes, and the Host
ends a sandbox whose sizes do not name exactly the bytes it sent. Code in the
sandbox can write to this endpoint itself, so the Host also bounds what it
keeps: the text of a message has a fixed ceiling, only a CodeRun result and a
namespace dump attach bytes, each attachment is at most the sandbox's file-size
limit and a dump at most half of the machine's memory. A message above that
ends that sandbox alone, and its CodeRuns fail with the reason. Host and
sandbox share no memory: the macOS boundary grants no POSIX segment beyond the
system libraries' own, and a Linux sandbox has a private `/dev/shm`. A dump
attaches views of the live values and lets no code of that event loop run until
they have left.

The channel is stateless and cannot decide recovery, retry, Task lifecycle or
persistence.
Every `exec` produces one `exec_result`, including a message that fails
runtime preparation: that fault is `exit=failure` rather than a missing
result the Host would wait out.

A start that fails is logged by the Host at error level with its reason, the
child's exit status and the end of its stderr; the `sandbox.boot` span carries
the same for a Host that exports spans.

An exited subprocess is a terminal lifecycle state rather than a peer that has
stopped answering. The exit watcher transitions the process lifecycle to
`FAILED` once, idempotently under repeated observation, and every host-issued
command funnels through one send path that refuses a non-`CONNECTED` lifecycle
before writing to the socket, raising immediately with the subprocess return
code instead of awaiting a timeout it cannot meet. Because the precondition sits
on the shared path, every call site inherits it and none repeats it: a CodeRun
submission and a control command against a dead sandbox fail the same way and in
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

Another process of the Host, such as a command of an Agent on macOS or an
installer, has no such watch. When the Host and the broker are both killed it
goes on until the Instance is opened again. The Host therefore names every
process in the Instance (`process_home_debt.json`) before the broker lets it
run, and refuses to run one it cannot name. The next Host ends the recorded
sessions, also where the first process has ended and others of it have not,
before it starts a process of its own. A clean stop removes the record.

The record can be old and its numbers given out again, so the next Host ends
only what it can prove to be of this Instance. The recorded process is known by
its start. Where it is gone, or a clock step leaves its start undecided, one of
its session must hold `process-mark` open, an empty file of the Instance that
every process inherits from the broker. Anything else is left alone, kept in the
record and named in the log; so is a process that runs as root, which the Host
may not signal. A command under `nohup` stays in its session and ends with it. A
process that made a session of its own (`setsid`) does not, as at a clean stop.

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
and a spare is never kept for a Context between its CodeRun residencies.

A subprocess that has not exited but has stopped answering is the third state,
and the kernel rather than elapsed time distinguishes it. The kernel closes a
dead process's end of the channel at once, so an end of stream without an exit
means the sandbox can no longer be reached, and the Host kills and names it. A
control command unanswered for `sandbox_silence_timeout` reads the subprocess's
state rather than concluding from the clock: an exited subprocess is reported
by its return code, one the system holds stopped is killed and named, and a
running one is waited on until the caller's own operation budget expires. A
command taking long is never itself the reason a subprocess is killed. Every
sandbox has its own channel, so the loss of one never touches another.

Closing a sandbox is one operation with one entry, `SandboxProcess.aclose`, and
it terminates. It runs shielded, so signalling and reaping the subprocess still
happen when the owner is being cancelled, and it therefore carries its own
deadline: a shielded region admits no caller's timeout, and the code host's
teardown that invokes it is shielded as well. Within that deadline the close
kills and reaps the child, releases the process home and the egress endpoint,
and only then drains the work it has already cancelled. Closing the channel and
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
across restart becomes `OUTCOME_UNKNOWN` before its interrupted CodeRun
settles, for both values of effect settlement. The off value omits that
uncertainty from the Agent's Handle state, unknown-outcome guide, and the
interruption sentence. It does not rewrite a started operation as not
started. Historical Python and external operations are never executed
implicitly.

The resident process is volatile and replaceable; the Context's committed
state is not. A process is replaced when it dies, is killed for a resource
breach, is reclaimed while idle, or has its own OS isolation scope tightened.
A generation value graph is an optional restore input; Handle bindings are
reconciled on the host by declared lifecycle kind before the sandbox installs
them: against kernel state for a durable control object, against the owning
driver's host-resident runtime object for a resource, and not restored at all
for a derived logical view. The bounded variable observation is an
independent recovery surface.

The variable observation gives each top-level name its type, a short value,
the CodeRun that last wrote it (id and title), the write time, whether a
running CodeRun is writing it now, and its source and version when it has
one. A function gives its signature, docstring and defining CodeRun. A
Variable carries a `value_fingerprint` of its whole value beside its bounded
excerpt, so a change past the excerpt is detected and a rebinding to an equal
value is not; the fingerprint is not rendered into the prompt. The observation
is produced at every settlement and is part of the namespace snapshot.

An unexpected process exit settles every running CodeRun as `interrupted`
with a summary of how the process ended, including its signal or exit status,
and no pending-future list or stderr. When the process died on its own, the
error of the CodeRun also states a stable location; a Host stop, a cancellation
and a stop at a declared limit record none. The next CodeRun runs in a fresh process
restored from the latest commit; it waits only until the interrupted CodeRuns
have left the ended process. Repeated failures with one signature from the
same inference are repeated observations and reach the no-progress ceiling; a
firing lost with its process or a killed Host pauses its subscription at once if
a call that may change something has no known end. A
process exit caused by Host shutdown is cleanup, not a request to restart the
whole backend. Every interrupted settlement records its cause in its detail:
a settlement the Runtime could not record names the error that stopped it
rather than a process stop, and the Dashboard shows the cause beside the
interruption.

The Host closes sessions the Context no longer references. Each host-resident
driver lists its held sessions through `RunResourceAuthority.held_by`, and
the Handle bindings of the Context namespace last committed or restored name
the sessions it references. A held session no binding of its own type and
identity names is closed: at each commit, at restore, and when a process is
killed or dies. One a name still reaches ends when the Context has rested for 15
minutes, whether or not a process still holds the name; its next use raises
`ResourceClosed`. Restoring a Handle observes the Context's existing held object
through `HeldObjectAuthority`; it does not reclaim that object for the new
process. The sandbox releases nothing itself. A browser page is not listed,
because a session adopts pages no Handle named. An operation is never closed
this way: one whose Handle has no name runs on and settles its Operation
record.

Agent Python runs inside the resident event loop with native asyncio:
`await`, `TaskGroup`, `asyncio.timeout`, `asyncio.gather` and `asyncio.wait`.
Agent code does not call `asyncio.run()` or `run_until_complete()` or manage
event loops; tasks it creates belong to its CodeRun's scope. The sandbox `time`
module and `datetime` are the standard library's own, so code reads the real
clock and nothing is re-executed or replayed. Visible Tool and WorkItem
attribution is coroutine-local; sibling coroutines do not share a mutable stack
or scalar, and that context is never persisted, restored, or replayed.

There is no `verify` primitive: an Agent checks its own values with ordinary
Python. A recorded Step-era `step.check_receipt` still decodes.

Long work is a long-running CodeRun on the resident event loop; it does not
block inference. An isolated program that must run outside the Agent's
process starts through `shell.spawn(...)` (Python via `input=`). Such a process does not
see the Task environment; a program that needs packages runs with `uv run` in
a uv project or environment the Agent keeps in `me.workspace`. That Handle records
the same Operation request/start/terminal facts used by other asynchronous
Resources. Settlement of the CodeRun that started it does not stop it.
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

This lifecycle is not the ordinary information-shaping path. Agent code
parses, normalizes, deduplicates, filters, bounds, and validates its inputs
and Tool results, retaining semantic results in its namespace or
externalizing large material behind an Agent-visible file, id or Handle. An
Agent selects `shell.spawn(...)` only when an isolated program must execute
outside its process or survive a process replacement. A spawned program never
becomes a second Agent namespace.

## Python write grounding

For Agent-authored Python writes, the resident process's runtime preparation carries a derived
set of canonical path/raw-byte-digest pairs. The Host/Kernel derives every known
version from this Context's committed successful Python read, `show()` and
captured-write Operations across CodeRuns; a restored process receives the
same projection. A successful captured read seeds it immediately for every
CodeRun of the process, and resolved writes add their resulting versions. Returning to an earlier
known version is therefore allowed. Text captured for display and diffs does
not define byte identity.
Historical identities retain the canonical path recorded at observation time;
repointing an alias cannot transfer its observation to another target.

The installed Python interception surface compares the bounded current bytes
against any known version before calling `open`, `os.open`, `io.FileIO`,
`truncate`, `rename`, or `replace`; the C module behind `io` counts as `io`,
except for the import system. Unknown bytes raise at the Agent-code line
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
(above); no WorkItem, active or otherwise, is a precondition of it, and the
runtime preparation carries no commitment fact for the interception points to
ask. A WorkItem is an optional commitment the Agent chooses to track.

`work.create` takes `refs` as a required keyword argument. Omitting it is a
signature error before any Operation exists. The list the caller passes,
including an empty one, is committed as cited. A create is not refused because
a ref is the Requester's instruction, a check receipt, or absent.
`decide_create_work_item` stays pure and does not read a referenced Message.
`WorkItemOrigin.RUNTIME` names the runtime's own creates: the receiver's
WorkItem that a delegation creates in its receiving transaction.

## WorkItem settlement

A Context has no goal, return contract or goal outcome. The WorkItem is the
only unit of work and of settlement. Work arrives by delegation
(`item = await agent.delegate(task, done_when=..., returns=..., inputs=...,
parent=...)`) or is recorded with `work.create(...)`. It settles only through
`await item.complete(result=..., files=[...])` or `await item.cancel(result=
"failed" | "abandoned", note=...)`; the delegator's `await item` returns the
result or raises an exception carrying the `note`.

The delegator declares the result shape with `returns=`. `complete` validates
the result against it in the owner's code; a result that does not conform
raises there and leaves the WorkItem open. The Runtime performs no semantic
check of result content. A result containing the usable finished parts is a legal
completion; `cancel(result="failed")` is for a delegator who would have
nothing usable. Without `returns`, `result` may be omitted or be any
serializable value. A CodeRun's value, a settlement, a process exit or a
cancellation settles no WorkItem.

When an Agent is idle (no running code, no unclaimed input, no declared wait)
while a WorkItem it owns is open, the Runtime reminds it once and lists those
WorkItems.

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
CodeRun's. A Browser page keeps requesting while no CodeRun uses it, and a
process a Shell session spawned keeps its connections after the CodeRun that
started it settles. That activity is authorized by the resource still being open
and by its owning Context's current permissions, read live: revocation denies
it and it never asks a person. No CodeRun, inference, pause, cancellation or
WorkItem state gates it, so a paused Context's page
keeps its network. The resource ends by its lifecycle: the Agent closes it, it
is released as unreferenced at a namespace commit, its Context is released,
or it crashes. An Agent action on the resource keeps its own per-call checks
and may ask. The Browser proxy uses the Context's authority outside an action and the
call's own during one; the Shell session's route answers with the Context's
authority once its call is not live, for as long as any invocation of the
session still runs. A Shell session shares one network namespace across its
commands, so that gate is the session's running invocations, not one command's.
A package command and a `shell.sudo` command each run in a process of their own
after their call has returned. Their traffic follows the same rule until that
process ends.

The browser admits HTTP(S) navigation and external requests. Direct non-HTTP
navigation is refused before dispatch; scheme-targeted request routes abort
local-file requests. Same-page data/blob subresources and inline srcdoc subframes
rooted in an admitted HTTP(S) main page remain available; srcdoc inherits its
parent's origin. Other in-memory
documents that produce no request event are closed on their navigation event,
after commitment, so this does not promise to prevent their momentary execution.
From that event the page serves no call: the running call and every later one get
the refusal without waiting for the close. A page close that does not end within
its bound is logged and closes the whole browser session.
WebSocket sessions are refused and Chromium disables non-proxied WebRTC UDP.
Ordinary HTTP(S) requests retain their existing proxy route without a new
Python interception hop. Playwright's existing Plugin UI route already uses
its Node driver's browser interception; scheme filtering adds no new HTTP hop.

`web.search` is one Operation, recorded as `web.search_start`: the call returns
a `WebSearchHandle` at once, while the runtime runs the search against the
Agent's `timeout` (the default is declared by `plugins/builtin/web/driver.py`,
covering the one selected route including same-provider retries) and commits
the results as the end of that same Operation. The service is chosen and granted
before the call has its Handle. Each time the search asks for its key, the Host
chooses the service again and gives the key only when it is the same service and
secret, still permitted, for a running search of an open Context. The search
goes on when its code ends or its Context is paused.

`web.download` is one Operation: the call returns a `WebDownloadHandle` at once,
while the runtime runs the transfer against the Agent's `timeout` and commits the
path of the file as the end of that same Operation. The bytes are written to a
hidden `.part` file, which gets the name of the download, or the next free
numbered one, only when it is whole. A download that ends earlier removes it, and
when a Host was killed the next start of the Context removes it before it records
the unknown outcome. A download goes on, and can be read and cancelled, when its
code ended, its Context is paused or the Web Plugin is turned off.

`web.request` is one Operation: the call returns a `WebRequestHandle` at once,
while the runtime runs the HTTP work against the Agent's `timeout` (whose
default is declared by `plugins/builtin/web/http_request.py`)
and commits a snapshot dict as the end of that same Operation.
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
raw body is delivered as above and never cut. The rendered result row of a response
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

- [`perdura.infra.runtime.effects.runner`](../../packages/perdura/src/perdura/infra/runtime/effects/runner.py)
  carries each call of code from its request to its end, and
  [`perdura.infra.runtime.effects.running`](../../packages/perdura/src/perdura/infra/runtime/effects/running.py)
  owns the task of every running call and writes its Operation.
- [`perdura.infra.runtime.sandbox.process`](../../packages/perdura/src/perdura/infra/runtime/sandbox/process.py)
  owns the Sandbox subprocess. Named startup stages share its one boot deadline
  and preserve acquisition, handshake and cleanup order.
- [`perdura.infra.runtime.sandbox.patches`](../../packages/perdura/src/perdura/infra/runtime/sandbox/patches.py)
  builds the file-operation interceptors and installs them in one ordered scope.
- [`perdura.infra.runtime.sandbox.sandbox_channel`](../../packages/perdura/src/perdura/infra/runtime/sandbox/sandbox_channel.py)
  owns the stateless channel between the Host and one Sandbox.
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

Execution consumes CodeRun submissions, Tool/Handle contracts, the VFS
dispatcher, MessageLog-backed syscall recording, and confined runtime
resources. Context snapshots, prompt rendering, diagnostics, and recovery
consume the committed settlements.

## Decisions, specifications, and active plans

[Tool execution](tool-kernel-execution-model.md) owns dispatch and capability
checks. [Current state and recovery](current-state-and-recovery.md) owns recovery
consequences. Active Sandbox plans cannot override this current protocol before
delivery.

A Python write is grounded before it mutates, by the bounded mutation check
described above. No isolated completion check or probe runner exists: a WorkItem
completion cites shown items.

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
inside the resident process's resource scope. A missing terminal effect result
becomes `OUTCOME_UNKNOWN` state and blocks automatic re-execution; operator
reconciliation uses committed evidence rather than retrying the effect.
Effect settlement chooses whether the Agent is shown that uncertainty. It
does not choose a second durable outcome.
