"""Open the production Instance-only command composition for persistence tests."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle

from helpers.config_service import build_test_bootstrap_config


@asynccontextmanager
async def open_instance_administration(
    instance_root: Path,
) -> AsyncIterator[InstanceLifecycle]:
    async with DefaultApplicationServicesFactory().open_settings_command(
        config=build_test_bootstrap_config(), store_root=instance_root
    ) as services:
        runtime = services.runtime
        if not isinstance(runtime, InstanceLifecycle):
            raise TypeError("Instance administration must use the actual lifecycle")
        yield runtime
