"""Secret placeholder and injection boundary tests (unified ${perdura.secret:name} syntax)."""

from __future__ import annotations

import urllib.parse

import pytest
from perdura.abi.plugin.security import (
    CREDENTIAL_MASK,
    ConfigValueKind,
    OpaqueSecretRef,
    SecretInjectionError,
    agent_json_of_secret_ref,
    contains_secret_placeholder,
    secret_mask,
    secret_placeholder,
    substitute_secret_references,
)
from perdura.app.plugin_host.secret_resolver import SecretResolver


def test_opaque_secret_ref_stringifies_to_non_plaintext_placeholder() -> None:
    ref = OpaqueSecretRef(name="github_token")

    placeholder = str(ref)

    # The unified syntax references the secret by name; the name is not sensitive,
    # only the value is. The placeholder never carries plaintext.
    assert placeholder == "${perdura.secret:github_token}"  # pragma: allowlist secret
    assert agent_json_of_secret_ref(ref) == placeholder
    assert repr(ref) == "OpaqueSecretRef(name='github_token')"
    assert ref.kind is ConfigValueKind.OPAQUE_SECRET_REF


def test_contains_secret_placeholder_recurses_through_payload() -> None:
    payload = {
        "headers": {"Authorization": f"Bearer {secret_placeholder('secret:abc123')}"},
        "body": ["public"],
    }

    assert contains_secret_placeholder(payload)
    assert not contains_secret_placeholder({"headers": {"Accept": "application/json"}})


# The stored value of the one secret these tests bind: sent by the Host, and
# never to be found in anything a call hands back.
STORED_TOKEN = "t0ken/with space&more"  # pragma: allowlist secret


def _resolve(name: str) -> str:
    return {"api_token": STORED_TOKEN}[name]


def test_a_reference_is_substituted_in_every_value_position() -> None:
    reference = OpaqueSecretRef(name="api_token")

    substituted = substitute_secret_references(
        {
            "headers": {"Authorization": f"Bearer {reference}"},
            "json": {"outer": [{"inner": reference.model_dump(mode="json")}]},
            "auth": ["user", str(reference)],
            "count": 3,
        },
        resolve=_resolve,
    )

    assert substituted.value == {
        "headers": {"Authorization": f"Bearer {STORED_TOKEN}"},
        "json": {"outer": [{"inner": STORED_TOKEN}]},
        "auth": ["user", STORED_TOKEN],
        "count": 3,
    }
    assert substituted.credentials == (STORED_TOKEN,)
    assert STORED_TOKEN not in repr(substituted)


def test_a_value_placed_in_text_is_encoded_for_its_position() -> None:
    substituted = substitute_secret_references(
        f"/bot{secret_placeholder('api_token')}/send",
        resolve=_resolve,
        encode=lambda value: urllib.parse.quote(value, safe=""),
    )

    assert substituted.value == "/bott0ken%2Fwith%20space%26more/send"
    assert substituted.credentials == (STORED_TOKEN,)


def test_a_reference_in_a_dictionary_key_is_refused_with_its_position() -> None:
    with pytest.raises(SecretInjectionError) as refusal:
        substitute_secret_references(
            {"headers": {secret_placeholder("api_token"): "value"}},
            resolve=_resolve,
            position="web.request",
        )

    assert "web.request.headers" in str(refusal.value)


def test_a_bare_name_object_is_data_and_not_a_reference() -> None:
    body = {"name": "api_token"}

    substituted = substitute_secret_references(body, resolve=_resolve)

    assert substituted.value == body
    assert substituted.credentials == ()


def test_an_unbound_name_raises_what_the_resolver_raises() -> None:
    with pytest.raises(KeyError):
        substitute_secret_references(secret_placeholder("missing"), resolve=_resolve)


def test_the_mask_covers_the_value_its_encodings_and_derived_forms() -> None:
    basic_credential = "dXNlcjp0MGtlbg=="  # pragma: allowlist secret
    mask = secret_mask((STORED_TOKEN,), derived=(basic_credential,))
    echoed = {
        "raw": f"saw {STORED_TOKEN}",
        "query": "key=" + urllib.parse.quote_plus(STORED_TOKEN),
        "path": "/" + urllib.parse.quote(STORED_TOKEN, safe=""),
        "header": f"Basic {basic_credential}",
        STORED_TOKEN: 1,
    }

    masked = mask.json(echoed)

    assert masked == {
        "raw": f"saw {CREDENTIAL_MASK}",
        "query": f"key={CREDENTIAL_MASK}",
        "path": f"/{CREDENTIAL_MASK}",
        "header": f"Basic {CREDENTIAL_MASK}",
        CREDENTIAL_MASK: 1,
    }
    assert mask.text(f"error: {STORED_TOKEN}") == f"error: {CREDENTIAL_MASK}"
    assert mask.data(b"\x00" + STORED_TOKEN.encode() + b"\x01") == (
        b"\x00" + CREDENTIAL_MASK.encode() + b"\x01"
    )
    assert mask.longest_form_bytes >= len(STORED_TOKEN.encode())
    assert STORED_TOKEN not in repr(mask)


def _allowed_resolver(
    values: dict[str, str] | None = None,
) -> SecretResolver:
    stored = values if values is not None else {"api_token": STORED_TOKEN}
    return SecretResolver(
        resolve_instance_secret=stored.get,
    )


def test_resolve_allowed_fills_an_opaque_secret_ref_instance() -> None:
    resolver = _allowed_resolver()
    ref = OpaqueSecretRef(name="api_token")

    filled = resolver.resolve_allowed(ref, sink="shell.spawn.input")

    assert filled.value == STORED_TOKEN
    assert filled.credentials == (STORED_TOKEN,)


def test_resolve_allowed_fills_a_serialized_ref_and_a_placeholder() -> None:
    resolver = _allowed_resolver()
    serialized = OpaqueSecretRef(name="api_token").model_dump(mode="json")

    from_dict = resolver.resolve_allowed(serialized, sink="mcp.call.arguments")
    from_text = resolver.resolve_allowed(
        f"Bearer {secret_placeholder('api_token')}",
        sink="web.request.headers",
    )

    assert from_dict.value == STORED_TOKEN
    assert from_text.value == f"Bearer {STORED_TOKEN}"


def test_resolve_allowed_walks_nested_dict_list_and_tuple() -> None:
    resolver = _allowed_resolver()
    ref = OpaqueSecretRef(name="api_token")

    filled = resolver.resolve_allowed(
        {"outer": [{"inner": ref}, (ref,)]},
        sink="mcp.call.arguments",
    )

    assert filled.value == {"outer": [{"inner": STORED_TOKEN}, [STORED_TOKEN]]}
    assert filled.credentials == (STORED_TOKEN,)


def test_resolve_allowed_rejects_a_sink_that_is_not_on_the_table() -> None:
    resolver = _allowed_resolver()

    with pytest.raises(SecretInjectionError, match="argv") as refused:
        resolver.resolve_allowed(
            OpaqueSecretRef(name="api_token"),
            sink="argv",
        )

    assert "plaintext was not used" in str(refused.value)


@pytest.mark.parametrize(
    "sink",
    ("im.credential", "mcp.connect.env", "mcp.connect.headers", "shell.spawn.env"),
)
def test_context_credential_is_resolved_at_each_allowed_consumer(sink: str) -> None:
    resolver = _allowed_resolver()
    filled = resolver.resolve_allowed(OpaqueSecretRef(name="api_token"), sink=sink)
    assert filled.value == STORED_TOKEN
    assert filled.credentials == (STORED_TOKEN,)


def test_missing_context_credential_is_not_invented_at_an_allowed_sink() -> None:
    resolver = _allowed_resolver({})
    with pytest.raises(ValueError, match="no committed"):
        resolver.resolve_allowed(
            OpaqueSecretRef(name="api_token"), sink="im.credential"
        )


def test_a_mask_over_no_value_returns_what_it_was_given() -> None:
    mask = secret_mask(())

    assert not mask
    assert mask.text("unchanged") == "unchanged"
    assert mask.json({"a": ["b"]}) == {"a": ["b"]}
    assert mask.data(b"bytes") == b"bytes"
