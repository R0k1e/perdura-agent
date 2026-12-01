from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.kernel.instance.plugin_commands import (
    AdmitInstancePlugin,
    decide_admit_instance_plugin,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)


@given(count=st.integers(min_value=1, max_value=8))
def test_exact_catalog_versions_replay_deterministically(count: int) -> None:
    live = InstancePluginState()
    messages = []
    for raw_version in range(1, count + 1):
        version = PluginVersion(f"{raw_version}.0.0")
        digest = PluginContentDigest(f"{raw_version:064x}")
        resource_digest = ResourceDigest(f"{raw_version:064x}")
        command = AdmitInstancePlugin(
            name=PluginName("memory"),
            version=version,
            content_digest=digest,
            package=ResourceRecord(
                resource_id=ResourceId(f"package-{raw_version}"),
                digest=resource_digest,
                size=ByteCount(raw_version),
                media_type=MediaType("application/zip"),
                locator=canonical_resource_locator(resource_digest),
            ),
            manifest=PluginManifest.model_validate(
                {
                    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                    "name": PluginName("memory"),
                    "version": version,
                    "description": "Memory",
                    "extensions": {
                        "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
                    },
                }
            ),
            resource_message_id=MessageId(f"resource-{raw_version}"),
            message_id=MessageId(f"admitted-{raw_version}"),
            occurred_at=OccurredAt(float(raw_version)),
            admitted_for=None,
        )
        message = decide_admit_instance_plugin(
            command,
            live,
            package_integrity_verified=True,
        )[1]
        messages.append(message)
        live = reduce_instance_plugin_message(live, message)

    replay = InstancePluginState()
    for message in messages:
        replay = reduce_instance_plugin_message(replay, message)

    assert replay == live
