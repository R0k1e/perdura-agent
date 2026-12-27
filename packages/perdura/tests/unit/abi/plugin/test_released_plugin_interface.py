"""Every name, member and parameter v0.1.4 published to Plugins is still there.

The reading was made from the v0.1.4 source. A name that left the interface
would fail an installed package when it imports or reads it.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

from pydantic import AliasChoices, BaseModel

from tools.perdura_development.scripts.audits.released_public_abi import (
    RELEASED_PLUGIN_INTERFACE_RELPATH,
)

_REPOSITORY = Path(__file__).resolve().parents[6]
_SOURCE = "packages/perdura-abi/src/"


def _released_modules() -> dict[str, dict[str, object]]:
    reading = json.loads((_REPOSITORY / RELEASED_PLUGIN_INTERFACE_RELPATH).read_text())
    return {
        path.removeprefix(_SOURCE)
        .removesuffix(".py")
        .removesuffix("/__init__")
        .replace("/", "."): names
        for path, names in reading["modules"].items()
    }


def _has_member(owner: type, name: str) -> bool:
    return any(
        name in vars(base) or name in inspect.get_annotations(base)
        for base in owner.__mro__
    )


def _refused_parameters(found: object, released: list[object]) -> Iterator[object]:
    taken = inspect.signature(found).parameters if callable(found) else {}
    if any(one.kind is inspect.Parameter.VAR_KEYWORD for one in taken.values()):
        return
    # A member read from its class binds `cls`, or stands as a property.
    yield from (name for name in released if name not in {*taken, "self", "cls"})


def _new_requirements(owner: type, released: dict[str, object]) -> Iterator[str]:
    """Fields a package of the release does not know and would have to give."""

    if not issubclass(owner, BaseModel):
        return
    for name in inspect.get_annotations(owner):
        field = owner.model_fields.get(name)
        if field is None or not field.is_required() or name in released:
            continue
        alias = field.validation_alias
        names = alias.choices if isinstance(alias, AliasChoices) else (alias,)
        if released.keys().isdisjoint(names):
            yield name


def _losses(module: object, names: dict[str, object]) -> Iterator[str]:
    for name, declared in names.items():
        if not hasattr(module, name):
            yield name
            continue
        found = getattr(module, name)
        if isinstance(declared, list):
            yield from (
                f"{name}({item}=)" for item in _refused_parameters(found, declared)
            )
        if not isinstance(declared, dict):
            continue
        if not isinstance(found, type):
            yield f"{name} is no class"
            continue
        yield from (f"{name}({item}=)" for item in _new_requirements(found, declared))
        for member, parameters in declared.items():
            if not _has_member(found, member):
                yield f"{name}.{member}"
            elif isinstance(parameters, list) and not isinstance(
                present := inspect.getattr_static(found, member), property
            ):
                yield from (
                    f"{name}.{member}({item}=)"
                    for item in _refused_parameters(
                        getattr(present, "__func__", present), parameters
                    )
                )


def test_no_released_name_of_the_plugin_interface_is_missing() -> None:
    modules = _released_modules()
    assert len(modules) > 50
    assert not [
        f"{path}: {loss}"
        for path, names in modules.items()
        for loss in _losses(import_module(path), names)
    ]
