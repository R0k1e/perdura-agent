"""A Context setup worker cannot acquire an operator source from other planes."""

from time import time

import pytest
from helpers.context_plugin_services import _call, _harness
from perdura.abi.plugin.gateway import IMSetupSessionStartRequest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.primitive.identities import ContextId


@pytest.mark.anyio
@pytest.mark.parametrize("untrusted", ("missing_principal", "host_worker"))
async def test_context_setup_refuses_a_source_without_operator_ingress(
    tmp_path, untrusted
):
    service, runtime, _backend, _materializer = _harness(tmp_path)
    call = _call("setup-source")
    source = call.call.model_copy(
        update={"principal_id": None}
        if untrusted == "missing_principal"
        else {"source_plane": BoundarySourcePlane.HOST}
    )
    with pytest.raises(ContextAccessDenied, match="operator ingress"):
        await service.admit_operator_im_setup(
            call.model_copy(update={"call": source}),
            IMSetupSessionStartRequest(
                platform="email",
                name="vendor",
                owner=IMProfileOwner.context(ContextId("leaf")),
            ),
            "email:vendor:source-probe",
            time() + 30,
        )
    assert runtime.commands == []
    assert runtime.states[ContextId("leaf")].record.revision == 0
