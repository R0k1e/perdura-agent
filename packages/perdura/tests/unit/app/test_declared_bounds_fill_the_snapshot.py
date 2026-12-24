from __future__ import annotations

from helpers.builtin_plugins import builtin_registry


def test_the_snapshot_leaves_no_placeholder() -> None:
    snapshot = builtin_registry().build_tool_docs_snapshot()
    texts: list[str] = []
    for docs in snapshot.module_docs.values():
        texts.extend((docs.prompt_summary, docs.info_doc))
    for spec in snapshot.tool_specs:
        texts.extend((spec.description, spec.signature))
    for spec in snapshot.handle_specs:
        texts.append(spec.description)
        texts.extend(method.description for method in spec.methods)
        texts.extend(description for _, description in spec.state.field_descriptions)
    leftover = [text for text in texts if "${" in text]
    assert leftover == []
