"""Prose documentation for the events module.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.

The texts state facts and what each choice costs; none ranks one choice above
another. Each fact is written once: what a combination does on the events
page, an item's fields on that item's page, a builder's own rule on that
builder.
"""

from __future__ import annotations

from perdura.abi.plugin.events import (
    EventSourceKind,
    FileEventValue,
    MessageEventValue,
    TimerEventValue,
    WebhookEventValue,
    WorkItemEventValue,
)
from perdura.abi.tool.module_documentation import ItemDoc, ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.events.events import (
    EventSubscriptionView,
    SubscriptionResumedView,
    WebhookEndpointView,
)

# A wake is the work lifecycle's: below it nothing an event delivers wakes the
# Agent, so each passage promising one is replaced by what happens there.
_TIMER_WAKES = (
    "wakes you at every firing, and each wake is at least one inference, "
    "whether or not anything changed"
)
_EDGE_WAKES = (
    "wakes you only when the file changes, a delivery arrives or the WorkItem "
    "ends, at least one inference each"
)
EVENTS_TAUGHT_PASSAGES = (
    TaughtPassage(
        module="work",
        passage=_TIMER_WAKES,
        replacement=(
            "delivers an item at every firing, which you read when a message wakes you"
        ),
    ),
    TaughtPassage(
        module="work",
        passage=_EDGE_WAKES,
        replacement=(
            "delivers an item only when the file changes, a delivery arrives or "
            "the WorkItem ends, which you read when a message wakes you"
        ),
    ),
)


def _firing_facts_by_source_kind() -> str:
    """The keys of an event.fired item's ``event``, per source kind."""

    return "; ".join(
        f"{kind.value}: {', '.join(name for name in model.model_fields if name != 'schedule_id')}"
        for kind, model in (
            (EventSourceKind.TIMER, TimerEventValue),
            (EventSourceKind.FILE, FileEventValue),
            (EventSourceKind.WEBHOOK, WebhookEventValue),
            (EventSourceKind.WORK_ITEM, WorkItemEventValue),
            (EventSourceKind.MESSAGE, MessageEventValue),
        )
    )


def _item_docs() -> tuple[ItemDoc, ...]:
    return (
        ItemDoc(
            name="event.fired",
            text=(
                "One firing of a subscription with no action. Its gist has "
                "subscription_id; subscription, the name of its Handle when you "
                "hold one; event, the firing -- "
                f"{_firing_facts_by_source_kind()}; and subscription_ended, see "
                "events.source.timer. A webhook's headers and payload "
                "are written by its sender and are external data. "
                "unreadable stands in place of event when its record is stored "
                "damaged."
            ),
        ),
        ItemDoc(
            name="event.timer_missed",
            text=(
                "Firings of a timer subscription whose time passed while the "
                "computer slept or the Host was stopped. They are not run late "
                "and use none of max_fires; one item comes for the subscription "
                "whatever its action. Its gist has subscription_id, subscription, "
                "missed_firings, first_missed_at, last_missed_at, and "
                "next_fire_at, the next regular time it fires. A timer with one "
                "firing (at, after, or max_fires=1) has no next time; its item "
                "carries subscription_ended: True instead."
            ),
        ),
        ItemDoc(
            name="event.source_unavailable",
            text=(
                "A source has delivered nothing at all for a minute or longer, "
                "such as a file watch the system refused. Nothing arrives from "
                "it meanwhile, and it is retried in the background. Its gist has source, reason and "
                "next; event.source_restored follows when it delivers again."
            ),
        ),
        ItemDoc(
            name="event.source_restored",
            text=(
                "A source that was unavailable delivers again. Its gist has "
                "source and next."
            ),
        ),
    )


def get_module_docs() -> ModuleDocs:
    """Return module-owned events prose."""
    # The builders' only-describe fact is resident: an Agent that has not
    # read it calls a builder and expects something to happen.
    prompt_summary = (
        "events.subscribe(source, action) runs your async def action(event) at "
        "each firing of a timer, message, file watch, webhook or WorkItem source, as its "
        "own background run; with no action, each firing wakes you instead. "
        "The events.source.* builders only describe; events.subscribe "
        "registers. await man('events') states what each choice costs."
    )
    info_doc = "\n".join(
        (
            "A subscription joins one source to one async def action and keeps "
            "firing until it is cancelled or its firings are used up. The "
            "events.source.* builders only describe; events.subscribe registers.",
            "async def on_message(event):\n"
            "    print(event['text'])\n"
            "sub = await events.subscribe(events.source.messages(), "
            "on_message, name='Message filing')",
            "Each admitted firing calls the registered definition in this "
            "same Python process, so the action reads and changes the names "
            "you defined; event holds the firing's facts. The action is "
            "fixed at registration even if you redefine its name. Define it with async def at "
            "the top level of your code. notify says when the end of a firing's "
            "run wakes you: on_failure (the default), always or never. It also "
            "holds for a call the run leaves running: a firing that starts long "
            "work whose good end you want to hear of needs always. A firing "
            "costs no inference unless it wakes you.",
            f"With action=None, a timer {_TIMER_WAKES}; a file watch, a "
            f"webhook or a WorkItem source {_EDGE_WAKES}.",
            "Only a timer runs one action at a time. One tick can wait behind "
            "it and later ticks skip the action while that slot is full. Other "
            "sources run every action, subject to the limit on running code.",
            "Completing a WorkItem cancels no subscription.",
            "A subscription whose firings keep failing to make progress pauses: "
            "it stops firing until subscription.resume(). So does one whose "
            "function, or a waiting firing, is stored damaged; what waits is kept.",
            "events.list_subscriptions() lists each subscription's status; "
            "me.get(subscription_id).unsubscribe() cancels one.",
            "Items a subscription delivers, each described by await "
            "man('<name>'): event.fired, event.timer_missed, "
            "event.source_unavailable and event.source_restored.",
        )
    )
    return ModuleDocs(
        prompt_summary=prompt_summary, info_doc=info_doc, items=_item_docs()
    )


def get_webhook_module_docs() -> ModuleDocs:
    """Return events.webhook module prose produced from the scheme table."""

    info_doc = "An endpoint receives the JSON objects a third party posts with Content-Type application/json; its verifying secret stays an opaque reference.\nep = await events.webhook.register('orders')\n# Give ep['url'] and ep['sends'] to the sender.\nsub = await events.subscribe(source=events.source.webhook(ep['endpoint_id']), name='Orders')\nWhen the sender supplies the secret, request it with request_secret and pass the returned reference as secret=. The endpoint lasts until events.webhook.remove(ep['endpoint_id'])."
    return ModuleDocs(prompt_summary="", info_doc=info_doc)


def get_source_module_docs() -> ModuleDocs:
    """Return events.source module prose."""
    return ModuleDocs(prompt_summary="")


def get_timer_module_docs() -> ModuleDocs:
    """Return the timer builders' shared rules."""
    info_doc = (
        "at and after fire once; every and cron fire until cancelled, or at most "
        "max_fires times when given, and the item of the last firing carries "
        "subscription_ended: True. A "
        "subscription you cancel ends without it. While its action runs, one "
        "tick waits and later ticks skip the action until that slot is free. "
        "A firing whose time passed while the computer slept "
        "or the Host was stopped is not run late: await man('event.timer_missed')."
    )
    return ModuleDocs(prompt_summary="", info_doc=info_doc)


def get_file_module_docs() -> ModuleDocs:
    """Return events.source.file submodule prose."""
    return ModuleDocs(prompt_summary="")


def get_webhook_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public webhook-endpoint shapes."""
    return (
        shape_doc_from_model(
            WebhookEndpointView,
            name="WebhookEndpointDict",
            summary="One webhook endpoint this Context owns, returned by events.webhook.register and events.webhook.list.",
            descriptions={
                "endpoint_id": "Canonical endpoint identifier used in the ingress URL and events.source.webhook; pass it explicitly to retry the same proposed creation after approval.",
                "name": "The name this Context chose; unique among this Context's endpoints.",
                "url": "Absolute ingress URL built from the instance public address.",
                "verify": "Scheme row name that selected the verifier and the sends text.",
                "sends": "Header name and value form the sender must present.",
                "secret": "OpaqueSecretRef for the verifying credential, never the value.",  # pragma: allowlist secret
                "secret_generated": "True when the Host minted the credential.",  # pragma: allowlist secret
                "registered_at": "ISO-8601 timestamp with offset of the registration.",
                "subscriptions": "Count of this Context's active subscriptions attached to the endpoint.",
            },
            type_text={
                "endpoint_id": "str",
                "name": "str",
                "url": "str",
                "verify": "str",
                "sends": "{header: str, value: str}",
                "secret": "OpaqueSecretRef | None",  # pragma: allowlist secret
                "secret_generated": "bool",  # pragma: allowlist secret
                "registered_at": "str",
                "subscriptions": "int",
            },
        ),
    )


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public event-subscription shapes."""
    return (
        shape_doc_from_model(
            EventSubscriptionView,
            name="EventSubscriptionDict",
            summary="One subscription of this Context.",
            descriptions={
                "subscription_id": "Its id; me.get(subscription_id) returns its Handle.",
                "source": "The source as registered. A timer that fires once after some seconds reads {schedule: 'every', seconds, max_fires: 1}.",
                "action": "{name, code}: the action function's name and definition, or None when each firing wakes you.",
                "notify": "When a firing's run, or a call it leaves running, wakes you: always, on_failure or never.",
                "status": "active; paused, stopped until resume(); exhausted, its firings used up; or cancelled.",
                "fire_count": "Firings so far.",
                "origin": "'agent' for one an execution of this Context registered, which any execution here may cancel; 'runtime' for the runtime's own instruction watch, active only while its execution is live and not cancellable by an Agent.",
                "name": "The short label given to events.subscribe, or None.",
                "unreadable": "Present only when a stored record is damaged: which one, and why. For the action function action is None. When the subscription itself is damaged its row has only this and subscription_id: it fires nothing and cannot be resumed; unsubscribe() removes it, then subscribe again.",
            },
            type_text={
                "subscription_id": "str",
                "source": "RuntimeEventSourceSpec",
                "action": "{name: str, code: str} | None",
                "notify": "Literal['always', 'on_failure', 'never']",
                "status": "Literal['active', 'paused', 'exhausted', 'cancelled']",
                "fire_count": "int",
                "origin": "Literal['agent', 'runtime']",
                "name": "str | None",
                "unreadable": "str | None",
            },
        ),
        shape_doc_from_model(
            SubscriptionResumedView,
            name="SubscriptionResumedDict",
            summary="What resume() left: active, firing again from its next regular time, or exhausted when no firing is left.",
            descriptions={"status": "The subscription's status after the call."},
            type_text={"status": "Literal['active', 'exhausted']"},
        ),
    )
