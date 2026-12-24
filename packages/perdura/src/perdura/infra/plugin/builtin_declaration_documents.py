"""Produce digest-keyed Builtin declaration documents for the one loader."""

from __future__ import annotations

import shutil
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory

import portalocker
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    decode_plugin_declaration_document,
)
from perdura.app.plugin_host.validation.model import (
    RuleSeverity,
    ValidationTarget,
)
from perdura.infra.plugin.declaration_store import (
    declaration_key,
    shipped_declaration_documents_root,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    materialize_plugin_package_contents,
    read_plugin_package_contents,
)
from perdura.infra.plugin.validation_rules import check_python_dependencies
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.runtime.builtin_plugin_packages import (
    shipped_builtin_plugin_packages,
)
from perdura.primitive.identities import PluginContentDigest
from perdura.primitive.json import JsonValue, canonical_json, is_string_object_dict
from pydantic import TypeAdapter

_DOCUMENT_NAME = "declarations.json"
_LOCK_NAME = "builtin_declarations.lock"
_LOCK_TIMEOUT_SECONDS = 180.0
_JSON_VALUE = TypeAdapter(JsonValue)


def _canonical_set_projection(source: object, encoded: JsonValue) -> JsonValue:
    """Normalize unordered fields at the model-to-JSON boundary only.

    The Python projection preserves set identity; the JSON projection owns all
    other encodings. Ordered lists and tuples retain their declared order.
    """
    if isinstance(source, (set, frozenset)) and isinstance(encoded, list):
        return sorted(encoded, key=canonical_json)
    if is_string_object_dict(source) and isinstance(encoded, dict):
        return {
            key: _canonical_set_projection(source[key], value)
            for key, value in encoded.items()
        }
    if isinstance(source, (tuple, list)) and isinstance(encoded, list):
        return [
            _canonical_set_projection(original, value)
            for original, value in zip(source, encoded, strict=True)
        ]
    return encoded


def _canonical_document(document: PluginDeclarationDocument) -> str:
    return canonical_json(
        _canonical_set_projection(
            document.model_dump(mode="python"),
            _JSON_VALUE.validate_python(document.model_dump(mode="json")),
        )
    )


def write_builtin_declaration_documents(
    destination: Path | None = None,
    packages: Iterable[CanonicalPluginPackage] | None = None,
    source_digest: str | None = None,
) -> tuple[PluginContentDigest, ...]:
    """Admit each Builtin digest once and write its document under that digest."""

    captured = (
        tuple(packages) if packages is not None else shipped_builtin_plugin_packages()
    )
    root = (
        destination if destination is not None else shipped_declaration_documents_root()
    )
    lock_path = root.parent / _LOCK_NAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with portalocker.Lock(lock_path, mode="a+", timeout=_LOCK_TIMEOUT_SECONDS):
        return _write_builtin_declaration_documents(root, captured, source_digest)


def _write_builtin_declaration_documents(
    root: Path,
    captured: tuple[CanonicalPluginPackage, ...],
    source_digest: str | None,
) -> tuple[PluginContentDigest, ...]:
    root.mkdir(parents=True, exist_ok=True)
    keys = {
        package.content_digest: _document_key(root, package, source_digest)
        for package in captured
    }
    current = set(keys.values())
    for child in root.iterdir():
        if child.is_dir() and child.name not in current:
            shutil.rmtree(child)
    written: list[PluginContentDigest] = []
    with TemporaryDirectory(prefix="perdura-builtin-declarations-") as scratch:
        scratch_root = Path(scratch)
        for package in captured:
            digest = package.content_digest
            document_path = root / keys[digest] / _DOCUMENT_NAME
            matching = _matching_document(document_path, digest)
            if matching is not None:
                canonical = _canonical_document(
                    decode_plugin_declaration_document(matching)
                )
                if matching != canonical.encode("utf-8"):
                    document_path.write_text(canonical, encoding="utf-8")
                written.append(digest)
                continue
            materialize_root = scratch_root / str(digest)
            materialize_plugin_package_contents(
                read_plugin_package_contents(package.content, expected_digest=digest),
                target_root=materialize_root,
            )
            result = validate_plugin_declaration_shape(
                ValidationTarget(plugin_dir=materialize_root),
                content_digest=digest,
            )
            document = result.declarations
            if document is None or any(
                item.severity is RuleSeverity.ERROR for item in result.violations
            ):
                raise ValueError(
                    "Builtin declaration generation failed; "
                    f"name={package.manifest.name!r} digest={digest} "
                    f"problems={tuple(item.remediation.problem for item in result.violations)!r}"
                )
            document_path.parent.mkdir(parents=True, exist_ok=True)
            document_path.write_text(_canonical_document(document), encoding="utf-8")
            written.append(digest)
    return tuple(written)


def _document_key(
    root: Path, package: CanonicalPluginPackage, source_digest: str | None
) -> str:
    """Keep a complete document; write one without dependencies only for want of it."""
    digest = package.content_digest
    complete = declaration_key(digest, source_digest)
    if (
        not check_python_dependencies(package.manifest)
        or _matching_document(root / complete / _DOCUMENT_NAME, digest) is not None
    ):
        return complete
    return declaration_key(digest, source_digest, without_dependencies=True)


def _matching_document(path: Path, digest: PluginContentDigest) -> bytes | None:
    try:
        raw = path.read_bytes()
        document = decode_plugin_declaration_document(raw)
    except (OSError, ValueError):
        return None
    if document.content_digest != digest:
        return None
    return raw


def main() -> int:
    written = write_builtin_declaration_documents()
    print(f"wrote {len(written)} Builtin declaration documents")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
