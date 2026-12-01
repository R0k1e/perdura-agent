from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import BaseModel, ConfigDict, ValidationError


class _CatalogKey(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion


@given(
    major=st.integers(min_value=0, max_value=10_000),
    minor=st.integers(min_value=0, max_value=10_000),
    patch=st.integers(min_value=0, max_value=10_000),
)
def test_plugin_version_accepts_semver_release(
    major: int,
    minor: int,
    patch: int,
) -> None:
    version = f"{major}.{minor}.{patch}"

    identity = _CatalogKey(name="weather", version=version)

    assert identity.version == version


@pytest.mark.parametrize(
    "version",
    ("latest", "v1.0", "1.0", "1!1.0.0", "1.0.0.0+", " 1.0.0 "),
)
def test_plugin_version_rejects_alias_invalid_and_noncanonical_text(
    version: str,
) -> None:
    with pytest.raises(ValidationError, match="PluginVersion requires"):
        _CatalogKey(name="weather", version=version)


@pytest.mark.parametrize(
    "name", ("Weather", "weather_name", "-weather", "weather-", "a--b", "a..b")
)
def test_plugin_name_requires_agent_plugins_identifier(name: str) -> None:
    with pytest.raises(ValidationError, match="PluginName"):
        _CatalogKey(name=name, version="1.0.0")


@pytest.mark.parametrize(
    "name", ("weather", "weather.tools", "weather-tools", "a1.b2-c3")
)
def test_plugin_name_accepts_agent_plugins_identifier(name: str) -> None:
    assert _CatalogKey(name=name, version="1.0.0").name == name
