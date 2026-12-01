"""Query segmentation behind memory search: this plugin's module that loads jieba.

`LLMWikiStore.search` names this module by reference and the Host resolves it
the first time a query is searched, so registering the plugin does not load
the segmenter.
"""

from __future__ import annotations

import logging
import warnings

with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore", message="invalid escape sequence", category=SyntaxWarning
    )
    import jieba

# The store resolves this module in a worker. Import publication happens after
# the default dictionary is ready, so simultaneous first searches share it.
jieba.setLogLevel(logging.WARNING)
jieba.initialize()


def segment_query_terms(query: str) -> tuple[str, ...]:
    """Segment one query into case-folded search terms, order preserved.

    Word boundaries do not exist in CJK text, so the query is cut by a
    dictionary segmenter rather than split on whitespace. Punctuation and
    separator tokens the segmenter emits carry no subject and are dropped.
    """

    terms: dict[str, None] = {}
    for token in jieba.cut_for_search(query):
        term = token.strip().casefold()
        if not term or not any(character.isalnum() for character in term):
            continue
        terms.setdefault(term, None)
    return tuple(terms)


__all__ = ["segment_query_terms"]
