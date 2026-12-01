from __future__ import annotations

import sys
import textwrap

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment


async def _run_import_probe(probe: str) -> tuple[int, str, str]:
    completed = await anyio.run_process(
        [sys.executable, "-c", probe],
        env=subprocess_environment(),
        check=False,
    )
    stdout = completed.stdout.decode("utf-8") if completed.stdout is not None else ""
    stderr = completed.stderr.decode("utf-8") if completed.stderr is not None else ""
    return completed.returncode, stdout, stderr


@pytest.mark.parametrize(
    "module_name",
    ("perdura", "perdura.abi", "perdura.sdk"),
)
def test_public_namespace_imports_have_no_global_side_effects(module_name: str) -> None:
    probe = textwrap.dedent(
        f"""
        import importlib
        import multiprocessing
        import threading
        from loguru import logger

        messages = []
        sink_id = logger.add(messages.append, format="{{message}}")
        threads_before = {{thread.ident for thread in threading.enumerate()}}
        children_before = {{child.pid for child in multiprocessing.active_children()}}

        importlib.import_module({module_name!r})
        logger.info("perdura-import-probe")

        threads_after = {{thread.ident for thread in threading.enumerate()}}
        children_after = {{child.pid for child in multiprocessing.active_children()}}
        failures = []
        if not any("perdura-import-probe" in message for message in messages):
            failures.append("the import removed or replaced the caller's Loguru sink")
        if threads_after != threads_before:
            failures.append(f"threads changed: {{threads_before}} -> {{threads_after}}")
        if children_after != children_before:
            failures.append(f"children changed: {{children_before}} -> {{children_after}}")
        try:
            logger.remove(sink_id)
        except ValueError:
            failures.append("the import removed the caller's Loguru sink registration")
        if failures:
            raise SystemExit("; ".join(failures))
        """
    )
    returncode, stdout, stderr = anyio.run(_run_import_probe, probe)

    assert returncode == 0, (
        f"Importing {module_name} changed process-global state. "
        f"stdout={stdout!r}, stderr={stderr!r}"
    )
