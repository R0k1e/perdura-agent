# One execution model: Inference and CodeRun

Status: Accepted
Review date: 2026-12-18
Supersedes: ADR-0002 (in part: the Runtime serializing top-level namespace writes)
Superseded by: None

## Context

ADR-0002 separated inference from Python execution and kept one resident
process per Agent. The first slice added that path beside the Step machinery
instead of replacing it. At `b916ad6` the code shows:

| Problem | Evidence |
| --- | --- |
| Two mechanisms for every concern | Execution (`_dispatch_step` and `_run_code_queue`), inference adapters, prompt assembly, recovery, namespace generations and events each exist twice |
| Step still on the hot path | `_inference_origin` returns None for Handle readiness, child results and cross-Agent messages, so they fall back to a Step Run |
| Two sandbox modes | At least eight branches on `execution_mode` or `submission_kind`; Handle `get()` has three meanings; `wait()` fails in the new mode |
| Long code cannot run | A CodeRun's absolute deadline is inference 300 s plus execution 60 s; syscalls stop at 300 s; expiry mostly kills the process and drops the namespace without a Python exception |
| Residency is not resident | Each CodeRun cancels every task it created; one Agent's CodeRuns run strictly in series |
| No single failure channel | Three paths return failures to the model, which sees one detail line without traceback or output |
| Routing is only tool calls | A finished delegation does not wake Personal; a follow-up is not routed back to its delegation; `work.create` guesses its delegation refs from the current anchor |
| Namespace invisible | The new prompt path hard-codes `namespace_observation=None` because only Steps produced observations |
| Size and performance | Personal holds 254,622 pending deliveries of failed Runs; Host RSS reaches 6–7.9 GiB after 60 s; 573 MB of a 2.25 GB store are Step prompt copies |

Patching both paths makes each harder to delete. This decision keeps one.

## Decision

1. **One execution model.** An Inference is one model call; a CodeRun is one
   Python program submitted to the Agent's resident process, from submission
   to settlement. They are the only executions. Step and Run retire;
   historical records stay readable. A CodeRun's `origin` is `inference`,
   `subscription` or `maintenance`; execution, settlement and recovery are
   identical for all three.
2. **Seven objects.** Context (the Agent), Message, Inference, CodeRun,
   Operation, WorkItem and Subscription. The Inbox is a partition of Context
   state, not an object.
3. **Raw records are queryable; the runtime reads snapshots.** The
   ContextActor appends raw records and updates the affected snapshots in one
   transaction. Restart, wake, routing, prompt rendering, parent views and the
   Dashboard read snapshots only. Raw records are indexed and read only by
   explicit paged queries such as `me.history`. A snapshot holds current state,
   not history; a missing field is a write defect, never filled by reading
   records.
4. **Concurrent CodeRuns share one namespace.** Each Agent has one resident
   process, one event loop and one global namespace `dict`. Every CodeRun is an
   asyncio task compiled with top-level await against that dictionary; a
   top-level write is visible at once. Switching happens only at `await`.
   There is no per-CodeRun overlay: mutable objects are shared by reference,
   so an overlay would isolate only rebinding. Submission compares the
   top-level names the new code writes with those of running code and reports
   any overlap. A contextvar attributes child tasks, syscalls and output to
   their CodeRun; a CodeRun settles when every task in its scope ends, and
   cancelling it cancels only its scope.
5. **A Bash-like code tool without an absolute deadline.** The model-side
   `code` tool (`title`, `notify`, `wait`, `background`, `progress_reminder`)
   waits for settlement and returns it as the tool result; past the wait window
   (default 30 s) it returns "still running" and the code continues. An
   external operation's own timeout raises `TimeoutError` in Agent code. A
   CodeRun without progress produces a long-running reminder starting at 10
   minutes and doubling. Cancellation raises `CancelledError` with a grace
   period. Only a resource breach kills the process: its running CodeRuns
   settle `interrupted`, with the line each coroutine stopped at and the
   committed and unknown Operations, and the namespace returns to its latest
   commit. The namespace commits at every settlement and before process
   reclaim. Settlement states are `succeeded`, `failed`, `cancelled`,
   `interrupted` and `needs_decision`; one settlement fact carries the value
   summary, output tails, traceback and Operations.
6. **One Inbox, one wake table, one atomic claim.** Every reason to wake a
   model is a typed Inbox input. A fact has exactly one consumer, claimed in a
   fixed order: a live awaiting coroutine, then a matching message
   subscription, then the wake table. An inference claims every pending input
   atomically at its start. The consecutive no-progress ceiling counts
   CodeRuns per source instead of Steps.
7. **Instructions, not a goal; WorkItem is the only settlement unit.** A
   Context has instructions that its creator edits and that never settle.
   Creation makes an Agent and carries no work. Work comes from delegation
   (`agent.delegate`, which creates the receiver's WorkItem in the receiving
   transaction) or from `work.create`, and settles only through
   `item.complete` or `item.cancel`. The delegator's `returns` is validated at
   completion. A CodeRun's last expression value is shown to the model only.
   Top-level `return` does not exist.
8. **Outbound messages only from code.** Model text is recorded in the
   Agent's own context and sent to nobody. The text reply path
   (`InferenceReplyRecorded`, `reply_to`) is removed.
9. **Handles under asyncio.** An object with an end (an Operation, a
   WorkItem, a sent message, a card) is awaitable; a persistent object (an
   Agent, a Channel, a subscription, a session) exposes methods. A call submits
   its work at once. Cancelling the waiter does not cancel the work;
   `await h.cancel()` does. `await h.state()` reads the snapshot. `wait()`,
   `suspend()`, a waiting `get()`, `HandleNotReady` and `handle.ready` are
   removed. Replies are awaited with `await m.response()`.
10. **Two routing layers and one subscription primitive.** Between Agents
    the Runtime decides deterministically: explicit target, then the reply
    chain to a delegation anchor or card, then Personal. Inside an Agent the
    claim order of rule 6 decides. `events.subscribe(source, action=None,
    notify=...)` takes an `async def` action run as a `subscription` CodeRun,
    or wakes the model when the action is None. Received messages are a source;
    Personal subscribes only to its own messages.
11. **Short prefixed ids.** New object ids are a one-letter class prefix and 12
    base32 characters of the intent digest that makes creation idempotent, so a
    retry yields the same id. A Context id that collides with another intent
    extends one character at a time. `me.get(id)` returns a Handle for every
    class except CodeRun, whose `r_` id is for the model side only.
12. **Agent-edited context; Maintenance is an inference.** The prompt has
    five sections: the Runtime-owned system section, standing context, work
    history, tail and current state. `me.context` exposes `standing`,
    `history`, `tail` and `state` as plain lists, diffed at settlement. Tail
    and state edits apply at the next inference; standing and history change
    only in Maintenance. Maintenance is a maintenance-mode inference whose code
    runs at once; its standing and history edits are staged on a frozen
    revision and published atomically when the inference ends. The Runtime
    writes no summary. Over budget after Maintenance, rendering omits the
    oldest tail entries by id and requests Maintenance again.
13. **Grants are once or for the workspace.** Without a goal, no grant is
    scoped to a goal or to an instructions revision. A grant answered on a card
    covers one Operation (Allow once) or the workspace. A workspace grant is
    durable state of the requesting Context, recorded through its records and
    read from its snapshot; it covers later calls, CodeRuns and subscription
    firings, survives Host restarts and ends when the Context closes. A child
    Agent starts with its parent's workspace grants as they stand at its
    creation, at every level; grants made later stay on the Context that
    received them and reach no parent or sibling. The former task
    grant is the workspace grant. Always-allow entries and continuing object
    rules are unchanged.

## Partial supersession of ADR-0002

ADR-0002 stated "The Runtime serializes top-level writes to that namespace".
Rule 4 replaces that sentence: CodeRuns of one Agent run concurrently and
write the shared namespace directly. Independent inference and code claims,
one resident process per Agent, no restoration of Python stacks, and
interruption with committed and unknown Operation outcomes remain in force.

## Reopened decision constraints

Each row below is quoted from
[decision constraints](../architecture/decision-constraints.md) as it stood
at `b916ad6`, with why its `because` no longer holds.

| Row (do_not) | Why the basis no longer holds | Disposition |
| --- | --- | --- |
| Restore `wait(until=)` or Agent-facing `wake_reason=until` | `wait` is removed (rule 9); timers are subscriptions and `asyncio.sleep` | Deleted |
| Restore `wait(reply_to=)` as the message or confirmation entrance | The positional `wait(target)` it defended is removed; replies use `await m.response()` | Deleted |
| Restore uncaught `HandleNotReady` auto-park, or make `get()` park | Parking and `suspend()` no longer exist; code is never interrupted for an unready result | Deleted; rule 9 row added |
| Accept `opening_brief`, `str`, `dict`, mixed Handle collections, or unrelated Handles as `wait` targets | There is no `wait` dispatch | Deleted |
| Let a parking Step's own printed output wake it | No Step parks | Deleted |
| Let a runtime notice reopen a settled goal other than Personal's | A Context has no goal (rule 7) | Rewritten for completed WorkItems |
| Decide or persist goal/execution-dependent wake eligibility when a message arrives | Its basis was overlap with a returning or suspending Step; consumers are now decided by the atomic claim (rule 6) | Rewritten for the claim |
| Restore an Agent asyncio facade or prebound asyncio | Its reopen condition, an Agent concurrency contract, is met by rule 4 and rule 9 | Deleted |
| State an in-Step browser bound as a number of the browser's own, or give its members a class per kind; Give an in-Step browser member a `timeout` parameter | The shared syscall ceiling and the Step deadline are removed; each operation carries its own timeout (rule 5) | Merged and rewritten |
| Put a dead sandbox's exit status or a deadline's value in `StepError.developer.summary` | `StepError` retires; the same signature rule applies to the CodeRun settlement | Rewritten |
| Name the construct or the value of a not-taken `return` in `StepError.developer.summary` | Code compiles as a module and has no top-level `return` (rule 7) | Deleted |
| File a failed Maintenance or Compression Step's report in the NORMAL lane | Lanes and Compression retire; Maintenance is an inference with atomic publication (rule 12) | Rewritten |
| State a provider's error text in `RunError.message`; Add a second caller-facing origin field that can disagree with the typed failure classification | Duplicates; Run retires | Merged |
| Infer execution, return, forwarding or suspension from model text without a native call | Return and suspension no longer exist; model text is never sent (rule 8) | Reworded |
| Restore `context.run`, `RunHandle`, or any Agent/Public/SDK operation creating, addressing or exposing an execution | Its because said opaque execution ids belong only to Dashboard evidence; the model now sees CodeRun ids to cancel or reference its own code (rule 11), while Agent Python still never receives one | Rewritten; rule kept for the Agent Python, Public and SDK surfaces |
| Give an execution a caller-supplied name or manual rename | Automatic naming spent a model call per execution; the model now names each CodeRun with `title` | Rewritten |
| Change creation arguments or return shape, or erase prior goal completion | Creation carries no arguments or return shape (rule 7) | Rewritten |
| Put the goal's typed result on an execution, or complete the goal merely because execution stopped | No goal result exists; the rule now holds for WorkItems | Rewritten |
| Keep a suspended or paused execution open and reuse its authority after wake | Nothing suspends | Deleted |
| Refuse or defer `return` because a conversation input assigned to it is unread | No `return` and no Step input reservation | Deleted |
| Release unread input only for some input kinds or some terminal phases | Step reservations retire; an inference claims all pending input (rule 6) | Rewritten |
| Key the retained transcript, its compaction state, its budget crossings or the Step number by execution | Steps and compaction retire; the five sections belong to the Context | Rewritten |
| Resume, reopen or resettle an ended execution to continue a conversation; Retry a failed execution by posting a Message, or by executing its recorded code again | Duplicates; restated for Inference and CodeRun | Merged |
| Order the conversation lineage by timestamp or by materialized Step order | No Step order exists | Rewritten |
| Render an execution name or a Context title into the prompt | The running-code column shows each CodeRun's model-written `title` | Rewritten to Context titles |
| Replay a failed Compression Step's compaction-source request as an ordinary retained turn | Compression retires | Deleted |
| Answer a provider context overflow on a path of its own, or drop turns for it outside the one context remedy | "A drop leaves a past that cannot be read back" fails: `me.history` reads every raw record back; Maintenance is the one remedy and must run over budget | Rewritten |
| Gate a Compression Step on its predicted relief | Compression retires; the rule applies to Maintenance | Rewritten |
| Stop listing a Handle in a state-projecting configuration…; Bound `[Handles]` by a row count…; Set a Handle's states from the delivery of `handle.ready`; Give a Handle type its own lifecycle field… | The Handle directory and `handle.ready` retire; Handles are namespace values shown by the variable observation | Merged into one row |
| Make `state()` read its authority when called | No Step loop to spin in; `await h.state()` reads the snapshot | Rewritten |
| Carry the resolved Handle states in the recorded Step runtime context or in the block submission | The Step runtime context retires | Deleted |
| Append a Message for a running Operation's progress | Prompts render from snapshots, not from Step assembly | Rewritten |
| The section "Compute deadline and lost Steps": kill at the compute deadline; stop Step code from a second thread or by cancelling its task; raise the stop inside a runtime frame; checkpoint the namespace during a Step; re-attach a Handle for a lost Step; no wall-clock class ceiling because the Step deadline bounds the call | No absolute deadline remains; cancellation is standard asyncio cancellation; the namespace commits at every settlement (rule 5) | Section rewritten as CodeRun cancellation and interruption; the `CommandRefusal` row moves to its own section unchanged |
| Gate a non-root Task's Job-scope statement write…; Put the identity check in a Job or Instance command…; Hold a Job's interaction mode in process memory…; Give the interaction mode an Instance default or a Task override | Task and Job are retired words | Reworded with Context roles; rules kept |
| Report a consecutive-signature ceiling as `infra_failure` … a repeated `SANDBOX_FAILED` Step included | The ceiling now counts CodeRuns | Reworded; rule kept |
| Let a return settle its Run while a WorkItem of its Context is open…; Reclaim a workspace while a Context in it holds an open WorkItem… | Duplicates; no return settles anything | Merged into a reclaim row |
| Return a schema-valid placeholder that only names what is missing | Moves to WorkItem completion | Rewritten |
| Let an Agent close, cancel or pause its own Context | Its because named return and `RunFailed` | Reworded; rule kept |
| Reclaim a workspace whose goal failed | A workspace persists until the person archives or deletes it | Rewritten |
| Reclaim a workspace by a timer or an elapsed-time grace | Workspaces are no longer reclaimed; the rule now governs closing idle child Agents | Rewritten |
| Give an Event action its own effect contract | Its because described an action binding one tool's arguments; an action is now Agent code (rule 10) | Reworded; rule kept |
| Record WorkItem fulfilment outside its `complete`… | The Context result store retires; WorkItem is the only result | Rewritten |
| Copy an Allow once grant into a child Context | Its because said task grants remain on their requesting Context and current goal; there is no goal, and grants are once or for the workspace (rule 13) | Rewritten |
| Return a response body as inline base64…; Give a Step a stored secret's plaintext…; Admit a second automatic execution from the same Channel and input Message | Rule holds; Step wording only | Reworded |

## Rejected alternatives

- Per-CodeRun threads: preemptive switching needs locks in Agent code, gains
  little under the GIL and cannot be cancelled safely.
- Per-CodeRun processes: the namespace could only be passed by serialization,
  losing reuse of variables and functions.
- Per-CodeRun namespace overlays merged at settlement: false isolation for
  in-place mutation, and long work's intermediate results become invisible.
- Wrapper methods for context edits: a settlement diff gives the same
  protections (pinned items restored, standing and history edits refused
  outside Maintenance, conflicting edits to one id refused) with plain lists.
- A separate reference-name layer over ids: two names for one object need a
  mapping table; a short id is used everywhere.

## Consequences

Step, parking, the per-execution inbox, automatic execution naming, the
Handle directory, Compression and Runtime summaries, the Context goal and its
result store, and the text reply path are deleted in the sibling members.
Historical Step and Message records migrate one way as read-only raw records;
rollback uses the pre-upgrade Instance snapshot. The Public API becomes three
steps: create a Context, delegate work, read the WorkItem result.

## Enforcement

The decision-constraint rows listed above are rewritten or removed. Added
rows under "Execution model" state rules 1, 3, 4, 6, 7, 8, 9 and 12. Import
contracts keep runtime paths away from raw-record queries. Acceptance runs a
two-hour CodeRun beside an ordinary conversation in one Workspace, a
cancellation with cleanup, a Host restart that restores the namespace and
reports unknown outcomes, two delegations settling in reverse order, and a
follow-up routed without a Personal inference.
