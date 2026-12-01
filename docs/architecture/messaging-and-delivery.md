# Messaging and delivery

## Responsibility boundary

This document is the detailed authority for canonical communication and
delivery state. Gateway transport topology belongs to
[Communication topology](communication-topology.md).

## Public contracts and authoritative state

Communication Messages are the only Message families that contain ChannelId.
They own channel membership, content, replies, interactions, read cursors, and
delivery lifecycle in the owning Context MessageLog.

A directed Message shared by Context members has one canonical
`communication.message_posted` in the Channel owner's Context store. A
different receiving Context commits `context.message_received` with required
`source_context_id` and `source_message_id`, the source frame, Channel
membership and receiver-local attachment references. Its communication and
inbox views are derived projections of that reference. Existing Resource
registration copies attachments into the receiving Context's capabilities.
The receive fact has an internal delivery identity; Agent-visible
`message_id` and reply edges retain the original posted Message identity.
A reply routes through the canonical Channel owner. This introduces no
second communication POST or durable queue.

An outbound send first commits the canonical communication and delivery facts.
The provider attempt runs as a post-commit effect. Success or failure is then
committed as a typed terminal delivery Message. Provider retries use the exact
finite policy declared by that provider and persisted schedule Messages.

What a posted Message's provider delivery has reached is read in one place,
`sent_message_delivery` over the Context's delivery records: not routed, pending,
delivered, or failed with the abandoned delivery's recorded error. A delivery
is delivered only on the provider's acknowledgement, which every adapter states
by naming the message it sent. The channel send receipt states its delivery
fields from that reading, and IM activation states its verification greeting
from it on every call, so `connected` is that acknowledgement, a greeting on
its way is `attached_verification_pending`, and an abandoned greeting is its
recorded cause. A Host provider posts and reads an execution-owned Message through
`RunOwnedOperationPort.post_owned_message` and `owned_message_delivery`: the
MessageId is derived from the owning execution, the Channel and that identity, so the Message is found without reading Channel history.
Activation owns its greeting this way, one generation per abandoned delivery.

Dashboard delivery and an external provider delivery are distinct recipients.
A dashboard projection does not prove that an IM or email provider accepted the
message.

An Email delivery captures account name, configuration provenance and originating
Context/execution identity in its target. It remains owed after execution settlement and does
not depend on a live inbound lease. Each attempt resolves that execution's frozen
configuration and exact package and acquires the selected outbound transport
for the attempt. Password-based profiles use SMTP. Microsoft sign-in profiles
submit the same MIME message through Graph `sendMail`. A Graph `202` records
provider acceptance. An attempt creates no inbound binding or IMAP consumer.
Missing inputs are delivery failures, and an uncertain submission is recorded
without resending.

A configured Email CA file is a separate File read requirement. Preparation
retains its actual source and aliases; authorization precedes reading its bytes
or opening a mail connection. TLS consumes the captured certificate data, never
reopens the configured path and never changes the Host trust store. Connection
acquisition retains the certificate selection, not its PEM bytes. Reconnection
and delivery check the current File policy independently of account ownership;
an explicit File denial still refuses them. A later read of the same authorized
file may capture rotated content without changing its object identity.

Reader attention — unread Messages and unanswered interaction requests — is
derived from the canonical per-Channel read cursor, never stored. One scan
classifies each Message once: `attention_by_channel` reports the terms and
`attention_summary` is their reader-wide total, so a Channel-level badge and the
Context badge cannot disagree about the same Message. A reader
is stated as the set of Endpoints they hold, so a Message reachable through
several of them counts once, and any one of their cursors covering it makes it
read. The `Channel` projection carries those terms alongside the Channel's last
message and whether its Context can still act; whether a Channel is
"ended" is derived from those by the reader and has no stored representation.

An alert is an ordinary posted Message whose `communication.message_posted`
payload carries `alert: true`; `me.dashboard.send(..., alert=True)` is the only
Agent producer. It has no read state of its own: the same scan's unread entries
that carry the flag are `unread_alerts_for_reader`, so an alert stops needing
the reader exactly when their Channel cursor covers it. The Dashboard attention
view lists them beside pending requests, and the Dashboard notifies both
through one path. An alert is not delivered to IM. Keeping the flag on the one
Message record means content, attachments and read state have a single owner.

The position is written the way it is stored and read: an acknowledgement names
the ChannelId it acknowledges, and the reader Endpoint whose cursor advances is
the Dashboard member of that Channel, resolved from membership. Context opening
installs its Dashboard Endpoint in its canonical operator Channel; interactions
may also join that reader to selected Channels. Operator Channel identity is
read from `operator_channel_id` with membership verification, independently of
those additional memberships. A Channel without a Dashboard reader cannot be
acknowledged, because the reader is not in it.

Read acknowledgements are monotonic at the command-decision and reducer
boundaries. If a valid request names a message older than the committed cursor,
the existing read-cursor Message advances to the already committed target and
the public `ChannelSeen` result returns that committed MessageId. The request is
therefore idempotent under out-of-order completion without introducing a second
cursor or a compatibility Message family; unknown targets and targets from
another Channel remain validation failures. Dashboard surfaces share one
connection/Context/Channel acknowledgement queue, serialize at most one request,
and suppress only exact duplicate MessageIds. The queue is an in-memory
delivery projection and is not durable state.

Execution inbox delivery is also distinct from provider delivery. The canonical
`RunInboxDelivery` owns the execution's pending, reserved or consumed phase;
`StepStarted.inbox_message_ids` owns the complete Step input. Dashboard
`ChannelMessageView.run_inbox_deliveries` exposes opaque execution identity,
phase and the effective receiving StepId. Public and Agent Channel projections
omit execution attribution. For a cross-Context input, the reserved frame id
names its local receive fact while the projected communication Message keeps
its original source id. Pending has no
Step, reserved uses the canonical reservation, and consumed resolves the unique
committed Step input after excluding a runtime-interrupted Step whose inbox was
requeued.

An execution's own directed post remains eligible mailbox context without waking its
sender. The visibility policy compares the posted Message's exact Context/execution
origin with the receiving execution; operator ingress without an originating Step
and another execution's directed post still wake their selected receiver. Sending
does not consume the own echo. A later externally woken Step can read it as
evidence of the effect the execution produced. Its item has no guide, and the
successful `reply()` or `send()` tool-result row is not admitted beside it;
a failed send keeps its row. The sender's `parent_preview` uses the bound
declared in `kernel/communication/transform.py`.

Admission reserves every eligible pending delivery of the lane together. An
answer committed before a Step is admitted can join its own pending request
echo in `StepStarted.inbox_message_ids`. A Step reserves that input before
its provider request, which is the edge an outside driver orders an answer
against when parking and answering Steps must remain distinct.
`helpers/queued_inference` is the only scripted provider endpoint and refuses
an unbudgeted inference rather than silently accepting a truncated execution.

`ChannelMessageMeta.step_id` remains the communication Message's originating
Step and is never reused as a receiving Step. Paginated Context Channel reads,
archived retained-state reads, Agent `ChannelHandle.messages()`, and live
Channel events all use the same application projection. `step.started` and
Step terminal facts publish `message_updated` with the full current
`ChannelMessageView`; its cursor is the causing Context-log position. Consumers
replace by MessageId. The update neither appends a communication Message nor
changes Channel message counts.

The Channel projector shares canonical Message/Step decoding with Dashboard
invalidation. Communication and execution evidence remain separate: Channel
updates do not emit execution lifecycle kinds or synthesize Messages from
runtime phases. Public/SDK observation follows Context state, messages, goal
outcomes; detailed execution and Step attribution belongs to Dashboard reads.

Inbound adapters validate provider payloads, register immutable media
Resources, and submit typed communication Commands. Endpoint-to-channel
membership is reducer state; adapters do not maintain persistent JSON binding
registries. IM gateway session metadata is committed separately as an instance
fact before attach; the communication reducer receives the resolved label in
the attach command and uses it for both the IM endpoint descriptor and the
initial Channel name. Later channel renames remain Communication facts and are
not overwritten by gateway discovery.

Agent code addresses communication through concrete handles. Every successful
communication send returns a logical
`CommunicationMessageHandle(message_id=...)`; delivery state remains canonical
MessageLog state rather than copied receipt fields. Reply identity is the target
MessageId. `ReplyAnchorProtocol` marks Handles that can supply that identity,
including `CommunicationMessageHandle` and the per-intent interaction request
Handles (`ApprovalRequestHandle` and its five siblings), whose
sole public identity field is `message_id`. A trusted communication mailbox item
is the other accepted anchor form: its `ChannelReplyHandle` or
`UserChannelReplyHandle` fixes that MessageId and routes `reply()` through the
same canonical send/delivery path. Destination Handles retain `send()` for new
communication, while mailbox reply Handles cannot choose a new destination or
anchor. Only a communication Message posted through a Channel carries reply
capability or anchors `reply_to`; a runtime record such as `run.opening_brief`
has no reply member, and using one, or passing the record as `reply_to`, fails at
the call naming it as a runtime record.
Interaction responses use `reply_to` as their sole request relation.

All six human typed answers remain answerable after their requesting execution
ends while their Context is open and the sender is authorized. They are Context
inputs like Text/Media, not Agent function results. Exact retries retain one
answer. Ordinary Agent replies remain text/files with the existing reply edges.

Assigning input to execution reserves it; a committed Step read consumes it.
Every ending releases all unread reservations, independent of input kind or
ending. Historical delivery evidence remains and no historical execution is
resurrected. A new automatic admission assigns all waiting input for which the
Context is the unique receiver in one command. An exact Channel and Message can
originate one automatic execution. If its own execution ends without reading
it, it stays pending without originating a retry; later independent input can
bring it into work, including after restart. Pending input is not necessarily
actionable. Paused input queues until explicit Context resume. A Message's
first delivery stays with the execution it arrived for, which every wake and
deliverability rule reads it through. A later delivery that carried it into
an ended execution, and that no Step of that execution listed as input,
moves in place to the next execution it is carried into, so a Message keeps
its first delivery and one carried pending delivery however many executions
end before one reads it. Reserved and consumed deliveries stay. Admission,
wake scans and that carrying read the Messages they change, never every
earlier delivery.

Each execution's first Step appends runtime-authored wake provenance after
retained turns. Context mailbox coordinates and conversation history continue
across executions. There is no second caller goal or execution Handle. Automatic
execution names and input-excerpt fallbacks are Dashboard metadata; the Agent
reads no execution name or Context title.

An APPROVE answer emits the existing one-time grants atomically with direct
assignment or admission of its actual receiver. An answer is granted once, on
the first Run it reached; its grants hold for that Run's goal and end with it,
and a later Run the answer reaches is not granted again.
Reading an answer and holding a grant are separate facts. File selection stays
on the canonical response. Live Tool/File and Python/Shell Network authorities
read the grants the Context holds for its current goal, then use the live
recheck of current rules; nothing spends a grant, and the goal settling or
being revised ends them. ALWAYS and opaque secret binding keep their existing
authorities.

A `request_choice` or `request_choices` request always admits a free-text answer: its
response carries a selection, typed text, or both, and the Agent reads no
selection as `value` `None` or `values` `[]` beside `other_text`. A surface
that draws a text input beside the options does — the Dashboard card and the
Feishu card; one that cannot renders the options alone, as the Telegram inline
keyboard does. A request whose options a provider cannot draw at all is still
refused before commit.

Responses to secret requests are the exception to ordinary single-response
submission: the existing binding Messages and the opaque interaction-response
Message are emitted by one ContextActor Command batch. The selected scope is
persisted in the canonical response and replay; collected plaintext never
enters the MessageLog or returns to Agent code.

Permission approval uses the shared typed Permission resolve Commands rather than
treating a generic `POST_MESSAGE` as authorization. A permission request carries
canonical objects and required levels. Interactive execution creates or reuses
the missing-authority cards and fails the current call without running its
effect. Its response Message and the ordinary grant or durable-policy Commands
are one atomic Context decision. An answer does not replay that failed call:
the Agent must issue a new call, which checks current authority again.
Non-interactive execution and explicit `none` refusals create no approval card.
Model-configuration failures expose only the selected model and retained request
identities, never the endpoint or credential requirements. Shell
execution has no separate elevation response, subject, capability, or approval
state. Providers and the Dashboard render the canonical request shapes but do
not own a parallel approval state. The runtime authors no approval title: the
Dashboard states an untitled approval from its permissions in its own locale,
a provider uses its default title, and plain-text previews use the Agent's
permission reasons.

## Composition and implementation entrypoints

- [`perdura.kernel.communication`](../../packages/perdura/src/perdura/kernel/communication/)
  owns Channel and communication state.
- [`perdura.kernel.delivery`](../../packages/perdura/src/perdura/kernel/delivery/) owns
  delivery state and scheduling decisions.
- [`perdura.app.delivery_executor`](../../packages/perdura/src/perdura/app/delivery_executor.py)
  owns application-level delivery execution.
- [`perdura.infra.runtime.provider_delivery`](../../packages/perdura/src/perdura/infra/runtime/provider_delivery.py)
  owns provider adapter execution.

## Dependencies and downstream consumers

Delivery consumes committed communication facts, Endpoint/Channel membership,
provider declarations, schedules, immutable Resources, and secret references.
Agent handles, Dashboard projections, external providers, and recovery consume the
same canonical lifecycle.

## Decisions, specifications, and active plans

[Message-to-mailbox pipeline](fact-to-mailbox-notice-pipeline.md) owns
Agent-visible projection. [Event log and storage](event-log-and-storage.md) owns
persistence. Gateway plans cannot redefine canonical delivery state.

## Validation entrypoints

- `packages/perdura/tests/property/test_communication_replay.py`
- `packages/perdura/tests/integration/runtime/`
- `packages/perdura/tests/unit/infra/runtime/execution/test_gateway_delivery_and_receipts.py`
- `packages/perdura/tests/unit/infra/persistence/test_message_log_command_idempotency.py`
- `packages/perdura/tests/integration/runtime/test_event_public_lifecycle.py`

## Operations

Provider delivery follows persisted finite attempt policy. An absent terminal
provider result remains explicit durable evidence; Dashboard receipt and
provider acceptance are never conflated. Operator diagnosis starts from the
delivery Messages and correlated request identity.
