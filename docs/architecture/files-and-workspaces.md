# Files and workspaces

The filesystem contains resources and Context workspaces, not parallel domain
state.

```text
<instance>/_instance/db/domain.db
<instance>/contexts/<sha256(context_id)>/domain.db
<instance>/contexts/<sha256(context_id)>/resources/
<instance>/contexts/<sha256(context_id)>/workspace/
<instance>/contexts/<sha256(context_id)>/shared/            # me.agentdir
<instance>/contexts/<sha256(context_id)>/workspace/memory/
<instance>/contexts/<sha256(context_id)>/media-inputs/
<instance>/contexts/<sha256(context_id)>/runtime-state/       # Plugin artifact markers, never Agent-visible
<instance>/_instance/cache/context-runtime/<sha256(context_id)>/...
```

`infra/persistence/context/layout.py` is the physical path authority; containment
depth does not change this placement. `resources` is the Context's one
content-addressed store: Resource bytes, result bodies, transferred Python
values and long text bodies. `PythonValueSlot` lives in
`kernel/execution/python_value.py`; a value reference keeps its producer-derived
identity and the digest of its bytes across execution settlement. A
`python-values/` directory left by an older release is adopted into the store
when its Context first opens. Namespace generations hold the Agent's
shared namespace as committed at a CodeRun settlement or before process
reclaim, with manifest-verified value, Handle and observation lanes; the value lane's out-of-band buffers are files of the same directory
(`buffers/<ordinal>.bin`). `kernel/execution/namespace_generation.py` owns that
codec. Historical
observation payloads and digests remain subject to their retained decode rules;
reading an old snapshot does not rewrite it.

## Workspace scope

A workspace is one direct child Context of Personal and all descendants.
Personal opens it through `workspace.open`; child Agents stay in that workspace.
`kernel/context/workspace.py` derives the owner from complete lineage. The three
Agent-visible directories are `me.userdir` (Personal's `workspace/`, readable
across workspaces), `me.workspace` (the owner's `workspace/`, shared read/write
and used as cwd), and `me.agentdir` (the current Agent's `shared/` scratch).
In Personal, userdir and workspace coincide. Each Agent keeps its own namespace
and conversation. No directories or declarations are copied.

A workspace created from the Dashboard, through public Context creation,
which the CLI `session.start` uses, or by Personal's `workspace.open` may
instead work in an existing Host folder: each request carries an optional
`folder` that one `WorkspaceFolderPolicy` admits before anything is asked or
provisioned, and a refused folder fails creation naming its reason. A folder
`workspace.open` names is then shown on an approval card as an exact
workspace-folder object of Personal; only the person's answer authorizes it,
and a denial opens nothing. Its
provisioning intent records the resolved folder, and
`ContextDirectories` in `infra/persistence/context/layout.py` is the one resolver
that answers each Context's workspace and memory directory from the Instance
directory: the folder for that workspace and every descendant, the Context-owned
`workspace/` otherwise. Personal never records a folder, and the kernel admits
one only on a direct child of Personal. The folder is never created, and nothing is created in it for a child.
Creation refuses a folder that, after resolving symbolic links, is a shared system
root, lies in an operating-system tree, or is, lies inside or contains the
instance directory, a protected storage root, is or contains the Host home, or
lies under a component of the Host home whose name starts with a dot. There is still one workspace root per workspace; File rules remain the
authority for every other path.

New UI workspaces and Agent-created children record an explicit node-scoped
Context control grant to their parent through the same declaration constructor.
The operator can revoke or add it through resource sharing. Creation retries
reuse the original provisioning intent and do not restore revoked grants;
existing workspaces receive no automatic grant. Context control confers no
private-file, memory or export access.

Memory resides beneath `memory/` in userdir or workspace, and beneath
`.perdura/memory/` in a workspace on an existing folder, where it travels with
the folder and is shared by every workspace on it. Nothing else Perdura-owned is
written into such a folder. `MemoryRuntimes` and
`LocalContextMemoryAccess` bind the workspace store and readable Personal store,
resolving the store root through `ContextDirectories` and serializing writes per
store root; child Agents do not acquire another private memory store by default. Writes to
Personal memory from another workspace require explicit authorization.

Immutable artifacts, attachments, and Plugin packages are registered
as content-addressed Resources. Messages store same-scope ResourceId values;
resource metadata has one ResourceRecord authority. Agent-visible access is
projected as ResourceHandle without exposing host paths.

`perdura.primitive.durable_io` owns streaming file staging, explicit replacement
or exclusive publication, file synchronization and affected directory
synchronization. Storage owners choose permissions and validate immutable
content; a concurrent writer that finds equal published content confirms its
durability before acknowledging it. New directories are synchronized with
their parent entries, and moves synchronize both affected parents. Instance
lock metadata is updated through its locked descriptor, retaining the same
inode. Separate file and database publications remain independent transactions.

An Agent names a file with an absolute path under one of the execution
capabilities: `me.userdir`, `me.workspace`, or `me.agentdir`. Those names are `pathlib.Path` objects, and a path
object is accepted wherever a path string is: it crosses the syscall boundary
as its path text through one rule, `perdura.abi.json.project_boundary_path`,
which the sandbox's leaf projection and every JSON object payload apply. Committed attachments are materialized below the Context's
private directory at `attachments/<resource_id>/<name>`, and every Agent-facing read
— the prompt rendering, `channel.messages()`, and the reply-thread read
— states the corresponding absolute capability path and no identifier.
Creation and send file arguments take paths. The Host authorizes and reads the
source through the execution filesystem. A send records immutable message
attachments. Work completion records results under the delivering Context
and each file's canonical actual path, including authorized paths beyond the
workspace. A Work result can supply its exact immutable Resource as a message
attachment. Both use the same Context content-addressed store. Providers read
the message's attachments.

Creation and delegation files use this same attachment authority. Their
records keep ResourceIds without the source path or filename. The Inbox input
that carries them projects bounded input attachments with the generic leaf
`content` at `me.agentdir/attachments/<resource_id>/content`; omitted
attachment paths are counted explicitly and every declared input is
materialized under that directory. Canonical records and context snapshots keep
location-independent identities or attachment suffixes; Agent projections
expand the current absolute private-root path. Before a CodeRun starts, the
existing attachment materializer restores declared-input copies from their
immutable resources. These private copies have the existing attachment write
semantics; changing or removing one does not change the canonical bytes, and
the next CodeRun rematerializes it. Restart uses the same records, without a
new tool, directory capability or permission grant.

Storage is split into state and cache. State lives under the Context root and
only an explicit Context delete removes it; an existing folder a workspace works
in is not Context state, and deleting that workspace never deletes, moves or
edits the folder or its `.perdura/`: the namespace head
(`context_namespace_root`), the Python environment (`context_environment_root`),
the default workspace, the Context's one private directory and its media
inputs. A Context has one private directory, `context_shared_root`
(`me.agentdir`), which every execution of the Context reads and writes. It holds folded
CodeRun stdout at `stdout/<code_run_id>.txt`, the reference inputs a CodeRun read,
attachments, downloads (Web bodies and email attachment parts under `downloads/`),
screenshots, packed Plugins and other Agent files. Runtime bookkeeping is not an Agent file: Plugin artifact materialization
markers live in the Context's `runtime-state/artifact_copies/<plugin>/`, outside every
Agent-visible directory. The Dashboard Files tab lists memory as the ordinary real folder it is.
`context_media_inputs_root` holds the raw `file.show` inputs the context
sections still render; their reclaim reads the current context snapshot, so a
later execution keeps an earlier execution's media while an entry names it. A
context entry names places every later execution must reach, so no
execution-private directory exists. Cache lives under the single Instance cache root
and is re-derivable or disposable: `context_runtime_root` is one cache entry
per Context (cache area `context-runtime`), holding boot artifacts, the
CodeRun output spool, core dumps, provider media presentations, the process home
and the Context's non-head namespace generations beneath
`context_runtime_artifacts_root` and beside it. The residency that runs holds
the entry's lease for its lifetime, and the cache root's lock rule decides
every removal, so deleting the whole cache root while no Host runs loses no
state. A `.venv` that belongs to an Agent-authored workspace
project remains ordinary project content. Native layout and runtime
environment builders own these paths, not a `<job>/tasks/<task>` convention.

`ContextFilesystemProjection` binds the lineage-derived workspace, Personal
user directory and Agent directory. Process cwd, relative Python paths and the
Files projection consume that same selection. Only Personal opens a separate
workspace through `workspace.open`; child agents share their lineage-derived
workspace and no Agent call selects a workspace path.

The static prompt does not preload a directory inventory. The Agent's first
Inference carries, in its current-state section, one Host observation of paths
that already existed in `me.workspace` when the Agent started -- names and
kinds, never bodies -- so the Agent can `show(path=...)` a path before
depending on its wording, structure, or pixels. Later Inferences observe the
Agent's own writes through the write receipt of each CodeRun settlement, not a
repeated inventory.

The Python environment is the Context's `.venv` directory under
`context_environment_root`, shared by every execution of the Context. The
interpreter is `.venv/bin/python`. It starts empty with the sealed runtime's
Python and holds only what the Agent installed through `me.packages`; the
sandbox child imports the sealed runtime first and this venv second.
On residency start a venv whose Python minor version is the runtime's is
reused as it stands. A missing one is created empty; one of another minor
version, or a symlink, is discarded by one rename into the Instance cache and
replaced by an empty one, which the first CodeRun's settlement states. Neither residency
replacement nor execution settlement removes `.venv`. A CLOSED Context's `.venv`
is evicted behind an install record of what it held, and the next residency
after reopen reinstalls that record into a new venv before the first sandbox,
so a value whose class an earlier execution installed unpickles in the next
execution; only a record that can no longer be installed leaves an empty venv,
which the first CodeRun's settlement states was replaced. The explicit Context delete removes the
venv and its record with the Context root.

One composition-injected seed contract builds the sealed runtime once per
seed identity. Integration prebuild publishes and proves it through the same
`SealedRuntime` path without creating a Context environment. A source
checkout installs the `sandbox-runtime` dependency group with `uv sync
--only-group` and the two workspace packages, without their dependencies,
from wheels built with the internal `task-runtime` `perdura` build profile,
which omits the Host Dashboard resource. An installed release copies its
validated standard distribution set. The seed subprocess receives a declared
set of environment names -- where `uv` finds itself, an index, a proxy, and
trust anchors -- rather than the host process environment, plus
`UV_CACHE_DIR` set to the build's own cache (see
[Code-act execution](code-act-execution.md)). Both lanes reject executable,
external, or editable path metadata, validate that the runtime bootstrap
imports from the runtime itself, and record the base freeze set and the
immutable `perdura`/`perdura-abi` seed identity on the runtime. Agent installs
never write to the runtime; they use the Context's uv cache inside its venv,
which leaves with the venv. No
`_perdura_kernel.pth`, Host `sys.path`, source checkout, or worktree path is
an import authority. Archiving evicts `.venv` behind its install record and
restore reinstalls that record; neither regenerates it from Host paths.

The resident process resolves its sandbox profile at start from userdir,
workspace, agentdir, runtime roots and effective File allow rules; with the
Host's permissions off, a read grant on the Host root, write grants on the
Personal directory and `/tmp`, and no stored refusal. The process keeps that
frozen OS profile; each shell command runs in a sandbox built from the current
profile. Widening access needs no process change: effects outside the frozen
profile go through Host approval, and the process takes the new profile at its
next idle reclaim. Narrowing applies at once: revoked objects are refused at
the next Operation, and narrowing the process's own OS profile rebuilds the
process, settling its running CodeRuns `interrupted` and restoring the
namespace from its latest commit. Revoking access also closes resources that
depend on the old profile.
A compiled profile is reused across effects, advances, CodeRuns and Shell spawns
for exactly the same activation (with its current file policy value, so every
grant and revocation), projection, roots and launch flags, the same
Host-stated protected, sealed, plugin and private roots, and only while every
filesystem answer its derivation read is unchanged: where a path resolves,
whether it exists or is a directory, file or link, what a link names, which
entries a directory holds and whether a file is executable. Each compilation
creates one `FilesystemFacts` reader
(`perdura.infra.runtime.sandbox.filesystem_facts`) and passes it as a
parameter to every function on the derivation path: the resolver's
compilation, the access profile, the process home, the temporary root and the
interpreter install roots, and the read the source placement, the projection's
capability roots and the writable artifact roots require as a parameter, which
every other caller states explicitly. That reader is
their only filesystem access; the module has no module-level reads and no
ambient recording. The reader records each answer, and an acquisition replays
that record and compiles afresh when any answer or input differs, so a revoked
grant is absent from the next spawn's profile.
A call resolves its permissions and verifies a filesystem route once, at its
admission boundary: `perdura.infra.runtime.filesystem_grant.grant_filesystem_route`
returns a `VerifiedRoute` and its resolved authority, or a closed `Refusal`. The
held-filesystem accessors, the download destination and the file, shell and web
effects take that route as a required argument and neither walk the route nor
resolve permissions themselves. A later check is its own boundary: resuming an
effect after an approval wait, the per-write permission-revision comparison of a
streamed download, the commit that publishes it, and a held resource's own
liveness check at its use.

A call that names a session, page or connection a driver holds proves its
holder and its liveness once, the same way:
`perdura.abi.execution.held_grant.grant_held_resource` takes what the driver's
registry reports (the holding Context, the live resource object, whether it is
serving) and returns a `HeldGrant` or a closed `Refusal`. A resource another
Context holds, or one no registry knows, is out of scope and is not described; a
resource the caller held that has ended is `resource_closed`. The browser, shell
and MCP drivers each read their registry in that one place and map the
`Refusal` to the error the Agent already read; the later check after an approval
wait grants again. A resource closed or crashed is one typed refusal,
`perdura.abi.tool.resource_closed.ResourceClosed`, whichever layer notices: the
Handle's own state in the sandbox and each driver's registry (browser, shell,
MCP, IM setup) raise it, with the recorded ending as its reason and one Agent
sentence composed in one place. A driver reports who closed a session it
released (`recorded_end`), so closed is distinct from never held, and a Context
that did not hold the session is never told it existed. A retained directory
or parent entry (`held_filesystem_view.py`) outlives its admission, across an
approval wait, a later CodeRun or background watch traffic, and its path can be
replaced outside the process at any time, so each public use of it verifies its
source and entry once; a nested use of the same retained name does not repeat
that walk. The `ContextLifecycle.OPEN` gates inside the kernel reducers
are commit-time state-machine invariants, not authorization, and stay.

Files byte reads anchor traversal at the authorized root's directory
descriptor, open every relative component without following symlinks, and
validate and read the same regular-file descriptor. A concurrent pathname
replacement cannot redirect a validated read to another root. Descriptor size
checks and a bounded read enforce the response limit even when a file grows.

Context Files exposes the User, Workspace and Agent roots, using the same
projection as execution. For a workspace on an existing folder the Dashboard
Context detail states the folder's real path and whether it holds `.git`, and
Files shows that path and notes that `.perdura/` appears in `git status`;
`.gitignore` is never modified. Plugin-owned data uses the Host-derived confined
namespace. Agent-authored Plugin sources and packages use absolute paths under
the three directories, resolved through `ContextFilesystemProjection`.

Durable state cannot freeze that absolute shape, because an absolute path
carries an instance root the store never persists. The opening brief states a
declared input as `me.agentdir /` the location-independent
`attachments/<resource_id>/<name>` suffix from
`abi.execution.workdir.attachment_relative_path`, derived from the stored
attachment alone, so it needs no Agent filesystem. Agent-facing tool
projections such as `channel.messages()` state `ProjectedAttachment` with the
absolute path under the Agent-private root. This is a canonical-data/display-DTO
split, not a second Agent-facing path form.

The sandbox mode is the authority for which paths a confined run may read
and write. A confined run reads the home except the protected paths
(`~/.ssh`, `~/.aws`, `~/.gnupg`, the system keychains, the instance
`_instance` directory, and the credential files `~/.netrc`,
`~/.git-credentials`, `~/.docker/config.json`, `~/.codex/auth.json` and
`~/.claude/.credentials.json`). `read-only` writes the agentdir, the current
context's package cache, and `/tmp`. `workspace-write` also writes the
workspace and the Personal directory. Leaving that boundary asks when the
approval policy is on-request. There is no directory attachment table or
directory mutation command.
They govern Task crossings; a Host-process read such as a provider `auth_file` is
not one. A file event subscription on a directory outside the Context's roots is
watched by the Host under its own `directory` Tool permission, which grants no
File access; reading a file that arrived there is a Task crossing like any other.

`protected_storage_roots` remains the authority for the write veto on Host
state, databases, caches and runtime storage. A broad allow entry cannot override
it. Scoped read roots hide private instance data and reopen only the current
process's authorized capabilities and selected runtime bytes. The OS profile and
the managed Python checker consume this same resolved policy. `full-access`
retains profile metadata while releasing native confinement.

Python prechecks `open`, `os.open`, pathlib and shutil operations. In-profile
I/O stays native. On Linux, a file the Task created under its private home
stays native too, and so does a write there: the write lands in the private
upper. An uncovered Host-shaped read of that home, and any other miss, is a
leaving. A write under the Host home is never in the profile on the Host side.
A crossing that leaves the sandbox asks when the approval policy is on-request
and is refused when the policy is never. On approval the Host performs that
I/O in the same step. The frozen OS profile is not mutated.
Always allow is stored on the instance. `abi.execution.sandbox_policy` holds the
one list of protected home paths; the permission policy, the OS profile and the
Linux home masks read it. For each credential file it
also states the tool that owns it and what that tool says when it cannot open
it; the notice of a refusal and the description of `shell.external` read that.
A protected path is the same path under its link
target, and on macOS in any letter case and under `/System/Volumes/Data`. A hard
link the person made elsewhere is another path; a Task cannot make one. A file
that is created or replaced later stays protected, because the rule names the
path. A replacement by rename is a write of the path.

A credential file is protected alone: its folder and its neighbours keep the
ordinary rule. Whether it exists, its size and its times are read without a
question, because libraries look for `~/.netrc` before each request, and reading
an absent one fails as absent, in a shell command too. A Linux view of the home
fixes that when it is built: a file the Host has cannot be opened there, and one
it lacks stays absent for that view, also when the person creates it later. A
Task may then write a private file of that name, which the Host never sees. A
home that is itself on an overlay is the exception in
[code-act execution](code-act-execution.md).

An approval performs Host I/O and never opens the path to a native process. A
shell command stopped at a protected path settles as a refusal of kind
`protected_path`, which names the path and `shell.external`. git, codex and
claude do not always name the file they missed: when their message says that no
login was found and their file exists, the refusal names that file. On Linux, `~/.local/share/keyrings` and `~/.local/share/kwalletd` are hard
exclusions; a root Host also excludes its system credential files, listed in
[code-act execution](code-act-execution.md), and a Task's `XDG_CACHE_HOME` is
`/tmp`. Linux shell listing omits denied names. A macOS shell listing can still show names, because Seatbelt
permits an ancestor read of `/`.

Agent `open`, `pathlib`, and
`os.open` use the selected capability root, and every confined write, rename,
and delete additionally captures whole-file before/after content into the
Operation authority — ordinary Python I/O is the sole recorded write path, and
a write the interception layer never sees, from a subprocess or a C
extension, is not recorded. Such a write is still revealed to the Agent, as a path, a change kind and a
size and nothing more: one `scandir` traversal of the resolved Agent workdir
runs in a worker thread when each CodeRun starts and again when it settles,
compares the two passes by `(size, mtime_ns)`, and joins with that CodeRun's
own capture ledger into a single bounded `WorkspaceChanges` summary rendered as
`changed while this code ran` (exact counts, then names with kind and size,
within 1,000 characters, with no file bodies or diffs). When either pass stops
at the entry ceiling, no additions or removals are inferred from set differences
and the summary states only files seen by both passes with different metadata,
plus captured writes, noting that the workspace is too large to compare fully. A
captured write whose bytes equal what the path already held is no change,
although its modification time moved, so a CodeRun that only rewrites unchanged
content mints no summary. The traversal holds no state between CodeRuns and
never descends into `.git`, `.venv`, `node_modules`, `__pycache__`, or the
runtime-owned `.perdura` root, so runtime churn is never reported as the
Agent's own effect. A workspace write
requires no WorkItem: the only check this layer applies before a mutation is
content grounding ([Code-act execution](code-act-execution.md)).
The projection supplies directory capabilities; File rules authorize extra
paths. Approval never rewrites cwd or introduces a second directory authority.

Sandbox policy is one sandbox mode and one approval policy, both Instance
settings; an explicit Instance value wins over `config.yml`. A Context
declaration cannot override either. `perdura run --sandbox` and `--approval`, or
an authenticated public creation request, override them for the Context they
create only, and its admission freezes the resolved values with their
source. Agent calls do not set or clear either one. Live authorization is
rechecked without mutating a running CodeRun's recorded execution evidence; see
[Startup and configuration](startup-and-configuration.md).

The Agent workdir contains no Perdura runtime-artifact subtree. `TMPDIR`, `TEMP`,
and `TMP` point to the platform-managed `/tmp` scratch surface on Linux, and on
macOS to `/tmp/perdura-<uid>`, a directory of it the Host creates for its user;
`/tmp` is writable inside the sandbox, ephemeral, and not archived or used as
Task runtime storage. Job and Task creation do not initialize Git repositories. A `.git`
directory is visible only when it already belongs to an explicitly visible
workspace.

Task Shell sessions are not Python runtime processes. Their filesystem namespace
contains the effective File profile, the read-only Host root the
execution policy selects, and on Linux one Task-private home at the Host home's
own absolute path. Its read-only Host lower exposes ordinary home files, while
its Context-private upper holds writes and the final profile masks protected
and scoped storage. Shell sessions do not acquire the Task Python environment
or Host source support paths through this home projection. Their environment is composed by the
one process-environment builder that also serves Python runtimes, from the
immutable startup Host snapshot selected by `HostExecutionPolicy`, then the
Context shared-root and workdir `.env` overlays, command environment, resolved
secrets, and finally
the runtime's own identity and gateway values. The snapshot selection is an
allowlist ([Startup and configuration](startup-and-configuration.md)). The Host resolves one `uv` on
its startup PATH and refuses to start without it; that executable's directory
comes first on every Shell session and `shell.sudo` PATH whatever the
inheritance policy selects, and is a sandbox read root, so `uv` resolves by
name in every shell. Which project or environment `uv` then uses is its own
working-directory behavior; a uv project environment in `me.workspace` is never
the Task environment. A new permission affects only a
newly created immutable Shell session. Another Context opening or closing adds
or removes only protected Host storage this session could not write under
either profile, so it leaves a live session usable.

Each CodeRun settlement, and each process reclaim, atomically publishes one
immutable generation directory named by its commit Message identity. It writes
only the top-level names assigned since the previous commit, deduplicating
large objects by content; values of other running CodeRuns are included as they
stand, and an object that cannot be serialized is recorded as missing and listed
at restore. The manifest independently addresses the ordinary value graph,
typed Handle records, and bounded namespace observation. Current namespace
state owns the only readable generation references;
startup never scans the directory as a recovery authority. Corruption is
lane-local, and a missing or corrupt graph never triggers historical Python
execution. The next live decision receives the usable observation and Handle
recovery report as context. Unreferenced directories are orphan data and are
removed before Task activation.

Plugin filesystem declarations use a pinned-package-relative source and a
Plugin-namespace-relative target. The Host derives the owner and Plugin
namespace; Plugin activation never writes into an external workspace or
user-authored shared top-level path.

Package-owned MCP servers receive two runtime roots at launch: `PLUGIN_ROOT`
is the immutable extracted package root and
the Context private `plugin-data/<sha256(plugin_name)>/` is the writable, Context-owned
`PLUGIN_DATA` root. Both are Host-owned names; package declarations may refer to
the latter through `${PLUGIN_DATA}` in arguments, environment values, or cwd.
The command itself is never placeholder-expanded, and a package may not declare
either reserved environment name.

## Reply file links

Schemeless Markdown links in Dashboard Agent messages resolve on the Host from
the sending Context's working directory. Paths inside its Workspace, Agent or
User Files root open that root-relative location in Files, including absolute
paths under an existing-folder workspace. An outside destination resolves only
when it names something on the Host; one that names nothing is not returned
and stays plain text. Outside destinations draw no reference
card. Inline outside links are clickable only when the backend access projection
reports a local loopback operator; remotely they remain plain text.

A Dashboard link is not a file. Before a message link reaches the resolver, the
Dashboard reads a link to its own origin or one carrying `?center=` as its own
URL state and navigates there on the message's connection; a Bridge App path
opens that workspace's App page. Any other Host service path (`/bridge/v1`,
`/ui-api/v1`, `/api/v1`, `/dashboard`) stays plain text.

An explicit local open request accepts an absolute path and inspects its resolved
target. Regular documents with recognized document extensions and no executable
mode or executable header open with the system default application. Scripts,
app bundles, executables and unknown formats are revealed in the file manager;
macOS uses `open -R`, Linux opens the containing directory with `xdg-open`.
A missing target returns not-found. The desktop uses the same authenticated Host
operation, since its native IPC has no file open/reveal operation.
