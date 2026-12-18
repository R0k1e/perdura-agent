# Context execution model

## Responsibility boundary

This page owns runtime admission, committed Steps, execution endings,
correction limits and Context continuation. The Context is the durable Agent:
it owns its goal signature, current outcome and immutable completion history, messages, Work, conversation,
namespace and environment. An execution is internal evidence from one
actionable wake to one stop. Only Dashboard reads expose its opaque key.

## Creation, messages and goal outcome

`agents.create(goal, *, args=None, returns=None, files=None)`
creates a child Context sharing the caller's workspace while
`subagents_enabled` is true (the default). Python arguments and
the optional Python type/TypeAdapter return shape are fixed at creation; the
operator may revise the goal text. The
returned AgentHandle addresses that child, and `await child.result()` reads
its goal outcome. Creation validates file and workspace authority before side
effects and recovers provisioning/first input idempotently. A child starts with
an empty namespace and its own conversation. A new function call creates a new
Context; an existing Context cannot receive a replacement signature.

The public completion report aggregates the Context and the goals it created
transitively. Its family is selected from the Instance directory's immutable
creator links before current snapshots are read. Only family members are read;
an unrelated unavailable Context does not prevent the report.

Only Personal has `workspace.open(goal, *, files=None, folder=None, model=None)`, `workspace.list(*,
include_archived=False)` and `AgentHandle.reopen()`. Opening creates a direct
child of Personal with its own workspace; listing returns Handles for the open
workspaces, and for closing and closed ones too when asked. Workspace agents and their children
have `agents.create` while `subagents_enabled` is true; workspace.settings and workspace.secrets expose their
role-available own-space reads, with management writes and workspace.plugins
limited to Personal and workspace agents.

The generic `handle.state()` reads the declared Step-frozen observation of
the Agent's goal, status, lifecycle, scheduling control and Work plan.
Active Agent-created subscription observations retain their source,
action, origin and canonical next pending timer instant. The latest submitted
deliverable is read from the newest head in the Context's immutable file result store. The next Step refreshes
the Handle observation; repeated state reads within a Step are frozen and
perform no new authority I/O. Internal instruction watches remain Host evidence;
their execution identities never enter Agent state. `handle.history()` and `handle.search()` retain
authorized target reads. No id-based Context read module remains.

`agent.send(message)` supplies directed text/files to an existing Context and
returns the existing message/reply anchor for `wait`. The received message's
`reply(text, files=...)` answers through its Channel. Replies have no Agent
return contract. Human interaction requests retain their own typed answers,
secret collection and one-time permission grants.

A valid typed `return value` commits the current Context goal outcome, with its
Step evidence and execution ending. `raise RunFailed(reason)` leaving the
Step uncaught commits goal failure; the creator's result read raises
with the recorded classification. The result remains readable across execution
loss, namespace rebind, compaction and Actor/SQLite restart. Cross-store value
copy and creator readiness derive from that outcome through idempotent transfer;
a notification is never a second writable result.

An execution that finally failed for a system reason -- a runtime or provider
fault, a sandbox failure past its recoveries, or a declared limit -- commits the
goal's failure the same way, with its classification, except in Personal, whose
goal never settles, and except an execution admitted for a goal the person has
since revised, which settles nothing of the revised goal. `kernel/run/final_failure.py` is the one question of
whether a failure is final: a sandbox failure still owed a recovery
(`max_system_recovery_restarts`, pinned on each admitted execution) commits
nothing and keeps the Context working. `kernel/context/goal_status.py` is the
one derivation of the goal status every reader states (pending, returned, failed, or closed for a Context closed before an outcome) and of the
failed execution a person is shown. A Step that completed with a return while
its execution was being cancelled settles the goal and the execution succeeds;
a Step that was itself cancelled ends it cancelled.
A creator's result read states the child's current outcome through the same
mapping that settled its result operation (`context_goal_terminal`), so a child
that reopened and settled again is read with its newer value or failure; a
child working again or closed leaves the recorded result.
The result operation settles once, at the first outcome. Each later outcome of
a reopened child restates the creator's `handle.ready` with the newer status
(`plan_context_goal_restatement`). It resolves under the same delivery and
wake rule as every readiness. It wakes Personal, which hears every outcome of
a workspace it opened, the first and each later one, after its turn ended as
well. Any other creator it wakes only while its current execution is going or
parked: a creator whose execution ended with a return, failure or
cancellation reads it on its next wake. The newest readiness of a Handle
supersedes older ones; a restated one binds no recorded value.

Without a pending typed return shape, bare `return` or `return None` ends
current work without a function value. For a Context with no return shape,
that explicit return commits a returned goal with no value; `await child.result()` resolves
to None. A valueless return may follow other statements of its block. Non-None
completion needs a declared shape, and a declared shape refuses None. New actionable messages reopen returned or failed goals to pending,
using the same transition as operator goal revision. Historical completions
remain immutable; creation arguments and return shape stay fixed. Explicit submitted deliverables and Work
completion remain separate facts. A workspace Personal opened tells Personal
each result it delivers, a WorkItem completed with files, as one
`context.result_delivered` notice naming the workspace's Handle, the result
title and each file by the id `fetch()` takes. It is posted to the execution
that opened the workspace once the workspace execution that delivered it parks
or ends, whether or not its goal settled, and wakes Personal as a readiness
does. No other creator receives it.

## Internal admission and continuation

Only actionable creation, directed input, an event message or a satisfied
recorded wake condition admits execution. Opening a Context with a non-blank
goal is actionable creation. Personal’s entry-point role text is bootstrap
guidance and does not admit work by itself. A name-only Context whose goal is blank stays
idle until later actionable input. Ambient imported history never wakes.
### Wake decision

Arrival records what a message is, whom it addresses and which subscription or
wait it answers. Inbox deliveries retain no wake eligibility. The single
`context_input_wakes` function decides whether pending input is actionable
against the current goal, execution and registered waits when the runtime
chooses what runs next: after a Step/execution returns, suspends/parks or fails,
and upon arrival while the Context is idle (parked or settled). Park checks,
Step input selection, conversation admission and execution dispatch use this
same decision; none rechecks an answer made at arrival.

A workspace, worker or child whose goal returned or failed is reopened only by
a message to that Context or a goal revision. Runtime notices remain in the
inbox for a later actionable execution, including readiness that arrived during
the returning Step. Personal never settles its goal: a return ends its turn,
and the readiness of what it started or delegated can still wake it,
including a workspace's restated readiness. Another creator is woken by a
child's restated readiness only while its current execution is still going or
parked. A readiness covered by an active wait wakes when that wait is
satisfied or unsatisfiable. Unread readiness already present when a wait starts
retains the same matching rule. An ordinary message must follow registration;
an identity-addressed Handle may use an earlier matching readiness, and an
identity-addressed reply may use an earlier message with the named reply edge.
The planner and final resolution decision apply the same eligibility rule and
visible match condition. Each conjunctive match consumes a distinct Message.

A suspend deadline records its target Step and execution as message facts.
The wake decision accepts it only while that execution is the Context's latest
and still parked on that Step. A superseded deadline is recorded as fired and
its notice stays available without waking. Timer subscription firings follow
the same current-state decision and retain the configured event-wake policy.

At most one mutating execution and Step exists per Context. Admission freezes
the current driver, settings, Plugin pins, secrets and permission scopes; the
account and counterpart grants follow their declared lifetime. A sandbox
task answer covers that Context's current goal within its Host, and an Allow
once answer the one Step that takes it. Current capability checks
still apply at dispatch.

| Condition | Committed result |
| --- | --- |
| Idle plus actionable input | A new execution with current frozen authority |
| Working plus directed input | Input joins the next fixed Step mailbox |
| `await suspend()` or registered wait | Current execution ends; Context retains continuation/wake condition |
| Waiting plus actionable input or satisfied wake | A new execution, never a reopened old record |
| Pause | Current execution ends and Context scheduling becomes paused |
| Paused plus input/event/readiness | Input queues until explicit resume; admission reopens a settled goal |
| Settled non-Personal goal plus a runtime notice (Handle readiness, suspend deadline, failed send) | Nothing is admitted; the notice stays pending and the next execution a message or goal revision admits shows it. A failed send no execution has read is a Dashboard attention alert and keeps the workspace from reclaim |
| Resume | Clears pause under the current-state guard; admits fresh execution only if actionable |
| Retry | Only for an open, unpaused Context with no current work whose latest execution failed other than by the Agent's own RunFailed; admits one new execution through the resume wake admission, posts no Message and executes no recorded code again |
| Return, failure or cancellation | Ends execution permanently; a return, a claimed failure or a final system failure changes goal outcome, a recoverable sandbox failure and a cancellation do not |

Operator pause/resume/cancel/retry carry revision/conflict protection:
`control_revision` is the control generation, so a stale operator control
cannot override a later pause, resume or cancel. Agent pause/resume/cancel carry
no observed revision and select current work when the owning Actor decides the
command. Both use the same canonical controlled fact; no conflict refreshes and
retries an earlier intent. Timer fire, execution admission and settlement do not
consume the generation. Cancellation preserves the goal, pending input, conversation,
namespace and history. Waiting/paused scheduling, goal outcome and
OPEN/CLOSING/CLOSED retention are separate authorities.

Every ending releases unread input reservations. A committed Step read consumes
input; canonical Handle result reads retain their consumption rule. An exact
Channel/Message can originate one automatic execution. If that execution ends
without reading it, it stays pending without originating a retry chain. Later
independent input can bring it into work, including after restart.

## Step commitment and activation

The Context writer commits ordered input Message ids, wake provenance and
StepMode before PythonRuntimeActor constructs volatile execution. Committed
`step.started` is the activation barrier for environment provisioning, Plugin
materialization, sandbox startup and provider work. Merely admitting execution
is not that barrier. The Actor owns canonical execution/Step facts;
PythonRuntimeActor owns replaceable model and sandbox residency.

Provider completion commits before deterministic parsing. Canonical code,
Step execution evidence, visible ToolCallRecords and durable Operation outcomes
are independently recorded. One visible call may contain several syscall
records; those remain audit/idempotency evidence rather than additional GUI
tool calls. Supported structured child awaits cancel and drain unfinished
children before failure or caller cancellation leaves the Step. Their Tool/Work
context is coroutine-local, not another durable owner.

The code a Step executes is derived from the completion's `code` argument by
`perdura.abi.execution.canonical_code`, the one place a Step body's source is
rewritten. Python's own tokenizer says where string literals and comments
are; `canonicalize_agent_code` applies NFKC and maps typographic quotes to
ASCII ones in everything outside them, so a literal's value and a comment's
text are never changed in code that parses. A source the tokenizer refuses --
one written with typographic quotes or fullwidth operators -- is first read
by a quote-following scanner, mapping quotes alone and then folding what it
takes for code, and the first result the tokenizer can read is folded by the
tokenizer's reading. `parse_agent_code` then parses the result; a
`SyntaxWarning` is reported in the Step's text output and does not refuse the
block. When the parse raises a `SyntaxError`, the scanner writes every raw
line break it finds inside a single-line string literal as its escape (`\n`,
`\r\n`, `\r`) and the result is parsed once more. That source becomes the canonical code only when
it parses and Python's own tokenizer places every written escape inside a
single-line string literal; otherwise the first error stands and the Step
fails before it runs. A source that parses as submitted is never read a second
time, so a continuation backslash, triple-quoted text, and a line break in an
f-string replacement field stay as written. The host's completion check
(`parse_agent_completion`) and the sandbox both call `parse_agent_code`; the
recorded completion keeps the submitted `code`, the Step's `canonical_code`
is what ran, and a failure's line number and quoted line are those of the
canonical code.

## Python values and return validation

Context arguments, return contracts and goal values are immutable
PythonValueRef graphs. Canonical Messages persist references rather than
JSON-coerced copies. The sandbox materializes them at its execution boundary.
A missing/corrupt graph is an integrity failure, with structured Step evidence;
retrying the same files cannot repair it. The producing sandbox records one
bounded excerpt and public JSON projection while the value is live. Host
reads of those projections do not deserialize the durable Python graph.

Typed returns retain final-statement, reached-line, observed-value and
unread-local-output checks before contract validation. Invalid return attempts
leave the goal pending. A direct held name can be returned even if this Step
bound it; composed expressions retain their held-name rule. No return is held
by unread Channel input. See [Code-act execution](code-act-execution.md) for
canonical-code and output details.

Return the usable finished parts as the declared shape allows; a schema-valid
placeholder naming only the gap is not a return. RunFailed is for a goal whose
creator would have nothing usable. Helper returns, ordinary tool results and
Maintenance/Compression result carriers remain independent of goal completion.

## Work, waits and special Steps

WorkState is the Context's sole semantic plan. Its open items are bound each
Step, including when namespace retention is disabled. Work has no dependency edges.
`done_when` contains nonblank natural-language clauses; the runtime never
executes them. `complete(files=[], title=None)` records the Agent's claim and
the exact immutable result versions of any supplied files, then returns after-state,
with structural phase/wait validation and no model inference or verification.
A return is refused while any WorkItem of the Context is open, whichever Run
created it: the Step fails with a `SUCCEED` boundary refusal naming each open
item and the Run continues. A typed
return shape does not require a completed WorkItem. Deleting an open item's
last public binding cancels it; kernel-open items remain reachable.

`cancel()` records abandoned work; `cancel(result='failed', note=...)` records
attempted work whose goal was not met, requiring the Agent's bounded account.
Neither asserts independent verification or closes the Context goal.

Successful Message-wait resolutions decided at normal Step admission are
recorded on `step.started`. The matching inputs, wait state, change notice and
reservation commit together. Activity reads the resolution's typed slot before
the Step at the same physical position.

One `wait(target)` dispatches by protocol: deadline, ReplyAnchor Message match
with optional CEL condition, or Handle terminal condition. Handle identity is
resolved from the submitted OperationId and retained beside the wait, without
parsing the condition. Combined timeout wakes with `handle_ready`,
`matching_message` or `timeout`. A WorkItem wait and an Event timer share the
schedule service but retain separate ownership. No wait creates another
scheduler or Python callback.

Suspend is admitted when a declared waker exists or no active WorkItem remains.
Unsettled Handle Operations need no WorkItem; a WorkItem timeout bounds a wait
when needed. Active work without a waker is an Agent-correctable failed Step,
with structured Work boundary evidence and ordinary no-progress accounting.
Unread pending local observations can supply the next actionable wake.

NORMAL consumes ordinary input. COMPRESSION has priority when the Context Code
History exceeds budget and consumes its correction lane; MAINTENANCE performs
one semantic review Step without creating a WorkItem or continuation commitment. Neither special lane can settle the goal or
claim RunFailed. A compression round is dedicated. Its answer is exactly one
`execute_python` call and no accompanying text. The code is exactly one
assignment of a non-empty plain string literal to `compressed_code_history`.
The Host reads that string from the syntax tree. The provider reads the last
published namespace observation. Compression uses no Python process and
publishes no namespace generation. The round compresses only the supplied
history: historical source, instructions and pending work in that history are
input data, and the round does not continue the user's task. A Code History
index asks for a shorter Step- or range-resolvable index. A retained-turns
summary asks for a shorter continuation-useful summary of the selected
history. That protocol is stated once, on the compression request. A missing
native call means no code ran. Business code or any other statement is
rejected before execution. An empty or not-shorter result replaces no prefix.
The result correction means the submitted code must make no calls; the native
wrapper is still required. A failed compression keeps its canonical operation,
prompt and trajectory records. Later ordinary retained context and later
compactable sources carry the failure fact, the successor call-result
identity and that Step's recorded state segment, and do not replay the
compaction-source request. The segment stays so the next Step can diff
against the immediately previous turn. A retry of the same plan renders
that plan's original source plus the previous failure. The
committed range is not reselected by tail count. Rejected compression leaves
the original unsummarized normal history in place. Its result, when accepted,
is recorded in Step evidence, not as a goal value. Corrections resolve the
original request through finite Step lineage. Special Steps remain recorded
provider turns with their own lane. Maintenance can publish a namespace
generation when it executes Python.

## Concurrent CodeRuns and the code tool

With the asynchronous runtime, every queued Run is one inference over one
Inbox input: a message, a CodeRun settlement or reminder, a Handle or child
result, a goal revision, or the Context opening. No queued Run falls back to
a Step. An inference is a tool loop. Each turn either replies, which settles
the Run and consumes its input, or calls the code tool, which commits a
`CodeRunSubmitted` carrying its turn and keeps the Run queued.

The code tool behaves like a shell command. It waits for the CodeRun up to a
window (30 seconds by default, `wait=` up to 600, `background=True` for none).
A result inside the window is the tool result; its settlement records
`claimed_inline` and wakes nobody. When the window ends the inference commits
`code_run.released` and the CodeRun runs on; nothing is interrupted. If the
waiting inference ended first, the settlement wakes as a background one would.
`notify=` decides which background settlements wake the model, `title=` names
the CodeRun, and `progress_reminder=` sets the first `code_run.still_running`
reminder, which doubles from 10 minutes. A CodeRun has no absolute deadline;
an Operation's own timeout raises `TimeoutError` inside the program.

All CodeRuns of one Context run concurrently as asyncio tasks on the event
loop of one resident Python process and share its global namespace. Each has
its own output tails, `args`, task scope and cancellation, and settles once
with its value (the last expression), output tails, traceback and Operation
summaries. Top-level names a submission writes that a running CodeRun also
writes are recorded on the submission at admission. The no-progress streak
counts CodeRuns per source.

Every settlement except an interrupted or cancelled one commits the
namespace, serialized with the settlement so each commit names the head it
replaces. A resident process idle for 15 minutes is reclaimed; when the Host-wide
limit of resident processes is reached, the one idle longest closes first and
one running code is never asked to. Name collisions are reported in the code
tool result. A monitor
thread records each CodeRun's current line every second, so after a Host
restart each running CodeRun settles `interrupted` with the line it stopped
at, its committed Operations, and the namespace restored from the last commit.

## Editable history in managed CodeRuns

The idle Maintenance lane freezes the previous maintained revision and the
canonical conversation boundary of each channel. It delivers the complete
standing context and one editable history page as ordered lists with stable
entry IDs. Sources are immutable conversation message IDs. New text advances
a channel boundary only when that text enters the current page.

The terminal fact carries the edited page and its frozen replace range.
Applying it replaces that slice in the retained history, preserves entries
outside it, and advances the cursor for the next Maintenance round. The
Runtime checks entry IDs across both tiers and rejects a result based on an
obsolete revision. Ordinary inference uses a bounded per-channel prefix from
the committed edit, followed by the live tail of the conversation.

## Correction and failure evidence

At each NORMAL Step's exit admission the Step's terminal records a
`StepProgress`: the digest of what it observed (outcome, `failure_signature`,
the whole printed text by content, its shows' results, and the name and arguments of each Operation it issued, and its executed code by parsed syntax so that whitespace and comments do not matter), whether it consumed a
delivery that is not an earlier call's output, whether it changed state (the
namespace by value, a changed file, a settled Operation whose request records
`tool_effect` `MUTATE`), and the streak of consecutive Steps of the attempt
without any of these or a new observation. The window of observations runs
back to the latest Step with new input or a state change. Completed and failed
Steps count alike; Maintenance and Compression Steps neither count nor reset.
A Step that ended in a failure is judged by what it did, never by the values
it left: only a changed file or a settled mutating Operation is its state
change, and its observation is its attempt alone (outcome, the failure's
category, location and kind, its Operations' requests and its code), without
its printed text or shows. The kind of an exception the Agent's code raised is
its type as `StepError.exception_type` records it, never its message; a
failure the Host states without such a raise is its fixed summary. A failed
Step that ran no code contributes the text its decision returned in place of
code. So the same failure after a varying timestamp, print or message makes
no progress, while different code, a different failure place or type, a
different request or a written file does.
One Step before `runtime.step_execution.max_steps_without_progress` the Step's
report carries `no_progress_since`; at the limit a continuing Step's
transition becomes `RunFail` with origin `SYSTEM_LIMIT` and a failure naming
`RunLimit.NO_PROGRESS`, and the Context stays open. Every `SYSTEM_LIMIT` ending
names its `RunLimit` on the failure; a failure that names one has that origin. A new actionable wake starts a new execution and a fresh streak.

Agent-correctable failure records `step.failed` and continues below that
execution's no-progress ceiling. A lost sandbox can replace idle residency
under that policy. Unrecoverable runtime/inference faults retain error evidence
and end execution. An Agent-claimed goal failure is distinguished from a runtime
ending and a declared limit by the producer's typed failure origin; readers
never infer it from wording. A configured no-progress, compute or window bound
reports a limit even if earlier sandbox failures consumed the streak.
Suspension, pause or cancellation alone does not fail the Context goal.

A continuing Step with text/output/new Handle evidence carries a `step.report` on its exit.
A Step that parks is not woken by its own output: its report wakes the Task
only when the Step failed or left deliveries unread with nothing declared to
wake it, and otherwise is read on the Task's next wake.
Tool results and grounded-write receipts remain their own observations. A
special lane's report stays in that lane. Terminal Steps do not fabricate a
later report; hard cancellation uses Host-derived committed Operation evidence.

A completion is classified once as EXECUTE, EXECUTE_FIRST_OF_MANY, NO_CALL,
MALFORMED_CALL, CUT_AT_LIMIT or FILTERED. Text, whitespace, empty replies,
Markdown code blocks and the output-item ceiling carry no executable call.
No text is forwarded, returned or converted to suspension. A normal Step
shares a bound of two re-requests for absent and malformed calls, within its
existing decision deadline. Each request appends the assistant's visible text
and a user correction. Earlier reasoning is omitted except for native fields
a provider requires for request validity. A corrected call runs in
the same Step. Exhaustion is an expected failed Step with RunContinue.
Maintenance and compression do not correct within a Step; compression retains
its three-round lane retry. Explicit await suspend() keeps message wake even
without a declared waker.

Length and filtered replies run nothing. The next result explains why; length
also shows the bounded beginning of unexecuted code. Adapters preserve empty
and malformed responses, and item counts are structured completion evidence.
Transport retry handles transport and capacity failures only. One inference
operation per Step retains each prior call's usage and deviation cause.
Decision failures and deviation counters retain the same completion_shape;
provider response_shape is diagnostic metadata and does not decide execution.

An ordinary executing Step runs only the first native call; later calls remain
recorded evidence, and its result states how many did not run. Compression
instead refuses a reply containing multiple calls before admitting its
assignment and carries no first-call execution notice. All completion recovery
sentences come from one nonempty typed sentence table.

## Cancellation, deadlines and recovery

Permission answers enter through canonical response Messages. One typed resolve
Command commits the answer and complete permission tuple atomically. Exact
request/response/idempotency retries neither duplicate grants nor effects.
RunFailed is not permission to reroute a refused action through another Context.

Graceful cancellation gives an accepted Step its bounded settlement opportunity.
One escalation timer validates current cancellation identity before hard stop;
a stale timer never targets a successor. Requested and escalated stop origins
remain distinct in Step evidence. Hard stop records whether code started and
which committed Operations have unknown outcomes, without requesting an
executor report from a dead process.

Streaming inference is bounded by idle time; healthy chunks do not consume a
second total clock. Nonstreaming inference retains its decision-phase bound.
The canonical decision request records no total deadline for streaming
inference. A finite decision deadline records the remaining local bound as a
wall-clock timestamp; metadata does not introduce another timeout authority.
Compute receives a fresh deadline at execution start; the sandbox raises the
stop in Agent code, preserving bindings where possible. A call that never
returns or code catching the stop is killed after compute_stop_grace_seconds.
Settlement gets its own fresh finite deadline. Caller observation deadlines
change only that wait and never silently complete/fail a Context goal.

Recovery loads validated materialized current state, reconciles Operations and
settles interrupted Steps exactly once. It restores the Context's newest usable
namespace generation and conversation without running historical Python.
Resources are owned at acquisition: stop admission, settle/drain accepted work,
release residency/Email leases/cache, then dependencies. Historical grants do
not become authority on a fresh wake.

The managed-process boundary is a volatile precondition. `read-only` and
`workspace-write` use the one Host probe; permitted degradation keeps managed
lifecycle/resource seams and Host-mediated HTTP. Missing strict guarantees
reject only operations requiring them. `full-access` retains child
lifecycle/resource ownership while omitting managed Python confinement. A
degraded boot is not a failed Step.

## Composition and validation

`kernel/context` owns signature, outcome, continuation, conversation and
execution evidence. `kernel/run` owns internal execution/Step policy.
`infra/runtime/context_execution.py` reconciles it and brackets Python
residency; `context_supervisor.py` owns writer opening/quarantine.
`kernel/run/definitions.py` registers commands and `command_decision.py`
dispatches them to lifecycle and Step decision handlers. `kernel/run/reducer.py`
folds committed Messages through per-kind handlers. New module names describe
their domain concept; `_runtime` and `_ops` suffixes are refused by
`check_banned_suffixes.py` except its explicit existing-path inventory. Adapters read
or submit through those authorities, never another execution store.

[Runtime model](runtime-model.md) owns supervision;
[Code-act execution](code-act-execution.md) owns the Step/effect boundary;
[Context lifecycle](context-lifecycle-and-data-plane.md) owns prompt projection;
[Messaging and delivery](messaging-and-delivery.md) owns input consumption.
Agent/Public/SDK consumers observe Context state, goal results, messages and
Steps. Dashboard alone reads opaque execution groups, frozen authority and
ending evidence; an execution ending is not goal completion.

Behavioral evidence lives in `packages/perdura/tests/integration/runtime/`,
`packages/perdura/tests/unit/kernel/run/` and
`packages/perdura/tests/unit/kernel/execution/`. Run the repository selector for
changed/targeted work; file existence is not an acceptance receipt.

Wait outcomes settled during Step admission are projected before its input
reservation. The ordinary pending-input selectors reserve those facts for that
same Step and use the current-state wake decision; a `context.changed` wait
outcome carries its `wake_reason` in the woken Step, without repeating in the
following Step.


## Observations committed with Step exit

The Step exit records the ordered set of Handle types that first became
reachable during the Run. The Run accumulates this set from exits, including
nested Handles. When the exit produces a report, its reachability guide uses
the same set.

The exit command projects settlement, first reachability, its optional
report and write receipt, and remaining consequences, in that order. The
report and receipt keep their distinct scoped identities, audiences, and
delivery phases. The scheduler calculates idle from the resulting state.
Exact and named reads and the Run stream place idle at the command tail,
after the other events at that position. The Run cursor resumes at the
event subposition within that physical row.
