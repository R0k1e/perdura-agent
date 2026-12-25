"""``--plugin`` carries declared package sources into ``ContextCreateSpec.plugins``.

``run_command`` are the CLI's single translation
point from operator flags to the ``ContextCreateSpec`` contract (``run.py:181-306``),
the same shared contract the HTTP API accepts as a peer
(``contracts/public/context_creation.py``). This exercises that translation
directly rather than through a subprocess, and closes the loop through the
real ``ContextCreateSpec`` validator so a CLI-declared path is proven to reach the
contract in the exact absolute form the closure requires.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock

import click
import pytest
import typer
from perdura.cli.commands.run import run_command
from perdura.cli.context import CliDependencies
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.contracts.public.context_completion import (
    ContextCompletionView,
    ContextStop,
)
from perdura.contracts.public.context_creation import (
    ContextCreated,
    ContextCreateRequest,
)
from perdura.primitive.identities import ChannelId, ContextId
from returns.result import Success


def _minimal_spec_data(**overrides: object) -> dict[str, object]:
    defaults: dict[str, object] = {
        "spec": '{"mcp_servers":[]}',
        "sandbox": None,
        "approval": None,
        "non_interactive": False,
        "initial_messages": None,
        "plugins": None,
        "mcp_servers": None,
        "mcp_eager_activation": None,
        "model_id": "fake-model",
        "name": None,
        "user_timezone": None,
    }
    options = {**defaults, **overrides}
    options["plugin"] = options.pop("plugins")
    captured = []

    class Boundary:
        async def create(self, call, request, **kwargs):
            captured.append(request.spec.model_dump(mode="json"))
            return Success(
                ContextCreated(
                    context_id=ContextId("fixture-context"),
                    channel_id=ChannelId("fixture-channel"),
                    message_cursor=MessageLogCursor("fixture-cursor"),
                )
            )

        async def observe(self, call, context_id, **kwargs):
            return Success(
                ContextCompletionView(
                    context_id=context_id,
                    stop=ContextStop.COMPLETED,
                    error=None,
                    question=None,
                )
            )

        async def list_messages(self, *args, **kwargs):
            return Success(SimpleNamespace(messages=()))

    class Factory:
        @asynccontextmanager
        async def open(self, **kwargs):
            boundary = Boundary()
            yield SimpleNamespace(
                context_creation=boundary,
                context_completion=boundary,
                channels=boundary,
            )

    with TemporaryDirectory() as directory:
        dependencies = CliDependencies(
            build_provider_dependencies=MagicMock(),
            application_factory=Factory(),
            store_root=Path(directory),
            instance_explicit=False,
            remote_client_factory=MagicMock(),
            backend_server_state=MagicMock(),
        )
        assert (
            run_command(
                typer.Context(click.Command("run"), obj=dependencies),
                "onboard a vendor",
                **options,
            )
            == 0
        )
    (spec,) = captured
    return spec


def test_repeated_plugin_flags_carry_absolute_sources_in_order() -> None:
    spec_data = _minimal_spec_data(
        plugins=["/srv/skills/vendor-onboarding", "/srv/skills/bundle.zip"],
    )

    assert spec_data["plugins"] == [
        "/srv/skills/vendor-onboarding",
        "/srv/skills/bundle.zip",
    ]


def test_declared_plugin_source_reaches_the_run_spec_contract_absolute() -> None:
    spec_data = _minimal_spec_data(
        mcp_servers='[{"name": "local", "command": "mcp-server"}]',
        plugins=["/srv/skills/vendor-onboarding"],
    )

    request = ContextCreateRequest.model_validate(
        {"instructions": "onboard a vendor", "spec": spec_data}
    )

    assert request.spec.plugins == (Path("/srv/skills/vendor-onboarding"),)


def test_a_relative_declared_plugin_source_is_refused_at_the_contract() -> None:
    with pytest.raises(typer.BadParameter):
        _minimal_spec_data(mcp_servers="[]", plugins=["vendor-onboarding"])


def test_mcp_servers_alone_infers_eager_activation_true() -> None:
    """A one-shot `--mcp-servers` invocation with no eager-activation choice
    expects that server's tools to already be usable on the Agent's first
    turn, not to require a manual `mcp.connect()` turn first."""

    spec_data = _minimal_spec_data(mcp_servers="[]")

    assert spec_data["mcp_eager_activation"] is True


def test_explicit_no_eager_activation_wins_over_the_mcp_servers_inference() -> None:
    spec_data = _minimal_spec_data(
        mcp_servers="[]",
        mcp_eager_activation=False,
    )

    assert spec_data["mcp_eager_activation"] is False


def test_explicit_eager_activation_alone_is_respected_without_mcp_servers() -> None:
    """An explicit `--mcp-eager-activation` is honored on its own, independent
    of whether `--mcp-servers` was also passed."""

    spec_data = _minimal_spec_data(mcp_servers=None, mcp_eager_activation=True)

    assert spec_data["mcp_eager_activation"] is True


def test_non_interactive_flag_reaches_run_spec_contract() -> None:
    spec_data = _minimal_spec_data(non_interactive=True, mcp_servers="[]")

    request = ContextCreateRequest.model_validate(
        {"instructions": "book a room", "spec": spec_data}
    )

    assert request.spec.interaction_mode.value == "non_interactive"
