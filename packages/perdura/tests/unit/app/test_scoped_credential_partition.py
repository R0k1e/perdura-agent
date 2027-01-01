"""A submitted credential is stored at its owning Context or Instance scope.

The two supported writers have different configuration authorities: an
admitted Run configures a Context Plugin, while setup writes an Instance Plugin
configuration. In both cases a credential is accepted as input, persisted in
the scope's secret store, and represented in committed configuration only by
an opaque reference.
"""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Protocol

from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _harness, _Now
from helpers.setup_service import FakeInstanceActorRef
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMMediaKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.plugin.configuration import InstancePluginConfigCommands
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.plugin_host.runtime_config_binding import opaque_secret_names
from perdura.app.secret_operations import resolve_context_secrets
from perdura.app.secret_reads import with_secrets
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginConfigPatchRequest,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.plugin_commands import ConfigureContextPlugin
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.command import Command
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    PluginName,
    RunId,
)
from perdura.primitive.setup_phase import SetupPhase

_PLATFORM = PluginName("mailbox")
_VERSION = "1.0.0"
_PROFILE = "main"
_HOST = "imap.example.test"
_SUBMITTED_PASSWORD = "typed-in-by-the-agent"  # pragma: allowlist secret


class _ContextRuntime(Protocol):
    states: _Now
    commands: list[Command]

    async def configuration_for(
        self, state: ContextNow, run_id: RunId | None = None
    ) -> ResolvedContext: ...


def _gateway_spec() -> IMProviderSpec:
    """A gateway platform declaring one plain field and one credential."""

    return IMProviderSpec(
        delivery_policy=DeliveryPolicy(
            timeout_seconds=30.0, max_attempts=3, backoff_seconds=(2.0, 5.0)
        ),
        platform=str(_PLATFORM),
        connect_tool_name="connect",
        connect_description="Connect a configured mailbox.",
        connect_signature="connect(name: str)",
        capabilities=frozenset({IMCapability.OUTBOUND_SEND}),
        supported_media=frozenset({IMMediaKind.FILE}),
        setup_hint="Supply host and password.",
        setup_mode=IMSetupMode.IMAP_SMTP,
        setup_fields=(
            IMSetupField(key="imap_host", label="IMAP host", required=True),
            IMSetupField(key="password", label="Password", required=True, secret=True),
        ),
        user_instructions=("Open the mailbox settings.",),
        agent_actions=("Write the profile, then connect.",),
    )


def _registration(root: Path) -> PluginPackageRegistration:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": str(_PLATFORM),
            "version": _VERSION,
            "description": "Gateway package owning a structured profile editor.",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            manifest.model_dump(by_alias=True, mode="json", exclude_none=True),
            indent=2,
        ),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    del ctx\n", encoding="utf-8"
    )
    package = build_canonical_plugin_package(root)
    return PluginPackageRegistration(
        manifest=manifest,
        root=root,
        content=package.content,
        content_digest=package.content_digest,
        provided_surfaces=frozenset({PluginSurface.CONFIG, PluginSurface.IM}),
    )


def _gateway_registry(root: Path) -> tuple[PluginRegistry, PluginPackageRegistration]:
    """Install one gateway package that owns its configuration provider."""

    registry = PluginRegistry()
    registration = _registration(root)
    registry.record_plugin_package(registration)
    registry.register_gateway(
        _gateway_spec(), owner=str(_PLATFORM), declared_by=str(_PLATFORM)
    )
    registry.register_im_config_provider(
        IMPluginConfigProvider(plugin_registry=registry), owner="im"
    )
    registry.mark_owner_loaded(str(_PLATFORM))
    return registry, registration


class _ContextWrite:
    """One committed Context-scope Plugin write and its collaborators."""

    def __init__(
        self, *, runtime: _ContextRuntime, backend: SecretOperationBackend
    ) -> None:
        self.runtime = runtime
        self.backend = backend

    @property
    def config_command(self) -> Command:
        commands = [
            command
            for command in self.runtime.commands
            if isinstance(command.data, ConfigureContextPlugin)
        ]
        if len(commands) != 1:
            raise AssertionError(
                "_ContextWrite.config_command: expected one ConfigureContextPlugin; "
                f"committed={[command.name for command in self.runtime.commands]!r}"
            )
        return commands[0]

    @property
    def config_values(self) -> dict[str, object]:
        data = self.config_command.data
        if not isinstance(data, ConfigureContextPlugin):
            raise AssertionError(
                "_ContextWrite.config_values: command identity changed"
            )
        return data.configuration.config.values

    async def resolved_secrets(self) -> dict[str, str]:
        configuration = await self.runtime.configuration_for(
            self.runtime.states[ContextId("leaf")]
        )
        return await with_secrets(
            partial(
                resolve_context_secrets,
                backend=self.backend,
                configuration=configuration,
                names=opaque_secret_names(self.config_values),
            )
        )


async def _write_context_scope_configuration(tmp_path: Path) -> _ContextWrite:
    service, runtime, backend, _materializer = _harness(tmp_path, agent=True)
    caller = ContextCaller(
        context_id=ContextId("leaf"),
        run_id=None,
        operation_id=OperationId("configure"),
    )
    await service.configure_agent(
        caller,
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0,
            values={"region": "leaf-region"},
        ),
        idempotency_key=IdempotencyKey("context-credential-partition"),
        secret_inputs={"token": _SUBMITTED_PASSWORD},
    )
    return _ContextWrite(runtime=runtime, backend=backend)


async def test_an_admitted_run_can_submit_a_context_scope_credential(
    tmp_path: Path,
) -> None:
    write = await _write_context_scope_configuration(tmp_path)

    assert write.runtime.states[ContextId("leaf")].record.revision == 1


async def test_the_submitted_credential_reaches_the_context_secret_store(
    tmp_path: Path,
) -> None:
    write = await _write_context_scope_configuration(tmp_path)

    assert list((await write.resolved_secrets()).values()) == [_SUBMITTED_PASSWORD]


async def test_the_committed_context_config_names_the_credential_by_reference(
    tmp_path: Path,
) -> None:
    write = await _write_context_scope_configuration(tmp_path)
    data = write.config_command.data
    assert isinstance(data, ConfigureContextPlugin)

    reference = OpaqueSecretRef.model_validate(write.config_values["token"])
    assert data.context_id == ContextId("leaf")
    assert reference.name in opaque_secret_names(write.config_values)
    assert write.config_values["region"] == "leaf-region"


async def test_the_credential_appears_nowhere_in_the_committed_context_message(
    tmp_path: Path,
) -> None:
    write = await _write_context_scope_configuration(tmp_path)

    for command in write.runtime.commands:
        assert _SUBMITTED_PASSWORD not in command.model_dump_json(), (
            "a committed Context Message carries the reference, never the value; "
            f"command={command.name!r}"
        )


async def test_nothing_is_silently_dropped_between_submission_and_commitment(
    tmp_path: Path,
) -> None:
    write = await _write_context_scope_configuration(tmp_path)
    values = write.config_values
    resolved = await write.resolved_secrets()
    reference = OpaqueSecretRef.model_validate(values["token"])

    assert resolved == {reference.name: _SUBMITTED_PASSWORD}


async def test_the_context_secret_change_and_configuration_commit_atomically(
    tmp_path: Path,
) -> None:
    write = await _write_context_scope_configuration(tmp_path)
    data = write.config_command.data
    assert isinstance(data, ConfigureContextPlugin)

    assert len(write.runtime.commands) == 1
    assert len(data.secret_changes) == 1
    reference = OpaqueSecretRef.model_validate(write.config_values["token"])
    assert str(data.secret_changes[0].name) == reference.name
    assert data.secret_changes[0].context_id == ContextId("leaf")


async def _write_instance_profile(
    tmp_path: Path,
) -> tuple[dict[str, object], dict[str, str | None]]:
    registry, registration = _gateway_registry(tmp_path / "mailbox-instance")
    binding = PluginBinding(
        name=_PLATFORM,
        version=_VERSION,
        content_digest=registration.content_digest,
        binding_message_id=MessageId("mailbox-instance-bound"),
    )
    runtime = FakeInstanceActorRef(
        phase=SetupPhase.COMPLETE,
        plugin_bindings=(binding,),
    )
    backend = SecretOperationBackend(
        LocalSecretBackend(tmp_path / "instance-secrets.json"),
    )
    config = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=runtime.read_state,
    )
    settings = SettingsUseCases(backend, config)
    commands = InstancePluginConfigCommands(registry, settings)
    await commands.write(
        runtime,
        str(_PLATFORM),
        _VERSION,
        {
            "profiles": [
                {
                    "enabled": True,
                    "name": _PROFILE,
                    "fields": {
                        "imap_host": _HOST,
                        "password": _SUBMITTED_PASSWORD,
                    },
                    "secret_refs": {},
                }
            ]
        },
        IdempotencyKey("instance-credential-partition"),
    )
    committed = commands.read(runtime, str(_PLATFORM))
    stored = {
        name: await with_secrets(
            partial(settings.resolve_instance_secret, runtime, name)
        )
        for name in opaque_secret_names(committed)
    }
    return committed, stored


def _single_profile(committed: dict[str, object]) -> dict[str, object]:
    profiles = committed["profiles"]
    if not isinstance(profiles, list) or len(profiles) != 1:
        raise AssertionError(
            f"_single_profile: expected one committed profile; committed={committed!r}"
        )
    profile = profiles[0]
    if not isinstance(profile, dict) or not all(
        isinstance(key, str) for key in profile
    ):
        raise AssertionError(f"_single_profile: entry is not an object; {profile!r}")
    return {str(key): value for key, value in profile.items()}


async def test_instance_setup_routes_each_declared_credential_to_the_store(
    tmp_path: Path,
) -> None:
    """The platform's own declaration decides which submitted fields are secrets."""

    committed, stored = await _write_instance_profile(tmp_path)
    profile = _single_profile(committed)
    secret_refs = profile["secret_refs"]
    assert isinstance(secret_refs, dict)

    assert {
        field_name: stored[OpaqueSecretRef.model_validate(value).name]
        for field_name, value in secret_refs.items()
    } == {"password": _SUBMITTED_PASSWORD}


async def test_instance_setup_commits_plain_fields_and_references_only(
    tmp_path: Path,
) -> None:
    committed, _ = await _write_instance_profile(tmp_path)
    profile = _single_profile(committed)

    assert profile["fields"] == {"imap_host": _HOST}
    assert profile["enabled"] is True
    assert profile["name"] == _PROFILE


async def test_instance_setup_keeps_the_credential_out_of_config_values(
    tmp_path: Path,
) -> None:
    committed, _ = await _write_instance_profile(tmp_path)
    profile = _single_profile(committed)
    fields = profile["fields"]
    assert isinstance(fields, dict)

    assert _SUBMITTED_PASSWORD not in fields.values()
    assert _SUBMITTED_PASSWORD not in str(profile["secret_refs"])
