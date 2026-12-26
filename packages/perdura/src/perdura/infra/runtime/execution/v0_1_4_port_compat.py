"""The port methods a third-party Plugin called directly in v0.1.4.

No built-in provider calls them. Each asks the one owner of its answer.
"""

from perdura.abi.execution.search_admission import (
    ConfiguredSearchAdmission,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import (
    IMSessionBinding,
    SentMessageDelivery,
)
from perdura.abi.plugin.gateway import IMDiscoveredSession
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
)
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchPort,
    WebSearchProvider,
)
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.abi.plugin.web_search_configuration import PreparedWebSearchService
from perdura.infra.runtime.execution.handle_records import HandleRecords
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
)
from perdura.infra.runtime.execution.search_selection import SearchSelection
from perdura.primitive.identities import OperationId


class ReleasedPortMethods:
    call: RecordedCall
    search: SearchSelection
    handles: HandleRecords

    @property
    def messaging(self) -> RunCommunicationOperations:
        raise NotImplementedError

    async def record_handle_operation_started(self, operation_id: OperationId) -> None:
        await self.handles.start(operation_id)

    async def read_web_search_service(
        self, provider: WebSearchProvider
    ) -> PreparedWebSearchService:
        return await self.search.configured_service(provider)

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        return await self.search.prepare_search_service(provider)

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        return await self.search.prepare_provider_search(selected, host_egress)

    def im_session_binding(
        self, *, platform: str, name: str, chat_id: str
    ) -> IMSessionBinding:
        return self.messaging.im_session_binding(
            platform=platform, name=name, chat_id=chat_id
        )

    def im_session_of_channel(self, channel_id: str) -> str | None:
        return self.messaging.im_session_of_channel(channel_id)

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        return self.messaging.owned_message_delivery(
            channel_id=channel_id, identity=identity
        )

    async def post_owned_message(
        self,
        *,
        channel_id: str,
        identity: str,
        text: str,
        account: MessagingAccountPermissionObject,
        activation_id: OperationId | None = None,
    ) -> SentMessageDelivery:
        return await self.messaging.post_owned_message(
            channel_id=channel_id,
            identity=identity,
            text=text,
            account=account,
            activation_id=activation_id,
        )

    def setup_conversations(
        self, account: MessagingAccountPermissionObject
    ) -> tuple[IMDiscoveredSession, ...]:
        return self.messaging.setup_conversations(account)

    def setup_person_for_conversation(
        self,
        account: MessagingAccountPermissionObject,
        chat_id: str,
    ) -> str | None:
        return self.messaging.setup_person_for_conversation(account, chat_id)

    def secret_replacements(self, arguments: JsonObject) -> tuple[tuple[str, str], ...]:
        return self.call.secret_replacements(arguments)
