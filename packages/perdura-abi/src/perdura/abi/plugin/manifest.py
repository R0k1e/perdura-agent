"""Plugin manifest ABI."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from perdura.abi.notice.message import is_internal_revalidation
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.filesystem import PluginFilesystemPlaneSpec
from perdura.abi.plugin.localized_text import (
    LocaleTextMap,
    LocalizedText,
    localized_text_with_default,
)
from perdura.abi.plugin.runtime_settings import CodexAppDeclaration
from perdura.abi.plugin.ui import UiView
from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)

_FORBIDDEN_FRONTEND_INSTALL_FIELDS = frozenset(
    {
        "frontend_dependencies",
        "npm_dependencies",
        "pnpm_dependencies",
        "yarn_dependencies",
        "package_manager",
        "install_command",
        "build_command",
    }
)

_FORBIDDEN_TOP_LEVEL_FIELDS = frozenset(
    {
        "abi",
        "api_version",
        "config",
        "definitions",
        "entrypoint",
        "filesystem",
        "hooks",
        "plugin_dependencies",
        "python_dependencies",
        "skills",
        "ui",
    }
).union(_FORBIDDEN_FRONTEND_INSTALL_FIELDS)

_AGENT_PLUGINS_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"


_PLUGIN_NAME_ADAPTER = TypeAdapter(PluginName)


def plugin_name(value: str) -> PluginName:
    """Return one canonical PluginName, rejecting anything the type forbids.

    Validating through the declared type keeps the grammar in one place: a
    `NewType` call is a no-op at runtime, so a constructor that only checked
    emptiness would let a name the type forbids reach persistence.
    """

    return _PLUGIN_NAME_ADAPTER.validate_python(value)


class PluginConfigField(BaseModel):
    """One plugin configuration field exposed to setup surfaces."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    label: LocalizedText = ""
    description: LocalizedText = ""
    format: str = ""
    default: str = ""
    examples: tuple[str, ...] = ()
    docs_url: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginConfigField.name must be non-empty")
        return normalized

    @field_validator("format", "default", "docs_url")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("examples", mode="before")
    @classmethod
    def _coerce_examples(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            normalized = value.strip()
            return (normalized,) if normalized else ()
        if isinstance(value, tuple):
            values = value
        elif isinstance(value, list):
            values = tuple(value)
        else:
            raise TypeError("PluginConfigField.examples must be a string list")
        return tuple(str(item).strip() for item in values if str(item).strip())


class PluginConfigSpec(BaseModel):
    """Static configuration schema declared by one plugin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    required: tuple[PluginConfigField, ...] = ()
    optional: tuple[PluginConfigField, ...] = ()

    @model_validator(mode="after")
    def _validate_fields(self) -> PluginConfigSpec:
        required_names = {field.name for field in self.required}
        optional_names = {field.name for field in self.optional}
        overlap = required_names.intersection(optional_names)
        if overlap:
            raise ValueError(
                "PluginConfigSpec fields cannot be both required and optional"
            )
        return self


class PluginAuthor(BaseModel):
    """Portable author metadata from the Agent Plugins manifest envelope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str | None = None
    email: str | None = None
    url: str | None = None

    @field_validator("name", "email", "url")
    @classmethod
    def _strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()


class PluginPythonDependency(BaseModel):
    """One Python import dependency declared by a plugin manifest."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_by_alias=True,
        validate_by_name=False,
    )

    package: str
    import_name: str = Field(default="", alias="import")
    version: str
    optional: bool = False

    @model_validator(mode="before")
    @classmethod
    def _reject_python_field_aliases(
        cls, value: object, info: ValidationInfo
    ) -> object:
        return _reject_wire_field_alias(
            value,
            python_field="import_name",
            wire_field="import",
            model_name="PluginPythonDependency",
            allow_internal_revalidation=_is_internal_revalidation(info),
        )

    @field_validator("package", "import_name", "version")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _validate_dependency(self) -> PluginPythonDependency:
        if not self.package:
            raise ValueError("PluginPythonDependency.package must be non-empty")
        try:
            constraint = SpecifierSet(self.version)
        except InvalidSpecifier as error:
            raise ValueError(
                "PluginPythonDependency.version must be a valid PEP 440 constraint; "
                f"package={self.package!r} version={self.version!r}"
            ) from error
        if not str(constraint):
            raise ValueError(
                "PluginPythonDependency.version must be non-empty; "
                f"package={self.package!r}"
            )
        return self

    @property
    def module_name(self) -> str:
        if self.import_name:
            return self.import_name
        return self.package.replace("-", "_")


class PluginDependency(BaseModel):
    """One plugin-to-plugin dependency declared by a plugin manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    optional: bool = False


class PluginMessageDefinitionRef(BaseModel):
    """One ordered exact Message definition exported by a pinned package."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: MessageName
    schema_version: int = Field(ge=1)

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> MessageName:
        if not isinstance(value, str):
            raise ValueError("PluginMessageDefinitionRef.name must be a string")
        return parse_message_name(value)


class PluginPerduraExtension(BaseModel):
    """Strict Perdura-owned declaration under ``extensions.dev.perdura``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    abi: int = 1
    entrypoint: str | None = None
    # A core Builtin stays enabled: the Agent cannot run without it.
    core: bool = False
    # The Dashboard's description per language; the portable top-level
    # description is its English text when the map states none.
    description: LocaleTextMap | None = None
    definitions: tuple[PluginMessageDefinitionRef, ...] = ()
    filesystem: tuple[PluginFilesystemPlaneSpec, ...] = ()
    config: PluginConfigSpec = Field(default_factory=PluginConfigSpec)
    python_dependencies: tuple[PluginPythonDependency, ...] = ()
    plugin_dependencies: tuple[PluginDependency, ...] = ()
    ui: UiView | None = None
    codex_apps: tuple[CodexAppDeclaration, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _reject_frontend_install_fields(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        normalized_value = {str(key): item for key, item in value.items()}
        forbidden_fields = sorted(
            frozenset(normalized_value).intersection(_FORBIDDEN_FRONTEND_INSTALL_FIELDS)
        )
        if forbidden_fields:
            forbidden_field = forbidden_fields[0]
            raise ValueError(
                "PluginPerduraExtension frontend install fields are forbidden: "
                f"field={forbidden_field!r}; host serves built UI assets "
                "and never installs frontend dependencies"
            )
        ui_value = normalized_value.get("ui")
        if not isinstance(ui_value, Mapping):
            return value
        forbidden_ui_fields = sorted(
            frozenset(str(key) for key in ui_value).intersection(
                _FORBIDDEN_FRONTEND_INSTALL_FIELDS
            )
        )
        if not forbidden_ui_fields:
            return value
        forbidden_field = forbidden_ui_fields[0]
        raise ValueError(
            "PluginPerduraExtension.ui frontend install fields are forbidden: "
            f"field={forbidden_field!r}; ui metadata must describe built "
            "artifacts only"
        )

    @field_validator("abi")
    @classmethod
    def _validate_abi(cls, value: int) -> int:
        if value < 1:
            raise ValueError(
                f"PluginPerduraExtension.abi must be a positive ABI number; got {value!r}"
            )
        return value

    @field_validator("entrypoint")
    @classmethod
    def _validate_entrypoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if ":" not in normalized:
            raise ValueError(
                "PluginPerduraExtension.entrypoint must use "
                "'dev.perdura/plugin.py:function' syntax"
            )
        module_path, function_name = normalized.split(":", 1)
        if module_path != "dev.perdura/plugin.py" or not function_name.strip():
            raise ValueError(
                "PluginPerduraExtension.entrypoint must use "
                "'dev.perdura/plugin.py:function' syntax"
            )
        return f"{module_path}:{function_name.strip()}"

    @model_validator(mode="after")
    def _validate_extension(self) -> PluginPerduraExtension:
        definition_keys = tuple(
            (definition.name, definition.schema_version)
            for definition in self.definitions
        )
        if len(definition_keys) != len(frozenset(definition_keys)):
            raise ValueError(
                "PluginPerduraExtension.definitions must contain unique refs"
            )
        filesystem_keys = tuple(
            (spec.scope, spec.package_relative_source, spec.plugin_relative_target)
            for spec in self.filesystem
        )
        if len(filesystem_keys) != len(frozenset(filesystem_keys)):
            raise ValueError(
                "PluginPerduraExtension.filesystem must contain unique specs"
            )
        dependency_keys = tuple(
            (dependency.name, dependency.version)
            for dependency in self.plugin_dependencies
        )
        if len(dependency_keys) != len(frozenset(dependency_keys)):
            raise ValueError(
                "PluginPerduraExtension.plugin_dependencies must contain unique exact refs"
            )
        app_keys = tuple(app.app_key for app in self.codex_apps)
        if len(app_keys) != len(frozenset(app_keys)):
            raise ValueError(
                "PluginPerduraExtension.codex_apps must have unique app keys"
            )
        app_ids = tuple(app.app_id for app in self.codex_apps)
        if len(app_ids) != len(frozenset(app_ids)):
            raise ValueError(
                "PluginPerduraExtension.codex_apps must have unique AppIDs"
            )
        return self


class PluginManifestExtensions(BaseModel):
    """Agent Plugins extension namespace map with a typed Perdura namespace."""

    # Extension namespaces are open by specification; only the Perdura namespace
    # nested inside this map has a strict schema.
    perdura_open_envelope: ClassVar[bool] = True

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        validate_by_alias=True,
        validate_by_name=False,
    )

    dev_perdura: PluginPerduraExtension | None = Field(
        default=None, alias="dev.perdura"
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_python_field_aliases(
        cls, value: object, info: ValidationInfo
    ) -> object:
        return _reject_wire_field_alias(
            value,
            python_field="dev_perdura",
            wire_field="dev.perdura",
            model_name="PluginManifestExtensions",
            allow_internal_revalidation=_is_internal_revalidation(info),
        )

    @model_validator(mode="before")
    @classmethod
    def _require_object_values(cls, value: object, info: ValidationInfo) -> object:
        if not isinstance(value, Mapping):
            return value
        normalized_value = {str(key): item for key, item in value.items()}
        if (
            "dev.perdura" in normalized_value
            and normalized_value["dev.perdura"] is None
            and not _is_internal_revalidation(info)
        ):
            raise ValueError(
                "PluginManifest.extensions['dev.perdura'] must be an object"
            )
        return value


class PluginManifest(BaseModel):
    """Frozen canonical Agent Plugins manifest and Perdura extension boundary."""

    # The portable envelope is intentionally open. Unknown portable fields are
    # retained in canonical package bytes and reported by the validation rule,
    # while this typed projection ignores them. Command closure accepts this
    # one explicitly marked open envelope; every Perdura-owned nested model remains
    # closed.
    perdura_open_envelope: ClassVar[bool] = True

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        validate_by_alias=True,
        validate_by_name=False,
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_python_field_aliases(
        cls, value: object, info: ValidationInfo
    ) -> object:
        return _reject_wire_field_alias(
            value,
            python_field="schema_url",
            wire_field="$schema",
            model_name="PluginManifest",
            allow_internal_revalidation=_is_internal_revalidation(info),
        )

    schema_url: str = Field(alias="$schema")
    name: PluginName
    version: PluginVersion
    description: str
    author: PluginAuthor | None = None
    homepage: str | None = None
    repository: str | None = None
    license: str | None = None
    keywords: tuple[str, ...] = ()
    extensions: PluginManifestExtensions | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_forbidden_top_level_fields(
        cls, value: object, info: ValidationInfo
    ) -> object:
        if not isinstance(value, Mapping):
            return value
        normalized_value = {str(key): item for key, item in value.items()}
        forbidden_fields = sorted(
            frozenset(normalized_value).intersection(_FORBIDDEN_TOP_LEVEL_FIELDS)
        )
        if forbidden_fields:
            forbidden_field = forbidden_fields[0]
            raise ValueError(
                "PluginManifest forbidden top-level fields are forbidden: "
                f"field={forbidden_field!r}; move Perdura declarations under "
                "extensions['dev.perdura']"
            )
        if (
            "extensions" in normalized_value
            and normalized_value["extensions"] is None
            and not _is_internal_revalidation(info)
        ):
            raise ValueError("PluginManifest.extensions must be an object")
        return value

    @field_validator("schema_url")
    @classmethod
    def _validate_schema_url(cls, value: str) -> str:
        if value != _AGENT_PLUGINS_SCHEMA:
            raise ValueError(
                "PluginManifest.$schema must be "
                f"{_AGENT_PLUGINS_SCHEMA!r}; got {value!r}"
            )
        return value

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginManifest.description must be non-empty")
        return normalized

    @field_validator("homepage", "repository", "license")
    @classmethod
    def _strip_optional_metadata(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()

    @field_validator("keywords", mode="before")
    @classmethod
    def _coerce_keywords(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)):
            raise TypeError("PluginManifest.keywords must be a string list")
        normalized: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise TypeError("PluginManifest.keywords must contain strings")
            normalized_item = item.strip()
            if not normalized_item:
                raise ValueError("PluginManifest.keywords must not contain empty text")
            normalized.append(normalized_item)
        return tuple(normalized)

    @property
    def perdura_extension(self) -> PluginPerduraExtension:
        """Return the typed Perdura extension, or its empty frozen declaration."""

        if self.extensions is None or self.extensions.dev_perdura is None:
            return PluginPerduraExtension()
        return self.extensions.dev_perdura

    @property
    def display_description(self) -> LocalizedText:
        """The description the Dashboard shows, per language when declared."""

        localized = self.perdura_extension.description
        if localized is None:
            return self.description
        return localized_text_with_default(
            localized, locale="en", text=self.description
        )

    @property
    def abi(self) -> int:
        """Project the current Perdura ABI value for downstream consumers."""

        return self.perdura_extension.abi

    @property
    def entrypoint(self) -> str | None:
        """Project the package-local Perdura entrypoint for downstream consumers."""

        return self.perdura_extension.entrypoint

    @property
    def definitions(self) -> tuple[PluginMessageDefinitionRef, ...]:
        """Project Perdura Message definitions for existing consumers."""

        return self.perdura_extension.definitions

    @property
    def filesystem(self) -> tuple[PluginFilesystemPlaneSpec, ...]:
        """Project Perdura filesystem planes for existing consumers."""

        return self.perdura_extension.filesystem

    @property
    def config(self) -> PluginConfigSpec:
        """Project the Perdura configuration schema for existing consumers."""

        return self.perdura_extension.config

    @property
    def python_dependencies(self) -> tuple[PluginPythonDependency, ...]:
        """Project Python dependencies for existing consumers."""

        return self.perdura_extension.python_dependencies

    @property
    def core(self) -> bool:
        """Project the core declaration; it is honoured for a Builtin only."""

        return self.perdura_extension.core

    @property
    def plugin_dependencies(self) -> tuple[PluginDependency, ...]:
        """Project plugin dependencies for existing consumers."""

        return self.perdura_extension.plugin_dependencies

    @property
    def ui(self) -> UiView | None:
        """Project the Perdura UI declaration for existing consumers."""

        return self.perdura_extension.ui

    @model_validator(mode="after")
    def _validate_manifest(self) -> PluginManifest:
        extension = self.perdura_extension
        if any(
            dependency.name == self.name for dependency in extension.plugin_dependencies
        ):
            raise ValueError(
                "PluginManifest.plugin_dependencies cannot reference the package itself; "
                f"name={self.name!r} version={self.version!r}"
            )
        return self


def _is_internal_revalidation(info: ValidationInfo) -> bool:
    return is_internal_revalidation(info.context)


def _reject_wire_field_alias(
    value: object,
    *,
    python_field: str,
    wire_field: str,
    model_name: str,
    allow_internal_revalidation: bool,
) -> object:
    if not isinstance(value, Mapping):
        return value
    normalized_value = {str(key): item for key, item in value.items()}
    if python_field not in normalized_value:
        return value
    if allow_internal_revalidation:
        if wire_field in normalized_value:
            raise ValueError(
                f"{model_name} received both Python field {python_field!r} and "
                f"wire field {wire_field!r} during internal rehydration"
            )
        return {
            wire_field if key == python_field else key: item
            for key, item in normalized_value.items()
        }
    raise ValueError(
        f"{model_name} received Python field name {python_field!r}; "
        f"use wire key {wire_field!r}"
    )


__all__ = [
    "PluginAuthor",
    "PluginConfigField",
    "PluginConfigSpec",
    "PluginDependency",
    "PluginManifest",
    "PluginManifestExtensions",
    "PluginMessageDefinitionRef",
    "PluginPerduraExtension",
    "PluginPythonDependency",
    "plugin_name",
]
