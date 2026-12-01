from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    contains_secret_reference,
    secret_mask,
    secret_placeholder,
    substitute_secret_references,
)

# Each secret's stored value: what the Host sends and no Step may read back.
STORED_VALUES = {"alpha": "stored-for-alpha", "beta": "stored for/beta?"}

_plain_text = st.text(
    alphabet=st.characters(blacklist_characters="$", blacklist_categories=("Cs",)),
    max_size=12,
).filter(lambda text: not any(value in text for value in STORED_VALUES.values()))
_names = st.sampled_from(sorted(STORED_VALUES))


@st.composite
def _leaf(draw: st.DrawFn) -> tuple[object, object]:
    """One leaf as (what the Step wrote, what the Host must send)."""

    form = draw(st.sampled_from(("plain", "object", "text", "number")))
    if form == "number":
        number = draw(st.integers(-5, 5))
        return number, number
    if form == "plain":
        text = draw(_plain_text)
        return text, text
    name = draw(_names)
    if form == "object":
        return OpaqueSecretRef(name=name).model_dump(mode="json"), STORED_VALUES[name]
    prefix = draw(_plain_text)
    return f"{prefix}{secret_placeholder(name)}", f"{prefix}{STORED_VALUES[name]}"


def _arguments() -> st.SearchStrategy[tuple[object, object]]:
    def extend(
        children: st.SearchStrategy[tuple[object, object]],
    ) -> st.SearchStrategy[tuple[object, object]]:
        as_list = st.lists(children, max_size=3).map(
            lambda pairs: ([pair[0] for pair in pairs], [pair[1] for pair in pairs])
        )
        as_dict = st.dictionaries(_plain_text, children, max_size=3).map(
            lambda pairs: (
                {key: pair[0] for key, pair in pairs.items()},
                {key: pair[1] for key, pair in pairs.items()},
            )
        )
        return as_list | as_dict

    return st.recursive(_leaf(), extend, max_leaves=8)


@given(_arguments())
def test_every_reference_becomes_its_value_and_nothing_else_changes(
    pair: tuple[object, object],
) -> None:
    written, expected = pair

    substituted = substitute_secret_references(
        written, resolve=STORED_VALUES.__getitem__
    )

    assert substituted.value == expected
    assert not contains_secret_reference(substituted.value)
    assert set(substituted.credentials) <= set(STORED_VALUES.values())
    assert contains_secret_reference(written) == bool(substituted.credentials)


@given(_arguments(), _plain_text)
def test_the_mask_leaves_no_substituted_value_in_what_comes_back(
    pair: tuple[object, object], around: str
) -> None:
    written, _expected = pair
    substituted = substitute_secret_references(
        written, resolve=STORED_VALUES.__getitem__
    )
    mask = secret_mask(substituted.credentials)
    echoed = {"echo": substituted.value, "text": f"{around}{substituted.value!r}"}

    masked = mask.json(echoed)

    for stored_value in substituted.credentials:
        assert stored_value not in repr(masked)
    if not substituted.credentials:
        assert masked == echoed
