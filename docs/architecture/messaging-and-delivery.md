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
`source_context_id`, `source_message_id` and the Channel. The same commit keeps
the copy as a Message row under the source's id, in the receiver's Channel and
with the receiver's own files; every view, prompt and input reads that row.
Existing Resource registration copies attachments into the receiving Context's
capabilities.
The receive fact has an internal delivery identity; Agent-visible
`message_id` and reply edges retain the original posted Message identity.
A reply routes through the canonical Channel owner. This introduces no
second communication POST or durable queue.

An outbound send is one Operation. The commit that posts the Message requests one
Operation for each external recipient; a Dashboard recipient has none, because
storing the Message delivers it. One loop per Host starts each requested send and
records its end on the same Operation. An attempt that certainly did not arrive
returns the Operation to requested with the time of its next attempt, within the
finite policy the provider declares. A send that may have arrived ends as unknown
and is never made again, and an attempt a stop cut off ends the same way. Only a
gateway that declares `delivery_supports_idempotency` is asked again in both cases,
with the same key. The Context commits a provider's failure count and pause
with the attempt's end. After a restart the same pause applies to new sends
and retries. While a saved IM account connects or reconnects, a send
for it stays requested. Publishing the live adapter wakes the waiting Contexts
before they start an attempt. Other recipients can go on in the meantime.

What a posted Message's provider delivery has reached is read in one place,
`sent_message_delivery` over the Operations of the Message: not routed, pending,
delivered, or failed with the recorded error of the send. A delivery
is delivered only on the provider's acknowledgement, which every adapter states
by naming the message it sent. The channel send receipt states its delivery
fields from that reading, and IM activation states its verification greeting
from it on every call, so `connected` is that acknowledgement, a greeting on
its way is `attached_verification_pending`, and an abandoned greeting is its
recorded cause. A Host provider posts and reads a Message it owns through
`RunOwnedOperationPort.post_owned_message` and `owned_message_delivery`: the
MessageId is derived from the owning Context, the Channel and the identity the
provider names, so a later call of the Context finds the Message too, without
reading Channel history. Activation owns its greeting this way: its identity
names the calling Operation, with one generation per failed send.

A plain send is meant for the person in Perdura and the members of the Channel
that can be reached there. A reply is meant for the author of the Message it
answers too. Whatever takes in a Message from outside states whether a reply here
reaches its author, and otherwise the way that does, if there is one; the Message
keeps that. Where there is another way, a reply is refused before anything is
posted and names it: a mail, once opened, has a `reply` of its own. Without one,
as for the speaker of an imported conversation, the reply is posted, and its
receipt and Handle say that this author was not reached.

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
and delivery check the current File policy independently of account ownership:
the sandbox mode and always-allow decide whether the file may be read. A later
read of the same authorized file may capture rotated content without changing its object identity.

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

An alert is an ordinary posted Message whose row carries `alert: true`; `me.dashboard.send(..., alert=True)` is the only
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

Read acknowledgements are monotonic at the Command. If a valid request names a message older than the committed cursor,
the existing read-cursor Message advances to the already committed target and
the public `ChannelSeen` result returns that committed MessageId. The request is
therefore idempotent under out-of-order completion without introducing a second
cursor or a compatibility Message family; unknown targets and targets from
another Channel remain validation failures. Dashboard surfaces share one
connection/Context/Channel acknowledgement queue, serialize at most one request,
and suppress only exact duplicate MessageIds. The queue is an in-memory
delivery projection and is not durable state.

Inbox claim is also distinct from provider delivery. The receiving Context's
Inbox holds a received message as one pending input until its one consumer
claims it; the claim is recorded and consumes it. Dashboard
`ChannelMessageView` exposes which inference or CodeRun consumed a message, as
opaque identities. Public and Agent Channel projections omit that attribution.
For a cross-Context input the receive fact is the local record, while the
projected communication Message keeps its original source id.

What one code sends to one Channel, and through it to one external chat or
mailbox, is posted and arrives in the order of its calls, also when they run
together: a send takes its place when its call reaches the Host, and gives it up
when it is refused, cancelled or waits for a person's approval. A send that must be tried
again holds back the later ones of that code to the same recipient until it has
ended. Other Channels, other code and all other calls do not wait.

A Context's own directed post joins its own context tail as evidence of the
effect without waking its sender. Operator ingress and another Agent's directed
post still wake their selected receiver. The successful `reply()` or `send()`
tool-result row is not admitted beside the echo; a failed send keeps its row.
The sender's `parent_preview` uses the bound declared in
`kernel/communication/transform.py`. `helpers/queued_inference` is the only
scripted provider endpoint and refuses an unbudgeted inference rather than
silently accepting a truncated one.

`ChannelMessageMeta` records the communication Message's originating CodeRun
and never a receiving one. Paginated Context Channel reads,
archived retained-state reads, Agent `ChannelHandle.messages()`, and live
Channel events all use the same application projection. An inference's claim
and a CodeRun's settlement publish `message_updated` with the full current
`ChannelMessageView`; its cursor is the causing Context-log position. Consumers
replace by MessageId. The update neither appends a communication Message nor
changes Channel message counts.

A replayed fact may need a stored row that is damaged. The stream then sends an
`unreadable` event with the row's `kind` and `key` and the cursor of that fact,
and goes on with the next one.

A Message whose input is damaged and that nothing answered carries that row's
`kind` and `key` in `unreadable`; the Dashboard then says beside it that it was
not answered.

The Channel projector shares canonical Message decoding with Dashboard
invalidation. Communication and execution evidence remain separate: Channel
updates do not emit execution lifecycle kinds or synthesize Messages from
runtime phases. Public/SDK observation follows Context state, messages and
WorkItem results; Inference and CodeRun attribution belongs to Dashboard reads.

Inbound adapters validate provider payloads, register immutable media
Resources, and submit typed communication Commands. Endpoint-to-channel
membership is a row; adapters do not maintain persistent JSON binding
registries. IM gateway session metadata is committed separately as an instance
fact before attach; the attach Command receives the resolved label
and uses it for both the IM endpoint descriptor and the
initial Channel name. Later channel renames remain Communication facts and are
not overwritten by gateway discovery.

Agent code addresses communication through concrete handles. Every successful
communication send returns a logical
`CommunicationMessageHandle(message_id=...)`; delivery state remains canonical
MessageLog state rather than copied receipt fields. Reply identity is the target
MessageId. `ReplyAnchorProtocol` marks Handles that can supply that identity,
including `CommunicationMessageHandle` and the per-intent interaction request
Handles (`ApprovalRequestHandle` and its five siblings), whose
sole public identity field is `message_id`. A received communication message,
held by its id through `me.get(id)`, is the other accepted anchor form: its
`ChannelHandle` carries that MessageId as `reply_to_message_id`, fixes it and
routes `reply()` through the same canonical send/delivery path. Destination Handles retain `send()` for new
communication, while reply Handles cannot choose a new destination or
anchor. Only a communication Message posted through a Channel carries reply
capability or serves as a reply anchor; a runtime record has no reply member,
and using one, or passing the record as an anchor, fails at the call naming it
as a runtime record.
Interaction responses use `reply_to` as their sole request relation.

All six human typed answers remain answerable after their requesting CodeRun
settles while their Context is open and the sender is authorized. They are Context
inputs like Text/Media, not Agent function results. Exact retries retain one
answer. Ordinary Agent replies remain text/files with the existing reply edges.

An inference claims every pending input of its Context when it starts; an
input arriving during it waits for the next inference. A claimed input is
consumed whatever its kind, and no historical inference or CodeRun is
resurrected for it. An exact Channel and Message can start one automatic
inference. Pending input is not necessarily actionable: the wake table decides.
Paused input queues until explicit Context resume. Historical claim evidence
remains. The Agent reads no CodeRun title of another Agent and no Context
title; it reads instructions and directed messages.

An APPROVE answer emits the existing one-time grants atomically with the claim
of its actual receiver. An answer is granted once, to the consumer that claims
it: Allow once to the one Operation that takes it, a workspace answer to the
requesting Context; a later claim of the same answer is not granted again.
Reading an answer and holding a grant are separate facts. File selection stays
on the canonical response. Live Tool/File and Python/Shell Network authorities
read the workspace grants the Context holds and any Allow once its
Operation took, then use the live recheck of current rules; nothing spends a
workspace grant, and revising the instructions does not end it. ALWAYS and opaque secret binding keep their existing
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
Non-interactive refusals create no approval card. The card for an explicit
`none` names the blocking rule, and only changing that rule allows the call.
Model-configuration failures expose only the selected model and retained request
identities, never the endpoint or credential requirements. Shell
execution has no separate elevation response, subject, capability, or approval
state. Providers and the Dashboard render the canonical request shapes but do
not own a parallel approval state. The runtime authors no approval title: the
Dashboard states an untitled approval from its permissions in its own locale,
a provider uses its default title, and plain-text previews use the Agent's
permission reasons.

An approval is posted in the external conversation that asked for the work, so
the person who wrote there answers it there; in every other case it is posted on
the operator Channel alone. The messages the Inference read are what asked. A
report of the Agent's own earlier work (settled or still running code, a full
context) may lead to more of that work, so it counts as the messages that work
began with; the notice that a delivery ended asks for nothing. Work that more
than one conversation may have asked for belongs to the operator Channel, and
each external chat among them gets a text without buttons that names the card
and its address, not what it asks. `requester_conversation` and
`chats_sharing_a_request` own this rule.

## Routing

Routing is two separate decisions.

| Layer | Decides | Owner |
| --- | --- | --- |
| Between Agents | Which Context a message enters | The Runtime, deterministically |
| Inside an Agent | Which consumer takes an input that entered | The receiving ContextActor's atomic claim |

Between Agents the Runtime stops at the first rule that holds and records the
basis on the receiver's `context.message_received`:

1. An explicit target: the workspace the Dashboard selected, or the Context a
   Public API call names.
2. The reply relation: a message whose reply chain reaches a delegation anchor
   or a card enters the Context that owns that delegation or card.
3. Otherwise Personal.

This layer calls no model and runs no Agent code. A follow-up the person posts
under the original request, an answer to a card and a message sent to a
selected workspace therefore reach their workspace with no Personal inference.
An anchor that no longer resolves, or one the sender may not reach, returns its
reason; the Runtime never silently picks another target. Only a message with no
anchor is left for Personal's model or its message subscriptions to route.
Inside an Agent the [Inbox claim order](fact-to-mailbox-notice-pipeline.md)
decides: a coroutine awaiting the message, then a matching message
subscription, then the wake table.

A Workspace or child Agent whose work has ended is not woken by a notice that a
source refused an item, became unavailable or was restored. Its work has ended
when its last inference other than Maintenance answered or failed and none of
its code, calls, WorkItems or delegated tasks is open. The notice stays pending
and is read with the next input that wakes the Agent; otherwise a connection
that keeps failing would cost a model request for every failure. An Agent with
an active subscription of its own that depends on the source still waits for
it: a file subscription depends on the file events of its Context, a message
subscription on the IM connection its channel or sender is reached through.
"Unavailable" and "restored" wake that Agent, each once per lasting outage and not per
retry; a refused item does not. A paused or cancelled subscription, or one of
another Context, does not count. Personal,
which people talk to directly, and an Agent that still waits are woken. The
person sees the failing source on the Dashboard in every case.

### Delegation

A delegation is a message bound to a WorkItem.
`item = await agent.delegate(task, done_when=..., returns=..., inputs=...,
parent=...)` posts one message carrying its delegation identity and the
anchor of the request it serves: the person's original message when Personal
delegates for the person, or the delegator's own WorkItem named by `parent`.
The submission identity derives from the call, so a retry reuses it. The
receiving ContextActor creates the receiver's WorkItem in the same transaction
that records the message, owned by the receiver and holding the delegation
identity and anchor; nothing guesses the link from running code. The
receiver's prompt states which delegation it received and which WorkItem
stands for it. An ordinary `send` creates no WorkItem.

The delegation thread is the existing reply relation: the reply chain that
starts at the delegation anchor. Follow-ups, the receiver's questions and
progress notes are messages on that chain, which the first routing rule
follows to the delegated WorkItem. The Dashboard hangs the result under the
original request by the same chain.

The owner writes progress, waiting declarations, result versions and the
terminal; the delegator, Personal and the Dashboard read the owner's WorkItem
snapshot and never write it, and a late older version never overwrites a newer
state. When the WorkItem ends, a coroutine awaiting it receives the result;
otherwise the delegator wakes once to decide whether to add anything, while the
Dashboard already shows the receipt under the original request. After a Host
restart the delivery of committed terminals resumes from those records, deduplicated by
delegation identity and terminal identity. A delegation made with `parent=W`
places the receiver's WorkItem under `W`, forming a tree across Agents;
cancelling `W` sends a cancellation request to each unfinished child. A
cancellation request reaches the owner as an input; the owner decides which
code to cancel and settles the item `cancelled`.

### Speaking and waiting for replies

Only code sends messages. Text the model writes is recorded in its own context
and reaches nobody; every message, reply and delegation is a call in a
CodeRun, written the same way in an inference's code and in a subscription's
action. An inference that claimed inputs from several senders answers each
explicitly, so no reply has an ambiguous address. `await
me.get(message_id).reply(...)` answers a received message, and
`await agent.send(...)` starts a new one.

A send ends when the message is sent and returns its message Handle. Waiting
for the answer is `answer = await m.response()`, which returns when a reply on
that message arrives and holds no inference while it waits. A receiver that
needs its delegator's judgment sends a question on the delegation thread with
`m = await me.parent.send(...)` and awaits `m.response()`; that question is an
ordinary message and wakes the delegator by the message rule. `NeedsDecision`
wakes only the raising Agent's own model and never crosses Agents.

Personal knows without being woken. Its message subscriptions are its standing
rules and stay in its context. Each direct route or rule-based route records
its basis on the receive fact, and Personal's current state lists the routes
since its last inference, counted by target with the latest few;
`me.history` reads them in full. Only an exception wakes Personal at once: a
rule that raises `NeedsDecision`, a target that refuses or fails, or a
delegated result no coroutine awaits.

## Composition and implementation entrypoints

- [`perdura.kernel.communication`](../../packages/perdura/src/perdura/kernel/communication/)
  owns Channel and communication state.
- [`perdura.kernel.delivery`](../../packages/perdura/src/perdura/kernel/delivery/) reads
  the sends of a Context from its Operations and states how each one ended.
- [`perdura.infra.runtime.outbound_sends`](../../packages/perdura/src/perdura/infra/runtime/outbound_sends.py)
  is the loop that makes the sends.
- [`perdura.app.provider_request`](../../packages/perdura/src/perdura/app/provider_request.py)
  resolves what one attempt gives its provider.
- [`perdura.infra.runtime.provider_delivery`](../../packages/perdura/src/perdura/infra/runtime/provider_delivery.py)
  owns provider adapter execution.

## Dependencies and downstream consumers

Delivery consumes committed communication facts, Endpoint/Channel membership,
provider declarations, immutable Resources, and secret references.
Agent handles, Dashboard projections, external providers, and recovery consume the
same canonical lifecycle.

## Decisions, specifications, and active plans

[Message-to-Inbox pipeline](fact-to-mailbox-notice-pipeline.md) owns
Agent-visible projection and the claim. [Event log and storage](event-log-and-storage.md) owns
persistence. Gateway plans cannot redefine canonical delivery state.

## Validation entrypoints

- `packages/perdura/tests/property/test_communication_replay.py`
- `packages/perdura/tests/integration/runtime/`
- `packages/perdura/tests/unit/infra/runtime/execution/test_gateway_delivery_and_receipts.py`
- `packages/perdura/tests/unit/infra/persistence/test_message_log_command_idempotency.py`
- `packages/perdura/tests/integration/runtime/test_event_public_lifecycle.py`

## Operations

A send follows the finite attempt policy of its provider. A send without a known
end is recorded as unknown; Dashboard receipt and provider acceptance are never
conflated. Operator diagnosis starts from the send's Operation, whose id every
attempt gives the provider as its idempotency key.
