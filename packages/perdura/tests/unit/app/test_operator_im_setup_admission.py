"""A Context setup worker cannot acquire an operator source from other planes."""

from time import time

import pytest
from helpers.context_plugin_services import _call, _harness
from perdura.abi.plugin.gateway import IMSetupSessionStartRequest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.contracts.dashboard.context_plugins import ContextPluginConfigPatchRequest
from perdura.primitive.identities import ContextId, PluginName
from returns.result import Failure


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


@pytest.mark.anyio
async def test_a_context_whose_owner_failed_takes_no_account_and_no_secret(
    tmp_path, monkeypatch
):
    service, runtime, backend, _materializer = _harness(tmp_path)
    leaf = ContextId("leaf")
    runtime.failed.add(leaf)
    with pytest.raises(ContextRuntimeUnavailableError):
        await service.admit_operator_im_setup(
            _call("setup"),
            IMSetupSessionStartRequest(
                platform="sample", name="main", owner=IMProfileOwner.context(leaf)
            ),
            "sample:main:session",
            time() + 30,
        )
    written = []
    monkeypatch.setattr(backend, "set", lambda *write: written.append(write))
    refused = await service.patch(
        _call("configure"),
        leaf,
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0, values={"token": "new-credential"}
        ),
    )
    assert isinstance(refused, Failure)
    assert written == []
    assert runtime.commands == []
