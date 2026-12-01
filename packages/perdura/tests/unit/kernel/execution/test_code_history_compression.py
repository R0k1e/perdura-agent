from __future__ import annotations

import pytest
from perdura.kernel.execution.code_history_compression import (
    canonicalize_code_history_compression_code,
    code_history_compression_text,
)


def test_canonicalizer_accepts_only_one_non_empty_plain_string_assignment() -> None:
    canonicalize_code_history_compression_code(
        'compressed_code_history = ("Steps 0-7: " "initialized state")'
    )

    assert (
        code_history_compression_text(
            'compressed_code_history = "Steps 0-7: initialized state"'
        )
        == "Steps 0-7: initialized state"
    )


@pytest.mark.parametrize(
    "code",
    (
        "other = 'text'",
        "compressed_code_history = ''",
        "compressed_code_history = build_index()",
        "compressed_code_history = 'ok'\nother = 1",
    ),
)
def test_canonicalizer_rejects_other_namespace_or_executable_behavior(
    code: str,
) -> None:
    with pytest.raises(ValueError):
        canonicalize_code_history_compression_code(code)
    with pytest.raises(ValueError):
        code_history_compression_text(code)
