from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.abi.plugin.provider import ReasoningEffort
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
    ValidationBoundaryError,
)
from perdura.app.application_services import ApplicationServices
from perdura.app.provider_configuration import ProviderSetRequest
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.contracts.config.models import ModelEntryPatch, ModelEntryView
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ModelId, PrincipalId, RequestId
from returns.result import Failure

_TEST_API_KEY = "test-provider-key"  # pragma: allowlist secret


def _query_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId(uuid4().hex),
        principal_id=PrincipalId("provider-test"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _mutation_context(key: str) -> MutationCallContext:
    return MutationCallContext(
        call=_query_context(),
        idempotency_key=IdempotencyKey(key),
    )


@pytest.mark.anyio
async def test_provider_settings_and_secret_binding_replay_across_application_reopen(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    request = ProviderSetRequest(
        model_entry=ModelEntryPatch(
            protocol="openai",
            model_name="gpt-test",
            model_id="primary",
            api_base="https://provider.invalid/v1",
            api_key=_TEST_API_KEY,
        ),
        make_default=True,
    )

    async with factory.open(
        config=None,
        store_root=store_root,
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as first:
        result = await first.provider_configuration.set_provider(
            _mutation_context("provider-primary"), request
        )
        repeated = await first.provider_configuration.set_provider(
            _mutation_context("provider-primary"), request
        )

        assert result == repeated
        assert result.unwrap().default_model_id == "primary"

    async with factory.open(
        config=None,
        store_root=store_root,
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as reopened:
        replayed = await reopened.provider_configuration.set_provider(
            _mutation_context("provider-primary"), request
        )
        assert replayed.unwrap().default_model_id == "primary"


@pytest.mark.anyio
async def test_provider_configuration_rejects_unknown_and_incomplete_requests(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=None,
        store_root=tmp_path / "instance",
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as application:
        requests = (
            ProviderSetRequest(
                model_entry=ModelEntryPatch(
                    model_id="default", protocol=" ", model_name="x"
                )
            ),
            ProviderSetRequest(
                model_entry=ModelEntryPatch(
                    model_id="default", protocol="openai", model_name=" "
                )
            ),
            ProviderSetRequest(
                model_entry=ModelEntryPatch(
                    model_id="default", protocol="missing", model_name="x"
                )
            ),
            ProviderSetRequest(
                model_entry=ModelEntryPatch(
                    model_id="default", protocol="openai", model_name="x"
                )
            ),
        )
        for index, request in enumerate(requests):
            result = await application.provider_configuration.set_provider(
                _mutation_context(f"invalid-provider-{index}"), request
            )
            assert isinstance(result, Failure)
            assert isinstance(result.failure(), ValidationBoundaryError)

        configuration = application.provider_configuration.list_configuration(
            _query_context()
        ).unwrap()
        assert any(
            descriptor.name == "openai" for descriptor in configuration.providers
        )


@pytest.mark.anyio
async def test_provider_configuration_rejects_a_custom_base_url_the_protocol_does_not_support(
    tmp_path: Path,
) -> None:
    """ACE-006: claude-code's capability declares `supports_custom_base_url=False`
    (it has no `api_base` consumption at all), so configuring one must be a
    rejected request, not a silently-ignored field."""
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=None,
        store_root=tmp_path / "instance",
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as application:
        request = ProviderSetRequest(
            model_entry=ModelEntryPatch(
                model_id="default",
                protocol="claude-code",
                model_name="sonnet",
                api_base="https://example.invalid",
                # Bypasses the separate local-subscription-login gate, which
                # runs before the capability check this test targets.
                args={"auth_file": str(tmp_path / "claude-auth.json")},
            )
        )

        result = await application.provider_configuration.set_provider(
            _mutation_context("claude-code-api-base-rejected"), request
        )

        assert isinstance(result, Failure)
        assert isinstance(result.failure(), ValidationBoundaryError)


def _primary_model(services: ApplicationServices) -> ModelEntryView:
    listed = services.provider_configuration.list_configuration(
        _query_context()
    ).unwrap()
    assert listed.default_model_id == ModelId("primary")
    assert len(listed.models) == 1
    return listed.models[0]


@pytest.mark.anyio
async def test_provider_field_merges_keep_explicit_values_and_a_reread_does_not_rewrite(
    tmp_path: Path,
) -> None:
    """Field merges follow `model_fields_set`, including explicit empties.

    A patch that sets only reasoning effort carries no API key and leaves
    every other stored field intact. Explicit zeros, an empty api_base,
    stream false, and context_window 1 are stored as given rather than
    replaced by defaults. An explicit reasoning_effort of None clears a
    stored effort. Listing the record again, including across reopen, does
    not change it.
    """

    store_root = tmp_path / "instance"
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    created = ModelEntryPatch(
        model_id=ModelId("primary"),
        protocol="openai",
        model_name="gpt-5.4",
        api_base="https://provider.invalid/v1",
        api_key=_TEST_API_KEY,
        stream=True,
        context_window=400_000,
        input_price_per_1m=2.5,
        output_price_per_1m=15.0,
        args={"max_tokens": 8192},
        reasoning_effort=ReasoningEffort.HIGH,
    )
    effort_only = ModelEntryPatch(
        model_id=ModelId("primary"),
        reasoning_effort=ReasoningEffort.XHIGH,
    )
    assert effort_only.model_fields_set == {"model_id", "reasoning_effort"}
    explicit_values = ModelEntryPatch(
        model_id=ModelId("primary"),
        api_base="",
        stream=False,
        # Smallest in-domain window: ModelEntryPatch rejects a non-positive
        # value, so 1 is the probe that must not collapse to the default.
        context_window=1,
        input_price_per_1m=0.0,
        output_price_per_1m=0.0,
    )
    assert {
        "api_base",
        "stream",
        "context_window",
        "input_price_per_1m",
        "output_price_per_1m",
    } <= explicit_values.model_fields_set
    cleared_effort = ModelEntryPatch(
        model_id=ModelId("primary"),
        reasoning_effort=None,
    )
    assert "reasoning_effort" in cleared_effort.model_fields_set
    assert cleared_effort.reasoning_effort is None

    async with factory.open(
        config=None,
        store_root=store_root,
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        created_result = await services.provider_configuration.set_provider(
            _mutation_context("field-merge-create"),
            ProviderSetRequest(model_entry=created, make_default=True),
        )
        assert created_result.unwrap().default_model_id == "primary"
        expected = ModelEntryView(
            model_id=ModelId("primary"),
            model_name="gpt-5.4",
            protocol="openai",
            api_base="https://provider.invalid/v1",
            api_key_ref="PERDURA_MODEL_PRIMARY_API_KEY",  # pragma: allowlist secret
            stream=True,
            context_window=400_000,
            input_price_per_1m=2.5,
            output_price_per_1m=15.0,
            args={"max_tokens": 8192},
            reasoning_effort=ReasoningEffort.HIGH,
        )
        assert _primary_model(services) == expected

        effort_result = await services.provider_configuration.set_provider(
            _mutation_context("field-merge-effort"),
            ProviderSetRequest(model_entry=effort_only),
        )
        assert effort_result.unwrap().model_id == "primary"
        expected = expected.model_copy(
            update={"reasoning_effort": ReasoningEffort.XHIGH}
        )
        assert _primary_model(services) == expected

        explicit_result = await services.provider_configuration.set_provider(
            _mutation_context("field-merge-explicit"),
            ProviderSetRequest(model_entry=explicit_values),
        )
        assert explicit_result.unwrap().model_id == "primary"
        expected = expected.model_copy(
            update={
                "api_base": "",
                "stream": False,
                "context_window": 1,
                "input_price_per_1m": 0.0,
                "output_price_per_1m": 0.0,
            }
        )
        assert _primary_model(services) == expected

        cleared_result = await services.provider_configuration.set_provider(
            _mutation_context("field-merge-clear-effort"),
            ProviderSetRequest(model_entry=cleared_effort),
        )
        assert cleared_result.unwrap().model_id == "primary"
        expected = expected.model_copy(update={"reasoning_effort": None})
        assert _primary_model(services) == expected
        assert _primary_model(services) == expected

    async with factory.open(
        config=None,
        store_root=store_root,
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as reopened:
        assert _primary_model(reopened) == expected
