# Event system

One primitive registers continuing work: a source plus a piece of code.

```python
await events.subscribe(source, action=None, *, notify="on_failure", name=None) -> EventSubscriptionHandle
```

`source` is a timer, the end of a WorkItem, a file watch, a webhook endpoint,
or a message this Agent receives.
`messages(channel=..., sender=..., reply_to=...)` matches by equality. CodeRuns
can register file sources and webhook endpoints through the same Event
Operations as other sources. A file or webhook subscription retained from an
earlier release continues under the Context's current Event authority.
`action` is a top-level `async def` taking the occurrence or
message; a lambda, a plain function, a nested function or one whose source
cannot be read is refused before anything is registered. On a match the Runtime
submits a CodeRun with `origin=subscription` that calls the registered
definition with the event. The function reads the Agent's current globals.
Registering a different function under the same name leaves the original
subscription's definition in place until that subscription is updated. With `action=None` no code runs: the occurrence is an Inbox input
and the wake table decides whether the model wakes. `notify` sets when the
action's settlement wakes the model, by default only on failure,
`needs_decision` or an unknown outcome; the action's return value is written to
that settlement. There is no message or spawn action: an action that runs a
program calls `shell` like any other code. Only a timer runs one action at a
time. While it runs, one tick waits and further ticks count toward the firing
limit but skip the action. The waiting tick starts after the earlier CodeRun
settles. Every message, file change, webhook and WorkItem firing runs its
action, alongside earlier ones within the running code limit. Action CodeRuns
share the Agent's
namespace and execution lane with other CodeRuns. A subscription belongs to
the Context and goes on after its instructions change: its source stays active,
and a firing not yet dispatched runs under the instructions current then. The
Agent reads the revision as an input and cancels what no longer applies. A subscription CodeRun
that its process did not finish settles as
`interrupted` with its code in the detail, so the model still reads what the
firing was to do. The occurrence supplies data; the
Operations the action calls own validation, permissions, recording and
results.

A message source claims a received message in the second place of the
[Inbox claim order](fact-to-mailbox-notice-pipeline.md): after a live coroutine
awaiting it and before the wake table. A message an action claimed does not
wake the model; an action that raises `NeedsDecision` hands the message and its
reason to the model. Personal subscribes only to messages it receives, which is
how it routes them by rule; timer and WorkItem sources belong to workspaces and
their children, as do the file and webhook subscriptions they hold. A wait that must resume by itself after a Host
restart subscribes to its answer, such as
`messages(reply_to=card.id)`, instead of awaiting it in a coroutine.

Adapters validate external payloads and submit exact typed Commands. Timer
delivery is reconciled from the existing schedule service. File delivery is
edge-triggered by at most one watcher per active Context -- the Host's own
FSEvents stream on macOS and its own inotify watches on Linux -- over the
Context shared roots, workspaces and named directories requested by
active Events. Agent Events remain Context-owned after the CodeRun that registered them settles,
and are then observed under the Context's current configuration, so a release that
changes a Builtin does not end them. A Context with
no active explicit file Event holds no OS watch, and no database, environment
or memory directory is watched. Generated and vendored trees inside a watched workspace
are filtered out. Changes arrive already coalesced, so one batch costs one read
of Context state before submitting `record.external_event_fire`. Webhook delivery
is reconciled through the Instance webhook target state. An attachment or
removal names the endpoint registration and the last committed target change.
A retry of that change gets the same receipt. After a pause removes a target,
Resume attaches it again under a new identity. None of these adapters
owns a second event envelope, poller, or result store.

An upgraded store can hold two kinds of action the Agent did not write. A
subscription that used to deliver a text has a function that prints the
occurrence and raises `NeedsDecision` with that text. A subscription that used
to run a command is cancelled, and its action prints its schedule and the
original command; the Context submits one CodeRun, once, that calls these and
raises `NeedsDecision`, so the Agent can subscribe again or tell the person.

A webhook subscription names an endpoint the Instance has registered. Agent code
registers an endpoint owned by its Context with `events.webhook.register`,
lists that Context's endpoints with `events.webhook.list`, and removes one with
`events.webhook.remove`; each is an ordinary CodeRun Operation. The register Operation reads the Instance webhook
state before it submits the Context Command and refuses an endpoint id that
state does not hold, or that another Context owns, as the expected failure
`WebhookEndpointNotRegistered`, whose error details carry the `endpoint_id`;
nothing is registered, so no subscription that no delivery could reach is
listed as active. An owned endpoint is deliver-only and verified; it remains
in Instance state until explicitly removed after its active Event subscriptions
are removed. A webhook firing's `event.fired`
item states the authority `external`.

Every inference reads `AGENTS.md` as it is at the start of that inference. A
workspace has a Runtime subscription to creation and modification of its
`AGENTS.md`. A change, including one the Agent made, wakes the workspace
Agent with the path and the kind of change. An Agent can also explicitly
subscribe to an instruction file through the normal file Event authority.

Explicit file Events are reconciled at filesystem moments: an inference starting
or ending, Agent code settling, a file subscription registered or withdrawn,
a change of file policy, a watcher batch or watcher start, and the reconcile
when Context observers start. An advance that changes none of these facts
reconciles no file work. Work a moment could not finish, such as a root that
does not exist yet, is retried at later advances until it is done. An ancestor's
policy change reaches a descendant at its next advance. One watcher batch and
one watcher start derive each watch's storage profile once; every held source
is still checked at each acquisition.

A watcher start compares twice, because a write can land while its
notifications are being armed, where nothing would report it. The notifier
exists before either comparison: on macOS the watcher starts only once its
FSEvents stream runs, and on Linux each directory's inotify watch is installed
before that directory is listed. The watcher then takes a census and compares,
and takes a second census, which arms a directory created during the first, and
compares again. A kernel notification that arrives during the start is taken
once the watcher runs, because the last census may have read its directory
before the change. A refused listing leaves its directory due for another
census under the source retry policy. A successful listing arms the directory
again and reports changes against the last reading. An idle watch makes no
timed reads.

What a census or a comparison found counts as read only once every change waits
to be told, and a change leaves that waiting set only with its Command. So a
read that fails at any point leaves the change to the next reading. A watcher
that replaces another one, or one that failed, compares its first census with
the last one that counted, removed files included, and a watch that could not be
read gets a new first census when it can be read again, since the notifications
of that time are spent.

The same comparison, on the same triggers, fires a file subscription an Agent
registered, for each of its patterns that names one directory's own entries:
every directory component literal, and only the last component free to hold a
wildcard (`report.csv`, `inbox/*.txt`). The binding reads the entries that
component names, each as `(st_size, st_mtime_ns)`, without descending, for
the active Context-owned Agent Events, including those registered by a settled
CodeRun. An entry appearing fires
`created`, a different entry fires `modified`, an entry gone fires `deleted`,
each when the subscription asks for it, and a notification for such an entry
fires nothing by itself, so one change fires once. Observers reconcile once
when they start, so a restarted Host builds the watcher and takes these readings
for an idle Context with no other activity. A directory's first reading is the
baseline, except for a subscription registered while the binding was already
looking at the Context, or found with `fire_count` 0 at the binding's first look.
For those, an entry modified since the subscription's `registered_at` and, for
the former, one moved in since then, which keeps its modification time, with the
registration clock slack declared in `infra/runtime/event_source_binding.py`,
fires once: `created`, or `modified` when the subscription asks only for that,
because the one reading cannot tell them apart. So a file written while the Host
was down wakes a subscription that had not fired, and an older file never fires
it.

The API answers before each Context's observers have started, one Context after
another, no start waits for a watch, and a Host can be killed before it told an
Agent of a file it had not read yet. So a binding stores, in
`runtime-state/files-read` of the Context's store, up to when its files were read and told:
the start of its last comparison and, for what only a census reads, up to five
minutes before it, since a notification can still be on its way, or its own end
when it stops in order. It stores them only while nothing is waiting: no file
settles, no change is being told, and every wildcard's folders were read. A first
reading, compared or census, then also fires every active subscription the
binding found for each entry changed since that time, whether the last Host ran
or none did. The entry's change time (`st_ctime_ns`) decides that, because a file
moved in keeps its modification time; the stored times are read from the clock
that stamps files, which on Linux trails the Host's by up to a tick; a change of an entry's permissions or
attributes alone in that interval fires it too. A path an occurrence shows as fired
for the subscription is told again only as `modified`, for content written since
that fire, so a stored time that is too old repeats nothing. Without the file, as
after an update from a version that stored none, the interval begins when the
Host composes its bindings. It begins no earlier than the subscription's
registration, and for a Context reopened from the archive than the reopening.

No reading survives a restart, so an entry deleted before the first
look fires nothing, and an entry an unfired subscription did not ask about when
it was written can fire it once after a restart. The same module declares
`COMPARED_DIRECTORY_ENTRY_LIMIT`; a directory exceeding it is not compared while
it does.
Every other pattern -- a wildcard in a directory component, `**`, a match
below the named directory, a directory over that limit -- is matched against
the notification census only: a change reaches it from an FSEvents or inotify
notification or, on a platform with kqueue, from the kernel notification
described below.

An idle Context watching a directory the person named gets no log advance when
a file arrives there, and FSEvents can lose the one notification without a drop
flag. Where the platform offers kqueue, the binding therefore also holds kernel
notifications, which do not go through `fseventsd`, for what it compares on
behalf of active Agent subscriptions: one on every compared directory, which a
file created, moved in or out, or removed makes ready, and, for a subscription
that asks for `modified`, one on every entry the last comparison read there,
which a rewrite in place, an append or a touch makes ready. Readiness runs the
same comparison a watcher batch runs; it is a trigger, not a second authority,
and nothing is timed or polled. Directory notifications follow the subscriptions
at every filesystem moment and entry notifications are re-pointed after every
comparison; a comparison that newly arms a path runs once more. Entry
notifications come from one budget per Host, `min(512, soft RLIMIT_NOFILE / 8)`
read after the Host raised its soft limit at start;
an entry beyond it relies on its directory for creation, move and removal, and
its rewrite in place waits for a notification or a filesystem moment. A pattern that holds
a wildcard can match below the directory it names, in a directory made after the
wait, and FSEvents can lose the only notification for such a file, so the binding
also holds a kernel directory notification for the directory the pattern's
literal prefix names and for each directory below it that the last census read,
to four levels, nearest first. Their readiness runs the notification census,
which reads the tree and fires what differs from the previous census, and then
the comparison; a directory newly armed runs the census once more, because a
change between the census and its notification is reported by neither. These
directory notifications and the entry notifications share the one per-Host
budget, directories first; beyond the budget or the four levels a directory has
no notification of its own and behaves as before. A file that a notification
and the census both report fires once. Nothing is timed or polled. On Linux, the
watcher's own inotify watches already come from the kernel and each directory is
armed before it is listed, so no kqueue notification is held.

The comparison and the notification census acquire a directory once for one look:
its route, lease, storage boundary and the current file policy are checked on the
event loop, a worker thread reads the entries beneath the held directory, and the
acquisition is checked again after the last. The directory's decision holds for
its entries, because only a protected path or a storage boundary refuses a file
read. An entry that is or leads to either, or to another source, and every link
is acquired and decided on its own. The census reads for at most
`_PAGE_SECONDS` under one acquisition, so admission waits no longer than that,
and no authority is held between two pages. Each page is
bracketed by its directory's acquisition, a failed closing check discards that
directory's whole listing, and a directory replaced between its pages is listed
again. A census reads only what its trigger names and keeps the last census's
reading of everything else: a hint names an entry, so its directory is listed
again, and an entry created, removed or moved has its whole tree read; a kernel
notification lists the directory it names; a newly armed directory is listed.
A listed directory also lists every directory below it that is new or whose
own entry changed. A hint without a name, a hint for a root, a name the last
census did not reach from a listed directory's root, a watcher's start, and a
change of a subscription's held source or of what decides its entries read the
whole tree.

A file source watches a Context root, the workspace by default, or one absolute
directory it names instead. The Task's `events.source.file.watch` constructor
expands `~` only through its own logical environment. Raw Host and SDK directory
inputs must be absolute. Patterns all name entries below one literal directory;
a literal pattern naming an existing directory watches that directory's entries.

Typed preparation retains the actual directory descriptor and its canonical
namespace, owner, requested identity and verified aliases. The subscription stores
that source evidence. Registration requires READ on the actual watched directory
and READ_WRITE on the owning Context before starting a watcher. Each observation
and firing resolves current authority again, including NONE. An Allow once
that the registration took covers that registration's one Operation; later
observations read the Context's workspace grants. Replacing a source
does not redirect a watch. Recovery must reacquire that same source identity;
missing or changed evidence provides no authority. A firing's path is relative
to the retained directory. Reading file bytes and writing action outputs still
require their own permissions.

A file source reports `created`, `modified`, and `deleted`. A rename inside a
watched workspace is the deletion of one name and the creation of another,
because whether a rename could be reported as a move depended on the watch
boundary happening to contain both of its ends.

A created or modified file fires once it has settled: its own entry, size and
modification time, must read the same for `FILE_SETTLE_SECONDS` (2 s, declared
in `infra/runtime/event_source_binding.py`). The Host cannot control the
writers of a watched folder, so this is judged by the reader alone and asks
nothing of them; a file renamed into place complete follows the same rule. Every
created or modified fire of an Agent subscription described above, compared or
notification-only, first joins the binding's waiting set; a
file already waiting keeps its first kind, so a file created and then written
again fires `created` once. Every trigger above re-reads the waiting files, and
so does one task per binding that sleeps until the earliest of them is due and
sleeps without a deadline while none is: a reading that differs restarts that
file's window, a file gone, unreadable or no longer subscribed stops waiting,
and a file whose reading held fires and leaves the set before its submission
awaits. Each settled version therefore fires once, and a file that keeps
growing, such as a log, does not fire until it stops. This is the only timed
read the binding makes; detecting a change stays untimed. A deletion fires when
it is seen and ends its file's wait. One binding holds at most
`SETTLING_FILE_LIMIT` waiting files; a change beyond it fires when it is seen,
as every change did before files were settled. The waiting set is not
recorded, so a file still waiting when the Host stops is judged by the
restart rules above.

Interval and cron sources fire until cancelled; an optional positive integer
`max_fires` bounds them. Each committed firing counts, and an
exhausted source waits for no time; a restart resumes the same recorded
count and bound. `timer.after` keeps its one-fire bound and `timer.at` remains
one-shot. There is no expiry field.

The firing that uses a timer subscription's last count records `last_firing`,
and its owner is told the subscription ended, once and with that firing: the
`event.fired` input of a subscription without an action, or the input that
reports the settlement of the last firing's CodeRun, says `subscription_ended`,
whatever its outcome. `notify` decides whether that settlement is an input, and
whether the end of a call the firing left running is one; the
last end of a command a release ran on a timer always is, as it was there. A
missed fact after which nothing fires says it too. A subscription its owner
cancels gives no such notice.

A timer occurrence whose time passed while the Host was stopped or the computer
slept is not run late. The schedule executor finds a time missed
when it came due before that executor started, or more than
`MISSED_FIRING_GRACE_SECONDS` (60, the bound within which the schedule clock
notices a due time that passed during a sleep) before it was found. Instead of
`event.fire_timer` it submits `event.record_missed_timer`, which commits one
`event.timer_missed` fact and, for a subscription with a next regular time, sets
that time with the same occurrence ordinal. The fact names the subscription, the count of missed
occurrences, the first and last missed instants and the next regular time. A
counted subscription spends no count on them and counts at most the firings it
had left. A timer with one firing -- `timer.at`, `timer.after` or a
`max_fires` of one -- has no next regular time, so its missed fact ends it as
exhausted. The fact is addressed to the subscription's owner and is consumed
the way a firing of that subscription is: the action receives it, or, without
an action, it is an Inbox input.

The current state section lists the active Agent subscriptions, including an
empty set. Each row carries identity, source, whether it has an action, origin,
the optional short name, committed fire count, and next scheduled instant. The
name is the label recorded at registration. Retained Runtime-origin instruction
watch records are excluded. WorkItem completion and cancellation do not unsubscribe.

A timer's next time is `due_at` in the row of its subscription. The transaction
that registers, fires, misses, resumes or changes the timer writes it there, and
the timer waits for it while its subscription is active. A paused subscription
keeps its last `due_at`, from which a resumed interval counts on. The schedule
clock fires the earliest one; the identity of that Command holds the time, since
a missed time and the one after it are the same occurrence of the subscription.
Intervals renew from their prior due time. The fact of a cron firing states the
evaluated next time. An absolute wall-clock occurrence is `events.source.timer.at`; a
delay inside running code is `asyncio.sleep`. A subscription changes no
WorkItem state, and subscription and WorkItem lifetimes are not coupled.

A subscription is cancelled through its Handle: the one `events.subscribe`
returned or, for one whose Handle the code does not hold,
`me.get(subscription_id)` with the id its `events.list_subscriptions()` row
carries. `unsubscribe()` submits the one `event.cancel_subscription` operation. The owner check
reads committed Event state, an id that names no subscription of the calling
Context is refused as `EventSubscriptionNotOwned`, and a subscription that is
already cancelled or exhausted commits
nothing and answers `already_ended`. The cancellation decides against the
committed row, not the caller's read: a timer whose last firing commits between
the two is still cancelled.

Personal ends a subscription of a workspace with
`AgentHandle.cancel_subscription(subscription_id)`, by the same command and with
the same answer. A subscription that the runtime set up for its own work is not
the user's to cancel and is refused.

The Handle's `history(limit=, before=)` lists the runs of the one subscription,
the newest `limit` of them in order of time. Each names the firing's Message and
time and what the code or the released command it ran came to. It reads the
Context's Event state and CodeRuns through the query `me.history` uses;
`me.history` itself does not select by subscription.

A subscription states who set it up: `EventSubscription.origin` is `agent` for
one an Agent's `events.subscribe` registered and `runtime` for one the runtime
registered for a Context. Upgraded stores can retain former default instruction
watch records. A row of `events.list_subscriptions()` carries its origin. The
Agent's cancel refuses a `runtime` subscription as
`RuntimeSubscriptionNotCancellable`. Every subscription records its origin explicitly;
a missing origin is refused rather than inferred from its identifier.

Public and Dashboard event subscription reads project this same typed `origin`.
The browser uses the recorded origin for cancellation controls; it does not
decode subscription IDs or introduce another legacy-origin resolver.

A committed fire retains frozen source and action provenance and
deterministically links one consumer: one action CodeRun, or one Inbox input
when the subscription has no action. Shared catch-up delivers it once across
the fire-before-consumer crash gap. Paused Contexts queue it until explicit
resume. No action supplies a task, arguments, return shape, foreign target or
execution name.

An input's gist retains subscription identity and the canonical firing
facts `event_task_argument` gives an action as its argument.
Webhook content keeps external-data authority and existing payload/header
redaction. Fire, consumption and the action's settlement are distinct facts;
none of them settles a WorkItem.

A Host reopening the Context checks retained firings against the CodeRun
records and their settlements before submitting an action again, so a firing
runs its action once. An action CodeRun is checked against the current
instructions revision and current authority like every CodeRun.

A subscription can also take `events.source.work_item(work_item_id)` while a
WorkItem in its own Context is open. The next completion or cancellation and the
matching one-shot `event.fired` commit in the same batch. The action receives
the exact terminal message ID, phase, and any immutable result attachments.
Reopening the WorkItem preserves that occurrence. After a restart the action
runs from the committed firing without a waiting Python coroutine. The Context
retains each unsubmitted action occurrence in its current event firing
projection. The existing CodeRun submission consumes that occurrence in the
same commit using its firing identity. A hold retains committed occurrences
until resume. Cancelling the subscription or replacing its action discards its
outstanding occurrences.

A program an action runs through `shell` uses current Context authority, and
a refusal is that Operation's result inside the action like in any other
CodeRun.

When a firing needs permission, the card names the subscription and the
access. A pending card covers repeated requests for that access. A call
that can wait continues on approval. When the last call waiting on a card
ends, the card can no longer grant access. A shell command that reports a
refused write keeps its exit status and asks for future firings. Allow once covers
that access for the same subscription until cancellation, including across
Host restarts. A denial stands until a person changes it.

A subscription pauses after three failed firings in a row.
A firing that could not start counts as failed. An unanswered shell refusal
leaves the count unchanged when that refusal alone ended the firing. After a
denial, subsequent failures count. A successful firing
resets the count, whatever it printed: a watch that finds nothing for days does
its work. A firing already running when a subscription pauses counts
for nothing, before a resume and after it; if it leaves an unknown effect, that
becomes the reason of the pause. An orderly stop of the Host, an update
included, ends a firing and its commands itself: the Agent reads that it was
interrupted and what it had started, the count stays as it is, and the next
firing runs at its time. A firing that a lost process or a killed Host
interrupted is judged by the calls it recorded. If one that may change
something was started and has no known end, the outcome is unknown and the
subscription pauses at once, because the next firing could repeat an effect
nobody has checked. Otherwise the firing counts as failed, and the next one
runs at its time. A cancelled firing changes nothing. The settlement that
pauses wakes the Agent whatever `notify` says and names the subscription and
the count; the Dashboard shows the reason and the error beside the
subscription. Resuming starts a new count.

A subscription also pauses, with the reason `record_unreadable`, when its
function or a firing that waits is stored damaged, or the function is gone. The
Host reads both before it submits the code of a firing. For the damaged one it
submits code that states the record and fails, and that Command pauses the
subscription, so the Agent, the Dashboard and the log learn of it as of any other
pause. The firings that wait are kept. After a repair of the row a resume runs
them, each once; another function through `event.update_subscription` ends the
pause and runs those that still read. A resume before the repair pauses once
more. The Command compares the function it was given with the one the occurrence
names now, and refuses when the subscription changed, paused or ended since the
read.

A subscription whose own row is stored damaged fires nothing and stops no other.
Every reader of several passes over it. The schedule executor tells the Agent of
it by the same kind of failing CodeRun, once for each damage also over restarts,
because the identity of that Command comes from the row and its damage. A paused
Context hears of it at its resume. Such a subscription cannot be resumed, since
nothing says any more what it watched. A cancel deletes its row and commits
`event.subscription_cancelled`; then the Agent subscribes again.

One occurrence can wait while an
action CodeRun runs. The Context's CodeRun records keep each action
settlement.

A paused subscription resumes by its owner's
`EventSubscriptionHandle.resume()`, the `event.resume_subscription` operation,
or by the person through the Dashboard's
`POST /ui-api/v1/contexts/{context_id}/events/{event_id}/resume`, which submits
the same Command. The Command commits `event.subscription_resumed`, which clears the hold
and states the next regular time, set in the same transaction: an
interval counts on from the last time it was scheduled for, a cron takes its
next time after the resume. A subscription with no firing left waits for
nothing and reads as exhausted. Either way, a subscription that is not paused is
refused and nothing is committed. A Dashboard request replayed with the same
Idempotency-Key answers what the first one answered.

Only webhook ingress accepts a source condition. That CEL expression is
evaluated once against `webhook.event_name`, `webhook.allowed_headers`, and
`webhook.payload` before `event.fired` is committed. False produces no fire;
evaluation failure records one bounded condition-failure occurrence and the
fact that names it. Timer and
file sources have no general condition field.

Public `ContextEvent` and `EventActivity` values are disposable Public HTTP read
views consumed by the remote SDK. They are not execution events or persistence
records. `ContextEvent` exposes structured `source`, `action`, the optional
short `name`, runtime status, `registered_at`, `next_fire_at`,
`last_fired_at`, fire count, `notify`, any pause reason, and `unreadable`, the
damaged record of its function. A subscription whose own row is damaged has none
of these values, so the list leaves it out and `GET …/events/unreadable` names it
with its damaged record; the Dashboard shows it as a line that can only be removed. An activity whose occurrence is damaged has the
kind `unreadable` and keeps its place among the others. The name is
presentation metadata on the
subscription. Every value is read from the subscription's row, so the list costs the same however often a subscription fired. An unnamed subscription leaves it unset; the Dashboard then
labels the row by the source kind and does not derive a name from the action.

A fired activity presents committed fire identity and its consumer: the Inbox
input, or the action CodeRun and its settlement. Source rejection admits no
action. A pending consumer is not success or failure, and no activity infers a
WorkItem result from a CodeRun terminal. Dashboard CodeRun attribution is
read-only evidence; Public/SDK event views expose no execution id.

Each firing, and each arrival whose condition could not be checked, is one
`event_occurrence` row. It holds the time, what occurred, the name of the function it runs
and whether that function still waits to be submitted. The facts
`event.fired` and `event.source_condition_failed`, and the input of a firing
that wakes the model, name the row and do not repeat it. The row stays, and
only the waiting ones are read for dispatch, so past firings cost a firing, a
start or an idle Context nothing.

The code of a function is one `event_action` row, named by its content. The
subscription, its registration fact, each occurrence and each CodeRun of a
firing name that row. An update to another text writes another row, and the
CodeRuns of earlier firings keep the text they ran. History builds the program of
such a CodeRun from the row as the sandbox did.

Activity is read through one Context-scoped operation over those rows, newest
first, narrowed by `event_id`, `since` and `until`. An optional `limit` reads
one page in the order of recording, and `before`, the `activity_id` of its last
entry, reads the next. Without `limit` the answer holds everything, by time. The Dashboard rule detail does not call this walk when it opens.
It states the subscription's recorded count, last firing, pause reason and
source readiness,
and links to the bounded Records history. A selected activity reads that one
record.

A rule with an action is the one exception: its detail reads the 50 latest
occurrences of that rule and lists its five latest action CodeRuns, each with when it fired,
how it settled and the first line of its error.

Dashboard Activity and receipts share one scheduled row per subscription in
the requested time window. The backend folds at the Activity high-water mark
before paging and orders the row by its latest occurrence. The row carries the
occurrence and attempt counts, latest status, any pause reason, observed action
CodeRun time, and zero model calls. Subscription detail keeps each occurrence
and its action settlement. A Work receipt includes the folded row when its
CodeRuns uniquely own the subscription registration. Workspace active time
unions observed CodeRun and inference intervals, including overlaps between
subscriptions. Action time not attributed to a WorkItem is unattributed in the
workspace receipt totals.

The Public Context Event schedule read is a separate, read-only
projection for future timeline shape. It starts at the time each
active subscription waits for, expands only within the requested
half-open `[since, until)` window, and reuses the runtime interval and
`CronTrigger` recurrence authority, including timezone and `max_fires`. Its
`EventScheduleOccurrenceView` rows carry only subscription identity, owner
Context identity, and `scheduled_at`; they have no activity identity, fire ordinal,
outcome, or persistence lifecycle. The projection is calculated at read time
from the active subscriptions and is never appended to the MessageLog or stored
as a second Event record. It is a Public API read with no Dashboard consumer:
the Workbench Timeline marks each active subscription's own single
`next_fire_at` from the Context Event list and draws no expanded schedule.

Recurrence uses APScheduler 3's `CronTrigger.from_crontab` and
`get_next_fire_time` contract, so the dependency stays below version 4.
The Context's ScheduleService owns dispatch; it does not run another scheduler.

Events own no store. Their rows are in the store of the Context, and every view
above is read from them.

Plugin source/action declarations and fire Commands live in
`perdura.abi.plugin.events`. Disposable Public read views live in
`perdura.contracts.public.events.views`; implementation lives in
`perdura.plugins.builtin.events`, `perdura.infra.runtime.event_source_binding`, and
the Context event reducer. The Inbox claim owns catch-up of committed firings
at startup and on log advance. There is no event-to-execution factory,
terminal completion witness or per-fire result transfer. An action runs as an
ordinary CodeRun with its own Operations.
Exact durable-effect recovery and terminal cleanup are covered through actual
Actor/SQLite restart tests; a model-backed Host and browser journey remain
separate acceptance boundaries.

## Source supervision

Every event source and inbound channel -- the file watcher, IM connections and
watched email -- follows one supervision contract, and a failure is handled in
exactly one of three ways:

1. One item deterministically refused -- an attachment over the inbound limit,
   one the provider will not serve, one that names no content -- is skipped
   alone: the rest of its event is delivered, the source's cursor advances past
   it, and the Context it was routed to receives `event.source_item_refused`
   naming the item and why. A mail that cannot be taken in is one item, named
   by its UID with the sender and subject its header gives; it stays in the
   mailbox and is stated once, also after a restart.
2. A transient failure -- the network, a rate limit, a provider server error --
   retries the same work with backoff and reaches no Agent.
3. A source unavailable as a whole -- a watch quota spent, a watcher that
   failed, an inbound consumer that died, a connection that could not be
   restored at Host start -- is retried in the background with
   `SOURCE_RETRY_BACKOFF` (`primitive/backoff.py`, doubling from one second to
   five minutes, the one bound the Host and provider adapters wait by) until it
   starts. A source that was up for a minute is tried again after one second.
   The first failure after the source has been away for a minute tells each
   Context subscribed to it, through `event.source_unavailable`, that it is
   unavailable and why, and `event.source_restored` follows when it starts. An
   outage that ends sooner is told to nobody, neither its start nor its end; a
   person sees it at once in the log and in the state the Dashboard shows
   (`app/source_retries.py`). A restart counts the minute afresh.
   A Context that cannot be told is told on a later retry, without keeping the
   others from being told, and each one told of an outage is told of its end,
   also when a person ended it by connecting again (`SourceNotices`). For email
   and IM connections, whom to tell is read from the notices in the Context's
   own log, so the next Host tells the end of an outage that an earlier one told
   of, and does not tell that outage again.

One Command, `event.record_source_failure`
(`kernel/context/events/source_failure.py`), commits all three facts. They are
addressed to their Context as Inbox inputs and wake it the way a directed
message does, because whether a source can deliver at all is not an event; a
Workspace or child Agent whose work has ended reads them with its next input
instead, except that its own active subscription to the source keeps it waiting
for that source ([messaging and delivery](messaging-and-delivery.md)). The fact
that file events are unavailable also leaves a row in its Context, which the fact
that ends it removes. While that row is there, or the Host cannot observe the
files now, the Dashboard and Public Event reads show an active file
subscription's `source_runtime` as `unavailable`. Each source decides which
handling a failure is, because only it knows what its errors mean; the shared
part is the backoff and the facts.

A file watcher the OS refuses (`EMFILE`, `ENOSPC`, or a running watcher that
failed), or whose Context's watches cannot be read, is that third case for its
Context's file sources: a folder that cannot be read is no sign that its files
are gone. A single watch that cannot be read, or that the
permissions of the Agent no longer allow, is a source of its own, named by its
subscription and with its own episodes and row; its reason names the folder, and
the others go on and stay `ready`; a folder that is not there yet is no failure.
The binding states it, keeps everything else, and asks for the watch again with
the backoff. A watcher that starts, or a watch that can be read again, ends what
the rows say is unavailable, also when an earlier Host stated it.

An IM connection (Feishu, Weixin, Telegram) that fails as a whole after it was
ready is the third case for every Context it routes to: each is told if it
lasts, the profile stays failed on the Dashboard while it is reconnected in the background
from its retained configuration, and a reconnect that becomes ready tells the
same Contexts it is restored
([communication topology](communication-topology.md#im-connection-supervision)).
An undecryptable or over-limit IM attachment is the first case.
