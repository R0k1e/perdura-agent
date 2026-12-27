"""A third party's prepared provider search, taken as far as `v0.1.4` let it go."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, first_turn_ends
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.search_configuration import configure_search
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    SecretBindingPermissionObject,
    ServicePermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.selected_model import selected_model_service_object
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

pytestmark = pytest.mark.anyio

_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "v0_1_4_plugins"
    / "probe_provider_search"
)
_WAYS = ("unbound", "own_call", "own_handle", "search_handle")


async def test_a_third_party_prepares_a_provider_search_and_cannot_send_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`v0.1.4` refused every way before a request; the product's own search runs."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store = tmp_path / "instance"
    probe = execute_python_turn(
        "Try to send a prepared provider search.",
        f"""
import json
from pathlib import Path

report = {{}}
for way in {_WAYS!r}:
    report[way] = await probe_provider_search(way)
found = await web.search("the product's own search", timeout=30)
report["product"] = [row["url"] for row in dict(found)["results"]]
Path("report.json").write_text(json.dumps(report), encoding="utf-8")
""",
    )
    async with (
        scripted_inference(
            store,
            monkeypatch,
            ("Ready.", probe, "Done."),
            provider="responses",
            api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
            model_name="gpt-5.4",
        ) as inference,
        open_lane_host(store) as host,
    ):
        await configure_search(host.app, provider=None, api_key=None)
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Probe the prepared provider search of v0.1.4.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID, mcp_servers=[], plugins=[_FIXTURE]
                    ),
                ),
                idempotency_key=IdempotencyKey("v014-provider-search-port"),
            )
        ).unwrap()
        context_id = ContextId(str(created.context_id))
        await first_turn_ends(host, str(context_id))
        runtime = host_server_state(host.app).services.runtime
        model = selected_provider_model_metadata(
            runtime.state.settings, SCRIPTED_MODEL_ID
        )
        assert model is not None and model.api_key_binding is not None
        await patch_context_permission_rules(
            host.http,
            str(context_id),
            PermissionRulesDraft(
                rules=[
                    ObjectPermissionRuleDraft(
                        object=permitted,
                        level=PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.TASK,
                    )
                    for permitted in (
                        ServicePermissionObject.model_validate(
                            selected_model_service_object(
                                LOCAL_INSTANCE_ID, model
                            ).model_dump(mode="json")
                        ),
                        SecretBindingPermissionObject.model_validate(
                            secret_binding_object(
                                LOCAL_INSTANCE_ID, model.api_key_binding
                            ).model_dump(mode="json")
                        ),
                    )
                ]
            ),
            idempotency_key="permit-the-provider-search",
        )
        await converse(host, str(context_id), "Run the probe.")
        view = await view_context(runtime, context_id)
        faults = [end.traceback for end in view.code_run_ends if end.traceback]
        assert not faults, faults
        sent = [str(request) for request in inference.search_requests]

    report = json.loads(
        (context_store_root(store, context_id) / "workspace" / "report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report.pop("product") == ["https://search.example/result"]
    assert set(report) == set(_WAYS)
    assert not [way for way, answer in report.items() if answer["sent"]], report
    assert report["own_call"]["reached"] == "bind", report
    assert len(sent) == 1 and "the product's own search" in sent[0]
