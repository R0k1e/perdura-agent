"""`LocalRuntimeQueryAdapter.account_usage` forwards the structured windows
field it receives from `read_account_usage` into the Dashboard-facing
`DashboardRuntimeAccountUsageView` -- the exact construction site where an
account usage window keeps its number -- without
re-deriving anything from the rendered `lines` prose.
"""

from __future__ import annotations

import perdura.infra.runtime.config.runtime_queries as runtime_queries
from perdura.infra.runtime.config.account_usage import (
    AccountUsageAccessMode,
    AccountUsageSettingsView,
    AccountUsageWindow,
)
from perdura.infra.runtime.config.runtime_queries import LocalRuntimeQueryAdapter


async def test_account_usage_forwards_structured_windows_from_the_settings_view(
    monkeypatch,
) -> None:
    fake_view = AccountUsageSettingsView(
        model_name="codex",
        provider="openai-codex",
        supported=True,
        access_mode=AccountUsageAccessMode.LOCAL_SUBSCRIPTION,
        access_ready=True,
        title="Account limits",
        plan="Pro",
        lines=("Account limits", "Session: 75% remaining (25% used)"),
        windows=(
            AccountUsageWindow(label="Session", used_percent=25.0, reset_at=None),
        ),
        error=None,
        fetched_at=1_900_000_000.0,
    )

    async def _fake_read_account_usage(config, runtime, settings, **_):
        del config, runtime, settings
        return fake_view

    monkeypatch.setattr(runtime_queries, "read_account_usage", _fake_read_account_usage)

    adapter = LocalRuntimeQueryAdapter(
        config=object(),
        runtime=object(),
        settings=object(),
        process_boundary=object(),
    )

    dashboard_view = await adapter.account_usage()

    assert dashboard_view.windows == fake_view.windows
    assert dashboard_view.lines == fake_view.lines


async def test_account_usage_states_no_windows_when_the_settings_view_has_none(
    monkeypatch,
) -> None:
    fake_view = AccountUsageSettingsView(access_ready=False)

    async def _fake_read_account_usage(config, runtime, settings, **_):
        del config, runtime, settings
        return fake_view

    monkeypatch.setattr(runtime_queries, "read_account_usage", _fake_read_account_usage)

    adapter = LocalRuntimeQueryAdapter(
        config=object(),
        runtime=object(),
        settings=object(),
        process_boundary=object(),
    )

    dashboard_view = await adapter.account_usage()

    assert dashboard_view.windows == ()
