from __future__ import annotations

import copy
from dataclasses import dataclass, field

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_variables_section,
)
from perdura.kernel.execution.value_fingerprint import value_fingerprint

_JSON_LIKE = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False)
    | st.text(max_size=8),
    lambda children: st.lists(children, max_size=4)
    | st.dictionaries(st.text(max_size=4), children, max_size=4),
    max_leaves=12,
)


@given(_JSON_LIKE)
def test_a_deep_copy_fingerprints_the_same(value: object) -> None:
    assert value_fingerprint(copy.deepcopy(value)) == value_fingerprint(value)


@given(_JSON_LIKE)
def test_a_change_past_any_excerpt_changes_the_fingerprint(value: object) -> None:
    before = {"padding": "x" * 5_000, "tail": value}
    after = {"padding": "x" * 5_000, "tail": [value]}

    assert value_fingerprint(after) != value_fingerprint(before)


def test_insertion_order_does_not_matter_for_equal_dicts_and_sets() -> None:
    assert value_fingerprint({"a": 1, "b": 2}) == value_fingerprint({"b": 2, "a": 1})
    assert value_fingerprint({"a", "b", "c"}) == value_fingerprint({"c", "b", "a"})


def test_sharing_a_member_does_not_differ_from_holding_two_equal_members() -> None:
    shared = ["member"]

    assert value_fingerprint([shared, shared]) == value_fingerprint(
        [["member"], ["member"]]
    )


def test_the_type_of_a_container_and_of_a_number_is_part_of_the_value() -> None:
    assert value_fingerprint([1, 2]) != value_fingerprint((1, 2))
    assert value_fingerprint([1]) != value_fingerprint([1.0])
    assert value_fingerprint("1") != value_fingerprint(1)
    assert value_fingerprint(b"1") != value_fingerprint(bytearray(b"1"))


def test_a_cycle_is_fingerprinted() -> None:
    cyclic: list[object] = [1]
    cyclic.append(cyclic)
    other: list[object] = [2]
    other.append(other)

    assert value_fingerprint(cyclic) != value_fingerprint(other)


def test_a_value_too_deep_to_walk_is_known_by_its_type() -> None:
    def nested(innermost: int) -> list[object]:
        deep: list[object] = [innermost]
        for _ in range(200_000):
            deep = [deep]
        return deep

    assert value_fingerprint(nested(1)) == value_fingerprint(nested(2))


@dataclass
class _Record:
    rows: list[int] = field(default_factory=list)


def test_an_object_is_compared_through_its_pickle() -> None:
    assert value_fingerprint(_Record([1])) == value_fingerprint(_Record([1]))
    assert value_fingerprint(_Record([1])) != value_fingerprint(_Record([2]))


class _Unpicklable:
    def __init__(self, value: int) -> None:
        self.value = value

    def __reduce__(self) -> object:
        raise TypeError("this object does not pickle")


def test_an_object_that_does_not_pickle_is_known_by_its_type() -> None:
    assert value_fingerprint(_Unpicklable(1)) == value_fingerprint(_Unpicklable(2))
    assert value_fingerprint(_Unpicklable(1)) != value_fingerprint(object())


def test_a_recorded_fingerprint_does_not_reach_the_rendered_variables() -> None:
    variable = AgentDataPlaneVariable(
        public_path="analysis",
        value_type="dict",
        bounded_value_excerpt="{'a': 1}",
        estimated_bytes=8,
    )

    def rendered(row: AgentDataPlaneVariable) -> str:
        return render_variables_section(
            AgentDataPlaneNamespaceObservation(
                functions=(),
                handles=(),
                variables=(row,),
                variable_memory_total_bytes=8,
            )
        )

    assert rendered(
        variable.model_copy(update={"value_fingerprint": value_fingerprint({"a": 1})})
    ) == rendered(variable)
