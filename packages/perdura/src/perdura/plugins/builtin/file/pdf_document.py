"""PDF reading behind `file.show`: this plugin's one module that loads pypdfium2.

`FileResource` names this module by reference and the Host resolves it the
first time a PDF is shown, so registering the plugin does not load the SDK.
"""

from __future__ import annotations

import pypdfium2 as pdfium


def pdf_page_count(raw: bytes, filename: str) -> int:
    document = pdfium.PdfDocument(raw)
    try:
        page_count = len(document)
        if page_count == 0:
            raise ValueError(f"PDF has no pages: filename={filename!r}")
        return page_count
    finally:
        document.close()


__all__ = ["pdf_page_count"]
