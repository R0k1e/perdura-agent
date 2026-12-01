"""What a browser call may hand back to the Agent, and what it may not.

A read that is a str is passed through unchanged, including when it is longer
than the budget. A structured result larger than the budget raises, naming its
size, the budget and a narrower call, so the Agent's variable is either the
whole structured value or an error.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, StrictStr

BROWSER_READ_CHAR_BUDGET = 50_000
"""The most characters one browser read hands the Agent."""


def exceeds_read_budget(encoded_chars: int) -> bool:
    return encoded_chars > BROWSER_READ_CHAR_BUDGET


def oversized_read_error(*, call: str, encoded_chars: int) -> ValueError:
    """The refusal that names the size, the budget and the way out.

    Nothing large crosses to the Agent: the Host measures a structured result and
    reports only its size, and the Agent's own code raises this from it.
    """

    return ValueError(
        f"{call}: the result is {encoded_chars} characters and the budget for one "
        f"read is {BROWSER_READ_CHAR_BUDGET}. Nothing was cut. Read less: a "
        "tighter locator, count() to see how many elements match, or "
        "aria_snapshot() scoped to one element."
    )


class PageState(BaseModel):
    """What a page's synchronous attributes read, as the Host saw it after a call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: StrictStr
    viewport_size: dict[str, StrictInt] | None
    is_closed: StrictBool


class OperationReport(BaseModel):
    """What every browser call on a page or session answers besides its own value.

    A page's `url`, `viewport_size` and `is_closed()` and a session's `pages` are
    synchronous in Playwright, so they cannot make a call of their own. The Host
    puts their current values in each answer instead, and the sandbox refreshes
    the handles from it: they are current as of the last call, never fetched.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    page: PageState | None = None
    pages: tuple[StrictStr, ...] | None = None


def report_of(answer: dict[str, object]) -> OperationReport:
    """The report inside one Host answer, validated."""
    return OperationReport.model_validate(
        {key: answer[key] for key in ("page", "pages") if key in answer}
    )
