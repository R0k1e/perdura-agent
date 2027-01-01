"""The environment a test subprocess receives, stated rather than inherited.

Production hands a child process a bounded environment: `CORE_ENVIRONMENT_NAMES`
names what a Task process inherits to run at all. A test that launches a child while
inheriting the whole host measures its subject through an instrument the host
can move -- most sharply where the subject is isolation itself, since an
inherited `PYTHONPATH` makes the child resolve the host's sources and the test
reports a leak that only its own launch created.

The floor here is that same selection, imported rather than restated, so a name
never has two answers. Only names the host actually sets are forwarded; a name
absent from the host stays absent from the child, which is what an allowlist
means.

The floor also carries what the test process authority states for every test
process (`isolated_user_home`): the home it replaced the developer's with
arrives as `HOME`, and the tool locations it resolved from the real home and the
failing keyring backend arrive by name, so no child falls back to the
developer's home or Keychain.

A site needing more says so. `also_forwarding` names host variables this
particular child depends on -- `uv` needs its cache and index, and
`TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST` is production's answer for exactly that
child. Keyword arguments assign values the test itself chooses, and win over
anything forwarded, because a test that sets `PERDURA_INSTANCE_DIR` means the one
it built rather than the operator's.

A `perdura` process that composes a Host is the one child every such site
describes the same way, so it has its own entry: `host_subprocess_environment`.
"""

from __future__ import annotations

import os
from collections.abc import Collection

from isolated_user_home import (
    DEVELOPER_TOOL_LOCATION_NAMES,
    KEYRING_BACKEND_ENV,
    NODE_EXECUTABLE_ENV,
)
from perdura.abi.execution.process_environment import (
    CORE_ENVIRONMENT_NAMES,
    PERDURA_DASHBOARD_PORT_ENV,
)
from perdura.infra.config.host_environment import (
    PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV,
    TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
)
from refuse_outside import GUARD_ENV_NAMES

# A Host seeds Task environments, so its `uv` needs what production forwards to
# that seed. It also needs the run-wide Task environment cache the test session
# points every in-process Host at (root `conftest.py`); without it the child
# derives a cache under its own fresh instance root and builds a Task
# environment from nothing. Its default listener port is the one the test
# process holds (root `conftest.py`), so a Host that starts without a chosen
# port fails to bind instead of reaching the product default.
_HOST_FORWARDED_NAMES = TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST | {
    PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV,
    PERDURA_DASHBOARD_PORT_ENV,
}

_TEST_PROCESS_FLOOR_NAMES = (
    frozenset(CORE_ENVIRONMENT_NAMES)
    | DEVELOPER_TOOL_LOCATION_NAMES
    | {KEYRING_BACKEND_ENV}
    | GUARD_ENV_NAMES
)


def node_executable() -> str:
    """The installed Node resolved before the test process isolated its home."""
    return os.environ[NODE_EXECUTABLE_ENV]


def subprocess_environment(
    *,
    also_forwarding: Collection[str] = (),
    **assigned: str,
) -> dict[str, str]:
    """Return the environment for a test-launched child process."""

    forwarded_names = _TEST_PROCESS_FLOOR_NAMES | frozenset(also_forwarding)
    forwarded = {
        name: os.environ[name] for name in sorted(forwarded_names) if name in os.environ
    }
    return {**forwarded, **assigned}


def host_subprocess_environment(**assigned: str) -> dict[str, str]:
    """Return the environment for a test-launched `perdura` process that
    composes a Host."""

    return subprocess_environment(also_forwarding=_HOST_FORWARDED_NAMES, **assigned)


__all__ = ["host_subprocess_environment", "node_executable", "subprocess_environment"]
