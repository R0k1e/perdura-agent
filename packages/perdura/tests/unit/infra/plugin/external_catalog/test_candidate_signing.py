from __future__ import annotations

from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalSource,
)
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateAuthority,
    SignedExternalPluginCandidateIdentity,
)
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion


def _identity(**overrides: object) -> SignedExternalPluginCandidateIdentity:
    fields: dict[str, object] = {
        "source": PluginExternalSource.CODEX,
        "kind": PluginExternalCandidateKind.MARKETPLACE_PACKAGE,
        "name": PluginName("sample"),
        "version": PluginVersion("1.0.0"),
        "revision": "a" * 64,
        "content_digest": PluginContentDigest("b" * 64),
    }
    fields.update(overrides)
    return SignedExternalPluginCandidateIdentity(**fields)


def test_issue_then_verify_round_trips_the_exact_identity() -> None:
    authority = SignedExternalPluginCandidateAuthority.create()
    identity = _identity()

    token = authority.issue(identity, now=1_000.0)
    verified = authority.verify(token, now=1_000.0)

    assert verified == identity


def test_an_identity_without_package_facts_round_trips() -> None:
    authority = SignedExternalPluginCandidateAuthority.create()
    identity = _identity(version=None, content_digest=None)

    verified = authority.verify(authority.issue(identity, now=1_000.0), now=1_000.0)

    assert verified == identity


def test_verify_refuses_an_expired_token() -> None:
    authority = SignedExternalPluginCandidateAuthority.create(ttl_seconds=60.0)
    token = authority.issue(_identity(), now=1_000.0)

    verified = authority.verify(token, now=1_000.0 + 60.0 + 0.001)

    assert verified is None


def test_verify_accepts_a_token_still_inside_its_ttl() -> None:
    authority = SignedExternalPluginCandidateAuthority.create(ttl_seconds=60.0)
    token = authority.issue(_identity(), now=1_000.0)

    verified = authority.verify(token, now=1_000.0 + 59.999)

    assert verified is not None


def test_verify_refuses_a_tampered_signature() -> None:
    authority = SignedExternalPluginCandidateAuthority.create()
    token = authority.issue(_identity(), now=1_000.0)
    payload_part, _separator, signature_part = str(token).partition(".")
    tampered = PluginExternalCandidateId(
        f"{payload_part}.{signature_part[::-1] or 'x'}"
    )

    assert authority.verify(tampered, now=1_000.0) is None


def test_verify_refuses_a_token_signed_by_a_different_authority() -> None:
    issuer = SignedExternalPluginCandidateAuthority.create()
    verifier = SignedExternalPluginCandidateAuthority.create()
    token = issuer.issue(_identity(), now=1_000.0)

    assert verifier.verify(token, now=1_000.0) is None


def test_verify_refuses_a_tampered_payload_even_with_a_valid_looking_signature() -> (
    None
):
    authority = SignedExternalPluginCandidateAuthority.create()
    genuine = authority.issue(_identity(version=PluginVersion("1.0.0")), now=1_000.0)
    forged = authority.issue(_identity(version=PluginVersion("9.9.9")), now=1_000.0)
    genuine_payload, _, _ = str(genuine).partition(".")
    _, _, forged_signature = str(forged).partition(".")
    mixed = PluginExternalCandidateId(f"{genuine_payload}.{forged_signature}")

    assert authority.verify(mixed, now=1_000.0) is None


def test_verify_refuses_malformed_tokens_without_raising() -> None:
    authority = SignedExternalPluginCandidateAuthority.create()

    assert authority.verify(PluginExternalCandidateId(""), now=1_000.0) is None
    assert (
        authority.verify(PluginExternalCandidateId("not-a-token"), now=1_000.0) is None
    )
    assert authority.verify(PluginExternalCandidateId("..."), now=1_000.0) is None
    assert authority.verify(PluginExternalCandidateId("a.b.c"), now=1_000.0) is None
    assert authority.verify(PluginExternalCandidateId("!!!.###"), now=1_000.0) is None
