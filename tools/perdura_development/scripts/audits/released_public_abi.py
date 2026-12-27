"""The released public ABI that no unused-code check may report.

Both `.github/ci/checks/check_unused_callables.py` and
`tools/perdura_development/scripts/audits/audit_abi_reachability.py` read it
here. The Plugin interface comes whole from the stored reading of the release's
own source, `released_plugin_interface.json`; a test holds every name of it in
the present modules. Symbols of other modules are listed one by one in
`released_public_abi.toml`. Wildcards are refused there, and every entry is
verified against the target module's AST.
"""

from __future__ import annotations

import ast
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

RELEASED_PUBLIC_ABI_RELPATH = Path(".github/ci/checks/released_public_abi.toml")
RELEASED_PLUGIN_INTERFACE_RELPATH = Path(
    ".github/ci/checks/released_plugin_interface.json"
)
_ABI_PREFIX = "packages/perdura-abi/src/perdura/abi/"
_WILDCARD_CHARS = frozenset("*?[]")


@dataclass(frozen=True)
class ReleasedAbiEntry:
    raw: str
    relative_path: str
    symbol: str
    member: str | None = None

    @property
    def vulture_key(self) -> str:
        target = self.member if self.member is not None else self.symbol
        return f"{self.relative_path}:{target}"

    @property
    def abi_module_identity(self) -> str | None:
        if self.member is not None:
            return None
        abi_rel = Path(self.relative_path.removeprefix(_ABI_PREFIX))
        parts = abi_rel.with_suffix("").parts
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        module = ".".join(("perdura", "abi", *parts))
        return f"{module}.{self.symbol}"


@dataclass(frozen=True)
class ReleasedPublicAbi:
    entries: tuple[ReleasedAbiEntry, ...]
    errors: tuple[str, ...]

    def vulture_keys(self) -> set[str]:
        return {entry.vulture_key for entry in self.entries}

    def abi_module_identities(self) -> set[str]:
        return {
            identity
            for entry in self.entries
            if (identity := entry.abi_module_identity) is not None
        }


def _defined_names(statements: list[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for node in statements:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.TypeAlias):
            names.add(node.name.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def _class_bodies(tree: ast.Module) -> dict[str, list[ast.stmt]]:
    return {
        node.name: node.body for node in tree.body if isinstance(node, ast.ClassDef)
    }


def _parse_entry(raw: str) -> tuple[ReleasedAbiEntry | None, str | None]:
    if any(ch in _WILDCARD_CHARS for ch in raw):
        return (
            None,
            f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
            f"cause=wildcard entry '{raw}' is forbidden "
            "expected=list each released public ABI symbol explicitly",
        )
    rel_path, sep, qual_name = raw.partition(":")
    if not sep or not rel_path.startswith(_ABI_PREFIX) or not rel_path.endswith(".py"):
        return (
            None,
            f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
            f"cause=invalid released ABI entry '{raw}' "
            f"expected='{_ABI_PREFIX}<module>.py:<Symbol>' or '<Class.member>'",
        )
    parts = qual_name.split(".")
    if len(parts) not in (1, 2) or any(
        not part.isidentifier() or part.startswith("_") for part in parts
    ):
        return (
            None,
            f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
            f"cause=invalid public symbol name in '{raw}' "
            "expected=public module symbol or Class.member identifier",
        )
    symbol = parts[0]
    member = parts[1] if len(parts) == 2 else None
    return ReleasedAbiEntry(
        raw=raw, relative_path=rel_path, symbol=symbol, member=member
    ), None


def _plugin_interface_entries(repository: Path) -> tuple[ReleasedAbiEntry, ...]:
    reading_path = repository / RELEASED_PLUGIN_INTERFACE_RELPATH
    if not reading_path.exists():
        return ()
    reading = json.loads(reading_path.read_text(encoding="utf-8"))
    return tuple(
        ReleasedAbiEntry(
            raw=f"{path}:{symbol}{'' if member is None else f'.{member}'}",
            relative_path=path,
            symbol=symbol,
            member=member,
        )
        for path, names in reading["modules"].items()
        for symbol, declared in names.items()
        for member in (None, *(declared if isinstance(declared, dict) else ()))
    )


def load_released_public_abi(repository: Path) -> ReleasedPublicAbi:
    """The Plugin interface as released, and the AST-verified list of the rest."""
    interface = _plugin_interface_entries(repository)
    list_path = repository / RELEASED_PUBLIC_ABI_RELPATH
    if not list_path.exists():
        return ReleasedPublicAbi(entries=interface, errors=())
    with list_path.open("rb") as handle:
        document = tomllib.load(handle)

    entries: list[ReleasedAbiEntry] = []
    errors: list[str] = []
    seen_raw: set[str] = set()
    parsed_files: dict[str, tuple[set[str], dict[str, list[ast.stmt]]] | None] = {}

    for group in document.get("group", []):
        for raw in group.get("names", []):
            if not isinstance(raw, str):
                errors.append(
                    f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
                    f"cause=non-string entry {raw!r} "
                    "expected=string entry"
                )
                continue
            if raw in seen_raw:
                errors.append(
                    f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
                    f"cause=duplicate released ABI entry '{raw}' "
                    "expected=list each symbol once"
                )
                continue
            seen_raw.add(raw)
            parsed, err = _parse_entry(raw)
            if err is not None or parsed is None:
                errors.append(err or f"invalid entry {raw!r}")
                continue
            if parsed.relative_path not in parsed_files:
                file_path = repository / parsed.relative_path
                if not file_path.is_file():
                    parsed_files[parsed.relative_path] = None
                else:
                    tree = ast.parse(
                        file_path.read_text(encoding="utf-8"),
                        filename=str(file_path),
                    )
                    parsed_files[parsed.relative_path] = (
                        _defined_names(tree.body),
                        _class_bodies(tree),
                    )
            file_info = parsed_files[parsed.relative_path]
            if file_info is None:
                errors.append(
                    f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
                    f"cause=released ABI file does not exist for '{raw}' "
                    "expected=restore the module or remove the stale entry"
                )
                continue
            top_names, classes = file_info
            if parsed.member is None:
                if parsed.symbol not in top_names:
                    errors.append(
                        f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
                        f"cause=released ABI symbol '{raw}' no longer exists "
                        "expected=restore the symbol or remove the stale entry"
                    )
                    continue
            else:
                class_body = classes.get(parsed.symbol)
                if class_body is None or parsed.member not in _defined_names(
                    class_body
                ):
                    errors.append(
                        f"location={RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
                        f"cause=released ABI member '{raw}' no longer exists "
                        "expected=restore the member or remove the stale entry"
                    )
                    continue
            entries.append(parsed)

    return ReleasedPublicAbi(entries=(*interface, *entries), errors=tuple(errors))
