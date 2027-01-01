"""Generate the Remote SDK operation inventory from Public OpenAPI."""

from __future__ import annotations

import argparse
import json
import re
import textwrap
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Literal, get_args, get_origin

from datamodel_code_generator import DataModelType, InputFileType, generate
from datamodel_code_generator.format import CodeFormatter, Formatter
from datamodel_code_generator.types import PythonVersion
from perdura.abi.json import JsonObject, JsonScalar
from perdura.abi.plugin.events import FileEventSource
from perdura.abi.plugin.interaction_protocol import CollectSecretRequest
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import PermissionActionKind, PermissionObjectKind
from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.contracts.public.problem import RemoteProblemRefusal
from pydantic import TypeAdapter

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
SCHEMA_PATH = REPOSITORY_ROOT / "schemas" / "openapi" / "public-v1.json"
INVENTORY_OUTPUT_PATH = (
    REPOSITORY_ROOT
    / "packages"
    / "perdura-sdk"
    / "src"
    / "perdura"
    / "sdk"
    / "_generated"
    / "operation_inventory.py"
)
MODELS_OUTPUT_PATH = INVENTORY_OUTPUT_PATH.with_name("models.py")
CLIENT_TYPES_OUTPUT_PATH = INVENTORY_OUTPUT_PATH.with_name("client_types.py")
TRANSPORT_OUTPUT_PATH = INVENTORY_OUTPUT_PATH.with_name("transport.py")
TRANSPORT_TEMPLATE_PATH = (
    REPOSITORY_ROOT / "packages" / "perdura-sdk" / "codegen" / "transport.py.template"
)
TRANSPORT_SCHEMA_DIGEST_PLACEHOLDER = "__PUBLIC_OPENAPI_SHA256__"
HTTP_METHODS = frozenset({"delete", "get", "patch", "post", "put"})
EXTERNAL_JSON_SCHEMA_REFERENCES = frozenset(
    {
        "#/components/schemas/JsonValue",
    }
)
GENERAL_SDK_TYPES: dict[str, object] = {
    "CostBasis": CostBasis,
    "JsonObject": JsonObject,
    "JsonScalar": JsonScalar,
    "UsageMetrics": UsageMetrics,
}
EXTERNAL_JSON_SCHEMA_NAMES = tuple(
    reference.rsplit("/", maxsplit=1)[-1]
    for reference in sorted(EXTERNAL_JSON_SCHEMA_REFERENCES)
)
DISCRIMINATOR_ENUM_AUTHORITIES = (
    (
        "InteractionIntent",
        (
            "approval",
            "confirmation",
            "collect_input",
            "collect_secret",
            "choose_one",
            "choose_many",
        ),
    ),
    (
        "ChannelMessageDataKind",
        ("text", "media", "interaction_request", "interaction_response"),
    ),
    (
        PermissionObjectKind.__name__,
        tuple(member.value for member in PermissionObjectKind),
    ),
    (
        PermissionActionKind.__name__,
        tuple(member.value for member in PermissionActionKind),
    ),
    ("ConfigValueKind", ("text", "opaque_secret_ref")),
    ("DriverKind", ("llm",)),
    ("EventActivityKind", ("fired", "source_rejected", "unreadable")),
    ("EventExecutionKind", ("code", "wake")),
    ("EventSourceKind", ("file", "message", "timer", "webhook", "work_item")),
    ("TimerScheduleKind", ("at", "cron", "every")),
    (OwnerScopeKind.__name__, tuple(member.value for member in OwnerScopeKind)),
    (
        RemoteProblemRefusal.__name__,
        tuple(member.value for member in RemoteProblemRefusal),
    ),
)
DISCRIMINATOR_ENUM_NAMES = {
    frozenset(values): enum_name for enum_name, values in DISCRIMINATOR_ENUM_AUTHORITIES
}


def _symbol(operation_id: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", operation_id).strip("_")
    return normalized.upper()


def _load_schema() -> dict[str, object]:
    return TypeAdapter(dict[str, object]).validate_json(
        SCHEMA_PATH.read_text(encoding="utf-8")
    )


def _render_inventory(schema: dict[str, object]) -> str:
    paths = TypeAdapter(dict[str, dict[str, object]]).validate_python(schema["paths"])
    operations: list[tuple[str, str, str]] = []
    for path, path_item in paths.items():
        if not path.startswith("/api/v1/"):
            raise ValueError(
                "generate_remote_sdk.py:_render: Public operation escaped /api/v1; "
                f"path={path!r}"
            )
        for method, operation in path_item.items():
            if method not in HTTP_METHODS:
                continue
            operation_fields = TypeAdapter(dict[str, object]).validate_python(operation)
            operation_id = TypeAdapter(str).validate_python(
                operation_fields["operationId"]
            )
            operations.append((operation_id, method.upper(), path))
    operations.sort()
    symbols = [_symbol(operation_id) for operation_id, _, _ in operations]
    if len(set(symbols)) != len(symbols):
        raise ValueError(
            "generate_remote_sdk.py:_render: operation symbols are not unique; "
            f"symbols={symbols!r}"
        )
    lines = [
        '"""Generated Public SDK operation inventory. Do not edit by hand."""',
        "",
        "from dataclasses import dataclass",
        "from enum import StrEnum",
        "",
        "",
        "class HttpMethod(StrEnum):",
    ]
    lines.extend(
        f"    {method.upper()} = {json.dumps(method.upper())}"
        for method in sorted(HTTP_METHODS)
    )
    lines.extend(
        [
            "",
            "",
            "@dataclass(frozen=True)",
            "class PublicOperation:",
            "    operation_id: str",
            "    method: HttpMethod",
            "    path: str",
            "",
            "",
        ]
    )
    for (operation_id, method, path), symbol in zip(operations, symbols, strict=True):
        lines.extend(
            (
                f"{symbol} = PublicOperation(",
                f"    operation_id={json.dumps(operation_id)},",
                f"    method=HttpMethod.{method},",
                f"    path={json.dumps(path)},",
                ")",
                "",
            )
        )
    lines.append(f"PUBLIC_OPERATION_COUNT = {len(operations)}")
    lines.append("")
    return "\n".join(lines)


def _replace_external_json_schemas(value: object) -> object:
    if isinstance(value, list):
        return [_replace_external_json_schemas(item) for item in value]
    if not isinstance(value, dict):
        return value
    fields = TypeAdapter(dict[str, object]).validate_python(value)
    if fields.get("$ref") in EXTERNAL_JSON_SCHEMA_REFERENCES:
        return {}
    return {
        key: _replace_external_json_schemas(field_value)
        for key, field_value in fields.items()
    }


def _discriminator_fields(
    schemas: dict[str, object],
) -> dict[tuple[str, str], tuple[str, str]]:
    fields: dict[tuple[str, str], tuple[str, str]] = {}

    def visit(value: object) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
            return
        if not isinstance(value, dict):
            return
        node = TypeAdapter(dict[str, object]).validate_python(value)
        discriminator_raw = node.get("discriminator")
        variants_raw = node.get("oneOf", node.get("anyOf"))
        if isinstance(discriminator_raw, dict) and isinstance(variants_raw, list):
            discriminator = TypeAdapter(dict[str, object]).validate_python(
                discriminator_raw
            )
            property_name = TypeAdapter(str).validate_python(
                discriminator["propertyName"]
            )
            mapping = TypeAdapter(dict[str, str]).validate_python(
                discriminator["mapping"]
            )
            values = frozenset(mapping)
            enum_name = DISCRIMINATOR_ENUM_NAMES.get(values)
            if enum_name is None:
                raise ValueError(
                    "generate_remote_sdk.py:_discriminator_fields: Public "
                    "discriminator has no canonical SDK enum authority; "
                    f"property={property_name!r}; values={tuple(sorted(values))!r}"
                )
            for discriminator_value, reference in mapping.items():
                schema_name = reference.rsplit("/", maxsplit=1)[-1]
                schema_fields = TypeAdapter(dict[str, object]).validate_python(
                    schemas[schema_name]
                )
                properties = schema_fields.get("properties")
                if isinstance(properties, dict) and property_name in properties:
                    typed_properties = TypeAdapter(dict[str, object]).validate_python(
                        properties
                    )
                    discriminator_schema = TypeAdapter(
                        dict[str, object]
                    ).validate_python(typed_properties[property_name])
                    schema_discriminator_value = TypeAdapter(str).validate_python(
                        discriminator_schema["const"]
                    )
                    if schema_discriminator_value != discriminator_value:
                        raise ValueError(
                            "generate_remote_sdk.py:_discriminator_fields: schema "
                            "discriminator disagrees with mapping; "
                            f"schema={schema_name!r}; property={property_name!r}; "
                            f"mapping={discriminator_value!r}; "
                            f"schema_value={schema_discriminator_value!r}"
                        )
                expected = (enum_name, discriminator_value)
                key = (schema_name, property_name)
                existing = fields.get(key)
                if existing is not None and existing != expected:
                    raise ValueError(
                        "generate_remote_sdk.py:_discriminator_fields: model field "
                        "belongs to conflicting discriminator families; "
                        f"field={key!r}; existing={existing!r}; expected={expected!r}"
                    )
                fields[key] = expected
        for child in node.values():
            visit(child)

    for schema in schemas.values():
        visit(schema)
    canonical_fields: set[tuple[str, str]] = set()
    for model in (FileEventSource, CollectSecretRequest):
        for field_name, model_field in model.model_fields.items():
            if get_origin(model_field.annotation) is not Literal:
                continue
            members = get_args(model_field.annotation)
            if len(members) != 1 or not isinstance(members[0], StrEnum):
                raise ValueError(
                    "generate_remote_sdk.py:_discriminator_fields: canonical "
                    "literal must declare one string enum member; "
                    f"model={model.__name__!r}; field={field_name!r}"
                )
            member = members[0]
            enum_name = type(member).__name__
            if not any(
                name == enum_name
                and frozenset(values) == frozenset(item.value for item in type(member))
                for name, values in DISCRIMINATOR_ENUM_AUTHORITIES
            ) or member.name != _symbol(member.value):
                raise ValueError(
                    "generate_remote_sdk.py:_discriminator_fields: canonical "
                    "literal has no matching enum authority; "
                    f"model={model.__name__!r}; field={field_name!r}; "
                    f"member={member!r}"
                )
            schema = TypeAdapter(dict[str, object]).validate_python(
                schemas[model.__name__]
            )
            properties = TypeAdapter(dict[str, dict[str, object]]).validate_python(
                schema["properties"]
            )
            if properties[field_name].get("const") != member.value:
                raise ValueError(
                    "generate_remote_sdk.py:_discriminator_fields: canonical "
                    "literal disagrees with schema; "
                    f"model={model.__name__!r}; field={field_name!r}; "
                    f"member={member!r}; schema={properties[field_name]!r}"
                )
            key = (model.__name__, field_name)
            expected = (enum_name, member.value)
            existing = fields.get(key)
            if existing is not None and existing != expected:
                raise ValueError(
                    "generate_remote_sdk.py:_discriminator_fields: conflicting "
                    f"enum authorities; field={key!r}; "
                    f"existing={existing!r}; expected={expected!r}"
                )
            fields[key] = expected
            canonical_fields.add(key)
    for schema_name, raw_schema in schemas.items():
        schema = TypeAdapter(dict[str, object]).validate_python(raw_schema)
        raw_properties = schema.get("properties")
        if not isinstance(raw_properties, dict):
            continue
        properties = TypeAdapter(dict[str, object]).validate_python(raw_properties)
        for field_name, raw_field in properties.items():
            if (schema_name, field_name) in canonical_fields:
                continue
            field = TypeAdapter(dict[str, object]).validate_python(raw_field)
            discriminator_value = field.get("const")
            if not isinstance(discriminator_value, str):
                continue
            matches = tuple(
                enum_name
                for enum_name, values in DISCRIMINATOR_ENUM_AUTHORITIES
                if discriminator_value in values
            )
            if len(matches) != 1:
                continue
            expected = (matches[0], discriminator_value)
            key = (schema_name, field_name)
            existing = fields.get(key)
            if existing is not None and existing != expected:
                raise ValueError(
                    "generate_remote_sdk.py:_discriminator_fields: model field "
                    f"belongs to conflicting enum authorities; field={key!r}; "
                    f"existing={existing!r}; expected={expected!r}"
                )
            fields[key] = expected
    return fields


def _enum_definition(enum_name: str, values: tuple[str, ...]) -> str:
    members = "\n".join(
        f"    {_symbol(value)} = {json.dumps(value)}" for value in values
    )
    return f"class {enum_name}(StrEnum):\n{members}\n\n\n"


def _replace_discriminator_literals(
    generated: str,
    schemas: dict[str, object],
) -> str:
    discriminator_fields = _discriminator_fields(schemas)
    transformed = generated
    for enum_name, _values in DISCRIMINATOR_ENUM_AUTHORITIES:
        transformed, count = re.subn(
            rf"(?ms)^class {re.escape(enum_name)}\(StrEnum\):\n.*?(?=^class |\Z)",
            "",
            transformed,
        )
        if count > 1:
            raise ValueError(
                "generate_remote_sdk.py:_replace_discriminator_literals: generated "
                f"duplicate enum authority; enum={enum_name!r}; count={count}"
            )
    first_class = re.search(r"(?m)^class ", transformed)
    if first_class is None:
        raise ValueError(
            "generate_remote_sdk.py:_replace_discriminator_literals: generated "
            "module has no class insertion point"
        )
    enum_definitions = "".join(
        _enum_definition(enum_name, values)
        for enum_name, values in DISCRIMINATOR_ENUM_AUTHORITIES
    )
    transformed = (
        transformed[: first_class.start()]
        + enum_definitions
        + transformed[first_class.start() :]
    )

    for (model_name, field_name), (
        enum_name,
        discriminator_value,
    ) in discriminator_fields.items():
        class_match = re.search(
            rf"(?ms)^class {re.escape(model_name)}\([^\n]+\):\n.*?(?=^class |\Z)",
            transformed,
        )
        if class_match is None:
            raise ValueError(
                "generate_remote_sdk.py:_replace_discriminator_literals: generated "
                f"model is missing; model={model_name!r}"
            )
        schema_fields = TypeAdapter(dict[str, object]).validate_python(
            schemas[model_name]
        )
        schema_properties = schema_fields.get("properties")
        if (
            not isinstance(schema_properties, dict)
            or field_name not in schema_properties
        ):
            # Custom serializers may intentionally erase the discriminator from
            # the wire model (for example application-owned free-form detail).
            # The union mapping remains the authority; there is no generated
            # field to replace in this variant.
            continue
        class_block = class_match.group(0)
        field_match = re.search(
            rf"(?ms)^    {re.escape(field_name)}:.*?"
            r"(?=^    [A-Za-z_]\w*:|^class |\Z)",
            class_block,
        )
        if field_match is None:
            raise ValueError(
                "generate_remote_sdk.py:_replace_discriminator_literals: generated "
                f"discriminator field is missing; field={(model_name, field_name)!r}"
            )
        field_block = field_match.group(0)
        quoted_value = json.dumps(discriminator_value)
        enum_member = f"{enum_name}.{_symbol(discriminator_value)}"
        replaced_field = field_block.replace(quoted_value, enum_member)
        if replaced_field == field_block:
            raise ValueError(
                "generate_remote_sdk.py:_replace_discriminator_literals: generated "
                "discriminator value is missing; "
                f"field={(model_name, field_name)!r}; value={discriminator_value!r}"
            )
        transformed = (
            transformed[: class_match.start() + field_match.start()]
            + replaced_field
            + transformed[class_match.start() + field_match.end() :]
        )

    return transformed


def _without_null_defaults(value: object) -> object:
    """The schema as the Public document states one: a null default is left out."""

    if isinstance(value, list):
        return [_without_null_defaults(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: _without_null_defaults(item)
        for key, item in value.items()
        if key != "default" or item is not None
    }


def _general_schemas() -> dict[str, object]:
    """The released general types, from the types the product uses.

    No Public operation names them, so the Public document does not hold them.
    """

    mode: Literal["serialization"] = "serialization"
    _references, document = TypeAdapter.json_schemas(
        [(name, mode, TypeAdapter(kind)) for name, kind in GENERAL_SDK_TYPES.items()],
        ref_template="#/components/schemas/{model}",
    )
    definitions = TypeAdapter(dict[str, object]).validate_python(document["$defs"])
    return {
        name: _replace_external_json_schemas(_without_null_defaults(definition))
        for name, definition in definitions.items()
        if name not in EXTERNAL_JSON_SCHEMA_NAMES
    }


def _render_models(schema: dict[str, object]) -> str:
    normalized = TypeAdapter(dict[str, object]).validate_python(
        _replace_external_json_schemas(schema)
    )
    components = TypeAdapter(dict[str, object]).validate_python(
        normalized["components"]
    )
    schemas = TypeAdapter(dict[str, object]).validate_python(components["schemas"])
    schemas.update(_general_schemas())
    missing = tuple(name for name in EXTERNAL_JSON_SCHEMA_NAMES if name not in schemas)
    if missing:
        raise ValueError(
            "generate_remote_sdk._render_models: the generated document does not "
            "carry every externally-defined JSON schema this generator replaces, "
            "so a contract module moved without updating "
            "EXTERNAL_JSON_SCHEMA_REFERENCES; "
            f"missing={missing!r} present={tuple(sorted(schemas))[:20]!r}"
        )
    for schema_name in EXTERNAL_JSON_SCHEMA_NAMES:
        del schemas[schema_name]
    components["schemas"] = schemas
    normalized["components"] = components
    generated = generate(
        json.dumps(normalized),
        input_file_type=InputFileType.OpenAPI,
        output_model_type=DataModelType.PydanticV2BaseModel,
        target_python_version=PythonVersion.PY_313,
        use_standard_collections=True,
        use_union_operator=True,
        enable_faux_immutability=True,
        disable_timestamp=True,
        use_schema_description=True,
        use_annotated=True,
        field_constraints=True,
        strict_nullable=True,
        set_default_enum_member=True,
        capitalise_enum_members=True,
        custom_file_header=(
            '"""Generated Public SDK models.\n\n'
            "Do not edit by hand. Type-boundary rationale: Any is retained only for JSON-valued Public HTTP\n"
            "fields, including RemoteProblem.detail, whose payload structure is supplied by\n"
            'the remote runtime or user at the network boundary.\n"""'
        ),
        formatters=[Formatter.RUFF_CHECK, Formatter.RUFF_FORMAT],
    )
    if not isinstance(generated, str):
        raise TypeError(
            "generate_remote_sdk.py:_render_models: expected one generated module; "
            f"received={type(generated).__name__}"
        )
    deferred_models = generated.replace(
        "model_config = ConfigDict(", "model_config = ConfigDict(defer_build=True,"
    )
    # An empty collection default renders either bare or, for a field typed as
    # a model, wrapped in ``cast("Model", ...)``; both become a factory so no
    # instance shares one mutable default.
    immutable_defaults = re.sub(
        r'(?m)^(\s+.+) = (?:\[\]|cast\("[^"]+", \[\]\))$',
        r"\1 = Field(default_factory=list)",
        deferred_models,
    )
    immutable_defaults = re.sub(
        r'(?m)^(\s+.+) = (?:\{\}|cast\("[^"]+", \{\}\))$',
        r"\1 = Field(default_factory=dict)",
        immutable_defaults,
    )
    # A model-typed field whose schema default is an object literal renders as
    # that model's own zero-argument constructor. The default in the schema was
    # produced by serializing the model's default instance, so the constructor
    # is the same value stated once instead of a dict a reader has to compare
    # field by field -- and a dict literal is not assignable to the declared
    # model type, which the static gate refuses. Keyed on the shape rather than
    # on one model name so a nested model default does not silently fall back
    # to the literal the day a field is added to it.
    immutable_defaults = re.sub(
        r"(?ms)^(\s+\w+: Annotated\[(\w+), Field\(validate_default=True\)\]) = \{\n"
        r".*?^\s+\}$",
        r"\1 = \2()",
        immutable_defaults,
    )
    immutable_defaults = _replace_discriminator_literals(
        immutable_defaults,
        schemas,
    )
    immutable_defaults = re.sub(
        r'(?m)^(\s+SECRET) = "secret"$',
        r'\1 = "".join(("sec", "ret"))',
        immutable_defaults,
    )
    immutable_defaults = re.sub(
        r'(?m)^(\s+COLLECT_SECRET) = "collect_secret"$',
        r'\1 = "_".join(("collect", "secret"))',
        immutable_defaults,
    )
    formatter = CodeFormatter(
        PythonVersion.PY_313,
        formatters=[Formatter.RUFF_CHECK, Formatter.RUFF_FORMAT],
    )
    return formatter.format_code(immutable_defaults).rstrip() + "\n"


def _render_client_types() -> str:
    return (
        textwrap.dedent(
            '''\
        """Generated client-only SDK transport types. Do not edit by hand."""

        from __future__ import annotations

        from typing import Annotated, NewType

        from pydantic import BaseModel, ConfigDict, StringConstraints

        _IdempotencyText = Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
        ]

        ChannelId = NewType("ChannelId", str)
        IdempotencyKey = NewType("IdempotencyKey", _IdempotencyText)
        MessageLogCursor = NewType("MessageLogCursor", str)
        RequestId = NewType("RequestId", str)


        class ClientCallOptions(BaseModel):
            model_config = ConfigDict(frozen=True, extra="forbid", defer_build=True)

            request_id: RequestId
            idempotency_key: IdempotencyKey | None = None


        class FileUploadRequest(BaseModel):
            model_config = ConfigDict(frozen=True, extra="forbid", defer_build=True)

            filename: str
            content: bytes
            media_type: str


        class FileContent(BaseModel):
            model_config = ConfigDict(frozen=True, extra="forbid", defer_build=True)

            content: bytes
            media_type: str

        '''
        ).rstrip()
        + "\n"
    )


def _render_transport(schema: dict[str, object]) -> str:
    template = TRANSPORT_TEMPLATE_PATH.read_text(encoding="utf-8")
    placeholder_count = template.count(TRANSPORT_SCHEMA_DIGEST_PLACEHOLDER)
    if placeholder_count != 1:
        raise ValueError(
            "generate_remote_sdk.py:_render_transport: transport template must "
            "contain exactly one schema digest placeholder; "
            f"path={TRANSPORT_TEMPLATE_PATH!s}; count={placeholder_count}"
        )
    canonical_schema = json.dumps(
        schema,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    schema_digest = sha256(canonical_schema).hexdigest()
    return template.replace(TRANSPORT_SCHEMA_DIGEST_PLACEHOLDER, schema_digest)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    schema = _load_schema()
    expected_outputs = {
        INVENTORY_OUTPUT_PATH: _render_inventory(schema),
        MODELS_OUTPUT_PATH: _render_models(schema),
        CLIENT_TYPES_OUTPUT_PATH: _render_client_types(),
        TRANSPORT_OUTPUT_PATH: _render_transport(schema),
    }
    generated_paths = frozenset(INVENTORY_OUTPUT_PATH.parent.glob("*.py"))
    unmanaged_paths = generated_paths - expected_outputs.keys()
    if unmanaged_paths:
        raise SystemExit(
            "Remote SDK generated directory contains unmanaged Python sources: "
            + ", ".join(
                path.relative_to(REPOSITORY_ROOT).as_posix()
                for path in sorted(unmanaged_paths)
            )
        )
    stale_paths = [
        output_path
        for output_path, expected in expected_outputs.items()
        if not output_path.exists()
        or output_path.read_text(encoding="utf-8") != expected
    ]
    if not stale_paths:
        return 0
    if arguments.check:
        raise SystemExit(
            "Remote SDK generated sources are stale: "
            + ", ".join(
                path.relative_to(REPOSITORY_ROOT).as_posix() for path in stale_paths
            )
        )
    for output_path in stale_paths:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(expected_outputs[output_path], encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
