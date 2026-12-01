"""Documentation for the bare top-level `show` tool.

CAT-004: `show` is a bare top-level primitive, not a module-owned tool -- its own
contract description (`file_ops.ShowTool.contract`) is the sole first-hop and
``man("show")`` prose; this file carries only the named result Shape. The `file` module
itself dissolves: it owned exactly one file-inspection tool, so once that tool is bare
there is no longer a module left to document.
"""

from __future__ import annotations

from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.plugins.builtin.file.file_ops import ShowResult


def get_show_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return the one public result shape for `show`."""
    show_result = shape_doc_from_model(
        ShowResult,
        name="ShowResultDict",
        summary="Metadata describing what show() presented from its source.",
        descriptions={
            "type": (
                '"text" for a windowed text read, "media" for images/PDFs, '
                '"value" for a Python value minted as a mailbox observation.'
            ),
            "media_type": "Detected or caller-supplied MIME type; None for a value.",
            "filename": "Original filename when the source came from a path; None for a value.",
            "page": "1-based page number that was exposed; None for a value.",
            "page_count": (
                "Total available pages for PDFs, 1 for other files, None for a value."
            ),
            "text": (
                'Exact contiguous decoded page for type="text" or type="value", '
                "without labels or inserted omission markers; None for media."
            ),
            "offset": "Zero-based character offset of the page; None for media.",
            "limit": "Effective character page limit; None for media.",
            "total": "Complete text length; None for media.",
            "truncated": "True when text remains after this page; False otherwise.",
            "next_offset": (
                "Next zero-based character offset for the same show call, or None "
                "when this page reaches the end."
            ),
        },
        type_text={
            "type": "str",
            "media_type": "str | None",
            "filename": "str | None",
            "page": "int | None",
            "page_count": "int | None",
            "text": "str | None",
            "offset": "int | None",
            "limit": "int | None",
            "total": "int | None",
            "truncated": "bool",
            "next_offset": "int | None",
        },
    )
    return (show_result,)
