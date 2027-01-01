# Workspace archive, restore, and retained reads

## Responsibility boundary

User surfaces operate workspaces: a Context whose parent is the personal
Context. Nested agents are not user-operable on those surfaces. The personal
root is not a workspace. Internally the model, commands and agent syscall stay
Context.

## Workspace archive and restore

Archive is the existing close cascade. User copy says 归档 / Archive.
`POST /api/v1/workspaces/{id}:archive` and its Dashboard twin submit
`context.request_close` for that workspace. The cascade stops every agent in
the workspace, cancels nonterminal executions, releases email connections and
residency, and keeps state. A workspace persists until the person archives or
deletes it; idleness reclaims only its resident process. Canonical lifecycle remains:

```text
OPEN -> CLOSING -> CLOSED -> (explicit delete) -> deleted tombstone
                      |
                      +-> OPEN   (only while every ancestor is OPEN)
```

`ContextRecord.lifecycle` and its revision belong to the Context MessageLog
and current state. An archive request is a canonical revision-checked Command.
If automatic reclaim wins admission, archive records operator ownership of the
same cascade while it is CLOSING or CLOSED. The expected revision must name
that cascade's original OPEN revision, its CLOSING revision or its CLOSED
revision. The ownership fact preserves the cascade's revision and descendants
and prevents messages from implicitly restoring the workspace.
The close settlement runs under the admission hold on every log
advance and at Host start. It cancels the Context's running CodeRuns with
standard asyncio cancellation and its grace period. A submitted CodeRun
that never started receives a cancellation-only claim and settlement, and
no code is dispatched for it. Closing starts no further inference and submits
`context.request_close` to every OPEN descendant, each under an
identity derived from the closing Context's revision. A Context commits
`context.closed` only when its CodeRuns are settled, its residency is released and
every descendant is CLOSED, so a CLOSED Context never has an open descendant.
Optional `wait_for_archived` uses log-advance subscriptions and a bounded deadline;
a timeout reports unfinished closure, not success.

Restore reopens the workspace through `context.reopen`, then every descendant
whose close command identity is the archive cascade of that workspace,
ancestor-first. Independently closed children stay closed. One restore
authority (`WorkspaceRestore`) serves the operator surfaces and Personal's
`AgentHandle.reopen()`, which restores any closed workspace, the person's
included, at the lifecycle revision it observes under the admission hold. A
Workspace or child Agent may close or reopen a Context below its own; see
[Agent-visible tool surfaces](agent-visible-tool-surfaces.md).

No Agent closes, cancels or pauses its own Context: it ends its work by
settling its WorkItems. A workspace is never closed by Perdura; only the
person's archive or delete closes it. Perdura closes an idle child Agent
instead. The reclaim decision is asked about every open child Agent by the
residency reconcile loop, at each log advance and at Host start, before its
views open. Under the admission hold it closes a child Agent that is open and
not paused, that owns no open WorkItem, and whose subtree has no running
CodeRun, no unsettled operation, no pending schedule, no message still being
delivered, no unclaimed Inbox input, no active event subscription an Agent
made, no Context-owned IM connection, mailbox connection or email binding, no human request
still shown (a stale approval included), no message an Agent sent the person that
the person has not seen (an alert included; reading it is the log advance that asks
again) and no app that a Context in it owns (an
enabled Plugin it declares itself with a loaded UI). The close identity derives from
the child and its open revision, and the close cascade above does the
rest; nothing is deleted. An open browser session or page does not keep a
child Agent from being closed: releasing each closing Context's residency
releases its drivers, and the browser driver closes every session, with its
pages, that the Context holds. A reopened Agent restores no session or
page; it opens what it needs again, and a Handle it kept for the old
session no longer reads open. Its namespace and context are restored from
their latest snapshots.

A close in which a step fails, such as a driver that does not release in time,
leaves the Context CLOSING. The residency tries it again at the next log advance
and otherwise after `TRY_AGAIN_SECONDS`, until it is CLOSED, and records the same
failure of one close once. A Context whose execution failed for good closes the
same way.

Every actionable message to a workspace or an automatically closed child Agent
reaches it through one entry,
`deliver_to_workspace` in `app/reclaimed_workspace_reopening.py`: the person's
message, request answer, rename or instructions revision, an Agent's
`AgentHandle.send`, `delegate` or reply on a Channel the workspace owns, and an inbound
IM message, live or from a committed webhook, on a conversation bound to a
Context in the workspace. Under the
admission hold the entry admits the sender's call and resolves the workspace
the message reaches. A reclaim still closing that workspace is waited for
outside the hold, on its log advance and bounded; a child Agent Perdura
closed is reopened with the Contexts its close cascade
closed; then the message is delivered under the same hold. The parent's
`await child.reopen()` uses the same reopening. Senders differ only
in the authority adapter (`ReclaimedWorkspaceSender`) the entry reads and
restores with: the operator's call, the Agent's admitted operation, which
may reopen only a Context below its own, or the runtime's own
authority (`InboundWorkspaces` in `app/inbound_workspace_delivery.py`) for an
inbound IM message, whose refused-item facts, attachments and Message commit
under the entry's hold. A workspace the person
archived refuses messages until restored. The automatic close identity and the
operator ownership fact tell the two apart, and the Dashboard detail read
states it as `reopens_on_message`. The cross-workspace Results read
(`/ui-api/v1/results`) uses the same fact: by default it leaves out the
WorkItem results of a workspace the person archived, and of the Contexts
inside it; `include_archived` lists them. A read filtered to one workspace
lists it whatever its lifecycle.

Kernel single-target reopen of one closed Context whose ancestors are OPEN
remains; user surfaces do not offer it. Reopen carries the Context's lineage,
and the kernel refuses it unless every ancestor is OPEN. A child is never
provisioned under a parent that is not OPEN. Host start closes any open Context
it finds under a CLOSED one through the same cascade, before residency
reconciliation.

Releasing a closing Context's residency runs the Instance cache's reclaim pass,
so a package root only that Context held is removed while the Host runs.
Closing removes no other file under a Context root: the Context's store, records,
workspace and memory are state. The one exception is the Python environment's
`.venv`: once the Context is CLOSED, the residency coordinator records what the
venv holds (`uv pip freeze`) in a Host-private install record beside the
environment birth receipt and discards the venv by one rename; Host start does
the same for any CLOSED Context that still has one. Host start reads that a
Context is CLOSED from its committed metadata and opens no owner for it.
Creation recovery, the list of Contexts that share memory and a delegator whose
helper's end is already recorded also read committed records only. The first
read, restore or message that needs the Context opens it. Restore leaves the record in
place, and the next residency reinstalls it before the first sandbox starts.
The record lists packages only, so the first code is told that files code put
into the environment itself may be missing.

Public and Dashboard list, read, archive, restore and delete use
`/api/v1/workspaces` and `/ui-api/v1/workspaces`, with `:archive`, `:restore`,
`:delete` and lifecycle `wait_for_archived`. There is no presentation-only
archive: browser-local archive labels are gone.

## Explicit deletion

`POST /api/v1/workspaces/{id}:delete` and its Dashboard twin delete a CLOSED
workspace and its whole subtree. The kernel still deletes a CLOSED subtree.
`ContextDeletionUseCases` refuses, changing
nothing, when the target is not a workspace, when the target is the personal
root Context, when a subtree member whose creation finished is
not CLOSED, or when an OPEN or CLOSING Context outside the subtree, or one of
its nonterminal executions, references an export of a member; each refusal names its
blockers. Under the admission hold it marks the subtree DELETING in the Instance
directory. It then stops each member's execution, retires its owner
(`ContextSupervisor.retire`) and removes its root through the layout builder.
It removes the message log before removing its Resource bytes, so a surviving
log remains readable if the Host dies mid-delete. A second Instance command replaces the entries by
identity tombstones (context id, provisioning Message id, source operation
identity, `deleted_at`). In that same transaction each member's
`instance.context_provisioning` Message is rewritten in place to
`instance.context_tombstone` with `secure_delete` on, and the WAL is truncated
after the commit; this is the one in-place Message rewrite. The same secure
transaction deletes the Context's derived execution projection entries from the
Instance store, and a racing observation write cannot recreate them. Host start resumes
every DELETING subtree before any owner opens, and both Commands derive their
identity from the subtree root, so a retry returns the same result.

Every read, command and Agent call addressed to a deleted Context answers the
typed deleted fact (`context_deleted`, HTTP 410); a surviving Context's own
history that names it stays readable. Nothing deletes a Context by age,
schedule, close or execution settlement.

### Damaged workspaces

`POST /api/v1/workspaces/{id}:delete-damaged` and its Dashboard twin are a
separate dangerous operator action. The request confirms the exact workspace
identity and acknowledges the private backup that remains after removal. A
subtree must contain an unavailable owner; readable workspaces use ordinary
archive and CLOSED deletion. Unreadable lifecycle state remains unknown.

Under the shared admission hold, deletion proves that every external reference
owner can be read and that no live reference points into the subtree. Reference
attachment uses the same hold. An unavailable or unfinished external owner
blocks this check. Each subtree execution then stops, and the Context supervisor
excludes every member from reopening for the rest of its lifetime and confirms
writer/log closure. A failed check or close removes no source state; an operator
may open a new Host lifetime for recovery.

The Context layout supplies every source root. Complete source inventories and
SHA-256 content checks bracket a private compressed archive of every regular
file. Directory paths, modes and symbolic-link targets are retained in the manifest; links remain
inert manifest data rather than executable or traversable backup links. Missing,
changing, unreadable or unsupported special-file evidence blocks removal.
The shared durable-I/O authority synchronizes content and every new parent
entry before atomically publishing a completed backup attempt. Only then does
the existing Instance DELETING protocol admit source removal and tombstones.
An interruption before DELETING preserves all source state and the retained
attempt; one after DELETING resumes the existing removal protocol at Host start.

Backups stay under `_instance/retained-workspace-backups/<workspace-digest>/`,
outside Context roots, catalogs and runtime discovery. Directories and regular
files are restricted to the operating-system user. The action returns that
location, and Dashboard keeps the result visible until acknowledged. Backups
are private retained recovery evidence: they are never automatically restored,
executed, admitted or reclaimed as cache. Product deletion does not erase them;
later backup removal requires a separate explicit operator action.

The backup manifest is an independently revisioned retained format. Its exact
format identity, revision, member inventories and regular-file archive are
validated before reporting a completed backup, including retries using the
recorded deletion subtree. A separately revisioned selection document names the
exact completed attempt and its manifest digest. It is durably published after
verification and before the Instance marks deletion; it carries no deletion
phase or progress. The operator receives that exact attempt's location.
Explicit damaged-deletion retries read only the selected attempt. Unselected
historical attempts remain inert and do not block a newly verified selection;
a missing, malformed or corrupt selected attempt never falls back to history.
A writer refuses an existing unknown or malformed selection format before
changing backup bytes.
Unknown or malformed formats and archive/manifest disagreement are refused
without changing their bytes. Frozen producer fixtures
protect this evidence format. It is outside live-store upgrades and has no
automatic restore, extraction or execution path.

Backup and removal worker admission, staged publication and failed-staging
cleanup consult the Host's existing Instance-root lease. An invalidated lease
refuses those actions, including root recreation and mutation of a replacement
root. Failed staging retains its original failure and any cleanup refusal;
it never treats a refused cleanup as successful release.

## Retained reads and files

Closed Contexts retain canonical history and current metadata. Reads remain
scoped and cursor-paged; they do not start a Python execution or mutate the canonical
log. A closed Context admits reopen, archive ownership of an automatic reclaim
and the Dashboard reader's read-cursor advance, so a message delivered before the archive
can still be read; it opens no execution. Metadata comes from the actual current
Context record, not from its original provisioning title or instructions. Restart loads
the same records.

The physical layout builder keeps a Context's store, resources, and content in
its own hashed directory independent of ancestry. Workspace members share the
workspace root's directory and memory by default. A member's own Context directory
and local memory remain separate; Personal and sibling workspaces require
explicit source authorization. An export reference alone grants no private
file read. Unlinking a reference does not delete source data.

## Implementation entrypoints

- [Context lifecycle use cases](../../packages/perdura/src/perdura/app/context_lifecycle_use_cases.py)
  own authenticated workspace archive/restore admission, the workspace gate,
  revision and settlement checks, and kernel close/reopen.
- [Close settlement](../../packages/perdura/src/perdura/app/context_run_closing.py)
  owns the cascade, and [close completion](../../packages/perdura/src/perdura/app/context_close_completion.py)
  owns the descendant gate before `context.closed`.
- [Context deletion](../../packages/perdura/src/perdura/app/context_deletion_use_cases.py)
  owns delete refusals and the recoverable deletion protocol.
- [Lifecycle commands](../../packages/perdura/src/perdura/kernel/context/lifecycle_commands.py)
  own facts, transitions and reducers.
- [Context supervisor](../../packages/perdura/src/perdura/infra/runtime/context_supervisor.py)
  owns current-state and retained history access.
- [Context scheduling](../../packages/perdura/src/perdura/infra/inbox/scheduler.py)
  owns live execution settlement before closure.
- [Context layout](../../packages/perdura/src/perdura/infra/persistence/context/layout.py)
  owns store and content paths.

[Current state and recovery](current-state-and-recovery.md) owns recovery;
[Files and workspaces](files-and-workspaces.md) owns file capabilities.
External backup transport and its credentials remain operator-owned.

## Validation entrypoints

- `packages/perdura/tests/integration/runtime/test_context_lifecycle_transitions.py`
- `packages/perdura/tests/integration/runtime/test_context_directory_restart.py`
- `packages/perdura/tests/integration/runtime/test_closed_context_reads.py`
- `packages/perdura/tests/unit/app/test_context_lifecycle_use_cases.py`
- `packages/perdura/tests/integration/runtime/test_a_context_closes_with_its_children.py`

Archive, restore and retained-read contracts are lifecycle transitions, not
presentation labels. A UI label is not evidence of a backend lifecycle
transition.
