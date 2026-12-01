"""Configuration inheritance accepts complete recursive Context provenance."""

from perdura.abi.context import ContextRevision
from perdura.kernel.plugin_configuration import (
    PluginConfigurationLayer,
    ValidatedPluginConfig,
    resolve_plugin_configuration,
)
from perdura.primitive.identities import ContextId, PluginContentDigest


def test_recursive_configuration_preserves_each_value_origin():
    origins = tuple(
        ContextRevision(context_id=ContextId(str(i)), revision=i) for i in range(4)
    )
    digest = PluginContentDigest("a" * 64)
    layers = tuple(
        PluginConfigurationLayer(
            origin=origin,
            config=ValidatedPluginConfig(
                content_digest=digest, values={str(i): i, "last": i}
            ),
        )
        for i, origin in enumerate(origins)
    )
    resolved = resolve_plugin_configuration(layers, inheritance_units=())
    assert resolved.config.values == {"0": 0, "1": 1, "2": 2, "3": 3, "last": 3}
    assert {source.field_name: source.origin for source in resolved.value_sources} == {
        "0": origins[0],
        "1": origins[1],
        "2": origins[2],
        "3": origins[3],
        "last": origins[3],
    }
