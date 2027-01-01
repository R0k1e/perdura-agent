# Communication topology

## Responsibility boundary

This document is the primary entrypoint for gateway ingress, provider adapter
topology, actor routing, onboarding/runtime composition, and reconnection. It
does not own provider inference declarations or canonical delivery state.

## Public contracts and authoritative state

Communication uses domain Messages for truth and typed adapters for transport.

```text
external provider
  → validated ingress adapter
  → typed InstanceActor or ContextActor Command
  → SQLite MessageLog commit
  → reducer state
  → body-free observer notification
  → gateway or dashboard projection
```

EndpointId names a sender or receiver address. ChannelId names a Context-owned
conversation. MessageId names one immutable fact. These identities are never
interchanged. `ChannelHandle` is the one channel-bound capability. A
mailbox-origin Message binds to a `ChannelHandle` anchored on that Message
(`reply_to_message_id`), which admits `reply()`; when the canonical sender is an
IM or Dashboard user the Handle also carries `person_present`, which admits the
interaction methods. The mailbox item itself does not expose destination
`send()`.

All IM providers, including Email, Telegram, Feishu, and Weixin, converge on
this same canonical Message and reply binding. Provider adapters and transport
topology remain unchanged. Which Context an inbound message enters, and which
consumer inside it takes the message, is decided by the two routing layers
([Messaging and delivery](messaging-and-delivery.md#routing)); an adapter
routes by no rule of its own. Agent replies leave only through code, as calls
on these Handles.

Every inbound IM event carries the provider's own stable identity for it,
`IMEvent.provider_key`: the event id, else the deduplication key, else the
message id. Ingress derives the event's idempotency from the exact profile,
chat and that key, so a
redelivered event commits nothing more. A card action or button callback is an
event like any other: Feishu's key is the event id in the callback header and
Telegram's is the callback query id, never the id of the card message every
press shares. An adapter does not emit an event the provider gave no identity.

Cursor-bearing transports acknowledge an event only after their consumer's
canonical ingress returns or explicitly refuses that one inadmissible event.
The shared acceptance handshake keeps queued work pending until that disposition;
infrastructure failure and cancellation preserve provider redelivery. A batch
checkpoint follows every member's disposition, never a successful poll or queue
write. Canonical ingress owns duplicate suppression; parsing and enrichment do
not mark a volatile global seen bit.

Inbound attachment streams share one aggregate budget: at most ten attachments
and 20 MiB per event. Declared length is checked before reading and actual bytes
are bounded while streaming. Watched raw email literals use the same byte bound
before allocation. Each connection retains bounded ordered work; synchronous
provider callbacks complete only after canonical disposition. Inbound channels
follow the [source supervision contract](event-system.md#source-supervision):
an attachment over the budget, one the provider refuses to serve (a client
error, or Telegram's `getFile` rejecting a file over its download bound), one
that names no download location, or one whose content does not decrypt with the
key the provider gave (Weixin) is refused alone (`receive_items` in
`plugins/gateway/common/attachments.py`). The event still arrives with every
other attachment and carries the refusal in `IMEvent.refused_items`; ingress
commits `event.source_item_refused` to the routed Context before the Message,
and an event whose every item was refused commits only that. The provider
cursor therefore advances past it; on Feishu the websocket callback completes
instead of failing the connection. A network or server failure while
enriching is transient: the batch is retried from the same cursor after
`SOURCE_RETRY_BACKOFF`, or after the longer wait a provider's rate limit
states, in the one poll loop Telegram and Weixin share
(`plugins/gateway/common/polling.py`), and never turns an
attachment-bearing message into text alone.

Outbound, `classify_media_kind` (`plugins/gateway/common/attachments.py`) sends
only the raster types every provider renders inline (PNG, JPEG, GIF, WebP, BMP)
as images and everything else, an SVG QR code included, as a file. The WeChat
adapter uploads every attachment to the CDN before posting any part of the
message, so a failed upload sends nothing. A CDN server error is retried up to
three times, as iLink's own client does; the failure names the HTTP status, the
CDN's `x-error-message` and the media kind, never the upload URL's signed query.
Feishu names a file it could not upload in the text, sends the rest and then
states a partial delivery with the reason.

An event ingress cannot admit is refused alone. `InboundEventRefused`
(`perdura.abi.plugin.gateway`) is the one type that means the event is
inadmissible: ingress raises it, with a closed kind, for an event with no
provider key or no content, an interaction response that is malformed, outside
the response contract or names no interaction request, and for the
`CommunicationTransitionError` the Context answers the event's Message with, which
is the Context refusing one Message while it keeps serving. The live consumer
(`IMAdapterRuntime._consume`) drops that event, writes one warning record bound
with the kind, and reads the next event; the profile stays ready and nothing
is committed. Every other exception out of ingress -- a faulted or unavailable
Context actor, the store, a session or attachment registration, an ambiguous
route -- fails the profile at stage `ingress` and disconnects its adapter, as
a transport failure does at stage `consume`. A refused answer leaves its
request's lifecycle as it was; no Message tells the owning Task.

A button names its request by the canonical MessageId, so a press can arrive
before the send of its card is recorded, or after a restart that never learned
how that send ended. A Telegram button names a choice by the number of its option
in the stored request, which keeps it within the callback-data limit. The id gives
no right: the card must have been sent to the pressed Endpoint, and as the
pressed provider message once the receipt is known. A press on a card of
an earlier release states only that provider message, and ingress resolves it
through the receipt, as it does for a provider reply. Anything else is refused as
`unknown_request`. The person whose answer was refused is told so once in the
chat, without a word about the request, which others there may not know; pressing
the same card again repeats nothing. This also
holds for a committed webhook delivery, which a refused event ends.

A provider reply names only a provider message. While a send to its Endpoint is
under way and the named message is unknown, the reply waits in the pending index
described below, with the later messages of that conversation behind it in order;
other conversations go on. When the send has ended the reply is committed with what
it answers, or without it if the provider's receipt was never learned.

Gateway ingress keeps provider route identity separate from display metadata.
Validated `IMEvent.title` and `IMEvent.display_name` are committed in the
frozen `GatewaySession` fact; a later event may append an immutable session
metadata update without changing its route identity. Discovery projects those
facts into `IMDiscoveredSession`, and IM attach uses one resolved label for both
`ImEndpointDescriptor.name` and the initial `ChannelDefinition.name`. Reducers
and Dashboard queries do not perform provider lookups; missing metadata uses a
neutral human label rather than an opaque route identifier.

An incoming event registers its discovered `GatewaySession` before resolving
Channel membership. Without an authorized destination, the Instance gateway owner
reserves the first admissible message per exact authenticated account, service,
profile and conversation. Its bounded pending index references immutable Instance
Resources for normalized content and attachments; it contains no SDK raw objects
or credentials. Discovery metadata grants no authority to read that content.
Only an explicit account and counterpart authorization followed by exact binding
permits replay to a Context. The original source identity determines its Context
message identity. Context commit observers reconcile both attachment overlap and
restart; the pending reference is consumed only after the exact Context receipt.

Reservation charges the complete measured input before any Resource is registered.
An interruption during registration keeps that budget and any already registered
Resources with the existing Instance owner. Resupplying the original event under
the same source identity resumes registration idempotently; the reservation alone
cannot reconstruct bytes that were never stored. A fully published source can
recover and replay without that provider resupply.
Once its full source identity has a reservation, a provider retry stays in this
source lifecycle. It can resume incomplete registration, but cannot enter ordinary
bound ingress after cancellation, consumption or a later binding change.

Later messages without a destination and exhausted admission limits are explicitly refused,
without disconnecting the live profile or evicting an accepted first message.
The bounds are 64 pending messages per profile, 256 per Instance and 64 MiB total,
in addition to existing message and attachment limits. Successful consumption,
actual profile removal or an explicitly authorized account-owner discard release
pending references and capacity; they do not rewrite Message evidence or erase
Resource history. There is no time-based expiration. A Context refusal retains
the Instance source. This preserves the request without granting an Agent an
unbound stranger inbox.

An exact pending setup-person activation can bind its actual first direct
conversation automatically. The sender must match the verified person and exact
account profile; an unrelated sender or cancelled activation cannot acquire this
route. The live transport supplies authenticated account and service identity;
adapter-provided identity cannot override it. Missing identity is refused, and a
replacement account cannot inherit pending sources or setup ownership.

The Agent supplies one short confirmation in the current request language to
`profile.activate_for_context(greeting=...)`. Omitting `chat_id` selects only the
verified `setup_principal`, never a discovered conversation by ordering. An
explicit `chat_id` still selects an exact discovered or authenticated setup
conversation and retains account and counterpart authorization.

A setup-person recipient is distinct from a provider conversation. Its canonical
IM delivery target has no `chat_id`; the existing adapter greeting capability
receives the verified person and durable idempotency key. The provider receipt
records the actual conversation it opened. The delivery observer binds that real
conversation and completes the activation Handle from the same canonical send.
It sends no second verification message. The bound descriptor retains the exact
account and setup-person association, so a replacement account cannot inherit
its ownership. Session listing and attachment derive authenticated setup bindings
from durable Context state as well as live discovery.
For native code the greeting identity includes its activation call; a replay
of that call reads the same greeting. The Context's own endpoint becomes the
member of the attached conversation. First-message ingress can verify the
canonical greeting against the originating call even before its activation
Handle is recorded.

Every canonical greeting, including an immediately acknowledged one, is observed
through its immutable message correlation. Pending delivery cannot settle the
Handle. The existing observer commits its terminal outcome, which code awaiting
the Handle receives; startup recovery recognizes the same canonical obligation. Provider
acceptance is not a recipient read receipt. Repeated reads never send again.
Completion reacquires the existing admission coordinator and rechecks the exact
operation before committing, so cancellation that already settled it wins
without a conflicting terminal fact or a failed delivery observer.
Native Handle completion commits the same terminal Operation without a Step's
`handle.ready` sibling.
Only explicit unsupported bot-first capability permits waiting for the exact
setup person's first message; network errors, ordinary rejection and uncertain
outcomes preserve their real classification. No fake-provider test establishes
real WeChat token-free delivery capability.

Authenticated login, started transport, and verified messaging stay distinct
facts. A provider login that returns the exact account and credential identity
can satisfy credential validation for that identity. Supplied credentials
without that proof still take the provider's real verification, and a restored
profile is checked by starting its normal transport. That authentication does
not mark messaging verified and does not require a first inbound message.
Credential-only verification cannot renew an earlier account identity proof for
rewritten credentials; only accepted fresh proof or the verifier's own account
proof reaches the credential writer. The normal transport owns the receiver.
Cancellation of a pending setup routes to the registrar already acquired for
the source execution's frozen contribution chain and joins that provider worker
before teardown. A CodeRun's call reads the Context's current configuration,
so its cancellation finds that registrar among those the Context's
materialized views already acquired. Authentication already saved remains
available. When that chain cannot identify the acquired owner, a still-pending
session stays pending and the cancellation is owner-unavailable. A
cancellation the owner
accepts remains cancelled, including cancellation of transport startup. Later
residency replay uses the same serialized profile owner, never an overlapping
receiver. An explicit Context close stops a startup that still holds that
profile owner lock through the driver that owns the session, and joins it
before transport release and closed publication. Completed authentication
stays succeeded. Residency replay waiting on the same lock is cancelled and
does not open a second receiver. The first inbound message remains the
receiver's and is retained by the existing discovery owner until authorized
binding.

That ownership evidence still passes through current permission resolution,
including an explicit `none` rule.

Every live connection records what it last heard (`perdura.abi.plugin.im_presence`):
the runtime notes each consumed event and each it discards (refused, refused by
policy, no destination), and an adapter that implements `InboundActivityAdapter`
records its own discards. The Feishu adapter logs each discard once at INFO with
platform, profile, app id and reason and never the message content. The
Dashboard reads `GET /ui-api/v1/plugins/im/presence` for each live connection's
bot name, app id, last received time and last drop reason, and, while no session
is discovered, the bot's own AppLink chat URL and its QR.

A Channel carries an identity, a name, and its members — it has no kind.
Membership is the authority for which Contexts a Channel concerns and whether
an operator can see it. Context opening derives its operator Channel identity
through `operator_channel_id`; a read resolves that exact open Channel and
verifies its Context and Dashboard members. The same Dashboard reader may also
join a selected provider or discussion Channel for an interaction. Those
memberships grant visibility without changing which Channel is the operator
Channel. A group conversation is a membership arrangement rather than a
distinct type.

Opening a child Context records its responsible endpoint and the explicit
parent communication descriptor in the same native opening transaction.
`kernel/context/code_run_binding_rows.py` reads the parent Channel with those
Context endpoints. The Context's `me.parent` is the corresponding ChannelHandle when
that relation exists; AgentHandle is not a Channel destination. Mailbox sender identity and selected-message reply Handles retain
canonical Context/Message authority. An interaction still requires an
authorized user member; a parent/child relation alone grants no such member.

Channel creation, membership, messages, reply relations, delivery attempts,
interaction requests and responses, and read cursors are reduced from the owning Context
MessageLog. A provider adapter cannot persist endpoint ownership in a JSON
registry. Dashboard read state is also a Message, not a sidecar file.

Secret interactions are a Dashboard-only plaintext-entry boundary. The Agent
may create a request, but an accepted response carries the explicit Context
owner and opaque references in one ContextActor command batch; external IM
renderers refuse the secret form before any request or delivery Message is
committed. The collected value is never returned to Agent code.

Actor command mailboxes and log-advance observers use bounded anyio streams.
They carry commands, ids, and cursors but never durable message copies. A
private socketpair is used only across the host/sandbox process boundary.

Provider delivery retry is explicit policy. Each delivery-capable provider
declares its finite timeout and attempts; the time of the next attempt is
recorded on the send's Operation before the wait. Provider adapters do not hide independent delivery
retry loops.

The detailed communication and delivery Message lifecycle belongs to
[Messaging and delivery](messaging-and-delivery.md).

## Composition and implementation entrypoints

Committed webhook ingress is consumed by the Host's
[`WebhookDeliverySupervisor`](../../packages/perdura/src/perdura/infra/runtime/webhook_delivery_supervisor.py).
It subscribes to Instance log-advance hints before reconciling pending
`webhook.delivery_received` facts, routes their idempotent effects through the
Context communication runtime, and records the routed outcome on the Instance
log. The in-memory hint is only a wake-up; startup reconciliation recovers
deliveries left pending by a previous process.

Webhook authentication compares encoded bytes, so malformed non-ASCII
credentials produce typed authentication failures rather than comparison errors.
A Host-local failed-authentication guard runs before credential resolution or
provider signature validation for both delivery and challenge requests. One
fixed 60-second window counts up to 20 failures per endpoint and socket peer;
forwarded headers do not establish the peer, and success does not clear another
peer's failures. At most 4096 windows are retained; saturation refuses new peers
until an expired window can be reclaimed. Each check accesses the requested
window and at most one oldest expiry in constant time, without cryptographic
fingerprints, table scans, added disk I/O or an extra process hop.

Provider authentication grammar remains unchanged. Body-only signatures and
bearer credentials carry no authenticated freshness, so the same authenticated
body can be accepted with an altered or omitted unsigned delivery ID, including
after restart. Canonical delivery receipts retain their delivery-ID idempotency;
they do not establish authenticated replay protection. No persistent or volatile
content replay window is maintained.

- [`perdura.plugins.gateway`](../../packages/perdura/src/perdura/plugins/gateway/) owns
  provider-independent gateway framing and attachment input.
- [`perdura.infra.transport.gateway`](../../packages/perdura/src/perdura/infra/transport/gateway/)
  owns ingress, webhook, and interaction re-entry adapters.
- [`perdura.infra.runtime.provider_delivery`](../../packages/perdura/src/perdura/infra/runtime/provider_delivery.py)
  resolves committed provider-delivery work.
- [`perdura.infra.setup.gateway_sessions`](../../packages/perdura/src/perdura/infra/setup/gateway_sessions.py)
  owns volatile setup sessions.
- [`perdura.bootstrap.application_host`](../../packages/perdura/src/perdura/bootstrap/application_host.py)
  composes live gateway services.

Context-scoped adapter activation and release share one Host-owned lock per
exact profile owner. Setup completion and residency replay therefore reuse one
holder and transport instead of publishing competing live owners. An
explicit close stops the owner's in-flight startup and joins it before
transport release, so a startup that holds the owner lock cannot block its
own close. The holder is removed only after that joined work has released
the lock and transport release completes. Different Context owners remain
independent.

Every `IMAdapterRuntime`, Instance or Context owned, also serializes one
connection by its platform and name: a receiver startup (Host restore, setup
activation, explicit connect or background reconnect) and a disconnect never
run at once. A second connect waits and then finds the live receiver, and a
disconnect arriving during startup waits and closes that receiver, so one
profile never has two receivers starting or running and none is left stale.

A running receiver records the credential fact it started with: the committed
secret binding revisions its profile references and its account identity,
never a secret value. A connect or activation for a live profile compares the
current fact under the same lock. Unchanged credentials leave the receiver
alone; different credentials (the owner running setup again with another
account or token) close the old receiver completely and then start one built
from the new credentials, so exactly one receiver remains and none overlaps.
Instance and Context owned profiles use this one mechanism; a builder that
reports no credential fact never replaces a live receiver.

Instance startup and Context residency replay acquire IM transports only for
gateway declarations with a restored-adapter factory. Other configured gateway
profiles remain discoverable through their own provider surfaces. Adapter
construction and connection share failure settlement: a construction failure
marks the profile failed without publishing a live adapter.

## IM connection supervision

`IMAdapterRuntime` follows the [source supervision
contract](event-system.md#source-supervision) for a connection that fails as a
whole after it was ready: its inbound stream ends unexpectedly or ingress
fails. An unexpected end includes normal exhaustion of the stream while the
account is still connected. The profile is marked failed through its Instance
failure fact, and each Context it routes to -- every Context with a channel
membership on one of its endpoints, and the owning Context of a Context-scoped
profile -- receives
`event.source_unavailable` once, if the outage lasts a minute
(`CommunicationIngressService.source`). The
runtime then reconnects in the background with `SOURCE_RETRY_BACKOFF`,
building each attempt from the profile's retained configuration; while it does,
the Dashboard guide says so. A reconnect that becomes ready commits
`event.source_restored` to every Context that still knows it as unavailable.
An explicit connect replaces the background reconnect, and an explicit
disconnect, a profile disabled in its configuration, the release of its owning
Context or a Host stop ends it. Once that stop has begun, no outage is told. A
visit that restores the saved accounts of a Context leaves an explicitly
disconnected one alone until its saved settings change or its setup runs
again, which connects it; the next Host start restores it. A
connect requested by a person makes at most four attempts for
transient network failures (refused/reset connections, DNS, timeouts,
provider 5xx or 429), waiting by the shared source backoff between attempts
(1, 2 and 4 seconds). Each failed acquisition releases its transport before
the next attempt. Authentication, credentials, configuration, certificate and
other user-action failures return immediately. Exhaustion returns the existing
failure to the caller and leaves the profile failed.

Restoring a saved account, at Host start or when its Context opens, makes one
attempt. Whatever the failure, an unreachable service or a revoked credential
included, the profile is marked failed with its cause and the background
reconnect takes it over, so the Host, the Context and the other accounts go on.
A later restoration leaves an account to its running reconnect, unless its
credentials or saved settings changed: those are tried at once.

The first connection of a platform may import a large SDK. A thread does that,
then the attempt that builds the adapter begins again, so the Host answers
meanwhile. The adapter itself is built on the event loop.

An account whose Plugin packages are missing is not tried again in this Host,
because only a restart takes up installed packages. Its Contexts are told of it as
of any other outage, and of its end by the Host that connects it.

Every account, a mailbox included, connects through `open_account`
(`infra/runtime/gateway/account_connection.py`), which either returns a
connected transport or closes all it opened. It ends with the Host's stop: once
that has begun, a connect that is under way is given up, no reconnect goes on
and no stream reads another event, so an adapter needs no knowledge of the
stop. A connection that is up stays open for what is still sent until the Host
closes it. A stopping Host does not state that its accounts stopped, because
its Instance takes no new command by then; the next Host states it before it
connects an account (`end_runtimes_of_an_earlier_host`), as it also must after
a Host that was killed.

An Instance account without a configuration in effect, because the shipped
Plugin refuses the saved one or none is saved, is not started. The profile is
marked failed with that cause, and the Host and other accounts start.

## Email execution leases

Email configuration provenance and transport ownership are separate. Each live
connection records its exact Context and execution alongside the profile owner/name.
Email profiles do not acquire IM transports during gateway replay. Outbound
messages carry a Date header and use the sender mailbox domain for Message-Id.
SMTP also uses that domain for EHLO.
Same-execution connects converge; concurrent executions using an inherited account own
separate adapters. Bindings name that exact lease and execution. Removing a connection
atomically removes its bindings through the Instance writer.

execution settlement first joins pending driver acquisition, then removes its canonical
leases and closes consumers and all command, watch and SMTP sockets before
completion notification. Startup checks the recorded execution's canonical phase before
opening a socket. Terminal or orphan leases are removed. Eligible leases restore
against their frozen execution configuration. A lease that cannot be restored,
because its owner is unavailable or the connection fails, is retried in the
background with the same backoff until it is restored, released, or the Host
stops, and its Context is told as of any other outage (`SourceNotices`). Restored Handles cannot adopt another execution's lease.

The opening window for retained Email connections is five seconds for the
whole pass. A mailbox still waiting for a credential continues in the Host's
task group. Another connection can open independently. A request for the
same lease waits for the current attempt and checks its transport. Recovery
checks the latest permission and lease again after the credential read and
confirms the lease before adoption. Withdrawal or Host stop ends recovery.

Detail and watch FETCH use BODY.PEEK and leave server flags unchanged. Details
and Handles report returned FLAGS; explicit mark_read alone sets Seen. Listing
retains header-only UID batching in `plugins/builtin/email/adapter.py` and the
summary fields declared by `perdura.abi.plugin.email.EmailMessageSummary`. A mail
that cannot be read in full is a row like any other: each header field is read by
itself, `unreadable` says what cannot be, and a value that is unknown is null. One
whose whole description cannot be read is asked for its header alone. A header is
fetched up to 1 MiB. SEARCH response size still depends on the mailbox. Watch retry/high-water and canonical provider-key
deduplication operate independently of Seen.

`plugins/builtin/email/imap_fetch.py` is the one BODYSTRUCTURE reader: it lists
a message's parts in `Message.walk()` order with their section numbers, transfer
encodings, encoded sizes, dispositions and decoded filenames. A listing derives
`has_attachments` from it. `message.read()` fetches FLAGS, BODYSTRUCTURE and the
header, then one PEEK of only the first non-attachment text/plain and text/html
sections; it never fetches the whole message or an attachment, and reports each
attachment's zero-based index, name, content type and server-encoded size.
`message.download_attachment(index)` refetches the structure, refuses an
out-of-range index or a part whose encoded size already proves it exceeds
`max_bytes`, fetches that one section, decodes it, refuses a decoded part over
`max_bytes`, and returns the bytes to the Host only (`EmailAttachmentContent`).
The email execution provider requires the account read and the
`me.agentdir/downloads/` directory together before any fetch, then publishes the
part through the shared `plugins/tool/download_files.py` used by Web downloads: a
staged write, then one basename by `attachment_basename` with a numbered suffix on
collision, leaving no partial file on failure.

The watch reads no content either. For each new UID it fetches UID, FLAGS,
RFC822.SIZE, BODYSTRUCTURE and the header as PEEK, through the same reader, so
`EmailEvent` carries the header facts, the message size and the attachment
metadata a read would list, and no body. A message with no text or HTML part,
attachment-only or empty, is an event like any other and reads as empty bodies
with its attachments. A message whose From names no sender that can be read, or
whose BODYSTRUCTURE cannot be read, is handed on with its `refusal`, and
`EmailInboundService` states it to the Context that watches the folder as
`event.source_item_refused`; so does it with a mail the Context itself refuses.
Any other mail is taken in, and its Message says what of it cannot be read.
`normalize_email_event` renders that event as the
Message text: the folder and UID `EmailHandle.open` takes, subject, sender,
recipients, date, size and each attachment's index, name, type and encoded size,
stating that the body was not fetched. Bodies and attachments are read only by
`message.read()` and `message.download_attachment(index)`.

Each folder reconciles before waiting for new mail and retains one fetched unit
until canonical ingress accepts it or explicitly refuses it. An unbound unit
parks until a committed attach wakes that exact connection. Infrastructure
delivery failures retry the same unit at most three times. Exhaustion, a
watcher failure that reaches the public stream, or a stream that ends while the
connection is held makes the connection unavailable as a whole: it is not
reported held and refuses operations, and the port acquires a replacement adapter
from the retained transport with `SOURCE_RETRY_BACKOFF` until one connects. The
owning Context hears of an outage that lasts, and then of its end, as
[source supervision](event-system.md#source-supervision) states. A release or Host stop ends the retry. UIDVALIDITY qualifies both
the accepted UID watermark and canonical identity, so a new mailbox generation
starts its own watermark. IDLE drains through its tagged completion; servers
without IDLE use the bounded watch interval and NOOP. Raw literals are refused
before allocation when they exceed the shared ingress byte budget.

Email source identity uses the stable account profile, folder, UIDVALIDITY and
UID, independently of its execution-owned transport lease. Bound ingress looks up the
derived MessageId in its destination Context before provisioning or submission.
Already committed mail is accepted without a new execution-specific command; each
independent Context still records its own canonical Message.

Moves require the server's MOVE capability and issue one UID MOVE. An uncertain
result is surfaced without replay, and moving one message never issues a
mailbox-wide EXPUNGE. Cancellation aborts carried sockets and joins the owned
worker before releasing its client; graceful QUIT and LOGOUT run in workers.

## Dependencies and downstream consumers

Gateways consume validated Plugin declarations, instance profile state for
restored long-lived transports, effective owner-scoped IM configuration for
config-aware Job/Task operations, Job communication state, secret references,
HTTP ingress, and bounded provider ports. Dashboard, Agent handles, and
external providers consume projections and delivery attempts.

The Dashboard Channel thread is a projection of public canonical pagination
plus a volatile SSE delta scoped to the same Job/Task or Job/Channel owner.
TanStack Query owns paginated browser history; the live delta is only a
deduplicated display overlay and is never durable Message state. Exact
MessageId lookup therefore waits for matching-owner history exhaustion and
does not infer absence from a browser render boundary. The order Messages render
in is the order they were served: pages concatenate oldest-page-first, live
frames append in stream order, and an optimistic local Message follows every
committed one. `created_at` is stamped where each Message was produced, so it is
a display value and never an ordering key.

Reply history uses the separate public reply-thread query: it resolves an anchor
through `Message.meta.reply_to` to the earliest ancestor and returns recursive
same-Channel descendants oldest-first, flattened across branches. What a Message
answers is projected with it — `ChannelMessageMeta.reply_parent` carries the
parent's MessageId, sender display name, and a bounded preview derived by the
same `message_preview_text` the Agent mailbox starts from (the Agent's own
receipt uses the sender-preview bound declared in
`kernel/communication/transform.py`) — so a client renders a quote
without holding the page the parent is on.

The Dashboard URL owns Channel selection and one open-thread fact per reading
scope: the Channels centre's thread is anchored in an explicitly selected
Channel, and the Workbench sidebar's in its Task's implicit operator Channel, so
each surface renders only the thread opened through its own scope. The shared
chat surface keeps one composer for both, and the conversation's host holds the
one pending reply anchor. Selecting Reply binds a parent; clicking a projected
reply quote or a root message's reply count opens the reply-history panel for
inspection; the composer stays in the conversation either way, and the
send that consumes an anchor is the send that gives it back on undo. The panel is
placed by the host: the Workbench chat pane offers no aside slot and replaces its
conversation, while the Channels detail card offers one slot that members and
reply history occupy one at a time — seated beside the conversation where the
card meets the aside breakpoint declared in the Dashboard channel layout
styles, and covering the same edge as a drawer below that breakpoint.

That delta lives exactly as long as its Job stays an active update source. A
Job leaving `active` ends the stream normally rather than faulting it, and the
Channel is read from the archived view afterwards; reopening the stream is
refused at admission because the Job no longer has a live runtime.

## Decisions, specifications, and active plans

[Provider capability](provider-capability-and-inference.md) owns inference
providers. [HTTP planes](http-planes.md) owns Ingress routing. Gateway implementation follows the live contracts above.

## Validation entrypoints

- `packages/perdura/tests/integration/runtime/`
- `packages/perdura/tests/integration/test_external_communication_authority.py`
- `packages/perdura/tests/unit/plugins/builtin/im/test_im_activation_verification.py`
- `packages/perdura/tests/unit/app/test_gateway_ingress_pending_activation.py`
- `packages/perdura/tests/unit/host/gateway/test_feishu_presence.py`
- `packages/perdura/tests/integration/runtime/test_plugin_http_public_lifecycle.py`
- `packages/perdura/tests/unit/infra/runtime/test_instance_runtime_composition.py`

## Operations

Onboarding validates configuration and commits exact profile lifecycle facts
before a live adapter is considered available. Reconnection within a live
connection belongs to the owning provider's finite policy; a connection that
fails as a whole is reconnected by the runtime's structured task group
([IM connection supervision](#im-connection-supervision)). A failed provider
does not create a JSON binding registry or poll for durable state.

On startup, an orphaned gateway identity is admitted to a restored adapter only
after the Instance semantic migration has validated and committed its current
provider configuration. Adapter construction and `is_profile_enabled` read
that current configuration; they do not inspect historical gateway files or
secret catalogs.

## External prerequisites

Enabled gateways require their provider webhook/session facilities and
operator-owned credentials. Public callback topology is deployment input, not
repository state.
