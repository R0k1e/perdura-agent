# Message-to-mailbox pipeline

The canonical input is `perdura.abi.notice.message.Message`. Each exact Message
name either has one registered `MessagePresentation` or keeps the Message
internal; `perdura.abi.notice.message_definition.MessageDefinition` carries no
transform reference itself.

A registration states two things about one name, and neither is optional:
`MessagePresentationRegistration` carries a `MessagePresentation` and a
`perdura.abi.notice.message_visibility.MessageVisibility`. The presentation answers how the
Message is rendered; the visibility answers which executions' mailboxes it enters,
whether a delivery wakes a waiting execution, and which `StepMode` lane it belongs to.
`MessageVisibility.audience` is a closed discriminated union of relations:
`OwnRunAudience`, `OwnerContextAudience`, `OperationOriginRunAudience`,
`DeliveryOriginRunAudience`, `ChannelMemberAudience`, `ContextBroadcastAudience`
and `NoRunAudience`. `perdura.kernel.run.inbox_projection` resolves it
exhaustively: presentation gate, audience match, then the optional `admit`
condition. `wake` is `WakeAlways`,
`WakeNever`, or one named read-only predicate over the Message and committed
Context state, and `lane` is a fixed `StepMode` or the mode of the Step a declared
payload field names. `admit` and a wake condition both answer `bool` over
frozen inputs and are evaluated only for a pair the audience already selected,
so neither can widen an audience or produce a projection.

A registration declares its wake; the run decides which declared wakes it
holds. `EffectiveMessageDefinitionRegistry.resolve_visibility` applies one
delivery wake rule, composed at the Context artifacts from `event_wake_mode`
(`perdura.app.ablation_surfaces`). Event wakes belong to the work lifecycle, so
the rule keeps every declared wake only where the run holds the work
lifecycle. In the `minus_w` configuration it keeps the
declared wake of `communication.message_posted`, `context.metadata_changed`,
`context.changed`, `step.report`, `run.suspend_deadline_reached` and the
source facts (`event.source_item_refused`, `event.source_unavailable`,
`event.source_restored`), and resolves every other name, including
`handle.ready` and `event.fired`, to `WakeNever`. Nothing is hidden: each
delivery still enters the inbox and is rendered on the next Step.

Every reader takes the same resolved answer:

- the recorded `wake_eligible`;
- whether an `event.fired` or a source fact becomes a Context execution
  input (`project_conversation_input`);
- whether an unsettled Operation is a declared waker (`operation_results_wake`
  in `perdura.kernel.run.parked_waker`).

`await suspend(timeout=seconds)` is the time-only wait in every configuration. The
exit of the Step that parks registers one `SUSPEND_DEADLINE` schedule, which
the schedule executor fires like any other. Its `run.suspend_deadline_reached`
fact wakes the Task only while that Step's park still holds: its execution is
the Context's latest and still waits on that Step. Every wake admits a new
execution, so a deadline whose park another wake ended records its schedule as
fired and nothing else. The deadline keeps its wake in every configuration because
elapsed time is not an event. A plain `await suspend()` waits for a wake alone,
and the parking Step's own printed output is not one.

`resolve_run_delivery` also holds the one Context-level narrowing of every
declared wake: once a goal other than Personal's has been returned, completed
or failed, only `communication.message_posted` and `context.metadata_changed`
wake the Context. A `communication.delivery_abandoned` addresses the Context's
latest execution rather than the ended one that sent it. A failed send of a
settled goal that no execution has read is listed among the Dashboard
attention alerts with `delivery_failed` and keeps its workspace from being
reclaimed.

A send reports how it ended, success included: an email or IM delivery that
its service accepts commits `communication.delivery_succeeded`, which addresses
and wakes the sending Context the way `communication.delivery_abandoned` does.
Both name the message by the `message_id` the send returned and by its subject,
null for IM; the accepted one also lists in `refused_recipients` each recipient
the server refused while accepting the rest, with the server's reply, which is
always empty for an IM delivery's single recipient. A Dashboard delivery is the
Host's own ledger and reaches no Agent; an interaction request is answered
by its response and an IM activation greeting by its activation Handle, so
neither reaches the Agent as a second outcome item. A message to another Context has no
provider delivery: it is in that Context when the send returns.

Visibility is per registration target rather than per presentation object:
`communication.delivery_failed` and `communication.delivery_abandoned` share
one presentation and declare different wake policies. Execution lifecycle
facts remain internal evidence; the Agent reads its Step's own report and
retained code history rather than a second lifecycle mailbox item.

```text
Message
  → validate
  → owner project(data only)
  → common meta/timestamp normalization
  → owner guide
  → zero or one AgentVisibleMessage
  → automatic memory recall (per message, newly admitted Step only)
  → LLM mailbox render
```

Project owns visible payload data, redaction, media, handles, and bounded reply
previews. It never returns a second envelope or routing identity. Guide derives
ordered action guidance only when the current fact determines one exact next
operation; otherwise it returns an empty tuple. The common pipeline owns the
canonical Message envelope and converts `MessageMeta.at` to the final
agent-visible timestamp once.

An automatic approval for a configured model carries Host-derived disclosure
provenance alongside its canonical request. The operator reads the complete
request and delivery diagnostics. Agent error details, Channel history, mailbox
content, pending-interaction summaries and reply previews expose the model id
and opaque request references without the model endpoint, credential references
or provider arguments. This projection does not change permission resolution,
request deduplication or the canonical approval card. Delivery-failure projection
receives only the current input Messages' delivery-to-model bindings, derived
from their actual delivery records and canonical requests; provider error text
cannot reintroduce the private card into an Agent observation.

At execution projection assembly, the exact Context's core guide registrations and
the admitted Plugin runtime's registrations compose through the existing
`MessageGuideContributionRegistry` registration rules. Plugin owner exclusions
still follow that execution's effective configuration. Disabling all guides excludes
both core and Plugin owners. The resulting visible Messages are recorded in the
Step prompt snapshot; later Step inspection reads that snapshot rather than
reconstructing guides from the current registry.
`AgentVisibleMessage.meta.message_id` is the sole traceability key back to the
original durable Message. For cross-Context communication,
`RunInboxFrame.framed_message` resolves the receiver's
`context.message_received` reference to its original source frame before
presentation, using the receiver's attachment capabilities. The receive
fact's internal frame id owns local reservation and Step-input evidence;
`source_context_id` and `source_message_id` name the sole original posted
Message. Agent-visible identity, reply anchors and reply edges use that
original Message id. The receiver's communication and inbox views are derived
from the receive fact, without another communication POST or request state.
Its `data` field is one kernel object and is never a length-one
sequence. The Agent-facing mailbox item maps that object to `item.gist` (the
payload: inner tool-result gist, or the message body) plus `item.tool` /
`item.error` on tool rows.

One-to-one is why a Step's receipt is one canonical fact rather than a
rendering rule. `step.report` is minted in `decide_record_step_exit` from the
state that decision already holds, and is the mailbox item describing what
the Step itself executed; the execution record, first-reachable Handle
types and Step terminal it replaces stay canonical.
`run.handle_type_first_reachable` and Step terminal facts have no separate
mailbox presentation. `step.report` carries the Step's visible outcome and
the newly reachable Handle contracts; Dashboard execution evidence reads the
underlying facts directly.
What the Step wrote is its own item, `step.write_receipt`, and no per-write
item exists: a bounded observation of every
changed path could only be a second unbounded field of the report.
Paths that already existed in `me.workspace` when the execution started are not
that receipt: the first Step reads one `run.opening_brief` item, a Host
observation of the Context's workspace, creation inputs,
effective Skills and MCP servers, including connected tools when available.
A tool outcome is not one of them either: `plugin.<name>.tool_result` remains its own
item with its own audience and guides, because outcomes whose
`SyscallResult.value` shapes all differ could share one item only by giving up
the returned values.
`observation.show` is the citeable mailbox item `show(value)` mints for every
positional value that is not raw bytes, a `str` included: the Agent-facing
page is one contiguous text slice with explicit coordinates and continuation,
and the canonical Message carries the full text the Judge reads. `print` stays stdout / `[Observations]` and is not a mailbox
Message. File `show(path=...)` remains `plugin.tool-file.shown`, and its
projected data carries the `path` the observation block labels itself and its
next call from. A successful `show` of an image, a PDF, text, or a Python value
reaches the Mailbox through its own fact alone -- `observation.show` for a
value, `plugin.tool-file.shown` for `path=` or bytes -- so the file Plugin's
`admit` condition on `plugin.tool-file.tool_result` refuses that call's tool
result, matched by the name the runtime records for the registered `show`
tool. A successful `show` of a type the active model cannot attach publishes
no shown fact, so that condition admits its tool result: the text says the
active model cannot attach the type and that no content from the file is
included, and the call does not count as a show for a later write. A failed
or refused `show`, which mints neither fact, keeps its tool result. The
tool-result Message is still committed.
Every Plugin's tool-result registration also carries one shared admit
condition, and a Plugin's own condition only narrows it further. A successful
call whose whole value is one Handle still `pending` is an acknowledgement the
calling code already holds, and a read that raised `HandleNotReady` is recorded
in the Step's own outcome. Neither is admitted, for any Handle kind. A read
that returned is its own row. `handle.ready` has no admit condition, and
`deliverable_pending` stops selecting it once the owner has a recorded
`operation.result.read` of that Operation that returned the terminal outcome.
Its wake is narrower than its delivery: a readiness that an unsatisfied,
still satisfiable wait covers does not wake, and neither does one no wait
covers once a Context other than Personal has returned, completed or failed
its goal. Either stays
pending and is rendered on the next Step something actionable admits.
Its gist states the operation id. It also states the status and, for a
failure, the error sentence, except an outcome-unknown readiness whose effect
settlement is off: that gist keeps the operation id and omits the unknown
status, its sentence, and the unknown-outcome guide. Its guide otherwise
names the next call without repeating the id.
A delivered `handle.ready` also states what the code did not read. The Step
input binds each readiness it holds to `AgentViewContext.handle_results`,
built when the input is built from the Operation's recorded terminal result and
origin: `result` is the value the Handle's `get()` returns (its type's
`ResultCapability.result_value` projection), present only for a succeeded
Operation whose `get()` declares a value; `handle_type`, `call`, `step` and
`line` name the Handle and the call that created it, each null when not
recorded. The Mailbox renders `result` through the rule of the
`<HandleType>.get` row, pointing at `gist['result']`. A readiness that carries
its value has no guide beyond the held-at-start sentence of a condition wait
that already held; one without a value keeps the guides above. The
tool-result row of a later successful read of that value is stale in
`deliverable_pending` once the readiness, or an answered interaction's reply,
was reserved for or consumed by a Step of that Task, so one result reaches the
Mailbox once; a read that raised keeps its row.

At Context scope, `context.changed` is minted in the same transaction as
the metadata, Plugin or Work change it summarizes, with one line per
change. Its registration declares `ContextBroadcastAudience` plus an `admit`
condition that starts after the Context's first Step. A `WakeWhen` condition
distinguishes visibility from waking: metadata and Plugin lines become
visible without waking an execution; a Work line wakes its owning Context
only for a wait outcome or deadline notice. A Work line caused by the owner's
own call carries `WorkChangeLine.cause = OWNER_CALL` and reaches no mailbox,
because the tool outcome acknowledges it. An execution that completes an item
and parks in the same block still follows the unread-at-park rule.
`resolve_run_delivery` evaluates `admit` and `wake` once per (Message, execution)
pair. `ContextChanged` requires its lines to share their addressed Contexts
and cause. `context.opened`, `context.metadata_changed`, and Plugin facts
remain canonical evidence. Ordinary visible `work.*`
facts have no separate presentation; `context.changed` supplies their visible
line. Canonical definitions, reducers
and Dashboard readers remain their respective authorities.
`work.wait.condition_failed` is the one Work fact that
keeps its own mailbox item:
what it states -- the stored expression and why it could not be evaluated --
has no slot in a `WorkChangeLine` and no other Agent-readable authority. It is
written for the Context that owns the waiting WorkItem, once per registration.

The "common meta/timestamp normalization" stage also resolves
`meta.authority: MessageAuthority` -- a closed four-member `USER` / `EXTERNAL`
/ `RUNTIME` / `AGENT` dimension stating what a message's content may do,
beside the identity `meta.source` already states. A `RuntimeMessageSource`
resolves to the `content_authority` its producer declared, `RUNTIME` or
`EXTERNAL` and never `USER` or `AGENT`: a tool-result and a `handle.ready`
record carry the `result_authority` of the callable that raised the
Operation, captured on its syscall request at dispatch, and a webhook firing
and a received webhook delivery declare `EXTERNAL`. An `EndpointMessageSource` resolves through the
registered endpoint descriptor the pure `AgentViewContext` was supplied at
projection time, one resolver total over that state, with no default member
and a boundary error for an endpoint with no registered descriptor. The value
is unforgeable by construction: `project(data only)` returns
`AgentVisibleMessageProjection`, a type with no `meta` field at all, so a
Message whose `data` names a key literally `authority` cannot reach the
value the common stage assembles.

Whether an item is a `message` or a `record` is a second, independent fact:
`mailbox_item_kind` (`perdura.abi.notice.message_transform`) returns
`MESSAGE` for `communication.message_posted` and `RECORD` for everything
else. It is derived from the name and never stored. The Host's reply
bindings, the sandbox's reply capability, the wait anchor, display protection,
recall eligibility and the row header all ask that one function; the header
comment leads with the kind word, `# message name=...` or `# record name=...`.

Automatic memory recall runs after `project`, outside the pure presentation
pipeline: for
each `AgentVisibleMessage`, one query built from that message's own content is
searched against every store the Job reaches -- its own and the instance's --
and hits at or above the recall threshold, ranked together, are attached to that
same message's `memory` field, each naming its store, capped by score at the
configured hit limit across both stores. The threshold, the hit limit, and the search
fanout come from the `MemoryRecallPolicy` the composition root builds from the
configuration of the plugin contributing the memory surface. It runs once when
the Step is admitted. Restart
does not re-execute the Step; its committed directive state is retained or the
interrupted Step is failed.

There is no pre-transform schema conversion, derived raw-notice object,
independent presentation state, or generic success fallback. Payload validation
happens through the exact MessageDefinition before Message construction. The LLM
renderer formats already-projected values and cannot change visibility; it
performs no second timestamp conversion, ID pruning, truncation, or semantic
projection.

A row's guide is exactly what the guide contributors registered for its target
produced, in registration order; the pipeline adds no text of its own. A row
whose fact determines no call has an empty guide and renders no `# guide` block.
That a non-communication mailbox item has no reply handle is enforced by the
sandbox item class and stated in the static prompt, not restated per row; reading
a reply member from such an item raises an error naming it as a runtime record.

Every row's gist is bounded by one rule, `render_gist`
(`kernel/execution/agent_prompt_mailbox_fold.py`): a gist of at most
`MAILBOX_ITEM_TEXT_CHAR_LIMIT` characters renders whole as
`gist = <literal>`, and a longer one renders as `gist_excerpt = <literal>` of
its bounded head and tail around one omission line from
`perdura.primitive.text.fold_text` that counts the omitted characters and
names `me.mailbox[s][i].gist` as where the whole gist is. The line names the gist and not a value: a tool
result's gist is what its tool authored.
A string gist is measured and folded as the string it
is; any other gist as its rendered Python literal. The rule reads nothing but
the gist, so no message name, tool, authority or tier has a bound of its own.
A producer that authors its own row measures it with
`mailbox_gist_characters` and spends its budget against the same limit: the
write receipt's cap, each opening brief item's subjects (including a bound MCP
Handle's rows) each stop where the item
would fold, and state what they left out.

Which rows a full section keeps is one declared property of the row, not a
rule inferred from guide presence. `mailbox_row_protection`
(`kernel/execution/agent_prompt_mailbox_protection.py`) is a pure function of a
row's name, authority, data and guide, and assigns one of two tiers. `CONTROL`
rows are admitted first and evicted last: any row that carries a contributed
guide, a plugin tool result that carries an error, a failed `step.report`, and
a `message` item whose authority is `USER` (the user's own
instruction, guide or no guide). Every other row is `ORDINARY` and is evicted
first. The tier decides admission only and never a row's bound.
The section cap is declared in `kernel/execution/agent_prompt_rendering.py`: a row that does not fit takes its compact
form, which shows none of its gist and still names its coordinate, and a row
whose compact form does not fit is omitted and listed by coordinate. Nothing
about the declaration is persisted: the snapshot records the rendered text,
which retained turns replay verbatim.

Communication notices carry only visible content, attachment names and
absolute capability paths, and parent preview text, whose ordinary and
sender-receipt bounds are declared in `kernel/communication/transform.py`. Wait
matching builds those parent previews through the same `parent_previews`
authority the Step mailbox uses, over committed communication messages, so a
reply candidate projects the bounded parent the mailbox would show. Delivery routing and
resource resolution use private runtime bindings keyed by canonical `MessageId`;
they are never recovered by parsing rendered mailbox data.

Plugin-defined visible Messages use the same mechanism through complete,
versioned, namespaced MessageDefinitions loaded from pinned packages.

`AgentPromptSnapshot.current_visible_messages` records the exact pure
`AgentVisibleMessage` tuple produced for one Step. A later Step may bind that
tuple as a historical `me.mailbox` slice and reconstruct the current
authorized `ChannelReplyHandle` or `UserChannelReplyHandle` at runtime, anchored
to the recorded MessageId. Explicit destination Handles are separate bindings;
the mailbox projection never gains a second send surface. This consumer does
not rerun the pipeline, reduce Message history, or persist another mailbox
representation.

A snapshot without an admitted `current_visible_messages` recording exposes
`mailbox_items=None`, explicitly unavailable. Rebuilding a committed Step whose recorded mailbox is unavailable takes
the same branch an uncommitted Step already uses: it re-projects that Step's
committed `inbox_message_ids` through this pipeline under the current
resolution rule, and the result is a reconstruction, not a replay of the
Step's original recorded projection.

Context goal-result readiness derives from the one committed Context outcome,
using stable source Operation identity and idempotent value transfer. Execution
endings do not complete a goal result. Event fires deliver input to their owning
Context and expose fire/delivery/consumption evidence, without an event result
lifecycle or target execution completion path.

Receipt and notice projections keep their own logical Message identities and
presentations. An exit carries its report and write receipt. A Work creation,
start, completion or Step-admitted wait can carry its Context-change notice.
A matching same-owner Handle terminal carries readiness. Each delivery is
projected in commit order, with wait notices projected before Step input
reservation.
