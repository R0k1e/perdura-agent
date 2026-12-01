"""Structured web-tool argument models."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WebSearchArgs:
    query: str
    num_results: int = 10

    @classmethod
    def from_dict(cls, args: dict[str, Any]) -> "WebSearchArgs":
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError(
                f"WebSearchArgs.from_dict: 'query' is required, got args={args!r}"
            )
        return cls(query=query, num_results=int(args.get("num_results", 10)))
