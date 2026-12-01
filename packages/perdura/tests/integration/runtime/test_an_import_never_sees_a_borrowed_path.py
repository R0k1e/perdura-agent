"""An installed import in flight retains its path during Plugin first use."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment

pytestmark = pytest.mark.contract_family("runtime.plugins")

_SCENARIO = """
import importlib
import json
import sys
import threading
from pathlib import Path
from types import ModuleType

from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER

root = Path(sys.argv[1])
gate_entry = str(root / 'gate')
installed_entry = str(root / 'installed')
package = PluginModulePackage(
    name='borrowed-path-probe',
    content_digest='a' * 64,
    root=root / 'package',
)
# Warm source decoding before the contested import owns interpreter import state.
PLUGIN_MODULE_LOADER.resolve(package, 'inert:VALUE')

gate = ModuleType('_perdura_borrowed_path_gate')
gate.loading = threading.Event()
gate.import_held = threading.Event()
gate.load_returned = threading.Event()
sys.modules[gate.__name__] = gate


class HoldThisPath:
    def find_spec(self, fullname, target=None):
        if fullname == 'borrowed_path_probe':
            gate.import_held.set()
            if not gate.load_returned.wait(30):
                raise RuntimeError('Plugin first use did not return')
        return None


sys.path_importer_cache[gate_entry] = HoldThisPath()
sys.path.extend([gate_entry, installed_entry])
original_path = tuple(sys.path)
outcome = {}


def import_installed():
    if not gate.loading.wait(30):
        outcome['import'] = 'Plugin execution never started'
        return
    try:
        outcome['import'] = importlib.import_module('borrowed_path_probe').VALUE
    except Exception as error:
        outcome['import'] = str(error)


thread = threading.Thread(target=import_installed)
thread.start()
try:
    outcome['plugin'] = PLUGIN_MODULE_LOADER.resolve(package, 'service:VALUE')
finally:
    gate.load_returned.set()
    thread.join(30)
outcome['path_unchanged'] = tuple(sys.path) == original_path
print(json.dumps(outcome))
"""


def test_an_import_in_flight_finds_its_module_during_plugin_first_use(
    tmp_path: Path,
) -> None:
    package = tmp_path / "package"
    package.mkdir()
    (package / "inert.py").write_text("VALUE = 0\n", encoding="utf-8")
    (package / "service.py").write_text(
        "import _perdura_borrowed_path_gate as gate\n"
        "gate.loading.set()\n"
        "if not gate.import_held.wait(30):\n"
        "    raise RuntimeError('installed import did not reach its gate')\n"
        "VALUE = 'resolved'\n",
        encoding="utf-8",
    )
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "borrowed_path_probe.py").write_text(
        "VALUE = 'imported'\n", encoding="utf-8"
    )
    completed = subprocess.run(
        [sys.executable, "-c", _SCENARIO, str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
    )
    assert json.loads(completed.stdout) == {
        "import": "imported",
        "plugin": "resolved",
        "path_unchanged": True,
    }
