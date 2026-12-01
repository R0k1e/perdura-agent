from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.app.config.configuration_authority import (
    ConfigurationAuthority,
    ConfigurationPath,
    classify_configuration_path,
    classify_experiment_config,
    enumerate_model_leaf_paths,
)
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
    FinalRuntimeBootstrapConfig,
)
from perdura.app.config.provider_app_registry import ProviderAppConfigRegistry


def _classifications():
    registry = ProviderAppConfigRegistry()
    registry.close()
    return classify_experiment_config(registry.definitions)


def test_current_experiment_config_leaf_inventory_is_closed_and_unique() -> None:
    classifications = _classifications()
    by_path = {item.path.rendered: item.authority for item in classifications}

    assert len(by_path) == len(classifications)
    assert by_path["default_model_id"] is ConfigurationAuthority.MESSAGE_OWNED
    assert by_path["models.*.api_key.kind"] is ConfigurationAuthority.MESSAGE_OWNED
    assert by_path["models.*.api_key.env_name"] is ConfigurationAuthority.MESSAGE_OWNED
    # Read from the merged bootstrap config like every other runtime key.
    assert (
        by_path["runtime.security.secret_backend"]
        is ConfigurationAuthority.STATIC_BOOTSTRAP
    )
    assert (
        by_path["runtime.security.max_var_value_len"]
        is ConfigurationAuthority.STATIC_BOOTSTRAP
    )


@given(index=st.integers(min_value=0, max_value=10_000))
def test_each_enumerated_core_path_resolves_to_its_single_catalog_authority(
    index: int,
) -> None:
    classifications = tuple(
        item
        for item in _classifications()
        if not item.path.rendered.startswith("provider_app_config.")
    )
    selected = classifications[index % len(classifications)]

    assert classify_configuration_path(selected.path) is selected.authority


def test_unknown_path_has_no_implicit_static_fallback() -> None:
    unknown = ConfigurationPath(parts=("unknown", "field"))

    try:
        classify_configuration_path(unknown)
    except ValueError as error:
        assert "unknown.field" in str(error)
    else:
        raise AssertionError("unknown configuration path unexpectedly classified")


def test_final_runtime_fields_equal_the_classified_bootstrap_runtime_fields() -> None:
    allowed_authorities = {ConfigurationAuthority.STATIC_BOOTSTRAP}
    expected_paths = {
        item.path.rendered
        for item in _classifications()
        if item.path.parts[0] == "runtime" and item.authority in allowed_authorities
    }
    final_paths: set[str] = set()
    for path in enumerate_model_leaf_paths(FinalRuntimeBootstrapConfig):
        rendered = f"runtime.{path.rendered}"
        if rendered == "runtime.syscall_limits.*.operation":
            continue
        final_paths.add(
            rendered.replace(
                "runtime.syscall_limits.*.limit.", "runtime.syscall_limits.*."
            )
        )

    assert final_paths == expected_paths


def test_bootstrap_leaf_paths_are_classified_as_static() -> None:
    for path in enumerate_model_leaf_paths(FinalBootstrapConfig):
        if path.parts[0] in {"runtime", "provider_app_config"}:
            continue
        assert (
            classify_configuration_path(path) is ConfigurationAuthority.STATIC_BOOTSTRAP
        )
