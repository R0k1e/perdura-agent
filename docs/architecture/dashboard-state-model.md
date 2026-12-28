# Dashboard state model

## Responsibility boundary

This boundary owns the addressable selection chain:

```text
URL → WorkspaceUrlSnapshot → workspace store → generated Dashboard query → render
```

[Work review](context-work-review.md) owns the rendered content and its
containers. [Dashboard build and delivery](dashboard-build-and-delivery.md)
owns packaged assets; [HTTP planes](http-planes.md) owns transport boundaries.

## Selection and navigation

Browser authentication is a server-validated HttpOnly cookie, never a token in
browser storage. Startup exchanges a sign-in fragment once and removes it from
history, or probes the retained cookie before rendering protected content. The
client keeps only an origin-scoped authenticated flag; 401 clears that flag and
shows the instruction to run `perdura dashboard`. Native clients retain their
origin-scoped in-memory Bearer credential and trusted local IPC acquisition.

The API client retries cancellable GET reads after network transport failures
with exponential backoff capped at 30 seconds. The caller's AbortSignal owns
both the request and the backoff, so unmount, connection replacement and pairing
expiry stop the attempt. HTTP responses and mutations are never replayed by
this mechanism. The client's transient retry observation drives quiet
reconnecting feedback; canonical query data remains in TanStack Query.
Dashboard admission is held once per API root: every client of one root shares
one admitted session and one in-flight session probe, and a credential change or
a contract mismatch drops it for all of them. It probes the session within a
30-second budget. When that
budget runs out, the client reports a `ConnectionError` of kind `unreachable` if
the last attempt was refused, or `no-response` with the budget if the attempt
was sent and never answered. The API client is the only classifier of transport
failures: presentation states a `ConnectionError` by its kind and the selected
origin, and its evidence is the endpoint and that kind, never the engine's
message.
The managed live stream reconnects with bounded backoff and its last event ID;
HTTP refusals terminate it. The sidebar observes stream connectivity alongside
read recovery. The usage alert threshold is a browser preference rendered with
model subscription usage, using the sidebar's existing threshold store.

Unavailable Personal and workspace surfaces share `ContextUnavailableCause`. It
reads the typed cause from a 503 problem or an unavailable directory source and
states which workspace cannot open and why, with one action: a missing Plugin
package opens Plugins at that package, a parent failure opens the parent, and an
owner failure keeps the surface's own retry. It owns no route or durable state.

`app/contextTarget.ts` declares the exact owner tuple:
`ContextTarget { connectionId, contextId, executionId }`. A null execution selects the live
Context; a non-null one selects that Context's Inference or CodeRun. Identifiers
are the short prefixed ids that storage, the Public API, the prompt and logs
also use; the frontend never constructs one from a display position.

`WorkspaceUrlSnapshot` in `app/workspaceUrlState.ts` carries the whole shareable
selection. Its URL vocabulary is:

| Parameter | Selection |
| --- | --- |
| `center` | Home, Work, global Receipts, global Apps, one app page (`app`, with its workspace and `application` item), global History, Settings, or Setup; Home is omitted |
| `connection`, `context`, `execution` | Exact Context target; connection and Context are required together |
| `page` | Context page; Progress is omitted |
| `item` | JSON-encoded discriminated `ContextFocus` |
| `preview` | JSON-encoded exact `{target, focus}` for a modal evidence or application preview, independently of the body owner |
| `search`, `q` | Search modal visibility (`search=1`) and submitted text |
| `section` | Instance or Context Settings section |
| `plugin` | Instance catalog package |
| `step` | Explicit nondefault Setup step |

Search overlays the selected center without clearing its exact owner, page or focus. Opening Search pushes once; submitted queries replace the entry and dismissal returns through history. A direct modal link closes by replacing its overlay selection. Result selections open the owning workspace Overview with the exact submission in a preview. Inference and CodeRun selections open their exact-owner previews above Search. Other result kinds commit their body destination. A Message opens the chat column on its conversation.

UI evidence and application previews retain the selected center and its mounted page, including local filters and reading position. Their owner comes from `preview.target`, never the active workspace. `readContextPreview` validates the owner tuple and reuses `readContextFocus`; body-only selections cannot become previews. A CodeRun uses the existing CodeRun detail in the root dialog. Receipt and submission selections open the workspace Overview when it is not already shown, with the exact owning Context kept in the preview. The root layer lazily reuses the existing CodeRun detail and reuses the Context detail and application renderers after the body detail layer, behind mandatory Setup. Its `previewOverlayEntry` history marker identifies a returnable entry. Dismissal uses the root Window's Navigation API when available, so an iframe's own fragment or router history does not become a product navigation step. Direct links and unavailable or rejected traversal clear the preview through the existing writer by replacement, retaining the mounted origin. Replacement does not retain the same Forward entry as successful traversal. Concurrent dismissal joins the current attempt; a late rejection cannot clear another selection.

Workspace tabs are Overview, Applications, Triggers, Files and Settings.
Activity opens on its own page from receipt records or the Overview footer.
The legacy workspace `page=records` location opens workspace-scoped Activity.
Overview lists Work items with receipts, pending decisions and submitted files.
The global Receipts center reads the same Work items across workspaces. Direct Inference and CodeRun body links render under the Work, below
its location path and without the tab strip. UI Inference, CodeRun and WorkItem evidence clicks open a preview above their mounted origin. An execution preview links to its full page. The workspace crumb on that page returns to the preview through the history entry that opened it. On a directly addressed execution page the crumb opens the workspace Activity. A Records focus
carries its type filter, recorded-time range and optional WorkItem or event
scope. Receipt entry links also carry the recorded identity to highlight.
Widening the scope retains the originating receipt in the path and the scope in
the URL. Workspace-wide reads include records without a Work item, from the
workspace and its descendants. The range is resolved to a `since` bound when a
page sequence starts.
`conversation` names a conversation intent, never a body page: it opens the
chat column on the exact Channel or Message focus. A workspace's intent also
shows that workspace's Progress unless the body already shows that workspace;
the Personal Agent's leaves the body unchanged. A restored `page=conversation`
URL normalizes the body to Progress and hands its focus to the column. Focus variants name exact CodeRuns,
Handles, Variables, submissions, resources, WorkItems, applications, events,
Channels, messages, reply threads, files, directories, or Memory concepts.
Files retain the declared root, optional mount name, and path. Conversation
focus retains ChannelId separately from MessageId. Handle and Variable focus
also retains the exact CodeRun settlement whose namespace snapshot it reads.
Saved Step identities address their converted CodeRuns. A saved Handle or
Variable opens that settlement's binding by public path or reports it
unavailable. A saved Steps filter selects CodeRuns.

`readContextFocus` validates the discriminated value. Memory index and concept focus require a
live Context. The index has its own typed focus; an empty concept path is not
an index identity. CodeRun, Handle, and Variable focus require an execution. A malformed focus
normalizes to no focus, without inferring an owner from an identifier.
`normalizeWorkspaceSnapshot` removes selections outside their center: a Work
target does not remain active in Instance Settings or the Plugin catalog.

`useWorkspaceNavigation.commitWorkspaceSnapshot` is the sole navigation commit.
It normalizes the whole requested snapshot. Ordinary body navigation writes
the workspace selection in one store update and calls `writeWorkspaceUrl`.
A conversation destination instead submits its typed `{target, focus}` request
to the existing `workspaceShellStore`. Conversation navigation to the Personal Agent, or to the workspace already
shown, preserves the body selection and URL; if a source detail is modal, the
same commit replaces only that modal focus to uncover the column. CodeRun and file
body focus remain selected. Hydration and correction normalize incoming
Conversation selections to Progress while passing their exact conversation
intent to the column. Callers do not prewrite a subset of their destination.
The Plugin catalog lives in the native Settings plugins section; its package
selection is retained only in that section. There is no separate catalog center.
`openContext`, `openCenter`, `openPlugin`, and
`focusContext` all delegate to this commit. An exact-target move states its
page and focus together.

Reader navigation pushes. Hydration and correction replace. `AppShell` reads
`popstate` and restores the whole snapshot through the same commit path.
Browser history therefore restores the owner, page, and evidence focus as one
selection. The small history-state values `hadPriorFocus`, `searchOverlayEntry`, `previewOverlayEntry` and `executionPageFromPreview` identify entries whose UI can return through browser history.

Setup remains gated by actual server status. Its default is represented by
absence. Unknown or failed status does not authorize exposing product content;
the existing startup, setup, connection, and update guards remain outside the
product route composition.

## Query ownership and live invalidation

`useConnectionApi` resolves the target's named connection. An unavailable named
connection never borrows the active connection. `infra/query/keys.ts` is the
cache-key authority: Context reads include connection and Context, and frozen
Inference or CodeRun reads include their exact additional identities. Generated
Dashboard clients own GUI requests; Public and Bridge clients do not stand in
for missing Dashboard contracts.

The product shell consumes the native projection event stream. A global stream
opens with a full refresh, which invalidates every read of its connection; each
later Context log advance is a change that names its Context and invalidates
only that Context's reads and the aggregate reads that list Contexts (directory,
attention, personal Context, global activity), never another Context's reads or
Instance administration. The deliveries read is such an aggregate: a change that names a Context refreshes
it while a view of it is active, and Host administration changes never do. The advances of several Contexts inside one second reach
a global reader as one change per Context, none lost; a log that belongs to no
Context arrives without one and refreshes every Context-owned read. A stream that
opens, errors or reconnects after an error still refreshes every read of its
connection. Host administration writes announce a backend change
that invalidates only the connection's backend reads: remote access, pairing and
device changes, and Instance settings, Instance secret and setup configuration
writes, from which the backend section derives the default model's account
usage. A default model switch therefore reaches every open usage view without
navigation. The section's `diagnostics.sandbox` states how the Host's in-force
process boundary runs Agent code (`available`, `unsandboxed` or `degraded`) and the
preparation command when preparation enables the sandbox; the sidebar's Host
card shows a quiet notice with that sentence and command whenever the state is
not `available`. One refresh round is in flight per connection,
and hints arriving during it coalesce into one following round. Context events
invalidate their declared query families within the exact Context prefix; a
Context stream reports the Messages it reads together, and those arriving inside
one second after a change, as one change resumable from its last cursor.
Cursor and reconnect behavior belongs to the stream consumer, without polling
or interpreting chat text as invalidation.

Every change names the query families its committed Messages can change; one
application-layer table derives them from the recorded Message names, and a name it
does not list names every Context family. The Dashboard holds one table from family
to the kinds of Context-owned read it can change (`infra/query/eventFamilies.ts`)
and invalidates only those reads inside the named Context and the aggregate reads
that list Contexts, so a burst of CodeRun settlements does not refetch files,
settings or the conversation; a WorkItem settlement or a failed Inference also
settles results, attention and the conversation. A read kind no family lists, a change that names no Context and an
event whose families the table does not classify refresh every read in scope; that
fallback is logged at debug level so a gap in the table is visible. Changes
arriving inside one 100 ms window merge into one refresh round, so a burst
refetches each affected read once. The first open and a refresh after a stream
error are not delayed by the window.
Runtime diagnostics and Context diagnostic summaries contain sampled recursive
storage measurements. They refresh on explicit diagnostics refresh, relevant
lifecycle actions or reconnect. Submitted searches refresh when Search opens and
when the same query is submitted again, and they do not poll. Context log
hints do not repeat these reads.
Submitted searches share a bounded candidate scan over authorized canonical
Context, execution, result, Message and filesystem sources. The response distinguishes
additional matching targets (`truncated`) from unproven exhaustive coverage
(`incomplete`); the modal labels incomplete empty results.
Execution events and Channel communication events remain separate typed
subscriptions over their canonical backend authorities. One browser-origin
leader carries all documents' subscriptions over a multiplexed SSE response.
Resource URLs identify subscriptions, rather than separate browser fetches.
Each resource has its own resume cursor; membership replacement and leadership
handoff preserve those cursors. Canonical head reads reconcile a conversation
when it joins an already active resource.

The Channel reader uses explicit membership and ChannelId. The default Channel
comes from the native list's declaration. Interaction responses use the
request's actual Context and execution, rather than guessing from the page that
happens to display the card. Attachment upload, rename, replies, and seen
cursors use that same owner boundary.

Channel Messages separate the live head from immutable loaded history in the
query cache. Context hints and reconnect refresh the head; unchanged older pages
are retained. Missed head pages are read only until the previous head is reached,
and displaced head Messages join retained history. Reads carry cancellation to
the transport. One visible owner holds one subscription, resuming its recorded event
checkpoint across hide/reveal rather than reopening on each fetched head cursor.
Projected Messages carry the canonical Context log observation position; the
newest observation of an exact Message wins across pages and stream frames.
Reply threads retain native oldest-first continuation, expose loaded-only counts
while incomplete, and allow subsequent replies to be loaded explicitly.

Settings reads expose effective values, local decisions, controls, metadata,
revision, lineage, and exact origins. The frontend does not rebuild inheritance.
Live edits send the observed revision and a mutation intent. A frozen execution is
read-only. Context Plugin configuration shares the existing Instance editor;
its native wrapper supplies Context revision and exact config origin. Instance
catalog lifecycle is separate from Context bindings.

Settings writes serialize and coalesce within the selected scope of one QueryClient.
Committed editors retain that flow owner, and in-flight writes keep it across editor
replacement. The final editor releases an idle owner after its final draft flush;
a remaining write releases it
when it settles. Render alone acquires no lease. A draft retains
the revision observed at its first edit, and queued writes advance it only through
their own successful acknowledgments. A fetched document updates untouched fields
while preserving local edits. Numbers commit on blur. A failed save retains the
draft and pauses autosave; explicit Retry uses the latest observed revision, while
Reload fetches canonical settings and discards that draft. Each control references
its visible setting title and description for accessible naming and help.

## State lifetime

HTML file previews use the shared file renderer with the original download bytes and unchanged opaque iframe sandbox. The preview toolbar places the file name, the path when it differs from that name, the download of those bytes, and Markdown's rendered and source controls on one row. The rendered document uses a reading measure and the reader heading scale. A document without its own base receives `about:srcdoc`, so native fragment navigation stays inside the artifact and relative URLs do not borrow the Dashboard address. Author handlers that prevent the default action, modified clicks, explicit targets and downloads retain their existing semantics. An unresolved link that the artifact's own router did not handle stays in place with an unavailable-link notice; no resource mapping or read capability is inferred.

Resource wrappers and the existing Plugin SDK can emit UI-only Escape notifications. The receiver checks the exact current iframe Window and expected origin (`null` for an opaque resource, the actual frame origin for a Plugin application). The nearest existing modal boundary checks containment and top-layer ownership, then invokes its existing dismissal callback, including any working-state guard. These notifications carry no port, credential, resource or API operation. There is no message-channel nonce: the Plugin SDK's existing CSP nonce authorizes its injected script, while capability tokens and declared ports continue to authorize Plugin calls independently.

The URL owns body selections. The shell's transient conversation request owns
explicit column targeting; it is not another URL or durable domain authority.
The column's Agent derives from the body selection, and its Agent selector's
choice is component state reset when that Agent changes; neither is written anywhere.
Browser-local preferences own the connection book, locale, Context pins, the
chat column (version, open state and width under one key; first visit closed)
and unsent conversation drafts (text per conversation under one key).
At wide widths the conversation and docked document previews share the workspace aside and its persisted width. Compact previews fill the viewport and the conversation opens as a bottom sheet.
Each stored value is read whole or discarded whole; storage refusal leaves the
live column and composer usable, and the column's width is written once a drag
ends. Pins retain their connection and Context identities;
labels are resolved against each pin's own connection. Pin preferences remain
browser-local; workspace archive and restore use the canonical lifecycle
commands. The archived directory is a presentation of those recorded states.
A failed source does not lend its last label to another connection.

`infra/platform/agentOpenness.ts` states once whether the Host takes a message,
name or instructions for an Agent, from the detail read's `layer`, `lifecycle`
and `reopens_on_message`. The composer, the work menu, the metadata editor and
failure notes read it there. The menu offers archive, restore and delete only
when the detail's `layer` is `workspace`. A refusal by a closed or closing Agent is presented
from its typed reason and lifecycle, and makes that Agent's detail and settings
read again. A settings control without a draft shows the stored value, and its
failed change stays visible until a later change is saved.

Work chrome reads the selected Context title through the same exact Context
query cache as its route. It owns the one title and visible lifecycle controls;
directory actions reuse the same mutation authority. Metadata editing is inline
at the title and instructions. A live edit carries the observed Context revision and mutation intent; a conflict retains its draft until explicit reload or cancellation. Recorded title provenance distinguishes manual, automatic and unknown historical sources. The body starts at its page navigation. Progress reads the recorded instructions from the same exact
Context detail query rather than duplicating Context state.

Completed damaged-workspace deletion receipts belong to the existing shell
store, not to the card, sidebar action or Context page that initiated deletion.
The stable DialogLayer presents their exact returned backup locations in
completion order until explicit acknowledgment. Captured owner, title and
connection label describe that completed operation; they are not a metadata
cache or another durable ledger. Receipts stay in memory across directory
refetch, owner removal and navigation, and are not written to browser storage.
Acknowledgment preserves the current body selection; deletion corrects that
selection only when it still names one of the returned deleted identities on
the same connection. Clipboard feedback belongs to each receipt separately.

Component state owns transient drafts, disclosure state, filters, and the
compact navigation drawer. One persistent Search surface retains its unsent
draft across dismissal and reopening; its submitted query and visibility belong
to the URL. The page head owns the single page title; there is no global title bar. The chat column
mounts the one conversation it shows and unmounts it when it closes or its
Agent changes. Its header names the Agent and holds the Personal switch, the
action menu (records and history) and close. First-use Home presents the
Personal conversation inline in the center instead. Its ownership retains
connection and Context; Channel selection, thread/message focus and drafts
retain the exact Channel within that owner, and the draft text survives
unmounting through browser storage. Attachment previews, reply anchors and
uncertain-send snapshots live with the mounted conversation; Activity-hidden
channels inside it disconnect observation effects without clearing these
resources, and unmount releases them.
The personal Context is discovered through the native read. Independent history
reads the same canonical Channel pages; a consumed locate request can later
locate the same Message again.

Conversation reading position is page memory scoped to the exact conversation.
It is distinct from the canonical Channel read cursor. The new-messages divider
is fixed when a conversation is arrived at and lives as long as that arrival. Query data remains in
the query cache, rather than being copied into a global domain mirror.

## Implementation and validation

The authorities are `app/workspaceUrlState.ts`, `app/contextTarget.ts`,
`app/useWorkspaceNavigation.ts`, `app/workspaceStore.tsx`,
`app/workspaceShellStore.tsx`, `domains/personal/AgentConversation.tsx`,
`shell/AppShell.tsx`, `shell/PersonalProductShell.tsx`, `shell/AgentPanel.tsx`,
`shell/agentPanelStore.ts`, `domains/chat/composerDrafts.ts` and
`infra/query/keys.ts`. There is no panel catalog, SlotStore, or second
Workbench provider.

Observable contracts are covered by `workspaceUrlState.test.ts`,
`contextNavigation.test.ts`, `useWorkspaceNavigation.test.tsx`,
`useConnectionApi.test.tsx`, `connectionQueryOwnership.test.ts`,
`AppShell.test.tsx`, the real-browser chat column flow
(`test_dashboard_agent_chat_column.py`), and the native domain HTTP/component suites. These cover
opaque identifier round trips, complete Back restoration, exact connection
resolution, cache isolation, startup refusal, explicit Channel ownership,
frozen Settings, and Context Plugin revision-safe writes.


Global Apps (`domains/personal/GlobalAppsRoute.tsx`) reads
`GET /ui-api/v1/applications`: the apps the Personal Agent's Context owns and,
for every open workspace, the apps that workspace owns, built per Context through
the same Applications projection its Applications page reads, with those Contexts
read as sources. An app a Context only inherits is listed under its owner alone.
A row names the app and its owner, Perdura or the workspace, and opens
the app as its own page: the `app` center, whose URL carries the owning Context
and the `application` focus. The page keeps the sidebar, has a slim header (back,
the app, its owner and a link to that owner's page) and renders the app below
it; the chat column beside it talks to the owner's Agent, and browser back
returns to Apps. An unavailable workspace is stated as a completeness limit as
on global Receipts. Neither center keeps app state of its own.

Global Receipts lists Work across the selected connection and date range. Today
also includes open Work. Workspace Overview uses the same Work rows with that
workspace's totals and pending decisions. Legacy Results and briefing links
open Receipts, and legacy briefing dates carry forward. An item preview keeps
its exact connection, Context and Work identity in the URL. Result links keep
the exact owning Context and version. Activity can filter result history.
The directory and Attention reuse the same authorized
row read, including nullable counts and a genuine request/result preview. A typed
owner-unavailable error isolates that owner; malformed or unauthorized result
reads preserve their canonical refusal rather than becoming empty content.

The Attention projection also lists each unread alert Message with its Context,
Channel, Message, preview excerpt and time. One notification coordinator per
connection reconciles the pending requests and unread alerts of that projection
as one arrival set and raises the system notification under the Instance popup
and sound settings, once per Message identity. Home uses Attention for current
pending decisions and unseen results. The period totals on Receipts use
recorded evidence in the selected display-zone dates.
A pending question or approval is listed under the Context that raised it, named from the directory or, for the Personal Agent and any Context the directory omits, from the Attention read itself; a source is called unavailable only when no title exists. An answered choice question states the chosen option label or the text given in Activity, taken from the request's options at projection time.

The Host query authority serializes Directory and Attention row construction and
retains one completed row per available owner and current-state cursor. Every
read reauthorizes the owner, checks its current snapshot and resolves canonical
pending requests through their actual owners before reusing a row. Cross-owner
lifecycle and availability changes therefore remain visible even when the
receiver's cursor is unchanged. Removed or unavailable owners release their
cached rows; cancelled or failed construction publishes no partial row. Failed
Execution summaries and current result heads belong to that same row projection.
Result attachment metadata comes from the authorized immutable ResourceRecord;
content reads verify the bytes on a worker thread. Progress constructs CodeRun,
result and recorded Work-mutation associations once for its snapshot and projects each
WorkItem from those indexes.

Receipt reads derive a directory from the authorized current Context and its
indexed Work facts. The delegation anchor, a directed person-authored
Message, anchors a delegated WorkItem's receipt. A WorkItem from `work.create`
contributes to a receipt when the CodeRun that created it identifies one
receipt owner. Per-item accounting assigns each exclusive Inference, CodeRun
and charge once. The remainder holds unassigned and shared evidence. An item
detail looks up its own Message identities and uses indexed CodeRun intervals
between the recorded facts. Opening a paper does not page the workspace
Activity feed.

The conversation reader observes the receiver Context's canonical progress and
its channel's event stream. A nonterminal Channel flag does not establish an
executing phase or a Channel-specific execution. Execution/waiting/settlement presentation
retains that owner. UI CodeRun references open the exact recorded CodeRun in a preview;
direct CodeRun body links remain valid Records destinations.

Conversation sends retain one frozen snapshot and mutation intent for an uncertain-outcome retry, including already uploaded attachment references. A send dispatches immediately; there is no undo window, and only canonical Channel Messages display message content. Sending and receipt-confirmation are non-message status until the exact returned MessageId appears in the existing stream/page projection. Equal-text new sends remain distinct intents. Pending attention requires the request’s canonical awaiting-response lifecycle and excludes exact replies already observed.

Each delivering Context has one result series per canonical actual file path.
The head version controls list ordering and the unseen mark. The version
identity opens exact bytes and the series identity records the highest
version opened. WorkItem completions retain their exact version references.
