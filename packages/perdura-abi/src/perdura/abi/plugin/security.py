"""Security contracts owned by the plugin mechanism layer."""

from __future__ import annotations

import ast
import inspect
import re
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import FunctionType, MethodType, ModuleType
from typing import Annotated, Literal, Protocol, get_args, get_origin

from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK, upstream_error_text
from perdura.abi.tool.results import KernelError
from perdura.primitive.identities import ContextId, RunId, SecretBindingId, SecretName
from perdura.primitive.json import JsonValue
from perdura.primitive.secret_identity import canonical_secret_name
from perdura.primitive.text_redaction import redact_exact_json, redact_exact_text
from pydantic import BaseModel, ConfigDict, Field, field_validator

_SECRET_PLACEHOLDER_KEYWORD = ".".join(("perdura", "secret"))

SECRET_PLACEHOLDER_PREFIX = (
    "${" + _SECRET_PLACEHOLDER_KEYWORD + ":"
)  # pragma: allowlist secret

IM_CREDENTIAL_SINK = "im.credential"
"""The sink an IM credential field resolves under (see ``ALLOWED_SECRET_SINKS``)."""

SECRET_PLACEHOLDER_PATTERN = re.compile(r"\$\{perdura\.secret:([^}]+)\}")


def secret_placeholder(name: str) -> str:
    """Render the single reference syntax for a secret name: ${perdura.secret:<name>}."""

    return f"{SECRET_PLACEHOLDER_PREFIX}{name}}}"


def contains_secret_placeholder(value: object) -> bool:
    if isinstance(value, str):
        return SECRET_PLACEHOLDER_PATTERN.search(value) is not None
    if isinstance(value, dict):
        return any(
            contains_secret_placeholder(key) or contains_secret_placeholder(item)
            for key, item in value.items()
        )
    if isinstance(value, list | tuple | set | frozenset):
        return any(contains_secret_placeholder(item) for item in value)
    return False


class ConfigValueKind(StrEnum):
    """Whether a configuration value is a literal or a stored-secret reference.

    One axis, one vocabulary: an MCP server's env entry and an IM profile's
    credential field answer the same question the same way.
    """

    TEXT = "text"
    OPAQUE_SECRET_REF = "_".join(("opaque", "secret", "ref"))


class SecretLocalDecision(StrEnum):
    BIND = "bind"
    DISABLE = "disable"
    INHERIT = "inherit"


class OpaqueSecretRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Literal so this model can be a discriminated-union member: an MCP server's
    # env value is either literal text or this reference, and one discriminator
    # decides which.
    kind: Literal[ConfigValueKind.OPAQUE_SECRET_REF] = ConfigValueKind.OPAQUE_SECRET_REF
    name: str = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def canonical_name(cls, value: str) -> str:
        return str(canonical_secret_name(value))

    def __repr__(self) -> str:
        return f"OpaqueSecretRef(name={self.name!r})"

    def __str__(self) -> str:
        return secret_placeholder(self.name)


def agent_json_of_secret_ref(ref: OpaqueSecretRef) -> str:
    """The Agent-visible JSON of a stored-secret reference.

    Observation excerpts, tool-result gists, and the prompt read this
    spelling. Syscall reconstruction and config storage keep the kind+name
    model and do not call this.
    """

    return secret_placeholder(ref.name)


class _SecretArgument(StrEnum):
    PARAMETER = "secret_parameter"


SecretArg = Annotated[str | OpaqueSecretRef, _SecretArgument.PARAMETER]
SensitiveText = Annotated[str, _SecretArgument.PARAMETER]


def secret_parameter_names(fn: Callable[..., object]) -> tuple[str, ...]:
    """Project secret positions without evaluating unrelated forward types."""
    annotations = inspect.get_annotations(fn, eval_str=False)
    function = fn.__func__ if isinstance(fn, MethodType) else fn
    namespace = function.__globals__ if isinstance(function, FunctionType) else {}

    def declares_secret(annotation: object) -> bool:
        arguments = get_args(annotation)
        if (
            get_origin(annotation) is Annotated
            and _SecretArgument.PARAMETER in arguments[1:]
        ):
            return True
        return any(declares_secret(member) for member in arguments)

    def resolve(node: ast.AST) -> object:
        if isinstance(node, ast.Name):
            return namespace.get(node.id)
        if isinstance(node, ast.Attribute):
            owner = resolve(node.value)
            if isinstance(owner, ModuleType):
                return getattr(owner, node.attr, None)
        return None

    def secret_annotation(annotation: object) -> bool:
        if isinstance(annotation, str):
            return any(
                declares_secret(resolve(node))
                for node in ast.walk(ast.parse(annotation, mode="eval"))
            )
        return declares_secret(annotation)

    return tuple(
        name
        for name, annotation in annotations.items()
        if name != "return" and secret_annotation(annotation)
    )


class SecretNotBoundError(ValueError):
    """A reference names a secret its owner has no committed binding for."""


class SecretInjectionError(KernelError):
    """Secret placeholder appeared in a sink that does not allow injection."""


class SecretBindingMetadata(BaseModel):
    """The actual declaring namespace and durable lifetime of one binding."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    owner: IMProfileOwner
    binding_identity: SecretBindingId

    @field_validator("name")
    @classmethod
    def _canonical_name(cls, value: SecretName) -> SecretName:
        return canonical_secret_name(value)


class SecretBindingMetadataReader(Protocol):
    def binding_metadata(self, name: str) -> SecretBindingMetadata: ...


@dataclass(frozen=True)
class NamedSecretBindings:
    """Metadata-only access to actual durable binding lifetimes."""

    bindings: Mapping[str, SecretBindingMetadata]

    def binding_metadata(self, name: str) -> SecretBindingMetadata:
        name = str(canonical_secret_name(name))
        binding = self.bindings.get(name)
        if binding is None or binding.name != name:
            raise SecretNotBoundError("Secret reference has no exact committed binding")
        return binding


class SecretResolverPort(SecretBindingMetadataReader, Protocol):
    def resolve(self, name: str) -> str: ...

    def resolve_secret_arg(self, secret_arg: SecretArg | dict[str, object]) -> str: ...

    def resolve_persisted_secret_arg(
        self,
        secret_arg: SecretArg | dict[str, object],
    ) -> str: ...

    def resolve_allowed(
        self,
        value: object,
        *,
        sink: str,
        encode: Callable[[str], str] | None = None,
    ) -> SubstitutedArguments: ...


def reject_secret_placeholders(value: object, *, sink: str) -> None:
    if contains_secret_placeholder(value):
        raise SecretInjectionError(
            f"SecretInjectionError: secret placeholder found in {sink}. "
            "This sink does not allow secret injection, so plaintext was not used. "
            "Pass the reference in an argument of a call that accepts one, such as "
            "web.request."
        )


class ContextSecretResolverFactory(Protocol):
    """Build the owner-scoped secret resolver bound to one Task activation.

    A driver is registered once at instance scope, yet a secret reference
    resolves with task > job > instance precedence for the Task that issued
    the call. A driver therefore receives this factory instead of a fixed
    resolver and calls it with the live ``job_id`` / ``task_id`` of the call.
    """

    def __call__(
        self, *, context_id: ContextId, run_id: RunId | None
    ) -> SecretResolverPort: ...


def contains_secret_reference(value: object) -> bool:
    """Whether a value holds a secret reference in either of its two forms."""
    return bool(referenced_secret_names(value))


def referenced_secret_names(value: object) -> tuple[str, ...]:
    """Read reference metadata through the same placeholder and object grammar."""
    names: dict[str, None] = {}

    def visit(current: object) -> None:
        if isinstance(current, str):
            for match in SECRET_PLACEHOLDER_PATTERN.finditer(current):
                names.setdefault(match.group(1), None)
        elif isinstance(current, OpaqueSecretRef):
            names.setdefault(current.name, None)
        elif isinstance(current, dict):
            reference = _reference_name(current)
            if reference is not None:
                names.setdefault(reference, None)
            else:
                for key, item in current.items():
                    visit(key)
                    visit(item)
        elif isinstance(current, list | tuple):
            for item in current:
                visit(item)

    visit(value)
    return tuple(names)


@dataclass(frozen=True)
class SubstitutedArguments:
    """The arguments of one Host-performed call with every reference resolved.

    It holds plaintext, so it lives only in the memory of the call that sends
    it: it is never recorded, returned to a Step, or printed.
    """

    value: JsonValue = field(repr=False)
    credentials: tuple[str, ...] = field(repr=False)


def substitute_secret_references(
    value: JsonValue,
    *,
    resolve: Callable[[str], str],
    encode: Callable[[str], str] | None = None,
    position: str = "arguments",
) -> SubstitutedArguments:
    """Replace every secret reference in the arguments of a Host-performed call.

    A reference is the object ``{"kind": "opaque_secret_ref", "name": ...}``
    or, inside a string, the text ``${perdura.secret:NAME}``. ``resolve``
    answers a name with its value and raises for a name nothing binds.
    ``encode`` is applied to a value placed inside a string, for a position
    with its own escaping such as a URL. A reference in a dictionary key
    raises ``SecretInjectionError`` naming ``position`` and the key's path.
    ``credentials`` is every value that was substituted, each once.
    """

    used: dict[str, None] = {}

    def resolved(name: str) -> str:
        plaintext = resolve(name)
        if plaintext:
            used[plaintext] = None
        return plaintext

    def in_text(text: str) -> str:
        def replace(match: re.Match[str]) -> str:
            plaintext = resolved(match.group(1))
            return plaintext if encode is None else encode(plaintext)

        return SECRET_PLACEHOLDER_PATTERN.sub(replace, text)

    def walk(current: JsonValue, path: str) -> JsonValue:
        if isinstance(current, str):
            return in_text(current)
        if isinstance(current, dict):
            name = _reference_name(current)
            if name is not None:
                return resolved(name)
            walked: dict[str, JsonValue] = {}
            for key, item in current.items():
                if contains_secret_reference(key):
                    raise SecretInjectionError(
                        "SecretInjectionError: a secret reference cannot be a "
                        f"dictionary key; position={path!r}. Put the reference "
                        "in a value."
                    )
                walked[key] = walk(item, f"{path}.{key}")
            return walked
        if isinstance(current, list):
            return [
                walk(item, f"{path}[{index}]") for index, item in enumerate(current)
            ]
        return current

    substituted = walk(value, position)
    return SubstitutedArguments(value=substituted, credentials=tuple(used))


def _reference_name(value: object) -> str | None:
    if not isinstance(value, dict) or set(value) != {"kind", "name"}:
        return None
    name = value.get("name")
    if value.get("kind") == ConfigValueKind.OPAQUE_SECRET_REF and isinstance(name, str):
        return name
    return None


@dataclass(frozen=True)
class SecretMask:
    """Masks what a Host-performed call returns against the values it sent.

    Built by ``secret_mask``. Every method returns its input unchanged when
    no value was substituted.
    """

    forms: tuple[str, ...] = field(repr=False)

    def __bool__(self) -> bool:
        return bool(self.forms)

    @property
    def _replacements(self) -> tuple[tuple[str, str], ...]:
        return tuple((form, CREDENTIAL_MASK) for form in self.forms)

    def text(self, value: str) -> str:
        return redact_exact_text(value, self._replacements)

    def json(self, value: JsonValue) -> JsonValue:
        if not self.forms:
            return value
        return _mask_json(value, self._replacements)

    def data(self, value: bytes) -> bytes:
        masked = value
        for form in self.forms:
            masked = masked.replace(form.encode(), CREDENTIAL_MASK.encode())
        return masked

    @property
    def longest_form_bytes(self) -> int:
        """The byte length of the longest masked form, for a chunked reader."""

        return max((len(form.encode()) for form in self.forms), default=0)


class SecretMaskedError(KernelError):
    """Carry an effect's used-value mask to canonical failure normalization.

    The original exception remains available to the Host classifier, including
    its structured policy refusal. Its public text and repr contain only the
    masked upstream message. This transient carrier is never persisted.
    """

    def __init__(self, error: Exception, mask: SecretMask) -> None:
        self.error = error
        self.mask = mask
        super().__init__(
            upstream_error_text(
                body=None,
                text=str(error),
                error_type=type(error).__name__,
                credentials=mask.forms,
            ).message
        )


def secret_mask(
    credentials: Iterable[str],
    *,
    derived: Iterable[str] = (),
) -> SecretMask:
    """The mask over the values one call substituted.

    It covers each value, its percent-encodings, and every ``derived`` form
    the caller itself encoded a value into (a Basic credential, for one).
    Forms are applied longest first, so a value inside a longer form does not
    leave that form's remainder behind.
    """

    forms: dict[str, None] = {}
    for credential in credentials:
        if not credential:
            continue
        forms[credential] = None
        forms[urllib.parse.quote(credential, safe="")] = None
        forms[urllib.parse.quote_plus(credential)] = None
    for form in derived:
        if form:
            forms[form] = None
    return SecretMask(forms=tuple(sorted(forms, key=len, reverse=True)))


def _mask_json(
    value: JsonValue, replacements: tuple[tuple[str, str], ...]
) -> JsonValue:
    if isinstance(value, dict):
        return {
            redact_exact_text(key, replacements): _mask_json(item, replacements)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask_json(item, replacements) for item in value]
    return redact_exact_json(value, replacements)


__all__ = [
    "CREDENTIAL_MASK",
    "IM_CREDENTIAL_SINK",
    "SECRET_PLACEHOLDER_PATTERN",
    "SECRET_PLACEHOLDER_PREFIX",
    "ConfigValueKind",
    "ContextSecretResolverFactory",
    "NamedSecretBindings",
    "OpaqueSecretRef",
    "SecretArg",
    "SecretBindingMetadata",
    "SecretBindingMetadataReader",
    "SecretInjectionError",
    "SecretLocalDecision",
    "SecretMask",
    "SecretMaskedError",
    "SecretResolverPort",
    "SensitiveText",
    "SubstitutedArguments",
    "agent_json_of_secret_ref",
    "contains_secret_placeholder",
    "contains_secret_reference",
    "referenced_secret_names",
    "reject_secret_placeholders",
    "secret_mask",
    "secret_parameter_names",
    "secret_placeholder",
    "substitute_secret_references",
]
