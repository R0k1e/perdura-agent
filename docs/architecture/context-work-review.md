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

Every Work page, execution, Step and plan item page starts with one `PageHead`: the
subject's title and status. The Work head adds its goal, clamped to two lines
with an expand control, and one labelled actions menu. The status line is a fixed
template over recorded fields (`domains/personal/pageStatus.tsx`): a phase,
an optional recorded reason and recorded measures. In a Work it says what the job
is doing: Running with its current plan item or Run name and duration, Waiting
with what it waits for and since when, Needs you with its question count, Failed
with its cause and time, and Done only when nothing is live or pending, the job
is not paused, waiting or failed, no subscription the Agent registered and no
plan wait is active, the newest execution succeeded, and either the goal settled
or at least one plan item is recorded and all are complete; no result is
required. Otherwise it says Not running with what is unfinished, or No job yet.
The word Done does not state that the goal settled, and a Done job reads idle in
the Home lists. The overview labels the plan as Agent-recorded: completed items
are declarations, completion conditions are authored criteria, and submitted
resources do not imply independent verification or user acceptance. A job without
a recorded plan explicitly leaves its remaining work unknown. Each waiting plan
row uses only its own recorded wait and associated sources, falling back to its
wait kind and deadline rather than another item's subscription. Item details expose
linked record previews and their original message navigation; unavailable records
remain visibly unavailable. A cancellation record with a note opens the original
full note in the shared document dialog from Activity. The
dialog preserves its recorded time and related plan entry without changing list
row geometry or presenting the historical note as current state. Records without
a cancellation note keep their normal direct navigation. Step evidence uses full recorded dates, while result
times remain submission commit times. Snapshot observation times do not stand in
for the last progress time.

A failed execution's Dashboard summary carries a `failure_cause` derived from its
recorded failure origin and category (`agent_reported`, `limit_reached`,
`model_request_failed`, `environment_failed`, `workspace_folder_missing`,
`runtime_fault`, or none when no origin was recorded). An execution that
cannot start because its workspace's existing folder is gone records the
`workspace_folder_missing` category at that boundary. A `limit_reached`
summary also carries `failure_limit`, the `RunLimit` its failure recorded
(`no_progress`, `compute_ceiling`, `step_compute_deadline` or
`context_window`). The status line, Overview failure card, Home row and
conversation notice phrase that classification, and a recorded limit by name,
in the reader's language. The Overview and conversation
quote an Agent-reported reason. For system failures the bounded, redacted line
from the recorded diagnostic, or a model failure's labelled facts, stays in
their technical details. A missing folder's card names the folder to put back
and offers Try again, not Model settings. Both failure cards offer the diagnosis
archive for the exact Run, including the full redacted failure record. The
conversation draws a card for every Run that failed for good, inside the
scrolled flow directly after the newest Message that Run took in or sent,
whatever later Messages and Runs do. Each Message's run delivery states
`run_failed`, and the channel stream restates a Message when the Run that took
it in fails, so a card appears without a reload. The card of the Context's
latest failed work also follows the newest row while its Message is not
loaded. Only that card offers Try again, because the retry control accepts
only the Context's latest failed work; every card keeps See details and the
diagnosis archive.
A Context whose observers stopped reads Unavailable with its recorded reason.
The workspace head is followed by Overview, Activity, Files, Triggers,
Applications and Settings navigation in a row that scrolls sideways when labels
cannot fit. Main views share the Work column, and the conversation can open
beside it. Execution, Step and plan item pages have no tabs. ProductSection owns
section title and metadata.
ProductSubsectionHeading owns nested section roles. Domain renderers retain
their own Markdown, code, chat, and Plugin typography. No broad descendant
heading or paragraph rule skins embedded content.

Empty, loading and dialog surfaces follow one placement rule. A region's
empty or loading state sits in that region's canvas with a shared minimum
height (`--loading-region-min-height`); a section's empty note is one inset
line under its heading. Modal dialogs anchor at `--dialog-top-offset` from
the top rather than centering, so a dialog does not move as its body loads.
A goal return carries the Run's displayed title, its recorded trigger class, and
whether that Run submitted results or changed the plan. Its result count comes
from committed publications. Adjacent same-day message returns without output
fold into one expandable reply row, with each title opening its Run. Activity
includes a Conversation replies filter.

**One record of a job.** A Work receipt reads the evidence attributed to its
Work item. It selects requests and answers, registered waits and resolutions,
event firings, result submissions, and the final Step if the execution stopped.
Ordinary Steps between two facts fold into one count row. Consecutive firings of
one subscription can fold across the Steps they admitted. A wait for a time and
its resumption read as one row, and consecutive ones fold the same way into one
row stating how many times, how far apart and how long the job waited in all.
Collapsed, the record shows requests, answers, deliveries, the final stop and
every folded row; a record none of these name shows its latest row, so neither
the receipt nor its image carries an empty record. Every time on a receipt uses
one format, the reader's locale's. Every duration a person reads, on receipts,
record rows, figure tiles, Activity, the status line, Step rows and dialogs,
handle lifetimes, tool calls, the running clock and model failures, reads the
one span format of the reader's language in whole units; something that took
less than a second reads as under a second, never as zero,
and token usage abbreviates thousands, millions and billions the same way in
every language (2.9K, 2.9千). A figure's value never breaks across lines. A
receipt's Steps, active time and model usage count the same Steps: those whose
recorded scope names its item, a Step woken by its item's own wait included. The receipt keeps
exact evidence links when it shortens a long record and opens Activity for the
full history.

**A recovered Step is not a failure.** A failed Step the execution went on from
is ordinary work. Overview, Home and the receipt state a failure
only when the execution finally failed: the job's newest Run is the one that
needs attention (`run_needing_attention`, carried as `attention_run_id`, or the
Home directory's `failed_run_count`), or was cancelled, and the failed or
stopped Step is the last Step of that Run. The failure is stated with the Run's
recorded `failure_cause`. Activity keeps every failed Step, and a Work whose job
was delivered carries no failed mark. A Step a stop interrupted before its code
began is not a failed Step at all: its Run continued with a fresh Step, its
activity terminal carries `interrupted` and its Step status reads
`interrupted`, so Activity, the Step list and the Step dialog state that
nothing ran and the work continued, never a failure reason.

The Personal Agent displays **Perdura** when its stored title is the seeded
Personal title or is absent. When the person renames it, the overview,
conversation, authors, navigation and notifications use the current title.
Both locales display the same title. A workspace's Agent is named Perdura
wherever the Dashboard names it as a speaker or an actor; the page it appears
on names the workspace.

Beside the conversation's name, one status states what the Personal Agent is doing from its recorded Runs, requests and waits: working with elapsed seconds when a start time is recorded, needs you, waiting for a named subject only for a specific wait, waiting for the model provider with its failed attempts while the live Step's request is retried (`provider_retry`, read from the recorded retry diagnostics and carried on both the progress read and each directory item, so Home and the Work sidebar state the same wait), and failed; only the newest execution's wait counts, so a failure after an older parked execution reads failed; an idle Agent states nothing, and an archived workspace states archived whatever its last Run recorded. The conversation footer takes its state from this same presented status, so header and footer never disagree. Reduced motion stills it. While Work detail loads, its page navigation and known directory title remain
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

Attention lists, beside unread alert Messages, each failed send of a settled goal that no execution has read yet. It also keeps the latest execution that finally failed while its goal is failed or still pending, Personal's failed turn included (`run_needing_attention` in `kernel/context/goal_status.py`, the one rule the directory row's failed count, the progress view's `attention_run_id` and reclaim read); a sandbox failure still owed a recovery, a recovered or succeeded execution and an execution whose goal returned, completed or closed leave Attention. A Work reads done only when its goal returned or completed, not because its plan is finished. History retains their recorded facts.

Home groups open workspaces into Waiting for you, In progress, Paused and
Idle. Each state filter counts exactly the workspaces of the block it names,
and a listed workspace carries the dot its header and sidebar draw for the same
state. The oldest pending decision opens inline and the remaining workspaces
disclose their own decisions in place. A workspace whose work failed, the one
attention counts, waits for the person too, with a failed mark and its cause;
the Waiting on you filter counts it. A paused workspace is listed as Paused,
and its header says so, whatever its last execution recorded. In progress holds
working workspaces and those waiting, a timer included, with the waiting mark
and what they wait for. It shows the supported open Work goal and the last
receipt line using the receipt's record formatter. Next lists current
timer subscriptions by next fire and can include workspaces from another block.
A settled goal holds its subscriptions' message firings until a retry or a
message admits work (`firings_held_until`); such a workspace states the hold
instead of a next fire and is not listed under Next.
Next and Idle start with five rows. Search and state filters replace the
blocks with workspace results, and search can explicitly include archives.
Unread result heads link to Receipts.

Home asks the workspace directory for its optional read model. It uses the
same authorized Context snapshots and period accounting as Dashboard Attention
and Receipts. The ordinary directory does not compute these fields.

Global Receipts selects a day or range in the display time zone. Applying
dates resolves inclusive `since` and exclusive `until` bounds. Work appears
when the range contains its Step activity or a receipt event. A row reports
the item's Steps, active time, and inference cost inside the range. All dates
covers the item's whole life. A Step counts at completion, active intervals
are clipped to the range, and inference cost belongs to its settlement time.
The header uses the same active-time measure and also reports Steps, cost,
messages received, and questions answered. Every source the header counts is
listed: the Personal Context is a group beside the workspaces, and a Context
whose Steps no Work item owns, such as Personal answering a request itself,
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
status, the goal with a one-line preview, and workspace totals. Its time is the
workspace's active time summed over its Contexts, the figure its Home row
states, rather than an elapsed time that keeps growing while it is idle. Overview
(`WorkspaceBriefing`) shows one pending decision at a time and a searchable
Work list. Its rows open receipts and the files recorded by Work completion.
Overview and Receipts show an empty mark for time and cost when a Work row
has no counted Steps, measured active time, or charge. Activity retains the
underlying records.

A workspace with no goal and no job offers a description field whose Start is the
ordinary goal edit. The failure card states the failure's cause, links to model
settings, and See details opens the failed Step, else the execution's records; Try again
calls the Context's retry control with its current control revision and posts no
message; the new execution's first Step requests a decision from the committed
conversation, and Try again is not offered when the Agent reported the failure itself. A
result card excerpts its report without a leading line repeating its title and has no
summary field of its own; a JSON result keeps its field display. A submission row uses
the full card width: title and version, the excerpt or fields, the files, the source and
the commit time each wrap in that order.

A record row leads with a trusted package name when the recorded package carries one,
otherwise with the object's localized kind, and with the localized action or outcome.
The package slug, any version or digest the fact actually records, and the verbatim
reason stay in expandable technical details. The Activity page keeps the earlier
facts and narrows by work, Steps, decisions, triggers and conversation replies.
Steps keep the Agent's summary.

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
live on the Instance Permissions page. The workspace head's one menu holds rename, edit goal, pin, archive and applicable
pause, resume or cancel; the title and goal are edited where they are read. The title
uses three default lines with accessible full-text expansion; editing retains the
complete title. Contextual menus use the shared anchored popover while confirmation
state stays mounted outside the conditional panel.

A plan item opens in the shared detail dialog (`ContextWorkItemDetail`) over the Work,
headed by its title and phase, with its `done_when` conditions, prerequisites,
submissions, attributed Steps and activity. Rules render on Triggers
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
content with its note, and a Step's duration or ending at the end. A permission
reason and package identity that the line does not show open under that row.
Adjacent reply-only returns on the same recorded day expand to the recorded
Run titles. Other facts keep their own rows. Global and workspace navigation
use the same Activity name; execution rows identify their technical record in
secondary metadata. Backend records and execution/Step detail retain their own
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
work, plan, steps, events, results, decisions, conversation replies). Changing either starts a new
page sequence. A sentinel below the feed requests the next older cursor page
once when it comes into view and states when no page is left. An execution opens its
read-only record and a Step its Step page; associations with WorkItems and events are
read on those detail pages. Work directory cards aggregate the existing
Context directory; an open Context is distinct from an active execution. Unavailable
counts remain unknown rather than zero, and the personal Context is separate
from work. Running durations in Work heads, execution rows, Steps and directory
cards share `RunningDuration`: one client timer advances server observation time
monotonically each second, corrected by each snapshot and its local receipt time.
Only duration leaves subscribe; settled durations retain recorded measurements.

Every surface shows a Step as `step_seq + 1` through one display rule
(`infra/stepNumber.ts`; "Step N", "第 N 步"), its place in the Context's
conversation, with the executing execution as attribution. Records includes each
execution's automatic display name at its admission. Execution detail is
read-only Dashboard evidence: wake Message/source, frozen authority, recorded
ending and naming cost. Callers supply no execution name and people cannot
rename one. Context title editing uses the shared Context rename authority on
both planes and the SDK. The Overview goal uses the same metadata editor: an
open live Context PATCHes `goal` through that contract. An untitled Context shows its clipped goal until its
first execution's naming records a title; manual titles are never overwritten.
Goal state/result and current execution status are separate projections.
Replies and submitted Results do not themselves settle the goal.

History scopes use the backend activity query authority: global, exact work,
WorkItem and event. Work dynamics projects immutable Work Messages, interaction
facts, submissions, event occurrences and failed/error/cancelled execution
outcomes. Ordinary Steps have a separate execution filter. Work changes retain
their recorded Message identity and optional execution/Step provenance; associations
come from canonical Work identities, Step tool attribution and submission
references. Missing historical evidence stays unavailable. A plan filter
selects recorded plan changes. A recorded wait is the evidence for a wait row.
The activity reader finds returns and terminal outcomes through the folded Step
exit. Other Step exits can still consume the bounded candidate scan, so the
cursor preserves coverage when another page is required.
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

A WorkItem dialog shows its conditions, prerequisites, results and recorded Step links. Optional Step summaries come from paged activity; missing summaries remain absent. Canonical code, tool attribution and exact message evidence belong to the shared Step detail. Message evidence opens the recorded Channel and Message in their actual Context in the single rail. A source modal detail closes without replacing the work body or its
ordinary evidence focus. Step activity opens the exact Context/execution/Step tuple
as Records body content, with an explicit return to its execution.

A red dot marks a workspace row while its directory entry states unread messages, and the chat toggle while the conversation it would show has unread messages. Every count derives from the one read cursor. A conversation advances that cursor through a Message once the Message has been in view for about one second while the page is visible (`useSeenMessages`); opening, scrolling or focusing the composer reads nothing. Answering a request advances the answering reader's cursor through that request, so the overview card and the conversation card read the same Messages. Opening a workspace from the sidebar while its directory entry names a first unread Message opens the workspace with its conversation in the chat column, in that Message's channel. Arriving at a conversation with unread Messages locates its first unread Message and draws a new-messages divider before it, fixed for that arrival, and marks the Messages still unread. Global Activity includes the Personal Agent as an owner and omits its opening fact.

Home and Work rows show unread messages and unseen results independently. Text
and media sent to the person count as messages, including messages with files.
A completion supplies the result version shown as a deliverable. Reclaim waits
while a message the Agent sent is unread.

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
dispatches to named Step, creation, submission, interaction and event handlers
in `perdura.app.context_activity_projection`.
A Message's attachments render between its sender and its text bubble as objects of
their own: an image as a tile at its own width up to 220 by 220 px, and a file as a
block of icon, name and type up to 340 px. A Message without text draws no bubble.
Channel identity, author origin, and execution inbox delivery are separate facts.
Execution events do not become synthetic Channel messages. Work attribution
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

Applications mount only a real Context/execution descriptor through DashboardFrame.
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
under the title, followed by the goal, pending decisions, recorded evidence
and delivered files. The paper scrolls when it is taller than the window. Esc,
a click beside the paper or the close control dismisses it with focus returned
to its opener. The summary follows
the workspace's recorded creator to the successful opening operation in
Personal and reads the directed user text and timestamps from the inputs that
admitted that Run. Without an originating text message, the receipt uses the
workspace goal and opening time.

Totals are the job's active time, the time its Agents spent executing and the
same figure its row in Overview and Receipts states, Steps, model tokens in and
out, and cost.
Cost distinguishes billed, estimated, subscription and unknown amounts. An
unpriced job, and any figure with no measured usage, states that its cost is
unknown rather than a billed zero. A receipt whose item no Step measured
says so for its Steps and model usage instead of printing zeros. The outcome is one of delivered,
needs you,
running, waiting, or not finished; a not finished job states its recorded cause,
and a paused or archived one says so.

A tab, the paper view and the Share control read one list of lines
(`receiptModel.ts`), so the text and the image carry what the receipt shows and
nothing else. Share offers copy as image, save as image, copy as text and, where
the browser provides it, the system share sheet. The image is drawn on a canvas
from those lines, in the paper's own light palette whatever theme the page
shows; the receipt adds no image-rendering dependency.

When a workspace's job stops working while the Dashboard is open and it needs the
person, failed, or went idle having delivered a new result, a small ticket naming
the workspace and the outcome appears once from the top edge; opening it opens
that receipt. Reduced motion shows the ticket, the paper and the stamp without
movement.

## Step and recorded namespace

An execution page (`WorkExecution`) shows its automatic name, wake provenance,
recorded ending and reason, start time and token measures. Its Steps retain
recorded summaries, terminal state and timing. Frozen configuration and naming
cost are read-only evidence. Context controls and the Context goal result stay
with their Context projections.

Records renders `ContextStepDetail` in the work body, independently of the
conversation rail. It hosts the single `StepDetailInspectorBody`, reading native
summary, detail, full-context, and workspace-evidence queries by exact StepId.
The Step page heads the Step with its recorded intent summary (or its recorded
number), its terminal and recorded error, and its timing and token measures.
The body then shows code, output, state changes, tool invocations (collapsed),
recorded file touches, prompt composition, assembly, observation, Mailbox and
identity, with Full Context in a disclosure. A changed Variable shows its
previous and current values. The Step number displayed is the number field the
Step record carries; the frontend never constructs a Step identifier from its
display index.

Mailbox items render their exact recorded AgentVisibleMessage, including data,
guide, memory, metadata, and the backend's recorded display time. Missing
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

Assembled sections are discovered from the recorded tuple. The Context self
section is titled Me; goal, model and capability changes are recorded as
state deltas. Observation shows the recorded Functions, Handles, and
Variables with their counts, measured memory, and shared entry grammar. Handle
capability state, observations, and changes use the existing Handle renderer;
Variable detail retains its snapshot, size, value, and recorded attribution.
Prompt composition uses recorded character counts and Provider-reported token
measurements where available.

A live execution namespace entry reads `observed_namespace_step`, the backend's
newest exact Step with a real recorded namespace observation. It does not
assume the newest execution observed one. `ContextRunNamespace` renders that
Step through the existing StepObservationSection. Handle and Variable focus
read the same exact-Step full-context query and cache. Attribution is bounded
through that Step, rather than folded from future execution. Function citations
retain their exact recorded owner and Step reference.

## Settings and diagnostics

Settings reuses the field/control registry and shows exact Context revision
origins. A field row is one line: label, origin and control, with booleans as
switches and numbers in a fixed-width field. A field whose declaration names
`depends_on` is indented under that field and disabled while it is off; the
dependency is declared with the settings field and projected in the settings
DTO, not inferred by the browser. Context Settings opens with the responsible
Agent's recorded configuration, the Context's events and its Memory, before
the scoped sections. Live Context permissions, secret decisions, resource grants, and Plugin
configuration use their canonical revision-aware commands. Execution Settings is a
frozen read. Materials contains the existing Files browser, mounts, semantic Memory index
and actual published exports. Files and semantic Memory retain different read
contracts. Memory/export access is managed beside that actual resource; Context
access remains work permissions. One revision-aware resource grant editor fixes
its source and resource and chooses recipients from the authorized directory,
preserving unrelated grants. Ordinary file access keeps its existing mounts and
permission authority. Resource sharing is source-owned and explicit; it is not inferred
from ancestry or copied into a frozen execution authorization surface.

The Step dialog names a Step by its place in the workspace's conversation, in its title and its position; a short read around it answers the total and its neighbours, so arrows and the picker cross Runs, and the Run appears only in Run details. The code stays on the left, above the tabs at a compact width, and the right holds Output, Changes and Run details. Run details states how the Step ran, the Messages it received, its tool calls, each locating its source line in the code, and the state it held marked with what it changed; files, the full context sent to the model and the technical identifiers stay collapsed. A Step whose return was not taken reads as partial, a plain note rather than a failure (`step_result_status`).

Permission review is one list per File, Network and Tool: each rule states its effect, object and any matching a reader cannot see, inherited rules name their owner and are not editable, then the unmatched default and adding a rule. Edits save at once; the revision stays the concurrency token and a conflict offers a reload. A declaration row is not an operation-independent authorization result; the canonical resolver retains permission precedence and mandatory constraints. Resource sharing remains beside its actual resource.
Operation and typed path scope lead each rule; regular expressions remain explicitly labeled as expressions, never inferred folder guarantees. Default behavior is labeled once. Frozen execution snapshots offer no mutation controls.

Notification popup controls require a confirmed local permission grant before selection. An unavailable device shows an unchecked disabled control and local authorization or recovery guidance without changing the shared Instance preference. Permission is requested from an explicit operator action, never from an arriving request. The popup switch and its granted on/off note read the same preference: the local value when set, otherwise the effective value. A settings action sits with authorization and recheck. The packaged macOS shell reports its settings capability and opens the system Notifications pane, where the person selects Perdura. Unsupported clients keep manual instructions and recheck, without an inoperative open button. Neither the action nor a failed launch writes the Instance preference, and the page does not claim to have read an OS master switch or Focus state. Sound previews and notification clients release their owned audio context and gesture listeners on teardown.

Settings uses one permanent desktop category rail and the shared compact category picker. Each category has one content heading; search retains exact field and group navigation without a second page-directory observer. Model registry editing precedes subscription import and optional usage/alert details. Instance Settings exposes native System, Usage, Attention, and Traces
operator diagnostics. Context and execution diagnostics preserve their exact owner;
Step transcript delegates to the same Step inspector. The Recorded messages
reader pages canonical Message history for an explicit Context or Instance,
including complete metadata and data, without a second event database.

## Validation authority

The complete frontend build and Vitest suite remain release gates. Native
AppShell, URL/navigation, Context query, Files, ChannelFlow/Thread, Settings,
Plugin configuration, and diagnostic suites protect public behavior.
`StepDetailInspector.test.tsx` retains the complete rich recorded-evidence
contract; `ContextWorkItemDetail.test.tsx` protects plan review and exact Step navigation. `ContextRunNamespace.test.tsx` and
`RecordedMessageHistory.test.tsx` traverse their actual generated HTTP paths.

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

Desktop directory cards keep a consistent ordering of title, goal summary,
canonical dynamic summary, observations and footer. Their regions follow actual content, with
footers aligned within each desktop grid row rather than fixed empty preview
reservations. Compact cards use the same content-driven sizing. Directory timing
labels distinguish the current execution's start or admission from last Step
activity. Title and goal clamps and the compact breakpoint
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
Allow once covers for it. It offers Allow once, allow for this task,
allow and never ask again, and deny with a message to the Agent; the two
lasting choices carry a scope picker, and a command run as root offers only
Allow once and deny. Unanswered leavings of one Run gather on the first card as
a checklist whose unticked items are denied. Always allow keeps a file, network,
plugin, or execution leaving on this machine until an operator revokes it, and
keeps an account, conversation, or other workspace object with the workspace
that asked. A recorded refusal
appears on the same card with the workspace that recorded it. Allowing replaces
that refusal. A wider rule says so before it can change. Keep blocked stops the
attempt and does not ask again for this task. A sandbox leaving that is not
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
workspace. Changed bytes advance the version. Identical bytes reuse the head
and keep its position. `WorkItemHandle.complete(files=[], title=None)` commits
the completion with its exact file version references. The completion title
defaults to the goal. With no files, completion records fulfilment alone.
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
A schemeless Markdown link names a file against the sending Run's working
directory. Inline links use the [Files reply-link resolver](files-and-workspaces.md#reply-file-links):
in-root destinations open Files, local outside destinations open documents or reveal
executables on this computer, and remote or missing outside destinations remain
plain text. A Dashboard link navigates inside the Dashboard and a Host service
path stays plain text; neither becomes a file open.

Model summaries prioritize the user label, actual model and provider. Their
configuration note reflects declared credential requirements, not inference
success. Credential references stay in authentication details. Unexpected
failures show a human-facing statement and retain raw diagnostics behind an
explicit disclosure; known API and goal failures keep their canonical meaning.

Activity Step terminal facts carry the same recorded error projection as Step
detail, including typed model-request evidence. Failed outcomes state their
cause in the reader's language; an execution's `intent_summary` is an Agent
note and never an outcome. Activity lines label Agent notes explicitly.


## Step accounting

Each Step carries its Work item identities in the owning Context. An exact
Work wait wake can set the scope at admission. An uninterrupted continuation
can carry scope from the preceding normal Step while those items are active.
A Work creation or lifecycle mutation issued by a Step adds the affected item
in the same transaction as that mutation. Recovery retains those identities,
including when a Step was interrupted before exit. Maintenance and compression
have no inherited Work scope. Exact evidence from an executing Step still
belongs to the Step that produced it.

The Context accounting read uses the materialized Step and operation records.
It returns exclusive item, shared, and unattributed buckets at one Context
position. Each Step and each measured provider charge enters one bucket.
An elapsed gap between Steps with the same scope belongs to that scope.
Other gaps enter the unattributed bucket. Waiting is the portion of the
accounted elapsed interval outside execution.

A Work item's receipt counts every Step that served it, in full: a Step
shared by several items adds its time, tokens and cost to each of their
receipts, without an estimated division. The gap between two Steps belongs to
the items both served. Workspace totals and global statistics count each Step
once from the Context's own kept totals and never add item rows; the
unattributed figures hold Steps with no item and the time no item held. A
Run's naming counts toward the items every Step of that Run served. Kept
receipt totals keep one running total per item, updated for every item of a
settled Step in the commit that records it, so a read stays independent of
history length.
