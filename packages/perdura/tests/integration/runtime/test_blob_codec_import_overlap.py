"""Concurrent public codec calls observe completed optional imports."""

from __future__ import annotations

import subprocess
import sys

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_CODEC_SCENARIO = """
import importlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import numpy
import pyarrow
import pyarrow.ipc
from perdura.infra.runtime.sandbox.blob_store import decode, encode

dependency, scenario = sys.argv[1:]
table = pyarrow.table({"data": [1, 2, 3]}, metadata={
    b"perdura.ndarray.shape": "[3]", b"perdura.ndarray.dtype": "<i8",
})
sink = pyarrow.BufferOutputStream()
with pyarrow.ipc.new_stream(sink, table.schema) as writer:
    writer.write_table(table)
data = bytes(sink.getvalue())
original_import = importlib.import_module
entered = threading.Event()
release = threading.Event()

def load(name, package=None):
    if name == dependency and not entered.is_set():
        entered.set()
        if scenario in {"retry", "fallback"}:
            raise ImportError("optional dependency temporarily unavailable")
        if not release.wait(10):
            raise RuntimeError("first codec caller was not released")
    return original_import(name, package)

with patch.object(importlib, "import_module", load):
    if scenario == "fallback":
        value = numpy.array([1, 2, 3])
        encoded, encoding = encode(value)
        if encoding != "pickle":
            raise AssertionError("a missing optional dependency must use pickle")
        numpy.testing.assert_array_equal(decode(encoded, encoding), value)
        encoded, encoding = encode(value)
        if encoding != "arrow":
            raise AssertionError("a recovered dependency must be usable later")
        numpy.testing.assert_array_equal(decode(encoded, encoding), value)
    elif scenario == "retry":
        try:
            decode(data, "arrow")
        except ImportError:
            pass
        else:
            raise AssertionError("the first missing dependency must be reported")
        numpy.testing.assert_array_equal(decode(data, "arrow"), [1, 2, 3])
    else:
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(decode, data, "arrow")
            try:
                if not entered.wait(10):
                    raise AssertionError("the first import was not reached")
                second = workers.submit(decode, data, "arrow")
                numpy.testing.assert_array_equal(second.result(timeout=10), [1, 2, 3])
            finally:
                release.set()
            numpy.testing.assert_array_equal(first.result(timeout=10), [1, 2, 3])
"""


@pytest.mark.parametrize("dependency", ["pyarrow", "numpy"])
@pytest.mark.parametrize("scenario", ["overlap", "retry", "fallback"])
def test_optional_imports_preserve_concurrent_and_later_codec_calls(
    dependency: str, scenario: str
) -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("pyarrow")
    completed = subprocess.run(
        [sys.executable, "-c", _CODEC_SCENARIO, dependency, scenario],
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
