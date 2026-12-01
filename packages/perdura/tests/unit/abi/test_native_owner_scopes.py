"""External scope parsing admits only the two native ownership boundaries."""

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.ownership import OwnerScopeKind, parse_owner_scope


@pytest.mark.parametrize("retired_scope", ["job", "task"])
def test_plugin_owner_boundary_refuses_retired_execution_scopes(retired_scope):
    with pytest.raises(ValueError):
        parse_owner_scope(retired_scope, location="Plugin owner")


@pytest.mark.parametrize("native_scope", ["context", "instance"])
def test_plugin_owner_boundary_preserves_the_exact_native_scope(native_scope):
    assert parse_owner_scope(native_scope, location="Plugin owner") is OwnerScopeKind(
        native_scope
    )


def test_message_scope_boundary_refuses_the_retired_job_store():
    with pytest.raises(ValueError):
        MessageScope("job")
