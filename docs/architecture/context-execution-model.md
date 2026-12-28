# Context execution model

## Responsibility boundary

This page owns scheduling, the Inbox claim, the wake table, settlement,
correction limits and WorkItem settlement. The Context is the durable Agent:
it owns its instructions, messages, Work, context sections, namespace,
history and environment. Inference and CodeRun are its only executions. Only
the Dashboard reads their evidence; Agent Python, the Public API and the SDK
address Contexts and WorkItems.

## Creation and instructions

`workspace.open(instructions, *, folder=None, model=None)` (Personal only)
and `agents.create(instructions)` (workspace Agents and their children while
`subagents_enabled` is true) run one `ContextCreateOptions` pipeline. The
entry fixes the role and its defaults; workspace isolation and a child's
inheritance of its parent's permissions are applied in the pipeline, not per
entry. Creation validates folder and workspace authority before side effects
and recovers provisioning idempotently. A child starts with an empty
namespace and its own context. Creation carries no work, arguments or return
shape.

A folder needs the person's answer. `workspace.open(folder=...)` in a CodeRun
posts one folder card in Personal's conversation and the code waits for it.
Approval opens the workspace on that folder; a refusal raises
`OperationFailed` with the person's words in the waiting code and opens nothing. The
approval admits one opening of that folder and leaves no standing rule. The
card stays answerable across a Host restart; the CodeRun that waited is
interrupted by the restart, so the answer goes to the model, and its next
opening of the same folder takes the approval.

Instructions say who the Agent is and what it is responsible for. They are
the head of the standing context section, written only by the creator (the
person, Personal or the parent Agent) and never settled. A revision is an
Inbox input that wakes the Agent. Claims and controlled effects recheck the
instructions revision current when they run.

A child Agent closes once it is idle and holds no open WorkItem. A message, a
delegation or `await child.reopen()` reopens it with its namespace and
context restored from snapshots. A workspace persists until the person
archives or deletes it; idleness reclaims only its process.

## Work and settlement

The WorkItem is the only unit of work and settlement. It has two sources:

- `item = await agent.delegate(task, done_when=..., returns=..., inputs=...,
  parent=...)` sends a message carrying a delegation identity derived from the
  call (a retry reuses it) and the delegator's anchor. The receiving
  ContextActor creates the receiver's WorkItem in the transaction that
  receives the message, recording the delegation and its anchor. The receiver's
  prompt states the delegation and its WorkItem. Personal delegating for the
  person omits `parent`; its anchor is the person's message. One delegation is
  one WorkItem.
- `await work.create(...)` records the Agent's own work. Local items do not
  nest; they reference each other through `refs`.

| Phase | Written by | Delegator sees | Wakes the delegator's model |
| --- | --- | --- | --- |
| Created on receipt | Runtime, in the receiving transaction | Accepted | No |
| In progress | Owner, `item.update(progress=...)` | Progress | No; shown in current state and the Dashboard |
| Waiting | Owner, `await item.update(waiting_for=h)` | The reason and `h`'s current state | A question to the delegator wakes it as a message; a card waits under the original request |
| Completed, failed, cancelled | Owner, `item.complete(...)` or `item.cancel(result="failed", note=...)` | Final phase and result version | A live `await item` receives it; otherwise the delegator wakes once |

`waiting_for` accepts any object with an end: a card, a sent question, an
Operation or a child WorkItem. The snapshot shows the awaited object and its
state, which clears itself when that object ends. Without a declaration the
snapshot shows the item in progress and the CodeRuns that called its methods.
Each successful Work operation records its WorkItem on the live CodeRun in
the same Context transaction, so receipt reads need only the current record.
The Runtime never infers what an item waits for.

`await item.complete(result=..., files=[...])` records the Agent's claim that
the acceptance conditions are met and the exact immutable versions of its
files, without verification or inference. When the delegator declared
`returns`, the result is validated and a non-conforming value raises in the
owner's code, leaving the item open; its content is not judged. Without
`returns` the result may be omitted or any serializable value. `await
item.cancel(result="failed", note=...)` records attempted work that failed,
with the owner's optional bounded account; `result="abandoned"` records work no
longer needed. A cancelled item is not reopened; a completed one reopens only
by its owner's `reopen`, keeping earlier versions.

The delegator reads the owner's snapshot and never writes it; a late older
version does not overwrite a newer state. `await item` returns the result or
raises carrying the failure note. `await item.cancel()` from the delegator is
a cancellation request: it wakes the owner, whose model decides which code to
cancel and settles the item `cancelled`; the Runtime does not guess which
CodeRuns belong to an item. A delegation with `parent=W` places the receiver's
item under W across Agents; a parent never completes because its children
did, and cancelling it sends a request to each open child. Each layer reads
only its direct children; the Dashboard shows the tree. An open item is not
transferred to another Agent.

When a WorkItem reaches a final phase the Dashboard shows its receipt under
the original request, with the text and files the owner returned; a completion
that returned neither adds no message. A coroutine awaiting it receives it.
Otherwise the delegator's model wakes once, sees the delegation, the original
request and the result, and decides whether to add anything; the person
already sees the receipt. After a Host restart, settled results and
delegation records are redelivered, deduplicated by delegation identity and
final phase.

An owner can be lost while its delegated item is open: its Agent is closed, is
deleted, or is quarantined because its owner cannot open. The delegator's
ledger then takes one input, `work.delegation_owner_lost`, with the item id,
the reason and the last progress the owner recorded; the progress is absent
when the owner's state cannot be read. Each close is reported once, and a
deletion or quarantine only when no loss of that delegation was. `await item`
raises with the reason instead of waiting. The item keeps its phase, because
only its owner ends it: reopening a closed Agent lets it go on. A close is
reported as soon as it commits, and again is read from the current state at
Host start, so a crash in between loses nothing.

Reconciliation treats each delegation on its own. A delegator or owner that is
refused, deleted or unable to serve leaves that delegation for a later advance
and does not hold back the Context's other delegations, routing or admission.
A reply routed to a lost owner is recorded as refused with the cause. A
settled delegation reads its owner again while that owner is open, or after its
metadata changed, to record a later end of a reopened item.

What one Agent sends another is delivered by one commit in the store of the
receiver. That commit holds the message and its input, so it is also the only
record of the delivery: no Operation or queue stands beside it. A message in a
Channel of the sender is owed until the receiver holds it, and what is owed is
found by asking the receiver, on each advance of the sender and at Host start.
The commit has an identity derived from the message and its receiver, so asking
again repeats nothing. Messages of one Channel are handed over in its order.

A Host lost before that commit delivers after its next start; one lost after it
does not deliver again, and the input wakes its receiver once. A `send` straight
into the Channel of a child Agent is that commit itself. When the Host is lost
around it, the call of the sender ends with an unknown outcome and the Runtime
does not send again.

When an Agent is idle -- no running code, no pending input, no declared
wait -- while its own WorkItems are open, the Runtime reminds it once and
lists them. The item keeps that its owner was reminded, so the end of a
command, a message or any other input that wakes the Agent later brings no
second reminder of the same work. Taking the item up again, or declaring a wait
for it, lets the owner be reminded once more.

When an Inference after that reminder has ended, a delegated WorkItem is still
open and its owner has nothing left to wait for -- no code, call, timer,
trigger, card or open work it delegated itself -- the Runtime tells the Agent
that delegated it: the WorkItem is open, its owner stopped, and this is what
the owner said last. The WorkItem stays open, and the delegating Agent decides
what follows; a later end is told as any other. This travels as the end of a
delegation does and is told once per stop: a restart repeats nothing, and only
a new input to the owner leads to another stop.

An owner whose last Inference failed did not stop by its own choice. Code that
awaits the WorkItem then ends with that failure, as it does when the owner is
closed or lost; after any other stop it goes on waiting, and the delegating
Agent answers its owner meanwhile.

An entry of the context has a bound, and the values it shows may be longer: a
goal, the inputs and the return schema of a delegation, a message, code.
`kernel/context/entry_text.py` builds every such entry. What fits is shown
whole; otherwise the short parts stay whole and the long ones are shortened,
each with how much is left out and the call that reads the record whole. One
fact of the current state takes at most 32,000 characters in a snapshot or
update.

## Scheduling

Each Context has two lanes, each under a global limit:

| Lane | Within one Context | Global |
| --- | --- | --- |
| Inference | At most one at a time; new input joins the next one | Rotated under each provider's concurrency limit |
| Code | Several CodeRuns run concurrently in the one resident event loop | Resident process cap and CPU slots |

The ready index is rebuilt at Host start from pending Inbox inputs, pending
CodeRuns and due timers. A claim is bound to the Host session and an attempt
number. Taking a claim and every controlled effect recheck current
authorization and the instructions revision. A committed claim is the
activation barrier for environment provisioning, Plugin materialization,
process startup and provider work.

## Inbox and wakes

Every reason to wake a model is one typed input in the Context's Inbox. Each fact has exactly one consumer, claimed atomically by the
ContextActor in fixed order:

1. a live coroutine awaiting it (a reply, a card, an Operation, a WorkItem);
2. a Subscription whose source matches it;
3. the model, by the wake table.

The claimant is recorded. If an awaiting coroutine was lost to a restart, the
input passes to the next consumer and is never dropped.
An Inference starts when its prompt is built, and holds the inputs it claimed
until then. Input arriving later waits for the next admission.

An input that nothing took wakes the model; which facts become inputs, and the
three that wait, are in the [wake table](fact-to-mailbox-notice-pipeline.md#wake-table).
A Skill activated or deactivated is no input: the next inference reads the
admitted Skill set. An inference that ended because its context was full goes
on with the same work in a new inference after Maintenance.

An inference claims every pending input atomically when it starts; input
arriving during it waits for the next inference. An Agent's opening is
admitted at once, and its first message often arrives while the prompt is
built. Before the first request the dispatcher therefore looks again: if an
input that wakes the Agent waits that no awaiting call, subscription or other
Agent takes, it admits the same Inference again with it, and the prompt is
built anew. So no prompt shows an input that then wakes the Agent a second time.
An Inference that a model answered already is never admitted again. The second
admission decides like the first: a message leads the opening or an event, with
its own request flags. When messages are pending,
the first message's inference is admitted and claims every other pending
message, whatever it replies to, and every pending event input with it; its
input names each claimed message by its id and channel, so each gets its own
reply. Work that goes on, such as that of an inference that ran full, keeps
its own inference first. An input that has become old news ends unread: a
reminder once its code has ended, and what code of earlier instructions
reported once the instructions are replaced. A settlement returned inline
as the `code` tool's result is already claimed and wakes nothing. While a
Context's execution stops, or its start settles the CodeRuns a previous Host
left running, no inference is admitted, though messages still move: those
CodeRuns settle interrupted first, and one inference claims all of them.

## Inference

An inference's input is the rendered prompt revision and the inputs it
claimed. Its text is recorded only in the Agent's own context and is sent to
nobody: every outbound message is sent from code, one reply per input when
it claimed several. Its calls are `code` submissions; it may also cancel a
CodeRun by its `r_` id. A message that arrives while code runs starts its own
inference; running CodeRuns continue.

One renderer builds every inference's prompt from the Context's state
snapshot, never from raw records, in this order:

1. the system segment: the execution protocol and the catalog of the calls its
   code can make;
2. the role, `me` with the content other Contexts delivered to it, and the
   permissions;
3. `AGENTS.md` and the active Skills, then the maintained standing context;
4. the work history;
5. the conversation tail, starting with a state snapshot at the first
   request and after every Maintenance. Running CodeRuns show their titles,
   start times and written names. The observed namespace, work, cards,
   subscriptions and Workspace directory follow. Later changes to these
   rows, permissions, the Memory Index and Plugin contributions join the
   Agent's notes and Channel messages as updates in the tail;
6. the time, waiting messages, routing notices, the claimed input and the
   memories its text recalls, then its images.

Upgrading a Context of a released build carries its earlier work into the
snapshot: what the Agent had in its context before, it has afterwards. The
upgrade writes one entry for each Message and, for each Step, its code and its
outcome at the time of each, in the form new code leaves them. A summary the
release stored goes into the work history and stands for the Steps it covers,
and only such a summary does: a released Maintenance tidied names and a failed
compaction changed nothing, so neither leaves out a Step. No later prompt reads
a Step. The result may be larger than the model's window; it is then
[fitted as every context is](context-lifecycle-and-data-plane.md).

Cache breakpoints follow parts 2 and 3 and the last tail block.
The first request freezes the beginning until Maintenance publishes.
Publication refreshes the system catalog along with the other sections.
Changes arrive as tail entries. Each request seals the new entries in
one block. An arrival between rendering and recording causes a fresh render.
The last message carries waiting notices, time and input.
`ContextInferenceFacts` gathers what the snapshot does not hold, at the start
of each inference. It asks the Context's file policy, which also checks every
call, for the answers the permissions state, under the flags of the request
this inference answers. An image goes to a model that reads images; for another
model the prompt says the image is not shown. Either way the message names its
path under `me.agentdir`, where code opens it.

A completion is classified once as EXECUTE, EXECUTE_FIRST_OF_MANY, NO_CALL,
MALFORMED_CALL, CUT_AT_LIMIT or FILTERED. Markdown code blocks are text and
carry no executable call. A malformed call is answered with a correction and
re-requested within a bound of two. Length and filtered replies run nothing;
the next result explains why. Adapters preserve empty and malformed
responses, and item counts are structured completion evidence. Transport
retry handles transport and capacity failures only. Streaming inference is
bounded by idle time; healthy chunks do not consume a second total clock.

Every request is committed as `inference.prompt_recorded` just before it is
sent: the messages and the tools, the inference, its turn, the model and the
time. A refused or interrupted request therefore has a record too, and a turn
that is sent again after a restart has one for each sending. A transport retry
repeats the same request and is an attempt of the turn's completion. Media is
recorded by path and digest, and configured secrets as a placeholder. The
record is what the Provider adapter received; the adapter then writes it in its
own protocol, and shows a model that reads no images a line of text for each.
The Dashboard reads a CodeRun's prompt and every request of an Inference from
these records on request. No runtime path reads them. Inference display names come
from recorded request text and CodeRun titles; historical names and their
provider usage remain readable. No separate naming inference is started.

## CodeRun submission

The `code` tool submits one CodeRun with `title` (one sentence naming what
the code does), `notify`, `wait`, `cancel` and `progress_reminder`. It
waits for settlement and returns it as the tool result, so the model
continues in the same inference; past the wait window (30 seconds by
default), or earlier once a message from someone else arrives, it
returns "still running" and the code continues in the background, never
interrupted or rerun. `wait=0` returns at once.

The code a CodeRun executes is derived from the call's `code` argument by
`perdura.abi.execution.canonical_code`, the one place submitted source is
rewritten. Python's own tokenizer says where string literals and comments
are; `canonicalize_agent_code` applies NFKC and maps typographic quotes to
ASCII ones in everything outside them, so a literal's value and a comment's
text are never changed in code that parses. A source the tokenizer refuses is
first read by a quote-following scanner, mapping quotes alone and then
folding what it takes for code. `parse_agent_code` parses the result; a
`SyntaxWarning` is reported in the output and does not refuse the code. When
the parse raises a `SyntaxError`, the scanner writes every raw line break it
finds inside a single-line string literal as its escape and parses once
more; otherwise the first error stands and the CodeRun fails before it runs.
A source that parses as submitted is never read a second time. The CodeRun's
canonical code is what ran, and a failure's line number and quoted line are
those of the canonical code.

The canonical code is stored once, in the row of the CodeRun, which stays after
it settles; `submitted_code.code_of` reads it. The recorded answer of the model
keeps the submitted `code` where canonicalization changed it and leaves it to
the row otherwise. The tail entry of the code names the CodeRun until the Agent
rewrites that entry.

Code compiles as a module with top-level `await` against the Agent's shared
namespace. Submission extracts the top-level names the code writes and
reports any overlap with running code in the submission receipt. There is no
top-level `return`: the last expression's value is the CodeRun's value,
written to the settlement (a large value by reference) and shown only to the
model. Work is delivered with `item.complete(...)`; `raise
NeedsDecision(reason, evidence=...)` asks the Agent's own model to judge.

## Settlement

A CodeRun ends `succeeded`, `failed`, `cancelled`, `interrupted` or
`needs_decision`. Each settlement commits one settlement fact with the value
summary, stdout and stderr tails, the traceback on failure, and every
Operation it committed with its final state, unknown outcomes included. A
waking model reads that fact's rendering; there is no other failure channel.
`needs_decision` commits the namespace and wakes the Agent's model once; it
never crosses to another Agent.

A settlement is final. An inference or CodeRun is never resumed, reopened or
resettled; continuing is a new inference reading committed state. Retrying a
failed CodeRun posts no Message and never re-executes recorded code.

## Timeouts, cancellation and interruption

| Case | Behaviour |
| --- | --- |
| One external operation times out | Standard `TimeoutError` raised in Agent code, catchable; the tool's `timeout=` (else the Agent's `operation_timeout`) stops the operation, while `asyncio.timeout` only stops waiting for it. An unknown outcome raises `OperationOutcomeUnknown`. Uncaught, the CodeRun fails with its traceback |
| A CodeRun runs long | No absolute deadline. Without progress (no Operation settled, no output, no await completed) the model receives a long-running reminder with recent activity, from 10 minutes and doubling; it continues or cancels |
| A person or Agent cancels a CodeRun | `CancelledError` raised in that CodeRun's tasks only, allowing cleanup; past the grace period it is treated as a resource breach |
| Resource breach (memory, an event loop blocked past a failed cancellation) | The process is killed: every running CodeRun of that Agent settles `interrupted` with its reason, and the namespace returns to its latest commit |

Defaults are adjustable per CodeRun (`progress_reminder` on `code`), per
call (`timeout=`) and per Agent
(`progress_reminder` and `operation_timeout` in
`workspace.settings.configure`, inherited by nearest-wins). The Runtime sets
lower bounds only.

A killed coroutine cannot report where it stopped, so the Runtime does. A
watcher thread in the process periodically records the line each suspended
CodeRun waits at and what it awaits; before a kill, `faulthandler` writes the
stack of the code holding the loop; committed and unknown Operations come from
the ledger. An interrupted settlement carries the last line, the awaited
Operation, completed and unknown Operations, and the time of the latest
namespace commit. A Host restart settles running CodeRuns the same way and
never restores Python stacks.

## No-progress ceiling

A settlement makes progress when it consumed new input, changed state (a
changed file, a successful mutating Operation, or, on success, a changed
namespace) or observed something new. A failure is judged by what it did,
never by the values it left: the same code, failure category and location,
and requests are the same failure, and dynamic exception text is not
progress. Chains are counted per submitting inference. At the ceiling
(`runtime.execution.max_code_runs_without_progress`, five by default) that
chain stops waking the model. The same number of failed firings in a row
pauses a Subscription, whatever its firings printed or found
([Event system](event-system.md)). The person is told the source, the count and
the latest error; a confirmation resumes it.
One settlement with progress resets the count. A limit that is hit is
reported as that limit, whatever kept failing.

## Concurrent CodeRuns and the code tool

An Inference is admitted by `inference.admitted`, which records its actual
Inbox inputs, continuation origin, model, content-addressed configuration
reference, request flags, permission goal epoch, responsible endpoint and
admitted permissions before provider dispatch. The ContextActor claims the
inputs and materializes the Inference lifecycle in the same transaction, so
admission and the inputs' scheduling decision commit together. An Inference
admitted again before its first request records a second `inference.admitted`,
and the last one counts: the stored record with its inputs changed. A message
that now leads also brings its time, request flags and configuration. All else
stays, such as the released Run it was. Its `admission_message_id` stays the
first one, which its Skill activations name, so no Skill is activated twice for
one Inference. A message, a
CodeRun settlement or reminder, a Handle or child result, an external delivery
outcome, an instructions revision or the Context opening can supply that
input. The admission's Operation identity addresses this Inference; retained
`run_id` values remain compatible with existing receipt and historical read
references.

An inference is a tool loop. A turn that calls no tool ends the inference:
`inference.reply_recorded` (an `InferenceEnded`) settles its lifecycle and
keeps the turn's text as one of the Context's latest inference notes, which
later prompts show and no Channel receives. A turn that calls the code tool
commits a `CodeRunSubmitted` with the model's answer and leaves the admission
open.
A terminal provider or runtime failure, operator cancellation or pause commits
`inference.terminated` with the exact Inference identity, phase and failure
when applicable. Settlement names the terminal Message and its time. Control,
close, recovery and current views read that lifecycle directly. Old Run and
Step records remain readable history; new Inferences do not produce Run
records. Code speaks through `communication.channel.send`.

An answer that cannot run is told why as the call's result, and the model
corrects it in the next turn: code that does not parse or is empty, invalid or
malformed arguments, an unknown tool, and an answer the provider cut. A
rejected call receives its error as a tool result. A cut answer's correction
shows its bounded text or decoded code prefix without replaying an incomplete
tool call. An answer with several calls runs its first; the result says how
many did not run. Each answer that cannot run adds one to the inference's
no-progress streak, whatever its error. At the ceiling the code tool closes
and the model ends the inference in finished text; an invalid or unfinished
answer after closure fails the Inference with the no-progress limit as its
cause.

Every model request is recorded once, with the usage of each provider call it
made and the reason code of each failed one. A request that neither submitted
code nor ended the inference, because its answer could not run, it failed or it
was interrupted, commits `inference.request_recorded` under its turn. A cancel,
a pause, new instructions or a failure of the runtime ends the Inference while
its request may still run: that command reads the calls made so far from the
Host's memory and commits this record with its own fact, before the request
itself is cancelled. A request sent before a Host stop is recorded as the stop
ends it. A crash records nothing of the open request. A Host that restarts an
open Inference reads its committed turn records and continues from that
recorded evidence.

The messages of one inference only grow. Before every request, including the
first, the Runtime compares the whole size before fitting with the context
mark and checks the step ceiling. On the first request, a size crossing
requires a departing entry beyond the named inputs or notes that can be
shortened. When a crossing calls for Maintenance or the provider refuses
a request for its size, the inference commits `inference.context_full`:
it settles the Inference, consumes its input and asks for Maintenance. That
fact is also the input of a new inference, which starts once this Maintenance ended,
successfully or not, answers the same original input and counts progress on the
same chain. If its predecessor closed the code tool, that closure carries
through Maintenance. It reads what the code did from the context and never runs it
again. A continuing inference whose first request is refused for its size
fails with the provider's error.

The code tool behaves like a shell command. It waits for the CodeRun up to a
window (30 seconds by default, `wait=` up to 600, `wait=0` for none).
A result inside the window is the tool result; its settlement records
`claimed_inline` and wakes nobody. A message from someone else posted after
the call ends the window early, and the tool result lists it in
`messages_waiting`; the next inference claims and answers it, unless the
running inference's own code reads it with `me.get` and the inference then
makes another request: such a message is consumed when that inference ends
and wakes nobody. Events and
deliveries do not end it: the running inference reads them in its next
request. Answers to the Agent's own questions do not either: the code or call
that asked reads them. A Maintenance inference's window
never ends early: what arrives during it waits for the full inference after
it. The window is held only in the Host that runs the inference: it opens
before the code commits and closes when the wait ends, and the settlement
asks under one lock whether it is still open. Ending the window records
nothing, so it cannot expire; the CodeRun runs on and nothing is interrupted.
A settlement after the window closed, or after the waiting inference ended
(a Host stop included), wakes as a background one would. A call that finds
its CodeRun already settled outside the window, as a replayed call does after
a Host stop, reports that outcome instead of "running in the background".
`notify=` decides which background settlements wake the model, and which ends
of the calls that go on after this code. A call that gave a Handle works on when
its code ends; its end is then an input of the Agent, recorded in the
transaction that ends the call: well, badly or unknown alike, also when the next
Host finds the work lost. Code that awaits the call takes that input, and so
does code that reads the result before an inference took it, so an end is told
once and the Agent need not poll. `title=` names
the CodeRun, and `progress_reminder=` sets the first `code_run.still_running`
reminder, which doubles from 10 minutes. Between timed reminders the same input
can report a blocked loop or the first batch of unwaited task failures. Later
failures share their own doubling intervals, even with `progress_reminder=0`.
With `notify="never"`
the latter stays silent. A CodeRun has no absolute deadline;
an Operation's own timeout raises `TimeoutError` inside the program.

What a CodeRun's code shows reaches the model once, when the CodeRun ends.
Each `plugin.tool-file.shown` and `observation.show` fact whose Operation
belongs to a running CodeRun is also kept, in order, on that CodeRun's record.
A settlement claimed inline gives the shown images and PDF pages as media
blocks of the code tool result, after its text, which names each shown item
and carries text pages. A background settlement gives them with the input
that reports its end. Both read the record, so a restarted Host rebuilds the
same content, and neither is delivered as a separate Inbox input. A request
carries at most 20 images of one CodeRun.
Each image counts against the request's context budget like the prompt's own
media. A shown item counts as delivered only once a request that carried it
was answered: when an inference runs full before that, the inference that
continues after Maintenance carries what its last answered call showed inline,
or what its own input brought when no request was answered. A prompt carries
shown items in order while they fit, before the tail, and names the paths or
labels of the rest so the model can show them again.

All CodeRuns of one Context run concurrently as asyncio tasks on the event
loop of one resident Python process and share its global namespace. Each has
its own output tails, `args`, task scope and cancellation, and settles once
with its value (the last expression), output tails, traceback and Operation
summaries. Top-level names a submission writes that a running CodeRun also
writes are recorded on the submission at admission. The no-progress streak
counts CodeRuns per source.

Every settlement except an interrupted or cancelled one commits the
namespace, serialized with the settlement so each commit names the head it
replaces. In the same settling command the Host observes the resident
namespace and replaces its row: each top-level name's type and bounded value,
each function's signature and docstring summary, and the CodeRun (`r_` id and
title) behind the claim that last changed it. `code_run.namespace_observed`
logs only what the CodeRun changed and the names that went. Whole
value fingerprints identify changed values even when their excerpts match.
A read or an equal-value rebinding retains the previous writer. The view is
shown only while it describes the current namespace head. An idle resident
process is reclaimed by the rule of the
[runtime model](runtime-model.md#resident-process); one running code is never
asked to close. Name collisions are reported in the code
tool result. A monitor
thread records each CodeRun's current line every second, so after a Host
restart each running CodeRun settles `interrupted` with the line it stopped
at, its committed Operations, and the namespace restored from the last commit.

## Control and recovery

Operator pause, resume and cancel carry `control_revision`, so a stale control
cannot override a later one; Agent controls act on current work when the
owning Actor decides the command. Pause stops claims; inputs queue until
resume. The current Context retains the latest cancellation revision, so a
running CodeRun observes a cancellation after its admission even when later
controls have already committed. Cancellation preserves pending input, the
context, the namespace and history. Permission answers enter through canonical response Messages; one
typed resolve Command commits the answer and its permission tuple atomically,
and retries duplicate neither grants nor effects.

Recovery loads validated snapshots, reconciles Operations and settles
interrupted CodeRuns exactly once. It restores the latest namespace commit
without running historical Python; objects that could not be serialized are
listed as missing. Resources are owned at acquisition: stop admission, settle
or drain accepted work, release residency, leases and cache, then
dependencies.

The managed-process boundary is a volatile precondition. `read-only` and
`workspace-write` use the one Host probe; permitted degradation keeps managed
lifecycle and resource seams and Host-mediated HTTP. Missing strict guarantees
reject only operations requiring them. `full-access` retains child lifecycle
and resource ownership while omitting managed Python confinement. A degraded
boot is not a failed CodeRun.

## Composition and validation

The execution subsystem has three parts: the scheduler (the two lanes and the
wake table), the code host (resident process, event loop and namespace
commits) and Operation dispatch (admission, authorization and settlement).
`context_supervisor.py` owns writer opening and quarantine. New module names
describe their domain concept; `_runtime` and `_ops` suffixes are refused by
`check_banned_suffixes.py` except its explicit existing-path inventory.
Adapters read or submit through these authorities, never another execution
store.

[Runtime model](runtime-model.md) owns supervision;
[Code-act execution](code-act-execution.md) owns the resident process and the
effect boundary; [Context lifecycle](context-lifecycle-and-data-plane.md) owns
context sections and Maintenance; [Messaging and
delivery](messaging-and-delivery.md) owns routing between Agents.

Behavioral evidence lives in `packages/perdura/tests/integration/runtime/`,
`packages/perdura/tests/unit/kernel/run/` and
`packages/perdura/tests/unit/kernel/execution/`. Run the repository selector for
changed or targeted work; file existence is not an acceptance receipt.
