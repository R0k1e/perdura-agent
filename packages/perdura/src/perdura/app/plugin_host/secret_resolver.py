"""Host implementation of the plugin secret-resolution capability.

References use the single syntax ``${perdura.secret:<name>}`` / ``OpaqueSecretRef(name)``.
Resolution keys on the secret name directly; there is no intermediate token layer.
Plaintext is sourced from the owner-scoped secret store through an injected
name-to-value reader, so this resolver owns no persistence of its own.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretArg,
    SecretBindingMetadata,
    SecretInjectionError,
    SecretNotBoundError,
    SubstitutedArguments,
    contains_secret_reference,
    reject_secret_placeholders,
    substitute_secret_references,
)
from perdura.primitive.json import JsonValue
from perdura.primitive.secret_identity import canonical_secret_name

ALLOWED_SECRET_SINKS = frozenset(
    {
        "web.request.url",
        "web.request.headers",
        "web.request.body",
        "web.download.url",
        "web.download.headers",
        "shell.spawn.env",
        "shell.spawn.input",
        "mcp.connect.env",
        "mcp.connect.headers",
        "mcp.call.arguments",
        "im.credential",
        "im.send.text",
        "browser.fill.value",
    }
)


class SecretResolver:
    def __init__(
        self,
        resolve_instance_secret: Callable[[str], str | None],
        *,
        binding_metadata: Callable[[str], SecretBindingMetadata | None] | None = None,
    ) -> None:
        self._resolve_instance_secret = resolve_instance_secret
        self._binding_metadata = binding_metadata

    def binding_metadata(self, name: str) -> SecretBindingMetadata:
        """Read actual declaring owner and lifetime without reading its value."""
        name = str(canonical_secret_name(name))
        if self._binding_metadata is None:
            raise SecretNotBoundError(
                "Secret resolver exposes no committed binding metadata"
            )
        binding = self._binding_metadata(name)
        if binding is None or binding.name != name:
            raise SecretNotBoundError("Secret reference has no exact committed binding")
        return binding

    def resolve(self, name: str) -> str:
        name = str(canonical_secret_name(name))
        value = self._resolve_instance_secret(name)
        if value is None:
            raise SecretNotBoundError(
                "SecretResolver.resolve: secret has no committed owner binding "
                "in the owner-scoped secret store; "
                f"name={name!r}"
            )
        return value

    def resolve_secret_arg(self, secret_arg: SecretArg | dict[str, object]) -> str:
        if isinstance(secret_arg, str):
            return secret_arg
        ref = (
            secret_arg
            if isinstance(secret_arg, OpaqueSecretRef)
            else OpaqueSecretRef.model_validate(secret_arg)
        )
        return self.resolve(ref.name)

    def resolve_persisted_secret_arg(
        self, secret_arg: SecretArg | dict[str, object]
    ) -> str:
        return self.resolve_secret_arg(secret_arg)

    def resolve_allowed(
        self,
        value: object,
        *,
        sink: str,
        encode: Callable[[str], str] | None = None,
    ) -> SubstitutedArguments:
        packed = _as_substitution_json(value)
        if sink not in ALLOWED_SECRET_SINKS:
            if contains_secret_reference(value) or contains_secret_reference(packed):
                reject_secret_placeholders(packed, sink=sink)
                raise SecretInjectionError(
                    f"SecretInjectionError: secret placeholder found in {sink}. "
                    "This sink does not allow secret injection, so plaintext was "
                    "not used. Pass the reference in an argument of a call that "
                    "accepts one, such as web.request."
                )
            return SubstitutedArguments(value=packed, credentials=())
        return substitute_secret_references(
            packed,
            resolve=self.resolve,
            encode=encode,
            position=sink,
        )


def secret_resolver_from_mapping(
    values: Mapping[str, str],
    *,
    bindings: Mapping[str, SecretBindingMetadata] | None = None,
) -> SecretResolver:
    return SecretResolver(
        resolve_instance_secret=values.get,
        binding_metadata=None if bindings is None else bindings.get,
    )


def _as_substitution_json(value: object) -> JsonValue:
    if isinstance(value, OpaqueSecretRef):
        dumped = value.model_dump(mode="json")
        if not isinstance(dumped, dict):
            raise TypeError(
                "resolve_allowed: OpaqueSecretRef must dump to an object; "
                f"got {type(dumped).__qualname__!r}"
            )
        return dumped
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, dict):
        return {str(key): _as_substitution_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_as_substitution_json(item) for item in value]
    raise TypeError(
        "resolve_allowed: value is not JSON or an OpaqueSecretRef; "
        f"type={type(value).__qualname__!r}"
    )


__all__ = [
    "ALLOWED_SECRET_SINKS",
    "SecretResolver",
    "secret_resolver_from_mapping",
]
