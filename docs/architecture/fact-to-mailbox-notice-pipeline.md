# Message-to-Inbox pipeline

The canonical input is `perdura.abi.notice.message.Message`. Each exact Message
name either has one registered `MessagePresentation` or keeps the Message
internal; `perdura.abi.notice.message_definition.MessageDefinition` carries no
transform reference itself. A presentation answers how a Message is rendered.
Whether a committed fact needs a consumer, and which one takes it, is decided
by the Inbox claim below, never by the presentation.

## The Inbox

Every reason to wake a model is one typed input in the Inbox of the Context it
addresses. The Inbox is a partition of Context state, not an object of its
own: the ContextActor writes an input in the same transaction as the fact it
stands for, keyed by that fact's Message, and the snapshot holds the pending
set only. There are no per-execution frames, no audiences, no lanes and no
second wake predicate beside the wake table; the Inbox is the one wake entry.

### Claim order

A fact that needs a consumer has exactly one. The owning ContextActor claims
it atomically, in a fixed order, and records the claimant:

1. a live coroutine awaiting it -- a reply through `await m.response()`, a
   card's answer, an Operation's terminal, a WorkItem's terminal;
2. a subscription whose source matches it, such as a `messages(...)` source on
   a received message ([Event system](event-system.md));
3. the Inbox, where the wake table decides whether an inference starts.

A coroutine that is gone, because the Host restarted or its CodeRun was
interrupted, passes the fact to the next consumer, so an input is never lost.
The model then reads that the code that waited was interrupted and that what
it waited for arrived. A fact claimed by a coroutine or a subscription does not
also wake the model.

### Wake table

| Input | Wakes the model |
| --- | --- |
| A message from the person or another Agent | Yes; a follow-up anchored to a delegation or card is first routed between Agents ([Messaging and delivery](messaging-and-delivery.md)) |
| CodeRun settlement, `origin=inference` | Yes, whatever the outcome, unless the `code` tool already returned it inline |
| CodeRun settlement, `origin=subscription` | Only on failure, `needs_decision` or an unknown outcome |
| Either settlement default | Overridden at submission by `notify="always"`, `"on_failure"` or `"never"` on the `code` tool and on `events.subscribe` |
| `NeedsDecision` | Yes, once per settlement |
| Long-running reminder | Yes; not fatal to the CodeRun |
| A result a live `await` consumed | No |
| A delegated WorkItem's terminal no coroutine awaits | Yes, the delegator; Personal for a delegation it made for the person |
| Instructions revised by the creator | Yes |
| Maintenance due | Starts a Maintenance inference ([Context lifecycle](context-lifecycle-and-data-plane.md)) |
| Idle with an open WorkItem it owns | One reminder listing those items |

The consecutive no-progress ceiling counts CodeRuns per source and can stop a
source from waking the model; [Context execution](context-execution-model.md)
owns that rule.

### Inference claim

At most one inference runs per Context. An inference claims every pending
Inbox input atomically when it starts; an input arriving during it waits for
the next inference. Claiming makes an input consumed: it is not offered
again, whatever kind it is.

## Delivery outcomes

A send reports how it ended, success included: an email or IM delivery that
its service accepts commits `communication.delivery_succeeded`, and one given
up commits `communication.delivery_abandoned`. Both name the message by the
`message_id` the send returned and by its subject, null for IM; the accepted
one also lists in `refused_recipients` each recipient the server refused while
accepting the rest, with the server's reply, which is always empty for an IM
delivery's single recipient. A coroutine awaiting the sent message's Handle
claims the outcome; otherwise it is an Inbox input of the sending Context.
An ordinary CodeRun send returns a queued receipt. Its provider later commits
the outcome as the sender's own Inbox input, whose visible body also enters
the context tail. A Dashboard delivery is the Host's own ledger and reaches no Agent; an
interaction request is answered by its response and an IM activation greeting
by its activation Handle, so neither reaches the Agent as a second outcome. A
message to another Context has no provider delivery: it is in that Context
when the send returns.

## Presentation

```text
Message
  → validate
  → owner project(data only)
  → common meta/timestamp normalization
  → owner guide
  → zero or one AgentVisibleMessage
  → automatic memory recall (once, when the entry joins the tail)
  → context tail entry
```

Project owns visible payload data, redaction, media, handles, and bounded reply
previews. It never returns a second envelope or routing identity. Guide derives
ordered action guidance only when the current fact determines one exact next
operation; otherwise it returns an empty tuple. The common pipeline owns the
canonical Message envelope and converts `MessageMeta.at` to the final
agent-visible timestamp once. A presented fact becomes one entry of the
context tail snapshot when it commits; the prompt renders that snapshot and
never re-projects raw records.

An automatic approval for a configured model carries Host-derived disclosure
provenance alongside its canonical request. The operator reads the complete
request and delivery diagnostics. Agent error details, Channel history, context
entries, pending-interaction summaries and reply previews expose the model id
and opaque request references without the model endpoint, credential references
or provider arguments. This projection does not change permission resolution,
request deduplication or the canonical approval card. Delivery-failure projection
receives only the current input Messages' delivery-to-model bindings, derived
from their actual delivery records and canonical requests; provider error text
cannot reintroduce the private card into an Agent observation.

The exact Context's core guide registrations and the admitted Plugin
registrations compose through the existing `MessageGuideContributionRegistry`
rules. Plugin owner exclusions follow the Context's effective configuration.
Disabling all guides excludes both core and Plugin owners. An entry keeps the
guides it was rendered with; a later registry change does not rewrite it.
`AgentVisibleMessage.meta.message_id` is the sole traceability key back to the
original durable Message.

For cross-Context communication, the receiver's `context.message_received`
resolves to its original source frame before presentation, using the
receiver's attachment capabilities. `source_context_id` and `source_message_id`
name the sole original posted Message; Agent-visible identity, reply anchors
and reply edges use that original Message id. The receive fact also records
the routing basis that selected the receiver. The receiver's communication view
derives from the receive fact, without another communication POST or request
state. Its `data` field is one kernel object and is never a length-one
sequence.

## What code did

`CodeRunSettled` is the one item describing what a CodeRun did: its terminal
state, the summary of its last expression value, the tails of its standard
output and error, the traceback of a failure, and every Operation it
committed with its terminal, unknown outcomes included. There is no separate
Step report, write receipt, opening brief or Handle-readiness item. A value an
Operation returned to awaiting code reaches no Inbox; the code holds it.

`observation.show` is the citeable item `show(value)` mints for every
positional value that is not raw bytes, a `str` included: the Agent-facing
page is one contiguous text slice with explicit coordinates and continuation,
and the canonical Message carries the full text. `print` goes to the CodeRun's
standard output and is not a Message. File `show(path=...)` remains
`plugin.tool-file.shown`, and its projected data carries the `path` the
observation labels itself with. A successful `show` of an image, a PDF, text,
or a Python value reaches the context through its own fact alone --
`observation.show` for a value, `plugin.tool-file.shown` for `path=` or bytes
-- so the file Plugin's `admit` condition on `plugin.tool-file.tool_result`
refuses that call's tool result, matched by the name the runtime records for the
registered `show` tool. A successful `show` of a type the active model cannot
attach publishes no shown fact, so that condition admits its tool result: the
text says the active model cannot attach the type and that no content from the
file is included, and the call does not count as a show for a later write. A
failed or refused `show`, which mints neither fact, keeps its tool result. The
tool-result Message is still committed. Every Plugin's tool-result
registration also carries one shared admit condition, and a Plugin's own
condition only narrows it further: a successful call whose whole value is a
Handle still running is an acknowledgement the calling code already holds and
is not admitted.

At Context scope, `context.changed` is minted in the same transaction as the
metadata, Plugin or Work change it summarizes, with one line per change, and
updates the current state section. A Work line caused by the owner's own call
carries `WorkChangeLine.cause = OWNER_CALL` and reaches no context entry,
because the call's own result acknowledges it. A delegated WorkItem's
creation, progress and waiting declaration reach its delegator as current
state without waking it; its terminal follows the claim order.
`ContextChanged` requires its lines to share their addressed Contexts and
cause. `context.opened`, `context.metadata_changed`, and Plugin facts remain
canonical evidence. Canonical definitions, reducers and Dashboard readers
remain their respective authorities.

## Authority and kind

The common meta/timestamp normalization stage also resolves
`meta.authority: MessageAuthority` -- a closed four-member `USER` / `EXTERNAL`
/ `RUNTIME` / `AGENT` dimension stating what a message's content may do,
beside the identity `meta.source` already states. A `RuntimeMessageSource`
resolves to the `content_authority` its producer declared, `RUNTIME` or
`EXTERNAL` and never `USER` or `AGENT`: a tool-result record and an Operation
terminal carry the `result_authority` of the callable that raised the
Operation, captured on its syscall request at dispatch, and a webhook firing
and a received webhook delivery declare `EXTERNAL`. An `EndpointMessageSource`
resolves through the registered endpoint descriptor the pure `AgentViewContext`
was supplied at projection time, one resolver total over that state, with no
default member and a boundary error for an endpoint with no registered
descriptor. The value is unforgeable by construction: `project(data only)`
returns `AgentVisibleMessageProjection`, a type with no `meta` field at all, so
a Message whose `data` names a key literally `authority` cannot reach the value
the common stage assembles.

Whether an item is a `message` or a `record` is a second, independent fact:
`mailbox_item_kind` (`perdura.abi.notice.message_transform`) returns
`MESSAGE` for `communication.message_posted` and `RECORD` for everything
else. It is derived from the name and never stored. The Host's reply
bindings, the sandbox's reply capability, the reply anchor, display
protection, recall eligibility and the entry header all ask that one function;
the header comment leads with the kind word, `# message name=...` or
`# record name=...`.

Automatic memory recall runs after `project`, outside the pure presentation
pipeline: for each `AgentVisibleMessage`, one query built from that message's
own content is searched against every store the Agent reaches -- its own and
the instance's -- and hits at or above the recall threshold, ranked together,
are attached to that same message's `memory` field, each naming its store,
capped by score at the configured hit limit across both stores. The threshold,
the hit limit, and the search fanout come from the `MemoryRecallPolicy` the
composition root builds from the configuration of the plugin contributing the
memory surface. Recall runs once, when the entry joins the tail; restart does
not recall again.

There is no pre-transform schema conversion, derived raw-notice object,
independent presentation state, or generic success fallback. Payload validation
happens through the exact MessageDefinition before Message construction. The
renderer formats already-projected values and cannot change visibility; it
performs no second timestamp conversion, ID pruning, truncation, or semantic
projection.

A row's guide is exactly what the guide contributors registered for its target
produced, in registration order; the pipeline adds no text of its own. A row
whose fact determines no call has an empty guide and renders no `# guide` block.
That a record has no reply handle is enforced by the sandbox item class and
stated in the system section, not restated per row; reading a reply member from
a record raises an error naming it as a runtime record.

## Bounds and protection

Every row's gist is bounded by one rule, `render_gist`
(`kernel/execution/agent_prompt_mailbox_fold.py`): a gist of at most
`MAILBOX_ITEM_TEXT_CHAR_LIMIT` characters renders whole as
`gist = <literal>`, and a longer one renders as `gist_excerpt = <literal>` of
its bounded head and tail around one omission line from
`perdura.primitive.text.fold_text` that counts the omitted characters and
names the entry id whose whole record `me.history(refs=...)` reads back. A
tool result's gist is what its tool authored. A string gist is measured and
folded as the string it is; any other gist as its rendered Python literal. The
rule reads nothing but the gist, so no message name, tool, authority or tier
has a bound of its own. A producer that authors its own row measures it with
`mailbox_gist_characters` and spends its budget against the same limit.

Which entries a full section keeps is one declared property of the entry, not
a rule inferred from guide presence. `context_entry_protection`
(`kernel/execution/agent_prompt_mailbox_protection.py`) is a pure function of
an entry's kind, and it protects exactly the items that must stay visible: the
instructions, the open WorkItems the Agent owns, running code, unanswered
cards and questions, and pending `NeedsDecision` settlements. Protected
entries are admitted first and evicted last, and an Agent edit that removes
one is reverted at settlement. Every other entry is ordinary. The protection
decides admission only and never an entry's bound. The section cap is declared
in `kernel/execution/agent_prompt_rendering.py`: an entry that does not fit
takes its compact form, which shows none of its gist and still names its id,
and an entry whose compact form does not fit is omitted and listed by id.

Communication notices carry only visible content, attachment names and
absolute capability paths, and parent preview text, whose ordinary and
sender-receipt bounds are declared in `kernel/communication/transform.py`.
Reply matching builds those parent previews through the same `parent_previews`
authority, over committed communication messages, so a reply candidate
projects the bounded parent the context would show. Delivery routing and
resource resolution use private runtime bindings keyed by canonical
`MessageId`; they are never recovered by parsing rendered entries.

Plugin-defined visible Messages use the same mechanism through complete,
versioned, namespaced MessageDefinitions loaded from pinned packages.

## Records and snapshots

The tail entry is the snapshot an inference renders; the Message is the raw
record. An inference records its prompt as a revision with references to the
section snapshots it rendered, not as a whole copy. Earlier inputs are read
back through `me.history(...)`, cursor-paged and never silently truncated;
there is no historical mailbox indexed by execution. A delegated WorkItem's
result reaches its delegator from the owner's WorkItem snapshot; a CodeRun
ending completes no work. Event fires deliver input to their owning Context
and expose fire, delivery and consumption evidence, without an event result
lifecycle.
