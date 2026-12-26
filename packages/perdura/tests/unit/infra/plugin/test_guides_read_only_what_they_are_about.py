"""Rows are read for Plugin guides only when a guide is about the input."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS, post
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.app.plugin_host.registry_contracts import PluginPackage
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.plugin.message_guides import PluginMessageGuides
from perdura.kernel.messaging.rows import RowPage, StoredRow
from perdura.primitive.identities import MessageId, PluginContentDigest

pytestmark = pytest.mark.anyio

_DIGEST = PluginContentDigest("a" * 64)
_POSTED = "communication.message_posted"


def _record_kinds_asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The kind of every read from now on, also of one that finds nothing."""

    asked: list[str] = []
    get, select = SQLiteRows.get, SQLiteRows.select

    def got(rows: SQLiteRows, kind: str, key: str) -> StoredRow | None:
        asked.append(kind)
        return get(rows, kind, key)

    def selected(rows: SQLiteRows, kind: str, page: RowPage) -> Iterable[StoredRow]:
        asked.append(kind)
        return select(rows, kind, page)

    monkeypatch.setattr(SQLiteRows, "get", got)
    monkeypatch.setattr(SQLiteRows, "select", selected)
    return asked


def _package(*targets: str) -> PluginPackage:
    return PluginPackage(
        manifest=PluginManifest.model_validate(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "orders",
                "version": "0.1.0",
                "description": "Orders.",
            }
        ),
        root=Path("orders"),
        content=b"",
        content_digest=_DIGEST,
        declarations=PluginDeclarationDocument(
            content_digest=_DIGEST,
            message_guides=(
                PluginMessageGuideSurfaceDocument(
                    contributions=tuple(
                        PluginMessageGuideDocument(
                            target=parse_message_name(target),
                            contributor_id=target,
                            contributor=PluginCallableReference(
                                module="dev.perdura/plugin.py", attribute="guide"
                            ),
                            injection_rule="Says how an order is answered.",
                        )
                        for target in targets
                    )
                ),
            ),
        ),
    )


@pytest.mark.parametrize(
    ("packages", "read", "given"),
    [
        ((), [], 0),
        ((_package(),), [], 0),
        ((_package("plugin.orders.tool_result"),), ["message"], 0),
        (
            (_package(_POSTED),),
            ["message", "endpoint", "namespace_view", "work_item"],
            1,
        ),
    ],
    ids=["no-package", "no-guide", "guide-on-another-message", "guide-on-the-input"],
)
async def test_only_a_guide_on_the_input_reads_the_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packages: tuple[PluginPackage, ...],
    read: list[str],
    given: int,
) -> None:
    store = await open_context_store(
        tmp_path / "context.sqlite3", *CONVERSATION_ROWS, post("seven chairs").message
    )
    asked = _record_kinds_asked(monkeypatch)

    found = await store.read(
        lambda rows: PluginMessageGuides().read_inputs(
            rows, (None, MessageId("seven chairs")), packages
        )
    )

    assert asked == read
    assert len(found.messages) == given
    assert bool(found.endpoint_authorities) is bool(given)
