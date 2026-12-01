"""Memory availability never invents an empty accessible store."""

import pytest
from perdura.contracts.dashboard.context_memory import DashboardContextMemoryView
from perdura.primitive.identities import ContextId
from pydantic import ValidationError


@pytest.mark.parametrize("available,root", ((True, None), (False, "memory")))
def test_memory_availability_requires_its_exact_root_contract(
    available: bool, root: str | None
) -> None:
    with pytest.raises(ValidationError):
        DashboardContextMemoryView(
            context_id=ContextId("personal"),
            available=available,
            memory_root=root,
            section=None,
        )


@pytest.mark.parametrize("available,root", ((True, "memory"), (False, None)))
def test_available_empty_and_unavailable_are_distinct(
    available: bool, root: str | None
) -> None:
    view = DashboardContextMemoryView(
        context_id=ContextId("personal"),
        available=available,
        memory_root=root,
        section=None,
    )
    assert (view.available, view.memory_root) == (available, root)
