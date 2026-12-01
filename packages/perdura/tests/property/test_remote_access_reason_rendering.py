from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.contracts.dashboard.backend import (
    RemoteAccessReason,
    RemoteAccessReasonKind,
)
from perdura.infra.transport.remote_access.access import render_remote_access_reason


@given(
    kind=st.sampled_from(list(RemoteAccessReasonKind)),
    detail=st.one_of(st.none(), st.text(min_size=1).map(str.strip).filter(bool)),
)
def test_every_reason_kind_renders_and_keeps_its_evidence_verbatim(
    kind: RemoteAccessReasonKind,
    detail: str | None,
) -> None:
    rendered = render_remote_access_reason(RemoteAccessReason(kind=kind, detail=detail))

    assert rendered.strip() != ""
    if detail is None:
        return
    assert detail in rendered


@given(kind=st.sampled_from(list(RemoteAccessReasonKind)))
def test_rendering_a_kind_never_leaks_its_wire_value(
    kind: RemoteAccessReasonKind,
) -> None:
    rendered = render_remote_access_reason(RemoteAccessReason(kind=kind))

    assert kind.value not in rendered
