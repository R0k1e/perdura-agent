"""What one package digest answers, and what it refuses, at every read.

`read_plugin_package_contents` is the one owner of "the members and
declarations of a package digest". A digest names exactly one byte string, so
everything it answers is derived once; the bytes a caller presents are hashed
against the digest they claim every time, whatever is already derived, so this
file reads a digest twice and then tries to get something else through the
same digest.
"""

from __future__ import annotations

import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from perdura.infra.plugin.package_archive import (
    PluginPackageContentsCache,
    build_canonical_plugin_package,
    discover_plugin_mcp_servers,
    discover_plugin_skills,
    read_plugin_package_contents,
)
from perdura.primitive.identities import PluginContentDigest
from pydantic import ValidationError

_MANIFEST = {
    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
    "description": "A package.",
    "extensions": {"dev.perdura": {"abi": 1}},
    "name": "sample",
    "version": "1.0.0",
}


def _manifest_bytes(name: str = "sample") -> bytes:
    return json.dumps(
        {**_MANIFEST, "name": name},
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _canonical_archive(entries: dict[str, bytes]) -> bytes:
    """Build exactly the canonical encoding the archive authority requires."""

    output = BytesIO()
    with ZipFile(
        output, mode="w", compression=ZIP_DEFLATED, compresslevel=9
    ) as archive:
        for name, content in sorted(entries.items()):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (0o100644) << 16
            archive.writestr(info, content, compress_type=ZIP_DEFLATED, compresslevel=9)
    return output.getvalue()


def _stored_archive(entries: dict[str, bytes]) -> bytes:
    """Build a valid ZIP of the same members that is not the canonical one."""

    output = BytesIO()
    with ZipFile(output, mode="w", compression=ZIP_STORED) as archive:
        for name, content in sorted(entries.items()):
            archive.writestr(name, content)
    return output.getvalue()


def _digest(content: bytes) -> PluginContentDigest:
    return PluginContentDigest(sha256(content).hexdigest())


def _set_attribute(target: object, attribute: str, value: object) -> None:
    setattr(target, attribute, value)


def _read_attribute(target: object, attribute: str) -> object:
    return getattr(target, attribute)


# The name of the operation a mapping that can be written offers and a
# read-only one does not.
_ITEM_ASSIGNMENT = "__setitem__"


def _skill_package(tmp_path: Path, *, name: str, body: str) -> tuple[bytes, str]:
    source = tmp_path / name
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Does {name}.\n---\n{body}\n",
        encoding="utf-8",
    )
    package = build_canonical_plugin_package(source)
    return package.content, str(package.content_digest)


def test_reading_a_digest_twice_returns_the_same_contents(tmp_path: Path) -> None:
    """PPR-001: the second read of a digest is the first read's own answer."""

    content, digest = _skill_package(tmp_path, name="review-code", body="# Review")

    first = read_plugin_package_contents(
        content,
        expected_digest=PluginContentDigest(digest),
    )
    second = read_plugin_package_contents(
        content,
        expected_digest=PluginContentDigest(digest),
    )

    assert first is second
    assert first.skills() is second.skills()
    assert first.mcp_servers() is second.mcp_servers()


def test_canonical_manifest_is_derived_from_verified_bytes() -> None:
    archive = _canonical_archive({"plugin.json": _manifest_bytes()})
    contents = read_plugin_package_contents(archive, expected_digest=_digest(archive))
    manifest = contents.canonical_manifest()
    assert manifest.name == _MANIFEST["name"]
    assert contents.canonical_manifest() is manifest
    with pytest.raises(ValidationError):
        manifest.name = "changed"


@pytest.mark.parametrize(
    "entries",
    (
        {"plugin.json": json.dumps(_MANIFEST).encode("utf-8")},
        {
            "plugin.json": _manifest_bytes(),
            ".claude-plugin/plugin.json": b"{}",
        },
        {
            "plugin.json": _manifest_bytes(),
            ".codex-plugin/plugin.json": b"{}",
        },
    ),
)
def test_canonical_projection_retains_runtime_refusals_without_eager_reads(
    entries: dict[str, bytes],
) -> None:
    archive = _canonical_archive(entries)
    contents = read_plugin_package_contents(archive, expected_digest=_digest(archive))
    assert contents.member("plugin.json") == entries["plugin.json"]
    messages = []
    for _ in range(2):
        with pytest.raises(ValueError) as caught:
            contents.canonical_manifest()
        messages.append(str(caught.value))
    assert messages[0] == messages[1]
    assert (
        read_plugin_package_contents(archive, expected_digest=_digest(archive))
        is contents
    )


def test_two_owners_of_one_digest_share_one_entry(tmp_path: Path) -> None:
    """PPR-001: equal bytes from two callers reach the same derived contents."""

    content, digest = _skill_package(tmp_path, name="shared-skill", body="# Shared")
    own_copy = bytes(bytearray(content))
    assert own_copy is not content

    first = read_plugin_package_contents(
        content,
        expected_digest=PluginContentDigest(digest),
    )
    second = read_plugin_package_contents(
        own_copy,
        expected_digest=PluginContentDigest(digest),
    )

    assert first is second


def test_a_remembered_digest_still_refuses_other_bytes(tmp_path: Path) -> None:
    """PPR-002: the hash runs on every call, whatever is already derived."""

    content, digest = _skill_package(tmp_path, name="hashed-skill", body="# Hashed")
    read_plugin_package_contents(content, expected_digest=PluginContentDigest(digest))

    tampered = bytearray(content)
    tampered[-1] ^= 0xFF
    with pytest.raises(ValueError, match="digest mismatch"):
        read_plugin_package_contents(
            bytes(tampered),
            expected_digest=PluginContentDigest(digest),
        )

    other_digest = _digest(b"some other package")
    with pytest.raises(ValueError, match="digest mismatch"):
        read_plugin_package_contents(content, expected_digest=other_digest)

    # The digest that was always right still answers what it answered.
    again = read_plugin_package_contents(
        content,
        expected_digest=PluginContentDigest(digest),
    )
    assert again.skills().declarations[0].name == "hashed-skill"


def test_a_non_canonical_archive_is_refused_every_time_and_never_remembered(
    tmp_path: Path,
) -> None:
    """PPR-002: a refusal is recomputed, never answered from what was kept."""

    del tmp_path
    entries = {
        "plugin.json": _manifest_bytes(),
        "skills/sample/SKILL.md": b"---\nname: sample\ndescription: D.\n---\n# B\n",
    }
    stored = _stored_archive(entries)
    stored_digest = _digest(stored)

    for _ in range(2):
        with pytest.raises(ValueError, match="requires canonical ZIP bytes"):
            read_plugin_package_contents(stored, expected_digest=stored_digest)

    canonical = _canonical_archive(entries)
    contents = read_plugin_package_contents(
        canonical,
        expected_digest=_digest(canonical),
    )

    assert dict(contents.entries) == entries


def test_an_unsafe_or_oversized_archive_keeps_its_refusals() -> None:
    """PPR-002: the path and limit messages the archive authority already gives."""

    unsafe = _canonical_archive(
        {"plugin.json": _manifest_bytes(), "../escape.txt": b"no"}
    )
    with pytest.raises(ValueError, match="unsafe ZIP paths"):
        read_plugin_package_contents(unsafe, expected_digest=_digest(unsafe))

    crowded = _canonical_archive(
        {"plugin.json": _manifest_bytes()}
        | {f"files/{index}.txt": b"x" for index in range(4096)}
    )
    with pytest.raises(ValueError, match="ZIP entry limit"):
        read_plugin_package_contents(crowded, expected_digest=_digest(crowded))


def test_a_package_without_its_manifest_is_refused() -> None:
    """PPR-002: the required-member check runs where it always ran."""

    archive = _canonical_archive({"skills/sample/SKILL.md": b"# No manifest\n"})

    with pytest.raises(ValueError, match="requires a manifest"):
        read_plugin_package_contents(archive, expected_digest=_digest(archive))


def test_every_builtin_package_discovers_what_the_pure_functions_discover() -> None:
    """PPR-004: discovery is a property of the members, for every Builtin."""

    packages = builtin_plugin_package_snapshot()
    assert packages

    for package in packages:
        contents = read_plugin_package_contents(
            package.content,
            expected_digest=package.content_digest,
        )
        members = dict(contents.entries)

        assert contents.skills() == discover_plugin_skills(members)
        assert contents.mcp_servers() == discover_plugin_mcp_servers(members)


def test_an_invalid_skill_is_refused_on_every_call_with_one_message() -> None:
    """PPR-004: a discovery refusal is never kept, and never changes wording."""

    entries = {
        "plugin.json": _manifest_bytes(),
        "skills/broken/SKILL.md": b"---\nname: broken\n---\n# No description\n",
    }
    archive = _canonical_archive(entries)
    contents = read_plugin_package_contents(archive, expected_digest=_digest(archive))

    with pytest.raises(ValueError) as first:
        contents.skills()
    with pytest.raises(ValueError) as second:
        contents.skills()

    assert str(first.value) == str(second.value)
    # The members answer although one declaration in them does not parse.
    assert dict(contents.entries) == entries
    assert contents.mcp_servers().declarations == ()


def test_an_invalid_mcp_declaration_is_refused_on_every_call_with_one_message() -> None:
    """PPR-004: the same holds for the MCP component."""

    entries = {"plugin.json": _manifest_bytes(), "mcp.json": b"not json at all"}
    archive = _canonical_archive(entries)
    contents = read_plugin_package_contents(archive, expected_digest=_digest(archive))

    with pytest.raises(ValueError) as first:
        contents.mcp_servers()
    with pytest.raises(ValueError) as second:
        contents.mcp_servers()

    assert str(first.value) == str(second.value)
    assert contents.skills().declarations == ()


def test_the_shared_contents_cannot_be_changed_by_a_caller(tmp_path: Path) -> None:
    """PPR-005: what one caller holds is what every caller holds."""

    content, digest = _skill_package(tmp_path, name="frozen-skill", body="# Frozen")
    contents = read_plugin_package_contents(
        content,
        expected_digest=PluginContentDigest(digest),
    )
    declaration = contents.skills().declarations[0]

    # The shared mapping carries no way to replace a member at all.
    assert _read_attribute(dict(contents.members), _ITEM_ASSIGNMENT) is not None
    with pytest.raises(AttributeError):
        _read_attribute(contents.members, _ITEM_ASSIGNMENT)
    with pytest.raises(AttributeError):
        _set_attribute(contents, "entries", ())
    with pytest.raises(AttributeError):
        _set_attribute(contents, "members", {})
    with pytest.raises(ValidationError):
        _set_attribute(declaration, "name", "renamed")

    second_reader = read_plugin_package_contents(
        content,
        expected_digest=PluginContentDigest(digest),
    )
    before = second_reader.member("skills/frozen-skill/SKILL.md")
    own_copy = dict(contents.members)
    own_copy["skills/frozen-skill/SKILL.md"] = b"replaced"

    assert second_reader.member("skills/frozen-skill/SKILL.md") == before
    assert b"# Frozen" in before


def test_an_absent_or_unsafe_member_is_refused(tmp_path: Path) -> None:
    """PPR-005: member lookup keeps the safe-path and absence refusals."""

    content, digest = _skill_package(tmp_path, name="member-skill", body="# Member")
    contents = read_plugin_package_contents(
        content,
        expected_digest=PluginContentDigest(digest),
    )

    with pytest.raises(ValueError, match="one safe package-relative path"):
        contents.member("../escape.md")
    with pytest.raises(ValueError, match="is absent"):
        contents.member("skills/member-skill/ABSENT.md")


def test_the_cache_holds_its_bound_and_rereads_a_dropped_digest_correctly(
    tmp_path: Path,
) -> None:
    """PPR-006: retained bytes are bounded and a dropped digest still reads."""

    packages = {
        name: _skill_package(tmp_path, name=name, body=f"# {name}")
        for name in ("alpha-skill", "beta-skill", "gamma-skill")
    }
    largest = max(len(content) for content, _ in packages.values())
    cache = PluginPackageContentsCache(max_retained_bytes=2 * largest)

    def read(name: str) -> object:
        content, digest = packages[name]
        return cache.read(content, expected_digest=PluginContentDigest(digest))

    first_alpha = read("alpha-skill")
    read("beta-skill")
    # Touch alpha so beta is the least recently used one when gamma arrives.
    assert read("alpha-skill") is first_alpha
    read("gamma-skill")

    assert read("alpha-skill") is first_alpha
    reread_beta = read("beta-skill")
    second_reread_beta = read("beta-skill")

    assert reread_beta is second_reread_beta
    beta_content, beta_digest = packages["beta-skill"]
    assert dict(reread_beta.entries) == dict(
        read_plugin_package_contents(
            beta_content,
            expected_digest=PluginContentDigest(beta_digest),
        ).entries
    )
    assert reread_beta.skills().declarations[0].name == "beta-skill"


def test_a_cache_refuses_a_bound_that_holds_nothing() -> None:
    """PPR-006: the bound is a number of bytes, so zero is not a bound."""

    with pytest.raises(ValueError, match="positive byte bound"):
        PluginPackageContentsCache(max_retained_bytes=0)
