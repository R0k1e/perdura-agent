"""Configure real search metadata and grants through an isolated Host."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import anyio
import httpx
from fastapi import FastAPI
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    SecretBindingPermissionObject,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.selected_model import selected_model_service_object
from perdura.abi.plugin.web_search_configuration import web_search_api_key_env
from perdura.app.configured_search_service import select_configured_search_service
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.plugins.builtin.web.config_provider import WebSearchPluginConfigProvider
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreated

from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_app import http_app_token
from helpers.queued_inference import QueuedInferenceServer
from helpers.tool_sandbox_lane_support import patch_context_permission_rules


async def configure_search(
    app: FastAPI, *, provider: WebSearchProvider | None, api_key: str | None
) -> PermissionRulesDraft:
    """Write the actual ancestor source before a new Context freezes it."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://perdura.test",
        headers={"Authorization": f"Bearer {http_app_token(app)}"},
    ) as http:
        personal = await http.get("/ui-api/v1/personal-context")
        assert personal.status_code == 200, personal.text
        personal_id = str(personal.json()["context_id"])
        settings_path = f"/ui-api/v1/contexts/{personal_id}/settings"
        if api_key is not None:
            if provider is None:
                raise ValueError(
                    "A keyed search fixture requires its selected provider"
                )
            settings = await http.get(settings_path)
            assert settings.status_code == 200, settings.text
            bound = await http.patch(
                f"/ui-api/v1/contexts/{personal_id}/secrets/{web_search_api_key_env(provider)}",
                json={
                    "expected_revision": settings.json()["revision"],
                    "decision": "bind",
                    "value": api_key,
                },
                headers={"Idempotency-Key": "fixture-search-key"},
            )
            assert bound.status_code == 200, bound.text
        config_path = f"/ui-api/v1/contexts/{personal_id}/plugins/tool-web/config"
        current = await http.get(config_path)
        assert current.status_code == 200, current.text
        configured = await http.patch(
            config_path,
            json={
                "expected_revision": current.json()["revision"],
                "values": {"providers": [] if provider is None else [provider.value]},
                "removals": [],
            },
            headers={"Idempotency-Key": "fixture-search-provider"},
        )
        assert configured.status_code == 200, configured.text
    if provider is None or api_key is None:
        # The actual driver must judge active-model and missing-binding routes.
        return PermissionRulesDraft()
    runtime = host_server_state(app).services.runtime
    personal_state = await view_context(runtime, ContextId(personal_id))
    if personal_state.record.parent_context_id is not None:
        raise ValueError("The actual Personal Context must own the fixture source")
    lineage = ContextLineage(nodes=(personal_state.record,))
    instance = runtime.state
    configuration = resolve_context(
        lineage,
        defaults=instance_execution_settings_with_origin(
            instance.settings, plugin_configurations=instance.plugins.configurations
        ),
    )
    selected = select_configured_search_service(
        configuration,
        lineage=lineage,
        instance=instance,
        inheritance_units=WebSearchPluginConfigProvider().inheritance_units(),
    )
    if selected is None or selected.provider is not provider:
        raise ValueError("The actual configured search source differs from the fixture")
    return PermissionRulesDraft(
        rules=[
            ObjectPermissionRuleDraft(
                object=ServicePermissionObject.model_validate(
                    selected.target.model_dump(mode="json")
                ),
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.TASK,
            ),
            ObjectPermissionRuleDraft(
                object=SecretBindingPermissionObject.model_validate(
                    secret_binding_object(
                        LOCAL_INSTANCE_ID, selected.credential
                    ).model_dump(mode="json")
                ),
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.TASK,
            ),
        ]
    )


@asynccontextmanager
async def configured_search_context(
    app: FastAPI,
    inference: QueuedInferenceServer,
    *,
    provider: WebSearchProvider | None = None,
    api_key: str | None = None,
) -> AsyncIterator[Callable[[ContextCreated], Awaitable[None]]]:
    """Hold the same server's first response until actual-target grants commit."""
    rules = await configure_search(app, provider=provider, api_key=api_key)
    inference.hold_first_response()

    async def authorize(created: ContextCreated) -> None:
        actual_rules = rules
        if provider is None:
            requested = await anyio.to_thread.run_sync(
                inference.first_response_requested.wait, 15.0
            )
            if not requested:
                raise TimeoutError("The actual Agent did not reach its first response")
            runtime = host_server_state(app).services.runtime
            snapshot = await view_context(runtime, ContextId(str(created.context_id)))
            admitted = snapshot.inferences
            if len(admitted) != 1:
                raise ValueError(
                    "The newly admitted search Context must have one actual Inference"
                )
            (inference_admission,) = admitted
            model_id = (
                inference_admission.model_id
                or snapshot.configuration_of(
                    inference_admission
                ).settings.default_model_id
            )
            if model_id is None:
                raise ValueError("The actual search Inference has no selected model")
            selected = selected_provider_model_metadata(
                runtime.state.settings, model_id
            )
            if selected is None:
                raise ValueError("The actual selected model definition is absent")
            target = selected_model_service_object(LOCAL_INSTANCE_ID, selected)
            service_rule = ObjectPermissionRuleDraft(
                object=ServicePermissionObject.model_validate(
                    target.model_dump(mode="json")
                ),
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.TASK,
            )
            model_rules = [service_rule]
            if selected.api_key_binding is not None:
                model_rules.append(
                    ObjectPermissionRuleDraft(
                        object=SecretBindingPermissionObject.model_validate(
                            secret_binding_object(
                                LOCAL_INSTANCE_ID, selected.api_key_binding
                            ).model_dump(mode="json")
                        ),
                        level=PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.TASK,
                    )
                )
            actual_rules = PermissionRulesDraft(rules=model_rules)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as http:
            await patch_context_permission_rules(
                http,
                str(created.context_id),
                actual_rules,
                idempotency_key=f"fixture-search-rules:{created.context_id}",
            )

    try:
        yield authorize
    finally:
        inference.release_first_response()
