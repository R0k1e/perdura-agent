from __future__ import annotations

import json
import subprocess
import sys

from helpers.subprocess_environment import subprocess_environment


def test_import_llm_module_uses_local_litellm_cost_map() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from perdura.infra.config.sdk_environment import configure_host_sdk_environment; "
                "configure_host_sdk_environment(); "
                "import perdura.plugins.builtin.litellm.service; "
                "from litellm.litellm_core_utils.get_model_cost_map import "
                "get_model_cost_map_source_info; "
                "source = get_model_cost_map_source_info(); "
                "assert (source['source'], source['is_env_forced']) == "
                "('local', True), source"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=subprocess_environment(),
    )

    assert result.returncode == 0, result.stderr


# Everything a Host does with litellm before and during a Task: import it
# through the provider package, then count tokens for the two encodings its
# counter selects. Names only are reported, never values.
_OBSERVE_THE_ENVIRONMENT = """
import json, os
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
configure_host_sdk_environment()
before = dict(os.environ)
import perdura.plugins.builtin.litellm.service
import litellm
counted = (
    litellm.token_counter(model="gpt-4o", text="hello"),
    litellm.token_counter(model="gpt-4", text="hello"),
)
after = dict(os.environ)
print(json.dumps({
    "counted": [count > 0 for count in counted],
    "written": sorted(
        name for name in set(before) | set(after) if before.get(name) != after.get(name)
    ),
}))
"""


def test_the_provider_package_leaves_the_environment_it_runs_in_unchanged() -> None:
    completed = subprocess.run(
        [sys.executable, "-c", _OBSERVE_THE_ENVIRONMENT],
        env=subprocess_environment(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr[-2048:]
    observed = json.loads(completed.stdout.splitlines()[-1])
    assert observed == {"counted": [True, True], "written": []}


def test_later_hosts_and_concurrent_sdk_callers_keep_bootstrap_settings() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
from concurrent.futures import ThreadPoolExecutor
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
configure_host_sdk_environment()
before = dict(os.environ)
def count(model):
    configure_host_sdk_environment()
    from perdura.plugins.builtin.litellm.sdk import litellm
    return litellm.token_counter(model=model, text='hello')
with ThreadPoolExecutor(max_workers=4) as workers:
    assert all(counted > 0 for counted in workers.map(count, ('gpt-4', 'gpt-4o') * 4))
assert dict(os.environ) == before
""",
        ],
        env=subprocess_environment(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
