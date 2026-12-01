"""The ABI graph keeps module-local registries and imports distinct."""

import sys
from pathlib import Path

import pytest

from tools.perdura_development.scripts.audits.audit_abi_reachability import main


def test_same_named_registries_follow_their_own_producers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    abi = tmp_path / "packages/perdura-abi/src/perdura/abi"
    abi.mkdir(parents=True)
    for module in ("events", "work", "dead"):
        (abi / f"{module}.py").write_text(
            f"class {module.title()}Request: pass\n"
            f"_REQUEST_TYPES = {{'request': {module.title()}Request}}\n"
            "def parse_request(kind): return _REQUEST_TYPES[kind]\n"
        )
    (abi / "gateway.py").write_text(
        "from .work import parse_request as parse_work\n"
        "def parse(value): return parse_work(value)\n"
    )
    (abi / "exports.py").write_text("from .gateway import parse as parse\n")
    consumer = tmp_path / "packages/perdura/src"
    consumer.mkdir(parents=True)
    (consumer / "use.py").write_text(
        "from perdura.abi.events import parse_request as parse_event\n"
        "import perdura.abi.exports as gateway\n"
        "parse_event('request')\ngateway.parse('request')\n"
    )
    monkeypatch.setattr(
        sys, "argv", ["audit", "--repository", str(tmp_path), "--fail-on-findings"]
    )
    assert main() == 1
    report = capsys.readouterr().out
    assert "unreachable dead.py:DeadRequest" in report
    assert "unreachable dead.py:parse_request" in report
    assert "unreachable events.py:" not in report
    assert "unreachable work.py:" not in report
    assert "reachable from production: 5" in report
