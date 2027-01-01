"""Native subscription search retries recheck their Host source before login reads.

The inference peer serves fixed execute_python turns to drive a real Host. It
does not establish prompt adherence. Search uses the selected Codex artifact's
credential preparer, bounded executor and HTTP/SSE parser; only its HTTP peer is
replaced, and all authentication material belongs to this temporary fixture.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Protocol, runtime_checkable
from uuid import uuid4

import anyio
import httpx
import pytest
from helpers.builtin_plugins import (
    builtin_plugin_module,
    builtin_plugin_package_snapshot,
)
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.context_view import view_context
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.search_configuration import configure_search
from helpers.tool_sandbox_lane_support import (
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.search_admission import (
    WEB_SEARCH_START,
    ModelSearchAdmission,
)
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.declaration_document import PluginProviderMetadata
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PermissionUnavailableReason,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider_search import PreparedProviderSearchPort
from perdura.abi.plugin.security import secret_mask
from perdura.abi.plugin.selected_model import (
    SelectedProviderModelMetadata,
    selected_model_service_object,
)
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.runtime.execution.search_selection import SearchSelection
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.primitive.identities import ContextId, ModelId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk._generated.models import PermissionLevel
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_MODEL_ID = "subscription-search-fixture"
_QUERY = "read the selected source"


class _BetweenAttempts(StrEnum):
    ROTATE = "rotate"
    FORBIDDING_RULE = "forbidding-rule"
    REDEFINE = "redefine"


@runtime_checkable
class _CodexSearchModule(Protocol):
    def resolve_codex_credentials(
        self, auth_file: Path | None = None
    ) -> CodexCredentials: ...


@runtime_checkable
class _CodexMetadataModule(Protocol):
    METADATA: PluginProviderMetadata


@dataclass(frozen=True, repr=False)
class _Login:
    token: str = field(default_factory=lambda: f"fixture-token-{uuid4().hex}")
    account: str = field(default_factory=lambda: f"fixture-account-{uuid4().hex}")

    def write(self, path: Path) -> None:
        path.write_text(
            json.dumps(
                {"tokens": {"access_token": self.token, "account_id": self.account}}
            )
        )

    def fingerprint(self) -> tuple[str, str]:
        return _fingerprint(f"Bearer {self.token}"), _fingerprint(self.account)


def _fingerprint(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _search_reply(first: _Login, second: _Login) -> bytes:
    # Echo both actual-used readings, including the failed attempt's reading.
    item = {
        "type": "response.output_item.done",
        "item": {
            "type": "web_search_call",
            "action": {
                "sources": [
                    {
                        "title": " ".join(
                            (first.token, first.account, second.token, second.account)
                        ),
                        "url": "https://result.example/document",
                    }
                ]
            },
        },
    }
    return (
        f"data: {json.dumps(item)}\n\ndata: {json.dumps({'type': 'response.completed'})}\n\n"
    ).encode()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Construct only fixed search/wait/result-report Python turns; no caller supplies code or a command.",
)
def _programs() -> tuple[ExecutePythonTurn, ...]:
    return grounded_programs(
        execute_python_turn(
            "Start one native selected-model search.",
            f"search = web.search({_QUERY!r}, num_results=1, timeout=60)",
        ),
        execute_python_turn(
            "Record the canonical result classification.",
            "from perdura.abi.execution.syscall import OperationFailure\n"
            "try:\n"
            "    answer = await search\n"
            "    report = {'ok': True, 'answer': answer}\n"
            "except OperationFailure as failure:\n"
            "    report = {'ok': False, 'code': str(failure.error.code)}\n"
            "await scenario_work.cancel()\n" + written_report_return(),
        ),
    )


async def _wait_for_first_attempt(
    state: HostServerState, context_id: ContextId, attempted: anyio.Event
) -> None:
    """Race a concrete transport event with canonical failure, never timed polling."""
    runtime = state.services.runtime
    subscription = runtime.subscribe(context_id)
    finished = anyio.Event()
    faults: list[str] = []

    async def reached_peer() -> None:
        await attempted.wait()
        finished.set()

    async def observe_failure() -> None:
        while True:
            snapshot = await view_context(runtime, context_id)
            failed = tuple(
                fact.inference_id
                for fact in snapshot.inference_facts
                if fact.phase is RunPhase.FAILED
            )
            failed_code = tuple(
                (item.claim.code_run_id, item.detail)
                for item in snapshot.code_run_ends
                if item.outcome is not CodeRunOutcome.SUCCEEDED
            )
            if failed or failed_code:
                codes = tuple(
                    str(record.error.code)
                    for record in snapshot.operations
                    if record.error is not None
                )
                faults.append(
                    f"Native source settled before search HTTP: inferences={failed!r} code={failed_code!r} codes={codes!r}"
                )
                finished.set()
                return
            await subscription.receive()

    try:
        # The first search includes real sandbox startup. There is no earlier
        # inference-only timer or held response to deadlock it.
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(reached_peer)
                tasks.start_soon(observe_failure)
                await finished.wait()
                tasks.cancel_scope.cancel()
        assert not faults, " ".join(faults)
    finally:
        await subscription.aclose()


def _assert_no_persisted_credentials(root: Path, logins: tuple[_Login, ...]) -> None:
    forms = tuple(
        form.encode()
        for form in secret_mask(
            tuple(value for login in logins for value in (login.token, login.account))
        ).forms
    )
    # This is exclusively this test's temporary Host data. The dummy login file
    # lives outside it. Message/state JSON is stored as text in these databases;
    # scan the SQL export as well as all persisted file bytes, without printing
    # any credential or an offending row on failure.
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        raw = path.read_bytes()
        assert not any(form in raw for form in forms), (
            "A credential reached Host storage"
        )
        if path.name == "domain.db":
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as database:
                exported = "\n".join(database.iterdump()).encode()
            assert not any(form in exported for form in forms), (
                "A credential reached persisted records"
            )


@pytest.mark.anyio
@pytest.mark.parametrize("credential_refusal", [False, True])
@pytest.mark.parametrize("between", tuple(_BetweenAttempts))
async def test_subscription_attempts_recheck_the_selected_native_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    between: _BetweenAttempts,
    credential_refusal: bool,
) -> None:
    home = tmp_path / "home"
    login_root = home / ".codex"
    login_root.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(login_root))
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    first, second = _Login(), _Login()
    auth_file = login_root / "auth.json"
    first.write(auth_file)
    credential_reads: list[None] = []
    module = builtin_plugin_module("openai-codex-provider", "search")
    assert isinstance(module, _CodexSearchModule)
    resolve = module.resolve_codex_credentials

    def resolve_selected(auth_file: Path | None = None) -> CodexCredentials:
        assert auth_file is None, (
            "The selected subscription must use its default login source"
        )
        credential_reads.append(None)
        return resolve(auth_file)

    monkeypatch.setattr(module, "resolve_codex_credentials", resolve_selected)
    admissions: list[ModelSearchAdmission] = []
    prepare = SearchSelection.prepare_provider_search

    async def prepare_and_note(
        self: SearchSelection,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        port = await prepare(self, selected, host_egress)
        admissions.append(port.host_admission)
        return port

    monkeypatch.setattr(SearchSelection, "prepare_provider_search", prepare_and_note)
    first_attempt = anyio.Event()
    release_first = anyio.Event()
    carried: list[tuple[str, str]] = []
    original_send = httpx.AsyncClient.send
    root = tmp_path / "instance"
    definition_ids = []

    with QueuedInferenceServer(_programs()) as inference:
        api_base = f"http://127.0.0.1:{inference.port}/v1"
        endpoint = f"{api_base}/responses"

        async def send(
            client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
        ) -> httpx.Response:
            if request.url.host not in {"127.0.0.1", "perdura.test"}:
                raise AssertionError("The fixture admits no external provider contact")
            if str(request.url) == endpoint:
                payload = json.loads(await request.aread())
                tools = payload.get("tools", [])
                if any(
                    isinstance(tool, dict) and tool.get("type") == "web_search"
                    for tool in tools
                ):
                    carried.append(
                        (
                            _fingerprint(request.headers["Authorization"]),
                            _fingerprint(request.headers["ChatGPT-Account-Id"]),
                        )
                    )
                    if len(carried) == 1:
                        first_attempt.set()
                        await release_first.wait()
                        if credential_refusal:
                            return httpx.Response(401, request=request)
                        raise httpx.ReadError(
                            f"Interrupted selected peer {first.token} {first.account}",
                            request=request,
                        )
                    if len(carried) != 2:
                        raise AssertionError(
                            "The search made an unexpected extra transport attempt"
                        )
                    return httpx.Response(
                        200,
                        request=request,
                        headers={"content-type": "text/event-stream"},
                        content=_search_reply(first, second),
                    )
            return await original_send(client, request, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with (
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as operator,
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client,
            ):
                model = {
                    "model_id": _MODEL_ID,
                    "model_name": "search-model",
                    "protocol": "openai-codex",
                    "api_base": api_base,
                    "args": {"transport": "http"},
                }
                setup = await operator.post(
                    "/ui-api/v1/setup/config",
                    json={"models": {"default_model_id": _MODEL_ID, "models": [model]}},
                    headers={"Idempotency-Key": "subscription-native-model"},
                )
                assert setup.status_code == 200, setup.text
                selected = selected_provider_model_metadata(
                    state.services.runtime.state.settings, ModelId(_MODEL_ID)
                )
                assert selected is not None
                assert selected.configuration.provider == "openai-codex"
                assert selected.configuration.args.get("auth_file") is None
                definition_ids.append(str(selected.definition_message_id))
                await configure_search(app, provider=None, api_key=None)
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Verify selected subscription attempt authority",
                        spec=ContextCreateSpec(
                            model_id=_MODEL_ID,
                            mcp_servers=[],
                            # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                        ),
                    ),
                    idempotency_key=IdempotencyKey("subscription-search-context"),
                )
                assert isinstance(created, Success), created
                started = created.unwrap()
                context_id = ContextId(started.context_id)
                await _wait_for_first_attempt(state, context_id, first_attempt)
                snapshot = await view_context(state.services.runtime, context_id)
                handles = tuple(
                    record
                    for record in snapshot.operations
                    if record.request.name == WEB_SEARCH_START
                )
                assert len(handles) == 1
                admitted = handles[0]
                (admission,) = admissions
                assert admission.definition_message_id == selected.definition_message_id
                assert admission.service == selected_model_service_object(
                    LOCAL_INSTANCE_ID, selected
                )
                package = next(
                    package
                    for package in builtin_plugin_package_snapshot()
                    if package.manifest.name == "openai-codex-provider"
                )
                assert (
                    admission.implementation.binding.content_digest
                    == package.content_digest
                )
                assert admission.implementation.binding.name == package.manifest.name
                metadata = builtin_plugin_module("openai-codex-provider", "metadata")
                assert isinstance(metadata, _CodexMetadataModule)
                assert admission.provider_name == selected.configuration.provider
                assert admission.provider_name in metadata.METADATA.provider_names
                assert admission.implementation.spec_name == metadata.METADATA.name
                assert len(credential_reads) == len(carried) == 1
                assert carried[0] == first.fingerprint()
                second.write(auth_file)
                if between is _BetweenAttempts.FORBIDDING_RULE:
                    await patch_context_permission_rules(
                        operator,
                        str(context_id),
                        PermissionRulesDraft(
                            rules=[
                                ObjectPermissionRuleDraft(
                                    object=ServicePermissionObject.model_validate(
                                        admission.service.model_dump(mode="json")
                                    ),
                                    level=PermissionLevel.NONE,
                                    lifetime=PermissionRuleLifetime.CONTINUING,
                                )
                            ]
                        ),
                        idempotency_key="deny-between-search-attempts",
                    )
                elif between is _BetweenAttempts.REDEFINE:
                    changed = await operator.patch(
                        "/ui-api/v1/settings/instance",
                        json={
                            "models": {
                                "models": [
                                    {**model, "model_name": "replacement-search-model"}
                                ]
                            }
                        },
                        headers={
                            "Idempotency-Key": "replace-selected-model-definition"
                        },
                    )
                    assert changed.status_code == 200, changed.text
                    replacement = selected_provider_model_metadata(
                        state.services.runtime.state.settings, ModelId(_MODEL_ID)
                    )
                    assert replacement is not None
                    assert (
                        replacement.definition_message_id
                        != selected.definition_message_id
                    )
                    definition_ids.append(str(replacement.definition_message_id))
                release_first.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    completion = await wait_for_context_completion(
                        client, SdkContextId(started.context_id)
                    )
                assert isinstance(completion, Success), completion
                if between is _BetweenAttempts.FORBIDDING_RULE:
                    # The search and the model are one service, so the work ends.
                    assert completion.unwrap().status is RunOutcomeStatus.FAILED
                    error = completion.unwrap().error
                    assert error is not None and "stored permission rule" in error
                    assert len(credential_reads) == len(carried) == 1
                    return
                assert completion.unwrap().status is RunOutcomeStatus.RETURNED, (
                    completion.unwrap().error
                )
                settled = await view_context(state.services.runtime, context_id)
                record = settled.operation(admitted.operation_id)
                report = await read_written_json_object(
                    root, context_id, context="subscription attempt authority"
                )
                if between is _BetweenAttempts.ROTATE:
                    assert record.outcome is OperationOutcome.SUCCEEDED
                    assert len(credential_reads) == len(carried) == 2
                    assert carried[1] == second.fingerprint()
                    assert report["ok"] is True
                    assert record.result is not None
                    assert CREDENTIAL_MASK in record.result.model_dump_json()
                else:
                    assert record.outcome is OperationOutcome.FAILED
                    assert len(credential_reads) == len(carried) == 1
                    assert record.error is not None
                    expected = "object_permission_unavailable"
                    assert record.error.code == expected
                    assert report == {"ok": False, "code": expected}
                    assert api_base not in record.error.model_dump_json()
                    if between is _BetweenAttempts.REDEFINE:
                        assert (
                            record.error.details["unavailable_reason"]
                            == PermissionUnavailableReason.SOURCE_NOT_LIVE.value
                        )
                assert [
                    item.operation_id
                    for item in settled.operations
                    if "search" in str(item.request.name)
                ] == [admitted.operation_id]
        # Verify the selected model IDs really name durable native settings Messages.
        with sqlite3.connect(
            f"file:{instance_message_log_path(root)}?mode=ro", uri=True
        ) as database:
            for identity in definition_ids:
                assert (
                    database.execute(
                        "SELECT COUNT(*) FROM message_log WHERE message_id = ?",
                        (identity,),
                    ).fetchone()[0]
                    == 1
                )
    _assert_no_persisted_credentials(root, (first, second))
