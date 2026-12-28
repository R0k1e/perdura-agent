"""Ask the guides Plugin packages declare about the Messages an Agent is given.

A guide is package code: it runs on a worker thread, for a bounded time, and
one that fails, answers with the wrong type or is late adds nothing.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial
from typing import Protocol, runtime_checkable

from anyio import create_task_group, move_on_after, to_thread
from loguru import logger
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
    HandleNameBinding,
    WorkItemGoalBinding,
)
from perdura.abi.plugin.declaration_document import PluginMessageGuideDocument
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.registry_contracts import PluginPackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.runtime.context_artifacts import build_context_message_definitions
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    resolve_endpoint_authority,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.rows import (
    ENDPOINT,
    INPUT,
    MESSAGE,
    NAMESPACE_VIEW,
    WORK_ITEM,
    latest,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, PluginContentDigest

GUIDE_SECONDS = 1.0
GUIDE_CHARS = 500


@dataclass(frozen=True)
class GuideInputs:
    """The Messages guides are asked about, and what the rows say beside them."""

    messages: tuple[Message, ...] = ()
    endpoint_authorities: tuple[EndpointAuthorityBinding, ...] = ()
    handle_names: tuple[HandleNameBinding, ...] = ()
    work_item_goals: tuple[WorkItemGoalBinding, ...] = ()


@runtime_checkable
class _Guide(Protocol):
    def __call__(self, message: Message, context: AgentViewContext) -> object: ...


def _answer(
    callback: object, message: Message, context: AgentViewContext
) -> tuple[str, ...]:
    if not isinstance(callback, _Guide):
        raise TypeError("A Plugin message guide must be callable")
    # Type-boundary rationale: package code is external Python.
    produced = callback(message, context)
    if not isinstance(produced, tuple) or not all(
        isinstance(item, str) for item in produced
    ):
        raise TypeError("A Plugin message guide must return a tuple of strings")
    return tuple(text for item in produced if (text := str(item).strip()))


def _input_fact(
    rows: RowReader,
    input_id: MessageId,
    definitions: EffectiveMessageDefinitionRegistry,
) -> Message | None:
    """The committed Message one input stands for, as its sender wrote it."""

    posted = rows.get(MESSAGE, str(input_id))
    if posted is not None:
        # Its Inbox entry may have ended before the conversation did.
        return Message(
            meta=MessageMeta(
                id=posted.message_id,
                name=MESSAGE_POSTED,
                source=EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT,
                    endpoint_id=posted.sender_endpoint_id,
                ),
                at=posted.occurred_at,
                reply_to=posted.reply_to,
            ),
            data=posted,
        )
    entry = rows.sound_row(INPUT, str(input_id))
    if entry is None or entry.ended:
        return None
    return entry.frame.framed_message(definitions)[1]


def _endpoint_authorities(rows: RowReader) -> tuple[EndpointAuthorityBinding, ...]:
    return tuple(
        EndpointAuthorityBinding(
            endpoint_id=row.endpoint.endpoint_id,
            authority=resolve_endpoint_authority(row.endpoint.descriptor),
            context_id=(
                row.endpoint.descriptor.context_id
                if isinstance(row.endpoint.descriptor, ContextEndpointDescriptor)
                else None
            ),
        )
        for row in rows.all(ENDPOINT)
    )


def _handle_names(rows: RowReader) -> tuple[HandleNameBinding, ...]:
    """The Handles the last code left in the namespace, by the names they have."""

    view = latest(rows, NAMESPACE_VIEW)
    return tuple(
        HandleNameBinding(
            handle_type=handle.handle_type,
            public_path=handle.public_path,
            identity=tuple(
                (name, str(value)) for name, value in handle.state.identity.items()
            ),
        )
        for handle in (() if view is None else view.observed().handles)
    )


def _work_item_goals(rows: RowReader) -> tuple[WorkItemGoalBinding, ...]:
    return tuple(
        WorkItemGoalBinding(
            work_item_id=str(item.work_item_id),
            goal=item.goal,
            context_id=str(item.context_id),
            is_open=not item.phase.is_terminal,
        )
        for item in rows.all(WORK_ITEM)
    )


def _declared_guides(
    packages: Iterable[PluginPackage],
) -> tuple[tuple[PluginModulePackage, PluginMessageGuideDocument], ...]:
    return tuple(
        (package.module, guide)
        for package in packages
        if package.declarations is not None
        for surface in package.declarations.message_guides
        for guide in surface.contributions
    )


class PluginMessageGuides:
    """The guides of every Context of one Host."""

    def __init__(
        self,
        *,
        seconds: float = GUIDE_SECONDS,
        definitions: EffectiveMessageDefinitionRegistry | None = None,
    ) -> None:
        self._seconds = seconds
        self._definitions = (
            build_context_message_definitions() if definitions is None else definitions
        )
        # A thread cannot be stopped, so a guide that was late once is not
        # asked again while this Host runs.
        self._late: set[tuple[PluginContentDigest, MessageName, str]] = set()

    def read_inputs(
        self,
        rows: RowReader,
        inputs: tuple[MessageId | None, ...],
        packages: Iterable[PluginPackage],
    ) -> GuideInputs:
        """The inputs of one inference that a guide of these packages is about.

        The packages are asked first: without a guide nothing is read, and
        without one for these inputs nothing beside them is.
        """

        targets = frozenset(
            guide.target for _package, guide in _declared_guides(packages)
        )
        if not targets:
            return GuideInputs()
        messages = tuple(
            message
            for input_id in dict.fromkeys(inputs)
            if input_id is not None
            and (message := _input_fact(rows, input_id, self._definitions)) is not None
            and message.meta.name in targets
        )
        if not messages:
            return GuideInputs()
        return GuideInputs(
            messages=messages,
            endpoint_authorities=_endpoint_authorities(rows),
            handle_names=_handle_names(rows),
            work_item_goals=_work_item_goals(rows),
        )

    async def for_inference(
        self,
        packages: Iterable[PluginPackage],
        inputs: GuideInputs,
        *,
        context: ContextRecord,
        tool_docs: ToolDocsSnapshot,
        user_timezone: str | None,
    ) -> tuple[str, ...]:
        """What the enabled Plugins' guides say about one inference's inputs."""

        if not inputs.messages:
            return ()
        parent = context.parent_context_id
        return await self.lines(
            packages,
            inputs.messages,
            AgentViewContext(
                viewer_role=context.layer,
                timezone_policy=TimezonePolicy(user_timezone=user_timezone),
                tool_docs_snapshot=tool_docs,
                endpoint_authorities=inputs.endpoint_authorities,
                handle_names=inputs.handle_names,
                work_item_goals=inputs.work_item_goals,
                viewer_endpoint_id=context_endpoint_id(context.context_id),
                requester_endpoint_id=(
                    None if parent is None else context_endpoint_id(parent)
                ),
            ),
        )

    async def lines(
        self,
        packages: Iterable[PluginPackage],
        messages: tuple[Message, ...],
        context: AgentViewContext,
    ) -> tuple[str, ...]:
        """What the guides of these packages say, each line once, in order."""

        guides = _declared_guides(packages)
        asked = [
            (package, guide, message)
            for message in messages
            for package, guide in guides
            if guide.target == message.meta.name
        ]
        answers: list[tuple[str, ...]] = [()] * len(asked)

        async def ask(
            index: int,
            package: PluginModulePackage,
            guide: PluginMessageGuideDocument,
            message: Message,
        ) -> None:
            answers[index] = await self._ask(package, guide, message, context)

        async with create_task_group() as group:
            for index, (package, guide, message) in enumerate(asked):
                group.start_soon(ask, index, package, guide, message)
        return tuple(dict.fromkeys(line for answer in answers for line in answer))

    async def _ask(
        self,
        package: PluginModulePackage,
        guide: PluginMessageGuideDocument,
        message: Message,
        context: AgentViewContext,
    ) -> tuple[str, ...]:
        key = (package.content_digest, guide.target, guide.contributor_id)
        if key in self._late:
            return ()
        try:
            callback = await to_thread.run_sync(
                PLUGIN_MODULE_LOADER.resolve, package, guide.contributor
            )
            with move_on_after(self._seconds):
                produced = await to_thread.run_sync(
                    partial(_answer, callback, message, context),
                    abandon_on_cancel=True,
                )
                text = "\n".join(produced)[:GUIDE_CHARS]
                return (f"{package.name}: {text}",) if text else ()
        except Exception as error:
            logger.warning(
                "A Plugin message guide failed; plugin={} contributor_id={} "
                "target={} cause={}: {}",
                package.name,
                guide.contributor_id,
                guide.target,
                type(error).__name__,
                error,
            )
            return ()
        self._late.add(key)
        logger.warning(
            "A Plugin message guide did not answer in {} seconds and is not asked "
            "again while this Host runs; plugin={} contributor_id={} target={}",
            self._seconds,
            package.name,
            guide.contributor_id,
            guide.target,
        )
        return ()


__all__ = ["GUIDE_CHARS", "GuideInputs", "PluginMessageGuides"]
