"""Main-content extraction behind ``web.request(markdown=True)``: the module that loads trafilatura.

``http_request`` names this module by reference and the Host resolves it the
first time a response is extracted, so registering the plugin does not load
the extractor.
"""

from __future__ import annotations

import trafilatura


def page_markdown(html: str, *, url: str) -> tuple[str, str | None] | None:
    """The main content of one HTML page as Markdown and its title.

    Returns ``None`` when the page has no main content to extract, which is
    what a page assembled by scripts yields. Headings, paragraphs, lists,
    tables and links are kept.
    """

    tree = trafilatura.load_html(html)
    if tree is None:
        return None
    title = trafilatura.extract_metadata(tree, default_url=url)
    extracted = trafilatura.extract(
        tree,
        url=url,
        output_format="markdown",
        include_tables=True,
        include_links=True,
        include_formatting=True,
    )
    if extracted is None or not extracted.strip():
        return None
    return extracted, (title.title if title is not None and title.title else None)


__all__ = ["page_markdown"]
