"""Build the product's operations of one recorded call from stated collaborators."""

from collections.abc import Mapping
from dataclasses import replace
from types import SimpleNamespace

from perdura.infra.runtime.execution.call_conversations import CallConversations
from perdura.infra.runtime.execution.call_files import CallFiles
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.run_event_operations import EventServices
from perdura.infra.runtime.execution.run_owned_operations import (
    RunOwnedOperations,
    run_owned_operations,
)


class _Unused:
    """A collaborator the test does not reach."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, member: str) -> object:
        raise AssertionError(f"Unexpected use of {self._name}.{member}")


class _NoConfigurations(_Unused):
    """A Host whose operator always allows nothing, and no other configuration."""

    security = SimpleNamespace(always_allow=())

    def permission_revision(self, context_id: object) -> object:
        raise ValueError(f"No configuration is resident for {context_id}")


def recorded_call_operations(
    collaborators: Mapping[str, object], *, secret_backend: object, **call: object
) -> RunOwnedOperations:
    """The operations of one call; a collaborator left out fails on first use."""

    def stated(name: str) -> object:
        return collaborators.get(name, _Unused(name))

    conversations = CallConversations(
        filesystem=stated("filesystem_projection"),
        im_admission=stated("im_admission"),
        interaction_support=stated("interaction_support"),
        requester_targets=stated("requester_targets"),
    )
    recorded = RecordedCall(
        **call,
        configurations=collaborators.get("configurations")
        or _NoConfigurations("configurations"),
        live_permissions=stated("live_permissions"),
        cards=conversations.interactions,
    )
    return run_owned_operations(
        recorded,
        conversations,
        CallFiles(
            recorded,
            stated("resources"),
            stated("submission_files"),
            stated("context_messages"),
        ),
        events=EventServices(
            instance_state=stated("instance_state"),
            plugin_agent=stated("plugin_agent"),
            settings=stated("settings"),
            file_sources=stated("file_sources"),
            public_base_url=stated("public_base_url"),
            endpoint_limit=stated("endpoint_limit"),
            deliveries_per_minute=stated("deliveries_per_minute"),
        ),
        plugin_agent=stated("plugin_agent"),
        secret_backend=secret_backend,
        cancel_delegated=stated("cancel_delegated"),
        cancel_handle_work=stated("cancel_handle_work"),
        run_beside=stated("run_beside"),
    )


def with_call(operations: RunOwnedOperations, **changed: object) -> RunOwnedOperations:
    """The same operations of a call that differs in what is stated."""

    call = replace(operations.call, **changed)
    files = replace(operations.files, call=call)
    secrets = replace(operations.secrets, call=call)
    return replace(
        operations,
        call=call,
        files=files,
        secrets=secrets,
        handles=replace(operations.handles, call=call),
        host=replace(operations.host, call=call, files=files, secrets=secrets),
        search=replace(operations.search, call=call, secrets=secrets),
        transfers=replace(operations.transfers, call=call),
        im_setup=replace(operations.im_setup, call=call),
    )
