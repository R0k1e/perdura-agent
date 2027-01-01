from __future__ import annotations

import pytest
from perdura.abi.plugin.security import OpaqueSecretRef, SubstitutedArguments
from perdura.plugins.builtin.weixin.permission_identity import (
    normalize_https_base_url,
)
from perdura.plugins.gateway.common.provider_helpers import (
    bool_arg,
    int_arg,
    optional_path_str,
    optional_str,
    require_str,
    resolve_optional_persisted_secret_arg,
    secret_arg,
    setup_field,
)


class _Secrets:
    def resolve_allowed(
        self,
        value: object,
        *,
        sink: str,
        encode: object = None,
    ) -> SubstitutedArguments:
        del sink, encode
        if isinstance(value, OpaqueSecretRef):
            return SubstitutedArguments(value=f"filled:{value.name}", credentials=())
        if isinstance(value, str):
            return SubstitutedArguments(value=value, credentials=())
        raise TypeError(f"unexpected secret argument: {type(value).__qualname__}")


def test_im_provider_argument_contracts(tmp_path) -> None:
    assert require_str({"name": "demo"}, "name", caller="test") == "demo"
    with pytest.raises(ValueError, match="name is required"):
        require_str({}, "name", caller="test")
    assert optional_str({}, "name") == ""
    assert optional_path_str({"path": str(tmp_path)}, "path") == str(tmp_path)
    assert int_arg({}, "count", 3) == 3
    assert int_arg({"count": "4"}, "count", 3) == 4
    with pytest.raises(TypeError, match="must be an integer"):
        int_arg({"count": {}}, "count", 3)

    for raw in (True, "true", "YES", "1", "on"):
        assert bool_arg({"enabled": raw}, "enabled", False)
    for raw in (False, "false", "NO", "0", "off"):
        assert not bool_arg({"enabled": raw}, "enabled", True)
    with pytest.raises(TypeError, match="must be a boolean"):
        bool_arg({"enabled": "sometimes"}, "enabled", False)

    field = setup_field(
        "token",
        "Token",
        "Create a token",
        required=True,
        secret=True,
        advanced=True,
        source_url="https://example.test/token",
        validation_hint="non-empty",
    )
    assert field.required and field.secret and field.advanced
    opaque = OpaqueSecretRef(name="token")
    assert secret_arg({"token": opaque}, "token", caller="test") == opaque
    dumped = opaque.model_dump(mode="json")
    assert secret_arg({"token": dumped}, "token", caller="test") == dumped
    with pytest.raises(ValueError, match="token is required"):
        secret_arg({}, "token", caller="test")
    with pytest.raises(TypeError, match="OpaqueSecretRef"):
        secret_arg({"token": 1}, "token", caller="test")
    resolver = _Secrets()
    assert (
        resolve_optional_persisted_secret_arg({}, "token", secret_resolver=resolver)
        == ""
    )
    assert (
        resolve_optional_persisted_secret_arg(
            {"token": "value"}, "token", secret_resolver=resolver
        )
        == "value"
    )
    assert (
        resolve_optional_persisted_secret_arg(
            {"token": OpaqueSecretRef(name="token")},
            "token",
            secret_resolver=resolver,
        )
        == "filled:token"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("", ""),
        ("example.test/", "https://example.test"),
        (" http://example.test/path/ ", "http://example.test/path"),
        ("https://example.test", "https://example.test"),
    ),
)
def test_weixin_endpoints_are_named_in_one_form(raw: str, expected: str) -> None:
    assert normalize_https_base_url(raw) == expected
