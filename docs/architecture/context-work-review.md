# Context work review

## Responsibility boundary

Work review presents live Context work and frozen execution evidence. Selection and
history belong to the [Dashboard state model](dashboard-state-model.md).
Canonical execution, communication, filesystem, Plugin, and Settings services
remain backend authorities; the browser renders their Dashboard projections.

## Product containers

`AppShell` installs one `PersonalProductShell`. `PersonalWorkspaceFrame` owns
chrome, navigation, and compact drawer behavior; CSS media queries, not a
measured window width, decide when navigation moves into the drawer. The
sidebar ends with one `PersonalSpaceCard` Settings target. It names the connection,
shows its observed status and a reported quota percentage when available, and
reveals the actual quota windows and reset details on hover or keyboard focus.
Unavailable quota never becomes a fabricated percentage. `ProductPage` owns content measure and insets
through shared tokens. In a Work, `WorkLocation` shows the page's parent path.
The shell has no shared title or browser-history toolbar. Each page owns its
single title. The Agent chat (`shell/AgentPanel.tsx`) occupies Home while the
workspace directory is empty. When the first workspace appears on Home
(`shell/useHomeSwitch.ts`), the same conversation moves beside the briefing
with its draft and reading position. A view transition raises the briefing
8 px as it appears. Without the View Transition API the briefing fades in,
and reduced motion switches instantly. Pin and
archive controls live in the workspace head and directory; metadata editing
is inside work. Ordinary and pinned workspaces share exact Connection/Context
selection semantics.

On a wide screen the page and the column are two sibling cards: rounded, bordered
surfaces on the sidebar's warm surface, each inset by one gutter from the
window's edges and from each other; the page keeps that gutter while the column
is closed and clips its content to its corners. Compact screens keep the page
edge to edge. One toggle, the panel icon, opens and
closes the column from one screen position: in the page's top corner while the column is
closed, as the column header's close control while it is open; it carries the
unread mark of the conversation it would show. On a wide screen the column opens as it was left, open with no stored choice. On a compact screen the sheet starts closed and opens only when the person opens it or asks for a conversation, so it never covers the workspace tabs or Home rows unasked. The
gutter left of the column is a divider that resizes it between 320 and 720 px while the
page keeps at least 600 px; one width serves every page, and a double click
restores the default. At 700 px or less the column is a bottom sheet over the
page, dragged taller or shorter by its handle and closed when dragged below
140 px. A conversation request closes the compact navigation drawer without
changing the selected work.

The column talks to the Agent of the page being read: a workspace page, its
executions and its app page address that workspace's Agent, titled with the
workspace name. Every other page addresses the Personal Agent. Where a
workspace's Agent applies, the title is a selector listing the Personal Agent's title and
that workspace's title, with the current one marked; the choice resets when the
page's Agent changes. A name too long for the header truncates and shows whole in
a tooltip. The header always states the Agent's status once its progress is read,
idle and an unnamed wait included. From the moment the person sends a message
until the progress shows what it started, the header reads working, following the
composer's own send. The full-page conversation shows the header once a
conversation has started. With several channels the header adds a
conversation-history button beside the close control; it holds no overflow menu.

Every Work page, Inference, CodeRun and WorkItem page starts with one `PageHead`: the
subject's title and status. The Work head adds the workspace's instructions,
clamped to two lines with an expand control, and one labelled actions menu. The
status line is a fixed template over recorded fields
(`domains/personal/pageStatus.tsx`): a phase, an optional recorded reason and
recorded measures. In a Work it says what the workspace is doing: Running with
its current WorkItem or the title of its running CodeRun and its duration,
Waiting with the `waiting_for` object a WorkItem declared and since when, Needs
you with its question count, Failed with its cause and time, and Done only when
nothing is live or pending, the workspace is not paused, waiting or failed, no
subscription the Agent registered is active, and at least one WorkItem is
recorded and all are settled; no result is required. Otherwise it says Not
running with what is unfinished, or No work yet. A Done workspace reads idle in
the Home lists. The overview labels the WorkItems as Agent-recorded: completed
items are declarations, completion conditions are authored criteria, and
submitted resources do not imply independent verification or user acceptance. A
workspace without a recorded WorkItem explicitly leaves its remaining work
unknown. Each waiting WorkItem row states only its own declared `waiting_for`
object and that object's current state, never another item's subscription; the
declaration clears when the object ends. Item details expose
linked record previews and their original message navigation; unavailable records
remain visibly unavailable. A cancellation record with a note opens the original
full note in the shared document dialog from Activity. The
dialog preserves its recorded time and related plan entry without changing list
row geometry or presenting the historical note as current state. Records without
a cancellation note keep their normal direct navigation. Inference and CodeRun evidence uses full recorded dates, while result
times remain submission commit times. Snapshot observation times do not stand in
for the last progress time.

An Inference that continues after the context filled carries
`first_inference_id` in its Dashboard summary. This names the first part of
that request by its public address. A retry, recovery or Maintenance has its
own identity, even when it inherits an earlier input. Activity folds the
parts visible on one recorded day under the latest one, with each part's
status and link. Diagnostics numbers parts from the complete Inference list
while keeping each measurement, time, page and link with its own Inference.
Request and turn detail name known prompt sections in the reader's language
and show an unfamiliar section under its recorded name. A repeated sending
of the same purpose and turn is numbered among the requests loaded so far.

A failed Inference's Dashboard summary carries a `failure_cause` derived from its
recorded failure origin and category (`limit_reached`,
`model_request_failed`, `environment_failed`, `workspace_folder_missing`,
`runtime_fault`, or none when no origin was recorded). Work that
cannot start because its workspace's existing folder is gone records the
`workspace_folder_missing` category at that boundary. A `limit_reached`
summary also carries `failure_limit`, the limit its failure recorded
(`no_progress` or `context_window`). A WorkItem its owner cancelled with
`result="failed"` is the Agent's own failure statement: the Overview and
conversation quote its note. The status line, Overview failure card, Home row and
conversation notice phrase that classification, and a recorded limit by name,
in the reader's language. For system failures the bounded, redacted line
from the recorded diagnostic, or a model failure's labelled facts, stays in
their technical details. A missing folder's card names the folder to put back
and offers Try again, not Model settings. Both failure cards offer the diagnosis
archive for the exact Inference, including the full redacted failure record. The
conversation draws a card for every Inference that failed for good, inside the
scrolled flow directly after the newest Message that Inference claimed,
whatever later Messages and Inferences do. The channel stream restates a
Message when the Inference that claimed it fails, so a card appears without a
reload. The card of the Context's latest failed work also follows the newest
row while its Message is not loaded. Only that card offers Try again, because
the retry control accepts only the Context's latest failed work; every card
keeps See details and the diagnosis archive. A CodeRun that fails wakes the
model that submitted it and is not a failure of the workspace.
A Context whose observers stopped reads Unavailable with its recorded reason.
The workspace head is followed by Overview, Activity, Files, Triggers,
Applications and Settings navigation in a row that scrolls sideways when labels
cannot fit. Main views share the Work column, and the conversation can open
beside it. Inference, CodeRun and WorkItem pages have no tabs. ProductSection owns
section title and metadata.
ProductSubsectionHeading owns nested section roles. Domain renderers retain
their own Markdown, code, chat, and Plugin typography. No broad descendant
heading or paragraph rule skins embedded content.

Empty, loading and dialog surfaces follow one placement rule. A region's
empty or loading state sits in that region's canvas with a shared minimum
height (`--loading-region-min-height`); a section's empty note is one inset
line under its heading. Modal dialogs anchor at `--dialog-top-offset` from
the top rather than centering, so a dialog does not move as its body loads.
A WorkItem settlement carries its title, the delegation it answers, and the
result versions it recorded. Its result count comes from committed
publications. Adjacent same-day reply Messages without other effects fold into
one expandable reply row, each opening the CodeRun that sent it. Activity
includes a Conversation replies filter.

**One record of a job.** A Work receipt reads the evidence attributed to its
Work item. It selects requests and answers, declared `waiting_for` objects and
their ends, event firings, result submissions, and the settlement of the
WorkItem. An open WorkItem waits on the person while a card it declares with
`waiting_for` is unanswered, or one asked by a CodeRun that serves only that
WorkItem: it answers the item's delegation or has changed the item. Any other
card waits on the workspace alone. Ordinary CodeRuns between two facts fold into one count row.
Consecutive firings of one subscription fold across the CodeRuns they
submitted into one row stating how many times, how far apart and how long the
work waited in all.
Collapsed, the record shows requests, answers, deliveries, the final stop and
every folded row; a record none of these name shows its latest row, so neither
the receipt nor its image carries an empty record. Every time on a receipt uses
one format, the reader's locale's. Every duration a person reads, on receipts,
record rows, figure tiles, Activity, the status line, CodeRun rows and dialogs,
Handle lifetimes, tool calls, the running clock and model failures, reads the
one span format of the reader's language in whole units; something that took
less than a second reads as under a second, never as zero,
and token usage abbreviates thousands, millions and billions the same way in
every language (2.9K, 2.9千). A figure's value never breaks across lines. A
receipt's CodeRuns, active time and model usage count the same Inferences and
CodeRuns: those whose recorded scope names its item. The receipt keeps
exact evidence links when it shortens a long record and opens Activity for the
full history.

**A failed CodeRun is not a failed workspace.** A CodeRun that failed woke the
model that submitted it, which went on; it is ordinary work. Overview, Home and
the receipt state a failure only when an Inference finally failed or a
WorkItem was cancelled with `result="failed"`. The failure is stated with the
recorded `failure_cause` or the WorkItem's note. Activity keeps every failed
CodeRun, and a WorkItem that was completed carries no failed mark. A CodeRun
settled `interrupted` by a process loss or Host restart states where it
stopped and which Operations are committed or unknown, never a failure
reason.

The Personal Agent displays **Perdura** when its stored title is the seeded
Personal title or is absent. When the person renames it, the overview,
conversation, authors, navigation and notifications use the current title.
Both locales display the same title. A workspace's Agent is named Perdura
wherever the Dashboard names it as a speaker or an actor; the page it appears
on names the workspace.

Beside the conversation's name, one status states what the Agent is doing from its snapshot: inferring or running code with elapsed seconds when a start time is recorded, needs you, waiting for a named subject only for a declared `waiting_for`, waiting for the model provider with its failed attempts while the live Inference's request is retried (`provider_retry`, read from the recorded retry diagnostics and carried on both the progress read and each directory item, so Home and the Work sidebar state the same wait), paused, and failed; an idle Agent states nothing, and an archived workspace states archived whatever it last recorded. The conversation footer takes its state from this same presented status, so header and footer never disagree. Reduced motion stills it. While Work detail loads, its page navigation and known directory title remain
visible with a named loading region. Missing titles never become opaque IDs.

Scroll ownership is explicit. A flow ProductPage owns its vertical scroll. A
fill ProductPage contains its region in its one canvas; Files, Settings,
or application content owns the scroll within that region. The retained conversation overlay owns its chat and independent history scroll regions.
The shell content does not add another scrolling viewport. Applications use
the available flex allocation, without a second viewport-height estimate.
At short viewport heights, fill pages use their outer ProductPage scroll and
let the head move away with the content; Settings and Files release their inner
scroll rather than leaving a narrow reading slot below persistent chrome.
Shared geometry, spacing, type roles, colors, borders, radii, and status tokens
live in `styles/tokens.css`; route-specific overrides do not redefine chrome.
The shell uses a warm light navigation surface and one white main canvas.
Neutral rounded surfaces group coherent content; their internal rows remain flat.
Deep ink green marks selection and active work; waiting work uses an outlined
slate marker, and needing a person or a warning uses amber.
Workspace menus use readable labeled actions and retain dialog ownership when dismissed.
Muted fills identify inputs and selected controls. Body, control and supporting
text have separate readable roles, with compact wrapping rather than smaller
text used to fit long facts.
Task descriptions, important states, settings explanations and permission effects
use the body text role. Concise dates, versions and ancillary counts retain the
metadata role. Decision source names are the source-navigation control itself;
the same owner is not repeated in an adjacent label and link. Choice questions
remain visible unless identical to the existing title or body, and still name
their option group. Permission provenance is stated once per owner group by the owner's name.

Attention lists, beside unread alert Messages, each failed send no inference has read yet, the latest Inference that finally failed, Personal's included, and each WorkItem its owner cancelled with `result="failed"` that the person has not seen. One rule decides it, and the directory row's failed count and the progress view read that rule; a later successful Inference leaves Attention. History retains their recorded facts.

Home groups open workspaces into Waiting for you, In progress, Paused and
Idle. Each state filter counts exactly the workspaces of the block it names,
and a listed workspace carries the dot its header and sidebar draw for the same
state. The oldest pending decision opens inline and the remaining workspaces
disclose their own decisions in place. A workspace whose work failed, the one
attention counts, waits for the person too, with a failed mark and its cause;
the Waiting on you filter counts it. A paused workspace is listed as Paused,
and its header says so, whatever its last execution recorded. In progress holds
working workspaces and those waiting, a timer included, with the waiting mark
and what they wait for. It shows the newest open WorkItem and the last
receipt line using the receipt's record formatter. Waiting for you holds the
WorkItems declared waiting on the person and the unanswered cards. Next lists
current timer subscriptions by next fire and can include workspaces from
another block. A subscription paused after failures states the pause
instead of a next fire and is not listed under Next.
Next and Idle start with five rows. Search and state filters replace the
blocks with workspace results, and search can explicitly include archives.
Unread result heads link to Receipts.

Home asks the workspace directory for its optional read model. It uses the
same authorized Context snapshots and period accounting as Dashboard Attention
and Receipts. The ordinary directory does not compute these fields.

Global Receipts selects a day or range in the display time zone. Applying
dates resolves inclusive `since` and exclusive `until` bounds. Work appears
when the range contains its CodeRun or Inference activity or a receipt event. A row reports
the item's CodeRuns, active time, and inference cost inside the range. All dates
covers the item's whole life. A CodeRun counts at settlement, active intervals
are clipped to the range, and inference cost belongs to its settlement time.
The header uses the same active-time measure and also reports CodeRuns, cost,
messages received, and questions answered. Every source the header counts is
listed: the Personal Context is a group beside the workspaces, and a Context
whose Inferences no Work item owns, such as Personal answering a request itself,
lists one Conversation row with that part's active time and cost inside the
range; it opens that Context's conversation. Message and answer cells carry the
dates into Activity. The calendar marks days with records. Unavailable
sources keep their coverage notice.

Confirmations render the shared `PendingDecision` form directly against its exact Connection, Context, Channel and Message. Optional comments start closed. Long request text can be disclosed independently of its response form; body length does not prevent answering. Source identity and required response validation remain visible and active. Non-secret response drafts live in one transient API-object-scoped store keyed by that exact identity, surviving harmless refresh and navigation; success or a canonical settled lifecycle discards them. Secret values remain component-local and clear on unmount. Source links open the recorded owner without inferring a parent workspace.

Before the first message, Home shows a headline, editable composer and four
requests from `personalStarters.tsx`. Selecting an example focuses the default
Personal conversation and adds the request to its draft. Sending remains a
separate action. From the first message until a workspace exists, the
conversation with its status header fills the main canvas. Deliberate workspace creation stays in the sidebar. The Work
heading opens the existing directory, whose active and archived views retain canonical
lifecycle ownership. It has a separate creation control and no duplicated local archive
menu. Product navigation never creates sample workspaces or results. With workspaces
present, Home shows workspace rows beside the Personal conversation.

Every workspace tab shares a header with the title, the conversation's Agent
status, the instructions with a one-line preview, and workspace totals. Its time is the
workspace's active time summed over its Contexts, the figure its Home row
states, rather than an elapsed time that keeps growing while it is idle. Overview
(`WorkspaceBriefing`) shows one pending decision at a time and a searchable
Work list. Its rows open receipts and the files recorded by Work completion.
Overview and Receipts show an empty mark for time and cost when a Work row
has no counted CodeRuns, measured active time, or charge. Activity retains the
underlying records.

A workspace with no instructions and no WorkItem offers an instructions field
whose Start is the ordinary instructions edit. The failure card states the
failure's cause, links to model settings, and See details opens the failed
Inference's records; Try again calls the Context's retry control with its
current control revision and posts no message; the new Inference reads the
committed context, and Try again is not offered for a WorkItem the Agent
cancelled as failed. A
result card excerpts its report without a leading line repeating its title and has no
summary field of its own; a JSON result keeps its field display. A submission row uses
the full card width: title and version, the excerpt or fields, the files, the source and
the commit time each wrap in that order.

A record row leads with a trusted package name when the recorded package carries one,
otherwise with the object's localized kind, and with the localized action or outcome.
The package slug, any version or digest the fact actually records, and the verbatim
reason stay in expandable technical details. The Activity page keeps the earlier
facts and narrows by work, executions, decisions, triggers and conversation
replies. CodeRuns keep the title their submitting model wrote.

Activity exposes execution facts, Context events and recorded Work. Its date
filter uses the shared calendar and adds All dates. Triggers lists the rules the
Agent registered with their recorded name or source kind, status, schedule,
next fire and an execution summary. Each row opens its rule detail, and a rule
link on Activity opens that detail on Triggers. With no rule, Triggers says how one comes to exist instead.

Files names its location once: the root dropdown, which offers exactly the roots the
backend returns, each with a one-line description, followed by a clickable path and the
entry to the workspace's memory, which opens on Files.
Workspace Settings holds only settings: General shows the language and time zone fields.
It has no permissions page: the sandbox mode and approval policy are instance-wide and
live on the Instance Permissions page. The workspace head's one menu holds rename, edit instructions, pin, archive and applicable
pause, resume or cancel; the title and instructions are edited where they are read. The title
uses three default lines with accessible full-text expansion; editing retains the
complete title. Contextual menus use the shared anchored popover while confirmation
state stays mounted outside the conditional panel.

A WorkItem opens in the shared detail dialog (`ContextWorkItemDetail`) over the Work,
headed by its title and phase, with its `done_when` conditions, its delegator
and original request, its `waiting_for` object, its child delegations,
submissions, attributed CodeRuns and activity. Rules render on Triggers
(`ContextTriggersRoute`): each Agent-registered rule is one row with its
recorded name or source kind, status, schedule, next fire, and execution
summary, opening `ContextEventDetail`; internal runtime subscriptions stay out
of the actionable rule list. A repeating interval states its elapsed duration
in hours, minutes, or seconds. Twenty-four hours and one hundred sixty-eight
hours stay elapsed hours; they are not a calendar day or a fixed time of day.
The exact second count stays in the source record.

Applications render the selected application in place through DashboardFrame;
a dropdown switches between several and an explicit action requests a new
one. An unavailable application states its recorded reason where it would
have rendered. Home and Results share submission presentation with recorded
commit time, version, text and resources, separately from independent
verification; a Results row names its producing execution. Files lists names with
recorded size and modification time.

Activity (`WorkActivityRecords`) presents recorded work facts and execution
evidence newest first, grouped by recorded day. Every row of the shared
`ActivityFeed` is one line: time, owner where the feed names owners, the
content with its note, and a CodeRun's duration or ending at the end. A permission
reason and package identity that the line does not show open under that row.
Adjacent reply-only CodeRuns on the same recorded day expand to their
recorded titles. Adjacent same-day firings of one subscription, with the code
or Inference each firing ran, fold into one row that states the source and the
number of firings and expands to them. An Inference the Runtime admitted for
Maintenance is named as context maintenance. Other facts keep their own rows. Global and workspace navigation
use the same Activity name; execution rows identify their technical record in
secondary metadata. Backend records and Inference/CodeRun detail retain their own
canonical chronology. A newly entered activity route starts at the top of its
owning ProductPage, which remains the single vertical scroll owner. Live
projection hints refresh the head and catch up missed pages while loaded older
pages retain their frozen cursors. Refresh preserves an older visible record
and offset without following incoming activity. The explicit latest button
returns to the top and shows the new-record count. Mounted previews retain
the origin's filters and reading position; no cross-route position ledger owns
ordinary route entry. Two controls narrow the feed: on a workspace the shared
calendar, globally a recorded-time range (today, seven days, thirty days, all),
and a type (all,
work, plan, executions, events, results, decisions, conversation replies, and on a
workspace Inferences). Changing either starts a new
page sequence. A sentinel below the feed requests the next older cursor page
once when it comes into view and states when no page is left. An Inference opens its
read-only record and a CodeRun its CodeRun page; associations with WorkItems and events are
read on those detail pages. Work directory cards aggregate the existing
Context directory; an open Context is distinct from an active execution. Unavailable
counts remain unknown rather than zero, and the personal Context is separate
from work. Running durations in Work heads, Inference and CodeRun rows and directory
cards share `RunningDuration`: one client timer advances server observation time
monotonically each second, corrected by each snapshot and its local receipt time.
Only duration leaves subscribe; settled durations retain recorded measurements.

Every surface names a CodeRun by its short `r_` id and the `title` its
submitting model wrote, and an Inference by its id and the inputs it claimed.
Inference detail is read-only Dashboard evidence: claimed Inbox inputs, frozen
authority, the prompt revision it rendered, its CodeRun submissions and usage.
People cannot rename a CodeRun. Context title editing uses the shared Context
rename authority on both planes and the SDK. The Overview instructions use the
same metadata editor: an open live Context PATCHes `instructions` through that
contract, and the revision reaches the Agent as an Inbox input. An untitled
Context shows its clipped instructions; manual titles are never overwritten.
WorkItem state and current execution status are separate projections. Replies
do not settle a WorkItem; only its owner's `complete` or `cancel` does.

History scopes use the backend activity query authority: global, exact work,
WorkItem and event. Work dynamics projects immutable Work Messages, interaction
facts, submissions, event occurrences and failed/cancelled/interrupted CodeRun
settlements. Ordinary CodeRuns have a separate execution filter. An Inference
whose code is listed is opened from the CodeRun's Run details; it has its own row
only when it failed, was cancelled or ran no code. The Inferences filter lists
every one.
Work changes retain their recorded Message identity and optional CodeRun
provenance; associations come from canonical Work identities, CodeRun tool
attribution and submission references. Missing historical evidence stays
unavailable. A plan filter selects recorded WorkItem changes. A declared
`waiting_for` is the evidence for a waiting row. Raw records are read through
their indexes, paged by the cursor.
Optional `since` and `until` bound the query by
recorded time before paging; a continuation cursor repeats the bounds of its
first page. The frontend appends cursor pages and starts a new sequence when
the scope, filter or range changes; it does not assemble a global history
from independently loaded work pages.

Global daily updates group the loaded canonical records by workspace and show
the newest decision, progress change, submitted result and recorded failure
when available. Recorded time, then source sequence, selects each category;
loading an older page cannot replace its newer fact. The shared ActivityFeed
retains exact evidence links and request attribution. Full Records keeps all
loaded facts and its original pagination and reading behavior. Daily updates
start at the top, with continuation below their groups.

## Work, conversation, and files

A WorkItem dialog shows its conditions, prerequisites, results and recorded CodeRun links. CodeRun titles come from paged activity; missing ones remain absent. Canonical code, tool attribution and exact message evidence belong to the shared CodeRun detail. Message evidence opens the recorded Channel and Message in their actual Context in the single rail. A source modal detail closes without replacing the work body or its
ordinary evidence focus. CodeRun activity opens the exact Context/CodeRun pair
as Records body content, with an explicit return to the Inference that submitted it.

A red dot marks a workspace row while its directory entry states unread messages, and the chat toggle while the conversation it would show has unread messages. Every count derives from the one read cursor. A conversation advances that cursor through a Message once the Message has been in view for about one second while the page is visible (`useSeenMessages`); opening, scrolling or focusing the composer reads nothing. Answering a request advances the answering reader's cursor through that request, so the overview card and the conversation card read the same Messages. Opening a workspace from the sidebar while its directory entry names a first unread Message opens the workspace with its conversation in the chat column, in that Message's channel. Arriving at a conversation with unread Messages locates its first unread Message and draws a new-messages divider before it, fixed for that arrival, and marks the Messages still unread. Global Activity includes the Personal Agent as an owner and omits its opening fact.

Home and Work rows show unread messages and unseen results independently. Text
and media sent to the person count as messages, including messages with files.
A completion supplies the result version shown as a deliverable. A child
Agent's automatic close waits while a message the Agent sent is unread.

The chat column has no picker of all workspaces. Decision links, WorkItem
Message references and incoming conversation URLs open the column on the exact
connection/Context/Channel and Message; a workspace's also shows that workspace
in the center unless it is already shown, and the Personal Agent's leaves the
page where it is. Only one conversation is mounted; each conversation's unsent
text is kept in this browser per conversation, so switching, closing or
reloading never loses a draft. The Personal Agent's chat is presented inline
only for first use and otherwise in the column. Both share the sole ChannelChatSurface, ChannelFlow and
reply-thread renderers,
virtualization, drafts, attachments, read cursors, and typed interaction cards.
`ChannelChatSurface` composes the flow viewport and composer hooks;
`ChannelComposer` owns the composer markup, `LocalSendRow` renders queued sends,
and `channelComposerModel` owns their shared values. Activity fact projection
dispatches to named Inference, CodeRun, creation, submission, interaction and event handlers
in `perdura.app.context_activity_projection`.
A Message's attachments render between its sender and its text bubble as objects of
their own: an image as a tile at its own width up to 220 by 220 px, and a file as a
block of icon, name and type up to 340 px. A Message without text draws no bubble.
Channel identity, author origin, and the Inbox claim are separate facts.
Execution events do not become synthetic Channel messages. Instead, a
conversation opens in view-only **Conversation only** density and lets the
reader switch to **Full detail** (`FlowDensitySwitch`, never persisted in the
URL or across sessions). Conversation only reads
`GET /ui-api/v1/contexts/{context_id}/channels/{channel_id}/messages`; full
detail reads the dedicated
`GET /ui-api/v1/contexts/{context_id}/channels/{channel_id}/activity`
(`DashboardChannelActivityPage`), which merges `MESSAGE` and channel-scoped
non-maintenance `CODE_RUN_RECORD` rows in `(recorded_at DESC, object.number DESC)`
order using a bounded two-stream cursor so each page reads `O(limit)` rows
regardless of history depth. CodeRuns belonging to another channel or an
unrelated subscription stay out of the channel's activity stream. Each CodeRun
record projects its total AST-extracted `head_call`, required `wake_kind`
(`message`, `subscription`, `code`, or `maintenance`), `namespace_change_counts`,
each operation's `external_effect` flag, and server-computed `group_duration_ms`
only for closed contiguous execution runs where every member is settled and
measured; the browser performs no arithmetic on server facts and omits the group
duration when the server leaves it absent. The `channel-activity` query belongs
to both `code_runs` and `conversation` projection families so starting or
settling CodeRuns that post no message appear and update live without reload,
while head catch-up and displacement archiving preserve loaded older pages
without gaps or duplicates. In `ChannelFlow`, neighbouring CodeRun rows between
messages collapse under one `ExecutionGroupHead` (collapsed by default, opened
by click or keyboard, and virtualized row-by-row through the same flow window
when open), with distinct aggregate status marks for done (`✓`), running (`◐`),
interrupted (`!`), and failed (`✕`). Each unfolded `FlowCodeRunRow` shows its
status mark (green `--status-ok` when succeeded, never overridden by external
effects), wake icon, recorded title or explicit absent headline (**Not recorded**
/ **未记录** without promoting the head call), leading call on the same line,
first line of the recorded error on failed or interrupted runs, neutral internal
call counts (`calls`) versus warning-marked external-effect counts
(`operations`), duration in the shared span format, and detail affordance
opening `CodeRunDetailDialog`. Consecutive silent CodeRuns fold into one
non-interactive count row; CodeRuns whose namespace counts were not recorded
remain unfolded with an explicit unrecorded chip, and maintenance runs stay
hidden. Work attribution
continues through the existing Agent WorkItem scope; selecting work in the UI
does not add message metadata or automatically inject Context text. Event detail uses a name and status header, then one column for the schedule,
the action once, execution evidence, and navigation. A long action expands and
collapses in place; the original body is not copied, and message prose is not
presented as program code. The default detail states the recorded fire count,
last firing, and source readiness, and links to the bounded Records history.
It does not walk Context event activity. A selected activity still renders that
record with EventFireRow, including a recorded error. An active source that is
starting or unavailable states that readiness and is not described as an action
failure. A stopped or exhausted rule does not demand a running source. Raw
identifiers, source parameters, and the fire limit stay in a disclosure, reusing
the source-parameter formatter and keeping exact seconds. Exhaustion and a
failed source stay visible with the status. It uses the canonical event rule
and cancellation API. The activity API is read only for a selected record.

Files retains the sole FileBrowser and file-content renderers. Tree selection
is addressable by root, mount, and path. Host directory picking uses the
Dashboard mirror of the existing directory service. Mount writes use Context
revision and the existing mutation-intent boundary. File permissions are
managed through Files/Mounts; Settings does not introduce a second file
selector authoring mechanism.

Applications mount only a real Context application descriptor through DashboardFrame.
The Instance Plugin catalog displays manifest UI declarations and offers an
explicit Context/application destination. It does not borrow the personal
Context or create an ownerless Bridge preview. Context Plugin bindings and
configuration live in the same Settings navigation, clearly separated from the
Instance catalog by scope. Frozen execution configuration is static.

## The job receipt

The workspace Overview and global Receipts use the same compact Work rows. A
row opens the receipt and links to the exact delivered file versions. The
receipt's unread mark compares its latest attributed record position with the
last version the operator opened. The Instance remembers that version across
Dashboard sessions. Reading the list or opening a file does not acknowledge the
receipt.

A Work row opens its receipt in English or Simplified Chinese (回执), including
after the workspace is archived. The preview shows its outcome and totals
under the title, followed by the WorkItem's task, pending decisions, recorded evidence
and delivered files. The paper scrolls when it is taller than the window. Esc,
a click beside the paper or the close control dismisses it with focus returned
to its opener. The summary follows
the delegation to its anchor, the original user Message in Personal, and
reads the directed user text and timestamps from that Message. Without an
originating text message, the receipt uses the WorkItem's task and creation
time.

Totals are the job's active time, the time its Agents spent executing and the
same figure its row in Overview and Receipts states, CodeRuns, model tokens in and
out, and cost.
Cost distinguishes billed, estimated, subscription and unknown amounts. An
unpriced job, and any figure with no measured usage, states that its cost is
unknown rather than a billed zero. A receipt whose item no CodeRun measured
says so for its CodeRuns and model usage instead of printing zeros. The outcome is one of delivered,
needs you,
running, waiting, or not finished; a not finished job states its recorded cause,
and a paused or archived one says so.

A tab, the paper view and the Share control read one list of lines
(`receiptModel.ts`), so the text and the image carry what the receipt shows and
nothing else. Share offers copy as image, save as image, copy as text and, where
the browser provides it, the system share sheet. The image is drawn on a canvas
from those lines, in the paper's own light palette whatever theme the page
shows; the receipt adds no image-rendering dependency.

When a workspace stops working while the Dashboard is open and it needs the
person, failed, or went idle having completed a WorkItem with a new result, a small ticket naming
the workspace and the outcome appears once from the top edge; opening it opens
that receipt. Reduced motion shows the ticket, the paper and the stamp without
movement.

## Inference, CodeRun and recorded namespace

An Inference page shows its claimed Inbox inputs, the prompt revision it
rendered, its CodeRun submissions, its text (recorded in the Agent's own
context and sent to nobody), start time and token measures. Frozen
configuration is read-only evidence. Context controls and WorkItem results
stay with their own projections.

Records renders the CodeRun detail in the work body, independently of the
conversation rail, reading native summary, detail and workspace-evidence
queries by exact CodeRun id. The CodeRun page heads it with its `title`, its
`origin` (inference, subscription or maintenance), its settlement state
(`succeeded`, `failed`, `cancelled`, `interrupted` or `needs_decision`) and its
timing. The body then shows code, the value summary, output tails, the
traceback, state changes, Operations with their terminal states (collapsed),
recorded file touches and the variable observation at its settlement. A
changed Variable shows its previous and current values. An interrupted
CodeRun shows the line it stopped at and what it was waiting for.

Inbox inputs render their exact recorded content, including data,
metadata, and the backend's recorded display time. Missing
structured recordings are explicitly unavailable. Full Context remains the
verbatim Provider input and is not a fallback parser for missing structured
fields. Each invocation retains its invocation_key, source attribution,
duration, outcome, argument excerpt, and result excerpt. Repeated tool names
remain separate rows. Cut excerpts render as recorded; complete excerpts use
the existing RecordedValue renderer.

The code gutter shares CodeBlock and attributes artifacts to their recorded
source lines. A recorded executed-line boundary marks what ran without
inventing execution below it. Workspace evidence joins touched paths and
captured whole-file changes through the single canonical projection; a write
that was not captured does not gain an invented diff.

An Inference's prompt is shown by its five sections: system, standing
context, work history, tail and current state, each from the revision it
rendered. Observation shows the recorded Functions and Variables with their
counts, measured memory, and shared entry grammar; each name states its type,
short value, the CodeRun (id and title) that last wrote it and when, and
whether running code is writing it. A Handle is a Variable whose value is a
Handle and uses the existing Handle renderer. Prompt composition uses recorded
character counts and Provider-reported token measurements where available.

One namespace row holds the live observation. The settlement stream records
only changes, with a whole observation and write counts in place of the
delta at the first settlement and every 32 settlements thereafter. A read
of the settlement and its predecessor uses at most 33 entries in one indexed
query. Live inspection resolves current Handle states. Historical inspection
uses the recorded states. The Changes tab compares adjacent observations for native CodeRuns. When the read cannot reach a whole, the tab reports missing variables and the detail still shows code and output. Variable lifetimes count observed value changes including the
initial binding, and show removals at the settlement that recorded them.
Function citations retain the CodeRun that defined them.

For a released Step, the Changes tab compares the namespace in the model
request (`syscall.requested`) with the observation in `step.exit_recorded`.
The historical namespace shows the latter. Both are read on demand from
the original log, using the archived request and settlement identities.
A missing request or one belonging to another Step leaves no recorded
namespace or prompt for that Step. The
Step exit reader resolves its bounded observation delta chain.

## Settings and diagnostics

Settings reuses the field/control registry and shows exact Context revision
origins. A field row is one line: label, origin and control, with booleans as
switches and numbers in a fixed-width field. A field whose declaration names
`depends_on` is indented under that field and disabled while it is off; the
dependency is declared with the settings field and projected in the settings
DTO, not inferred by the browser. Context Settings opens with the responsible
Agent's recorded configuration, the Context's events and its Memory, before
the scoped sections. Live Context permissions, secret decisions, resource grants, and Plugin
configuration use their canonical revision-aware commands. Frozen execution
settings are a read. Materials contains the existing Files browser, mounts, semantic Memory index
and actual published exports. Files and semantic Memory retain different read
contracts. Memory/export access is managed beside that actual resource; Context
access remains work permissions. One revision-aware resource grant editor fixes
its source and resource and chooses recipients from the authorized directory,
preserving unrelated grants. Ordinary file access keeps its existing mounts and
permission authority. Resource sharing is source-owned and explicit; it is not inferred
from ancestry or copied into a frozen execution authorization surface.

The CodeRun dialog names a CodeRun by its title and short id; a short read around it answers its neighbours in submission order, so arrows and the picker cross Inferences. The code stays on the left, above the tabs at a compact width, and the right holds Output, Changes and Details. Details states the Inference or subscription that submitted it, its tool calls, each locating its source line in the code, and the names it wrote; files and the technical identifiers stay collapsed.

Permission review is one list per File, Network and Tool: each rule states its effect, object and any matching a reader cannot see, inherited rules name their owner and are not editable, then the unmatched default and adding a rule. Edits save at once; the revision stays the concurrency token and a conflict offers a reload. A declaration row is not an operation-independent authorization result; the canonical resolver retains permission precedence and mandatory constraints. Resource sharing remains beside its actual resource.
Operation and typed path scope lead each rule; regular expressions remain explicitly labeled as expressions, never inferred folder guarantees. Default behavior is labeled once. Frozen execution snapshots offer no mutation controls.

Notification popup controls require a confirmed local permission grant before selection. An unavailable device shows an unchecked disabled control and local authorization or recovery guidance without changing the shared Instance preference. Permission is requested from an explicit operator action, never from an arriving request. The popup switch and its granted on/off note read the same preference: the local value when set, otherwise the effective value. A settings action sits with authorization and recheck. The packaged macOS shell reports its settings capability and opens the system Notifications pane, where the person selects Perdura. Unsupported clients keep manual instructions and recheck, without an inoperative open button. Neither the action nor a failed launch writes the Instance preference, and the page does not claim to have read an OS master switch or Focus state. Sound previews and notification clients release their owned audio context and gesture listeners on teardown.

Settings uses one permanent desktop category rail and the shared compact category picker. Each category has one content heading; search retains exact field and group navigation without a second page-directory observer. Model registry editing precedes subscription import and optional usage/alert details. Instance Settings exposes native System, Usage, Attention, and Traces
operator diagnostics. Context and execution diagnostics preserve their exact owner;
an execution record opens the same CodeRun and Inference detail. The Recorded messages
reader pages canonical Message history for an explicit Context or Instance,
including complete metadata and data, without a second event database.

## Validation authority

The complete frontend build and Vitest suite remain release gates. Native
AppShell, URL/navigation, Context query, Files, ChannelFlow/Thread, Settings,
Plugin configuration, and diagnostic suites protect public behavior.
The CodeRun detail tests retain the complete rich recorded-evidence
contract; `ContextWorkItemDetail.test.tsx` protects WorkItem review and exact
CodeRun navigation. The namespace and `RecordedMessageHistory.test.tsx` tests
traverse their actual generated HTTP paths.

Browser geometry tests use the shipped stylesheet and real shared containers,
including compact widths, long titles, Settings scroll ownership, Conversation
composition, CodeBlock and prompt composition. Source/style reachability and
fixture-DOM mirror checks remain independent authorities. Actual product
captures at wide and compact widths are inspected against the accepted visual
input; component fixtures do not establish real Host integration.


An open Agent overlay preserves the main canvas width. At compact width, navigation
uses its independent drawer and the conversation fills the compact work area. CSS owns that allocation for
both client rendering and the existing server-rendered geometry fixtures.
Permission declarations show readable effects and objects; exact selectors and
canonical audit data remain in details.

The compact conversation overlay and AppDialog share one modal focus boundary.
The topmost boundary owns Escape, focus containment and background inertness,
including registered portaled popovers; closing restores focus to a surviving opener.
Desktop conversations remain nonmodal so the page and navigation stay usable.
The conversation remains mounted rather than being moved between containers.
First use explains Perdura through its introduction and examples, without a permanent introduction page or sample workspace.

Permission editing retains local drafts across failed reads and writes. Explicit
reload replaces a draft only after a successful canonical read and names its
discard effect. Clean reads and successful saves have distinct states. Typed
revision conflicts block stale saving; unknown-outcome retries retain their
mutation identity. Inherited source names use the same connection's canonical
directory or Personal identity; unavailable names remain unavailable, while exact
source identity and revision stay accessible in details.

Desktop directory cards keep a consistent ordering of title, instructions summary,
canonical dynamic summary, observations and footer. Their regions follow actual content, with
footers aligned within each desktop grid row rather than fixed empty preview
reservations. Compact cards use the same content-driven sizing. Directory timing
labels distinguish the running CodeRun's start from the last settled CodeRun.
Title and instructions clamps and the compact breakpoint
are declared in `apps/dashboard-web/src/styles/domains/personal.css`, with complete
content in work detail. Unknown counts remain absent rather than being represented
as zero. In the compact layout the open conversation fills the work area; closing
it restores the same selected work and focus. The header keeps the Personal Agent's identity and essential controls on one row. Compact screens omit expansion because the
conversation already fills the viewport.
The anchored composer owns adjacent factual status.
A pending approval is one card. It names the object, the access, the owner,
the workspace that asked, and how long a grant lasts. A sandbox leaving card is
titled with the one action and shows its exact object: a command with its
directory, identity and reason, a file with its path and access, a web
request with its method and URL, or a file watch with its folder and what
Allow once covers for it. It offers Allow once, allow for this workspace,
allow and never ask again, and deny with a message to the Agent; the two
lasting choices carry a scope picker, and a `shell.sudo` command offers only
Allow once and deny. Unanswered leavings of one CodeRun gather on the first card as
a checklist whose unticked items are denied. Always allow keeps a file, network,
plugin, or execution leaving on this machine until an operator revokes it, and
keeps an account, conversation, or other workspace object with the workspace
that asked. A recorded refusal
appears on the same card with the workspace that recorded it. Allowing replaces
that refusal. A wider rule says so before it can change. Keep blocked stops the
attempt and does not ask again for that operation. A sandbox leaving that is not
asked automatically says the attempt already stopped; a choice then applies to
a later attempt. A waiting grant continues the original work. After a denial,
that history offers a review of the recorded rule. The review does not restart
the stopped work, and a stale revision is refused. A note stays collapsed until
requested. Every control in an interaction card's action row has one 32 px
height; touch reach is the Button reach layer. A card narrower than 440 px
moves the note and the refusal below the decisions.
The same card is used in conversation and briefing, without a raw request inspector
or duplicated generic heading.

After a decision the request and its response draw one row, in one component for live
and historical records: a check or cross, the decision, the object, the time and a
chevron that expands to the reason, scope, note and where the decision was saved. The
saved location and any edited file scope come from the response's own record, which
the Dashboard plane states and the Agent and Public planes omit. A jump to the request
lands on that row. Other interaction kinds retain their original evidence in
disclosures.

A delivered file has one result per delivering Context and canonical actual path.
The Context writer snapshots each authorized path, including files outside the
workspace. Changed bytes advance the version. Identical bytes from
the same WorkItem, or published without one, reuse the head and keep its
position. Another WorkItem that delivers the same bytes gets the next version
under its own title and time; the bytes are stored once. `await item.complete(result=..., files=[...])` commits
the completion with its exact file version references, after validating
`result` against the delegator's `returns`. The completion title defaults to
the WorkItem's title. With no files, completion records fulfilment alone.
`start()` reopens completed work with its history, and `update()` changes ready
or active fields. Cancelled items stay settled.

An Agent's `send(files=)` attaches immutable files. A delivery announcement
can attach the exact Work result versions. Overview and Receipts link from a
Work item to its result files. Result detail exposes version history and the
associated WorkItem title. The Dashboard records when the operator opens a
result version or its receipt.

The result dialog renders Markdown or plain text when the file has a readable
text body. It names the source Agent and offers immutable bytes for download.
A recorded Files location also opens the source path. That path may have
changed or been removed since publication.

The Dashboard displays each message attachment as an inline image or file
row that opens the viewer. SVG opens as an image with a source control.
A schemeless Markdown link names a file against the sending Context's working
directory. Inline links use the [Files reply-link resolver](files-and-workspaces.md#reply-file-links):
in-root destinations open Files, local outside destinations open documents or reveal
executables on this computer, and remote or missing outside destinations remain
plain text. A Dashboard link navigates inside the Dashboard and a Host service
path stays plain text; neither becomes a file open.

Model summaries prioritize the user label, actual model and provider. Their
configuration note reflects declared credential requirements, not inference
success. Credential references stay in authentication details. Unexpected
failures show a human-facing statement and retain raw diagnostics behind an
explicit disclosure; known API and WorkItem failures keep their canonical meaning.

Activity CodeRun settlement facts carry the same recorded error projection as
CodeRun detail, and Inference failures typed model-request evidence. Failed
outcomes state their cause in the reader's language; a CodeRun's `title` is an
Agent note and never an outcome. Activity lines label Agent notes explicitly.


## Execution accounting

Each CodeRun carries the WorkItem identities it served in the owning Context:
the items whose methods it called, added in the same transaction as each such
call. An Inference serves the items of the inputs it claimed and of the
CodeRuns it submitted. Recovery retains those identities, including for a
CodeRun settled `interrupted`. Maintenance inferences have no Work scope.
Exact evidence from a CodeRun still belongs to that CodeRun.

The Context accounting read uses the usage buckets, kept per Inference and
CodeRun. It returns exclusive item, shared, and unattributed buckets at one
Context position. Each CodeRun, each Inference and each measured provider
charge enters one bucket. Time outside every execution enters the
unattributed bucket. Waiting is the portion of the accounted elapsed interval
outside execution.

A Work item's receipt counts every Inference and CodeRun that served it, in
full: one shared by several items adds its time, tokens and cost to each of
their receipts, without an estimated division. Workspace totals and global
statistics count each once from the Context's own rows and never add
item rows; the unattributed figures hold executions with no item and the time
no item held. Work side by side counts once in active time: a Context has the
union of its intervals, an item the union of those that served it, and the
unattributed part what no item covers. No total is stored: one pass over the figures of the turns and
CodeRuns answers every item of a page.

## Held variables and open Handles

A workspace's **Overview** (`WorkspaceBriefing`), execution route, and
diagnostics Context view project the namespace a Context's code holds from
`GET /ui-api/v1/contexts/{context_id}/namespace`. Variables read the latest
`NAMESPACE_VIEW` row and report name, type, estimated bytes, share of resident
memory, oversized flag, whether the value was saved at checkpoint or why it was
not, and the bounded excerpt generated inside the sandbox so secrets and
protected values stay hidden just as they do for the Agent. Handles omit
`me.context` and refresh their live reference, session, result, operation
outcome, subject details, and opening timestamp directly from the Context's
`OPERATION`, `WORK_ITEM`, `SUBSCRIPTION`, `MESSAGE`, and `CHANNEL` rows — the
same rows that render `[Handles]`. Unrecorded timestamps stay unknown rather
than zero.
