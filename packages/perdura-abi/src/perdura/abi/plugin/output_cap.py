"""The one rule for how many tokens a single model reply may use."""

from __future__ import annotations

__all__ = [
    "DEFAULT_REPLY_OUTPUT_TOKENS",
    "default_reply_output_tokens",
    "positive_token_count",
    "resolve_reply_output_tokens",
]

# A reply that degenerates into repetition writes until its provider's own
# maximum, which takes many minutes. The cap includes any reasoning tokens a
# provider counts against it; 32000 leaves room for both reasoning and a long
# program.
DEFAULT_REPLY_OUTPUT_TOKENS = 32_000


def positive_token_count(raw: object) -> int | None:
    """A positive integer given as an int or a decimal string, else None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if value > 0 else None
    return None


def default_reply_output_tokens(configured: int, model_limit: object) -> int:
    """The configured cap, lowered to the model's maximum when it states one."""
    limit = positive_token_count(model_limit)
    return configured if limit is None else min(configured, limit)


def resolve_reply_output_tokens(
    *,
    request_cap: object,
    operator_cap: object,
    configured: int,
    model_limit: object,
) -> int:
    """The request's own cap, else the model entry's, else the default.

    An output-cap retry lowers the request's own cap, and a model entry's
    `max_tokens` is the operator's explicit choice for that route; neither is
    clamped. Only the default follows the model's stated maximum."""
    for raw in (request_cap, operator_cap):
        value = positive_token_count(raw)
        if value is not None:
            return value
    return default_reply_output_tokens(configured, model_limit)
