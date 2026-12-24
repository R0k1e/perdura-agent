"""One closed registry for Command definitions and validated execution stages."""

from __future__ import annotations

import hashlib
import json
import re
from math import isfinite
from typing import TYPE_CHECKING, NewType

import rfc8785
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model,
    revalidate_closed_frozen_model,
)
from perdura.primitive.identities import CommandName
from pydantic import BaseModel

if TYPE_CHECKING:
    from perdura.kernel.messaging.command import Command, CommandDefinition

CommandFingerprint = NewType("CommandFingerprint", str)

type _CanonicalScalar = None | bool | int | float | str
type _CanonicalValue = (
    _CanonicalScalar | tuple[_CanonicalValue, ...] | dict[str, _CanonicalValue]
)

_SAFE_JSON_INTEGER_MIN = -(2**53) + 1
_SAFE_JSON_INTEGER_MAX = 2**53 - 1

# The C encoder writes RFC 8785 strings, separators and literals exactly, and
# sorts keys by code point. Only numbers and one key order differ; see
# `_canonical_json_bytes`.
_JSON_ENCODER = json.JSONEncoder(
    ensure_ascii=False,
    allow_nan=False,
    sort_keys=True,
    separators=(",", ":"),
)
# Python writes a finite float as `repr` does. RFC 8785 writes the same digits
# unless `repr` used an exponent or wrote an integral value with ".0"; it also
# textifies an integer outside the safe range. Digits read as 0 and "E" as "e",
# so each of those three shapes is a fixed byte string outside strings.
_NUMBER_SHAPES = bytes.maketrans(b"0123456789E", b"0000000000e")
_EXPONENT = b"0e"
_INTEGRAL_FRACTIONS = (b".0,", b".0]", b".0}")
_SIXTEEN_DIGIT_STARTS = tuple(start + b"0" * 16 for start in (b",", b":", b"[", b"-"))
# UTF-8 lead bytes of a character above U+FFFF, and of U+E000..U+FFFF: the
# only two ranges whose code point order and UTF-16 code unit order disagree.
_ABOVE_BMP_LEADS = tuple(bytes((lead,)) for lead in range(0xF0, 0xF5))
_UPPER_BMP_LEADS = (b"\xee", b"\xef")
# One number token outside strings: the encoder writes nothing else that
# starts with a minus sign or a digit there.
_NUMBER_TOKEN = re.compile(rb"[-0-9][-+.0-9eE]*")
# The encoder writes no raw control byte, so these stand in for the two
# escapes that hide a quote, and for each string, while numbers are rewritten.
_ESCAPED_BACKSLASH = b"\x01"
_ESCAPED_QUOTE = b"\x02"
_STRING = b"\x03"


class CommandRegistryError(ValueError):
    """The Command definition set or one decision violates its contract."""


class CommandRegistryClosedError(CommandRegistryError):
    """A caller attempted to mutate an immutable Command registry."""


class CommandRegistryNotClosedError(CommandRegistryError):
    """A caller attempted to use an unvalidated Command registry."""


class CommandDefinitionNotFoundError(LookupError):
    """No exact Command definition exists for the requested name."""


class CommandDefinitionRegistry:
    """Mutable bootstrap builder that closes to one exact Command registry."""

    def __init__(self) -> None:
        self._pending: list[CommandDefinition] = []
        self._definitions: dict[CommandName, CommandDefinition] = {}
        self._closed = False

    @property
    def is_closed(self) -> bool:
        return self._closed

    def register(self, definition: CommandDefinition) -> None:
        if self._closed:
            raise CommandRegistryClosedError(
                "CommandDefinitionRegistry.register: registry is closed; "
                f"name={definition.name!r}"
            )
        self._pending.append(definition)

    def close(self) -> None:
        if self._closed:
            return
        definitions: dict[CommandName, CommandDefinition] = {}
        for definition in self._pending:
            if definition.name in definitions:
                raise CommandRegistryError(
                    "CommandDefinitionRegistry.close: duplicate Command name; "
                    f"name={definition.name!r}"
                )
            self._validate_fingerprint_coverage(definition)
            definitions[definition.name] = definition
        self._definitions = definitions
        self._pending = []
        self._closed = True

    def _validate_fingerprint_coverage(
        self,
        definition: CommandDefinition,
    ) -> None:
        covered_fields = definition.fingerprint_projector.covered_input_fields
        duplicate_fields = tuple(
            field for field in covered_fields if covered_fields.count(field) != 1
        )
        expected_fields = frozenset(definition.input_model.model_fields)
        actual_fields = frozenset(covered_fields)
        missing_fields = tuple(sorted(expected_fields - actual_fields))
        unknown_fields = tuple(sorted(actual_fields - expected_fields))
        if duplicate_fields or missing_fields or unknown_fields:
            raise CommandRegistryError(
                "CommandDefinitionRegistry.close: fingerprint coverage must name "
                "every input field exactly once; "
                f"name={definition.name!r} duplicate={duplicate_fields!r} "
                f"missing={missing_fields!r} unknown={unknown_fields!r}"
            )

    def _require_closed(self) -> None:
        if not self._closed:
            raise CommandRegistryNotClosedError(
                "CommandDefinitionRegistry: registry must close before use; "
                f"pending_count={len(self._pending)}"
            )

    def resolve(self, name: CommandName) -> CommandDefinition:
        self._require_closed()
        definition = self._definitions.get(name)
        if definition is None:
            raise CommandDefinitionNotFoundError(
                "CommandDefinitionRegistry.resolve: exact definition not found; "
                f"name={name!r}"
            )
        return definition

    def _validated_input(
        self,
        command: Command,
        definition: CommandDefinition,
    ) -> BaseModel:
        return revalidate_closed_frozen_model(
            command.data,
            model_type=definition.input_model,
            location=f"CommandDefinitionRegistry[{command.name}].input",
        )

    def _validated_command_parts(
        self,
        command: Command,
    ) -> tuple[Command, CommandDefinition, BaseModel]:
        definition = self.resolve(command.name)
        validated_input = self._validated_input(command, definition)
        validated_command = type(command).model_validate(
            {
                "command_id": command.command_id,
                "name": command.name,
                "data": validated_input,
            }
        )
        return validated_command, definition, validated_input

    def _fingerprint_from_validated(
        self,
        command: Command,
        definition: CommandDefinition,
        validated_input: BaseModel,
    ) -> CommandFingerprint:
        safe_projection = definition.fingerprint_projector.project_input(
            validated_input
        )
        return hash_command_fingerprint(
            name=command.name, projected_data=safe_projection
        )

    def _authorize_validated(
        self,
        command: Command,
        definition: CommandDefinition,
        validated_input: BaseModel,
        state: BaseModel,
    ) -> bool:
        require_closed_frozen_model(
            state,
            location=f"CommandDefinitionRegistry[{command.name}].state",
        )
        return definition.authorizer(validated_input, state)

    def _decide_validated(
        self,
        command: Command,
        definition: CommandDefinition,
        validated_input: BaseModel,
        state: BaseModel,
        *,
        resolved: BaseModel | None = None,
    ) -> tuple[Message, ...]:
        require_closed_frozen_model(
            state,
            location=f"CommandDefinitionRegistry[{command.name}].state",
        )
        # Only a definition that declares a resolver ever receives a third
        # positional argument: every other decision callable in this
        # codebase still has the original two-parameter shape, and calling
        # one with an extra argument would be a TypeError, not a silent
        # no-op.
        messages = (
            definition.decision(validated_input, state, resolved)
            if definition.resolver is not None
            else definition.decision(validated_input, state)
        )
        if not messages:
            raise CommandRegistryError(
                "CommandDefinitionRegistry.decide: expected a non-empty Message batch; "
                f"command_name={command.name!r} command_id={command.command_id!r}"
            )
        declared = frozenset(definition.emitted_message_names)
        dynamic_policy = definition.dynamic_emitted_message_policy
        for message in messages:
            if dynamic_policy is not None:
                if dynamic_policy(validated_input, state, message):
                    continue
                raise CommandRegistryError(
                    "CommandDefinitionRegistry.decide: dynamic Message policy "
                    f"rejected emission; command_name={command.name!r} "
                    f"command_id={command.command_id!r} "
                    f"message_name={message.meta.name!r}"
                )
            if message.meta.name not in declared:
                raise CommandRegistryError(
                    "CommandDefinitionRegistry.decide: undeclared Message emission; "
                    f"command_name={command.name!r} command_id={command.command_id!r} "
                    f"message_name={message.meta.name!r} "
                    f"declared={definition.emitted_message_names!r}"
                )
        return messages

    def validate(self, command: Command) -> Command:
        """Reconstruct one exact Command envelope and its declared input model."""

        validated_command, _definition, _validated_input = (
            self._validated_command_parts(command)
        )
        return validated_command

    def fingerprint(self, command: Command) -> CommandFingerprint:
        validated_command, definition, validated_input = self._validated_command_parts(
            command
        )
        return self._fingerprint_from_validated(
            validated_command, definition, validated_input
        )

    def authorize(self, command: Command, state: BaseModel) -> bool:
        validated_command, definition, validated_input = self._validated_command_parts(
            command
        )
        return self._authorize_validated(
            validated_command, definition, validated_input, state
        )

    def decide(
        self,
        command: Command,
        state: BaseModel,
        *,
        resolved: BaseModel | None = None,
    ) -> tuple[Message, ...]:
        validated_command, definition, validated_input = self._validated_command_parts(
            command
        )
        return self._decide_validated(
            validated_command, definition, validated_input, state, resolved=resolved
        )


def hash_command_fingerprint(
    *, name: CommandName, projected_data: BaseModel
) -> CommandFingerprint:
    """The fingerprint of a Command with this name and projected input."""

    canonical_bytes = _canonical_json_bytes(
        {"name": name, "data": projected_data.model_dump(mode="json")}
    )
    return CommandFingerprint(hashlib.sha256(canonical_bytes).hexdigest())


def _canonical_json_bytes(value: object) -> bytes:
    """RFC 8785 bytes of one JSON-mode dump, in one native serialisation.

    The result is byte-identical to `_reference_canonical_json_bytes`, which
    every stored fingerprint was written with. A dump the encoder refuses (a
    non-finite float), one that is not valid UTF-8 (a lone surrogate), and one
    whose keys could sort differently by UTF-16 code units take the reference
    path, which decides them exactly as it always has.
    """

    try:
        encoded = _JSON_ENCODER.encode(value).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return _reference_canonical_json_bytes(value)
    if not encoded.isascii() and _keys_may_sort_by_utf16(encoded):
        return _reference_canonical_json_bytes(value)
    # With both escapes that contain a quote stood in for, every quote left
    # delimits a string, so the even pieces between quotes are exactly the
    # text outside strings.
    pieces = (
        encoded.replace(b"\\\\", _ESCAPED_BACKSLASH)
        .replace(b'\\"', _ESCAPED_QUOTE)
        .split(b'"')
    )
    outside_strings = _STRING.join(pieces[::2])
    shapes = outside_strings.translate(_NUMBER_SHAPES)
    if (
        _EXPONENT in shapes
        or shapes.endswith(b".0")
        or any(start in shapes for start in _SIXTEEN_DIGIT_STARTS)
    ):
        rewritten = _NUMBER_TOKEN.sub(_canonical_number_token, outside_strings)
    elif any(fraction in shapes for fraction in _INTEGRAL_FRACTIONS):
        rewritten = _without_integral_fractions(outside_strings)
    else:
        return encoded
    pieces[::2] = rewritten.split(_STRING)
    return (
        b'"'.join(pieces)
        .replace(_ESCAPED_QUOTE, b'\\"')
        .replace(_ESCAPED_BACKSLASH, b"\\\\")
    )


def _keys_may_sort_by_utf16(encoded: bytes) -> bool:
    return any(lead in encoded for lead in _ABOVE_BMP_LEADS) and any(
        lead in encoded for lead in _UPPER_BMP_LEADS
    )


def _without_integral_fractions(outside_strings: bytes) -> bytes:
    """Write each integral float below 1e16 as RFC 8785 does: without ".0".

    A fixed-notation `repr` ends in ".0" only when the value is integral, and
    RFC 8785 writes it as its integer digits, and negative zero as 0.
    """

    rewritten = outside_strings
    for end in (b",", b"]", b"}"):
        rewritten = rewritten.replace(b"-0.0" + end, b"0" + end).replace(
            b".0" + end, end
        )
    return rewritten


def _canonical_number_token(match: re.Match[bytes]) -> bytes:
    token = match.group(0)
    if b"e" in token or b"E" in token or token.endswith(b".0"):
        return rfc8785.dumps(float(token))
    if b"." in token or len(token) < 16:
        return token
    if _SAFE_JSON_INTEGER_MIN <= int(token) <= _SAFE_JSON_INTEGER_MAX:
        return token
    return b'"' + token + b'"'


def _reference_canonical_json_bytes(value: object) -> bytes:
    return rfc8785.dumps(_canonical_value(value))


def _canonical_value(value: object) -> _CanonicalValue:
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        # RFC 8785 canonical JSON carries numbers through IEEE-754 binary64.
        # Python JSON permits larger integers, but feeding one directly to the
        # canonicalizer raises and turns an otherwise valid Task result into a
        # failed RecordStepExit.  Text is the lossless fallback at this
        # identity-only boundary; the public result projection itself retains
        # the original JSON integer.
        if _SAFE_JSON_INTEGER_MIN <= value <= _SAFE_JSON_INTEGER_MAX:
            return value
        return str(value)
    if isinstance(value, float):
        # RFC 8785 rejects NaN and infinities; preserve the fact as text rather
        # than allowing command identity generation to fail.
        if isfinite(value):
            return value
        return str(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, list | tuple):
        return tuple(_canonical_value(item) for item in value)
    if isinstance(value, dict):
        result: dict[str, _CanonicalValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CommandRegistryError(
                    "CommandDefinitionRegistry.fingerprint: expected string JSON key; "
                    f"key={key!r} key_type={type(key).__qualname__}"
                )
            result[key] = _canonical_value(item)
        return result
    raise CommandRegistryError(
        "CommandDefinitionRegistry.fingerprint: projection is not JSON serializable; "
        f"value_type={type(value).__module__}.{type(value).__qualname__}"
    )
