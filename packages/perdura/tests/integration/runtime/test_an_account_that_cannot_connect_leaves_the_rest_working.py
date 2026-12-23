"""An account whose connection is refused stops neither the Host nor other work."""

from itertools import pairwise
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_context_observation import PARK_PROGRAM
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.gateway")]

_MAIN = ScriptedFeishuTransport.app_id
_OTHER = "other-application"
_REPLY = execute_python_turn("Take the message.", PARK_PROGRAM)


def _account(name: str, application: str, credential: str) -> dict[str, object]:
    return {
        "name": name,
        "enabled": True,
        "fields": {"app_id": application, "app_secret": credential},
        "account_identity": {
            "principal": application,
            "service": "https://open.feishu.cn",
        },
    }


async def _configure(host: LaneHost, key: str, *accounts: dict[str, object]) -> None:
    catalog = await host.http.get("/ui-api/v1/plugins/catalog")
    version = next(
        item["latest_version"]
        for item in catalog.json()["packages"]
        if item["name"] == "feishu"
    )
    written = await host.http.post(
        f"/ui-api/v1/plugins/feishu/{version}/config",
        json={"values": {"profiles": list(accounts)}},
        headers=headers(key, key),
    )
    assert written.status_code == 200, written.text


def _gateways(host: LaneHost) -> InstanceGatewayState:
    return host_server_state(host.app).services.runtime.state.gateways


def _failure(host: LaneHost, name: str) -> str | None:
    gateways = _gateways(host)
    (profile,) = [item for item in gateways.profiles if item.connection_name == name]
    failure = gateways.runtime_failure(profile.profile_id)
    return None if failure is None else failure.error_message


def _attempts(transport: ScriptedFeishuTransport) -> list[float]:
    return [at for application, at in transport.connections if application == _MAIN]


def _assert_spaced(attempts: list[float]) -> None:
    for failures, (before, after) in enumerate(pairwise(attempts), start=1):
        assert after - before >= SOURCE_RETRY_BACKOFF.delay(failures)


@pytest.mark.parametrize(
    "refusal",
    [
        ConnectionRefusedError("the service is unreachable"),
        PermissionError("the application was revoked"),
    ],
    ids=["unreachable", "revoked"],
)
async def test_a_host_starts_without_an_account_that_cannot_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    transport = ScriptedFeishuTransport(monkeypatch)
    # Neither account connects until the Host starts again.
    transport.refusals = {_MAIN: refusal, _OTHER: refusal}
    async with scripted_inference(tmp_path, monkeypatch, (_REPLY,) * 4):
        async with open_lane_host(tmp_path) as host:
            await _configure(
                host,
                "configure",
                _account("main", _MAIN, "synthetic-one"),
                _account("other", _OTHER, "synthetic-two"),
            )
            personal = await permitted_personal_context(host)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_gateways(host).profiles) < 2:
                    await anyio.sleep(0.05)

        del transport.refusals[_OTHER]
        transport.connections.clear()
        async with open_lane_host(tmp_path) as host:
            try:
                assert str(refusal) in (_failure(host, "main") or "")
                assert _failure(host, "other") is None
                await converse(host, personal, "Are you there?")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await transport.message("inbound", "Through the other account")
                (discovered,) = _gateways(host).im_discoveries
                assert discovered.header.account.account_identity == _OTHER
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while len(_attempts(transport)) < 3:
                        await anyio.sleep(0.05)

                # The service accepts the account again; no person is needed.
                transport.refusals.clear()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while _failure(host, "main") is not None:
                        await anyio.sleep(0.05)
                _assert_spaced(_attempts(transport))
            finally:
                transport.close()
                transport.close()


async def test_a_context_goes_on_without_an_account_that_cannot_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = ScriptedFeishuTransport(monkeypatch)
    transport.refusals[_MAIN] = PermissionError("the application was revoked")
    async with (
        scripted_inference(tmp_path, monkeypatch, (_REPLY,) * 4),
        open_lane_host(tmp_path) as host,
    ):
        try:
            await _configure(host, "one", _account("main", _MAIN, "synthetic-one"))
            personal = await permitted_personal_context(host)
            await converse(host, personal, "Hello.")
            await converse(host, personal, "Hello again.")
            assert "the application was revoked" in (_failure(host, "main") or "")
            # The first attempt belongs to the person who configured the account.
            _assert_spaced(_attempts(transport)[1:])

            transport.refusals.clear()
            await _configure(host, "two", _account("main", _MAIN, "synthetic-two"))
            await converse(host, personal, "And now?")
            assert _failure(host, "main") is None
        finally:
            transport.close()
