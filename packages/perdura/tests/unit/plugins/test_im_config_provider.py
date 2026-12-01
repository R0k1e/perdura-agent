from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    PluginGatewaySurfaceDocument,
    gateway_metadata,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMIngressMechanism,
    IMMediaKind,
    IMProfileStatus,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.identities import PluginContentDigest, PluginName

_MANIFEST = PluginManifest.model_validate(
    {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "telegram",
        "version": "1.0.0",
        "description": "Telegram gateway",
        "extensions": {"dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}},
    }
)


class _SpecSource:
    def __init__(self, spec: IMProviderSpec) -> None:
        self._spec = spec

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return (self._spec,)

    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        if platform != self._spec.platform:
            raise KeyError(platform)
        return self._spec


def _provider() -> IMPluginConfigProvider:
    spec = IMProviderSpec(
        platform="telegram",
        connect_tool_name="connect",
        connect_description="Connect a configured Telegram profile.",
        connect_signature="connect(name: str)",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=10.0, max_attempts=1, backoff_seconds=()
        ),
        setup_mode=IMSetupMode.CREDENTIAL,
        capabilities=frozenset(
            {IMCapability.INBOUND_EVENTS, IMCapability.OUTBOUND_SEND}
        ),
        supported_media=frozenset({IMMediaKind.IMAGE}),
        setup_fields=(
            IMSetupField(
                key="telegram_bot_token",
                label="Bot token",
                required=True,
                secret=True,
            ),
        ),
    )
    return IMPluginConfigProvider(plugin_registry=_SpecSource(spec))


def _stored(*, token_ref: str = "") -> dict[str, object]:
    secret_refs = {"telegram_bot_token": {"name": token_ref}} if token_ref else {}
    return {
        "profiles": [
            {
                "enabled": True,
                "name": "main",
                "fields": {},
                "secret_refs": secret_refs,
            }
        ]
    }


def test_admitted_gateway_editor_keeps_typed_setup_and_delivery_metadata(
    tmp_path: Path,
) -> None:
    spec = _provider().plugin_registry.require_gateway_spec("telegram")
    digest = PluginContentDigest("a" * 64)
    document = PluginDeclarationDocument.model_validate_json(
        PluginDeclarationDocument(
            content_digest=digest,
            gateways=(
                PluginGatewaySurfaceDocument(
                    factory=PluginCallableReference(
                        module="unavailable", attribute="build"
                    ),
                    metadata=gateway_metadata(spec),
                ),
            ),
        ).model_dump_json()
    )
    registry = PluginRegistry()
    PluginContext(plugin_name="telegram", registry=registry).apply_document(
        document,
        package=PluginModulePackage(
            name=PluginName("telegram"), content_digest=digest, root=tmp_path
        ),
        resolve_reference=PLUGIN_MODULE_LOADER.resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
    installed = registry.require_gateway_spec("telegram")
    assert installed.delivery_policy == spec.delivery_policy
    assert installed.setup_fields == spec.setup_fields
    assert (
        IMPluginConfigProvider(registry)
        .config_schema(manifest=_MANIFEST)
        .required[0]
        .name
        == "telegram_bot_token"
    )


def test_im_runtime_projection_joins_connections_by_view_name() -> None:
    runtime_values = _provider().read_runtime_values(
        manifest=_MANIFEST,
        stored_values=_stored(token_ref="gateway.telegram.main.token"),
        gateway_connections=(
            {
                "connection_id": "telegram:main",
                "platform": "telegram",
                "name": "main",
                "enabled": True,
                "source": "instance.message",
                "status": "ready",
                "last_error_type": "",
                "last_error": "",
                "guide": "",
                "expires_at": "",
            },
        ),
    )

    assert runtime_values["profiles"] == [
        {
            "enabled": True,
            "name": "main",
            "fields": {},
            "secret_refs": {"telegram_bot_token": "gateway.telegram.main.token"},
            "connection_status": IMProfileStatus.READY,
            "connection_guide": "",
            # The connection row states none of these: they are the platform's
            # setup contract, the authority the Agent listing reads too.
            "ingress_mechanisms": (IMIngressMechanism.POLLING,),
            "inbound_supported": True,
            "outbound_supported": True,
            "attachment_supported": True,
            "reply_addressable": False,
            "connection_failure_stage": "",
            "connection_failure_type": "",
            "connection_failure_message": "",
        }
    ]


def test_a_profile_the_host_has_no_connection_row_for_reports_its_completeness() -> (
    None
):
    """An owner-scoped profile need not appear in the instance connection rows.

    Its status is then what the stored profile itself answers: complete enough
    to connect, or still missing a required field.
    """
    provider = _provider()

    complete = provider.read_runtime_values(
        manifest=_MANIFEST,
        stored_values=_stored(token_ref="gateway.telegram.main.token"),
        gateway_connections=(),
    )
    half_filled = provider.read_runtime_values(
        manifest=_MANIFEST,
        stored_values=_stored(),
        gateway_connections=(),
    )

    assert complete["profiles"][0]["connection_status"] is (IMProfileStatus.CONFIGURED)
    assert half_filled["profiles"][0]["connection_status"] is (
        IMProfileStatus.INCOMPLETE
    )
