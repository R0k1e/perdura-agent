"""Provider identities follow public principals and endpoints across rotation."""

import pytest
from perdura.abi.plugin.im_profile import IMPluginProfileConfig
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.plugins.builtin.feishu.provider import build_provider_declaration as feishu
from perdura.plugins.builtin.telegram.provider import (
    build_provider_declaration as telegram,
)
from perdura.plugins.builtin.weixin.provider import build_provider_declaration as weixin


def test_telegram_rotation_preserves_the_public_bot_but_replacement_does_not() -> None:
    resolver = telegram().permission_identity
    assert resolver is not None
    profile = IMPluginProfileConfig(
        name="main", secret_refs={"token": OpaqueSecretRef(name="bot-binding")}
    )
    first = resolver(profile, {"bot-binding": "123:first-credential"})
    rotated = resolver(profile, {"bot-binding": "123:rotated-credential"})
    replacement = resolver(profile, {"bot-binding": "456:other-credential"})
    assert first == rotated
    assert first != replacement
    assert first.principal == "123"
    assert "credential" not in first.model_dump_json()


def test_feishu_application_identity_excludes_its_rotating_secret() -> None:
    resolver = feishu().permission_identity
    assert resolver is not None
    profile = IMPluginProfileConfig(
        name="main", fields={"app_id": "application-one", "app_secret": "first-secret"}
    )
    first = resolver(profile, {})
    rotated = resolver(
        profile.model_copy(
            update={"fields": {**profile.fields, "app_secret": "rotated-secret"}}
        ),
        {},
    )
    replaced = resolver(
        profile.model_copy(
            update={"fields": {**profile.fields, "app_id": "application-two"}}
        ),
        {},
    )
    assert first == rotated
    assert first != replaced
    assert "secret" not in first.model_dump_json()


def test_weixin_service_replacement_changes_authority_but_token_rotation_does_not() -> (
    None
):
    resolver = weixin().permission_identity
    assert resolver is not None
    profile = IMPluginProfileConfig(
        name="main", fields={"account_id": "account-one", "token": "first-secret"}
    )
    first = resolver(profile, {})
    rotated = resolver(
        profile.model_copy(
            update={"fields": {**profile.fields, "token": "rotated-secret"}}
        ),
        {},
    )
    moved = resolver(
        profile.model_copy(
            update={
                "fields": {**profile.fields, "base_url": "https://other.example.test"}
            }
        ),
        {},
    )
    assert first == rotated
    assert first != moved


@pytest.mark.parametrize("credential", ("not-a-token", "abc:secret", ":secret"))
def test_malformed_telegram_credentials_never_become_permission_identity(
    credential,
) -> None:
    resolver = telegram().permission_identity
    assert resolver is not None
    with pytest.raises(ValueError):
        resolver(IMPluginProfileConfig(name="main", fields={"token": credential}), {})
