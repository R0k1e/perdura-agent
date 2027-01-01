"""A guide that a package declares for a core Message is read with that Message."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import converse
from helpers.http_sdk_lane_app import open_lane_host
from helpers.plugin_validation import validate_plugin
from helpers.queued_inference import SCRIPTED_MODEL_ID, input_text, scripted_inference
from perdura.app.plugin_host.validation.model import RuleId, RuleSeverity
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

pytestmark = pytest.mark.anyio

# The form an author wrote for release 0.1.4, where the first guide ran and the
# one on the package's own tool_result was accepted and never ran.
_MODULE = """
import time
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
)
from perdura.abi.plugin.module_reference import PluginCallableReference

def says_order(message, context):
    return (f"ORDER-GUIDE {message.data.content.text}", "ORDER-GUIDE " + "x" * 900)

def raises(message, context):
    raise RuntimeError("RAISED-GUIDE")

def answers_late(message, context):
    time.sleep(3)
    return ("LATE-GUIDE",)

def missed(message, context):
    return ("MISSED-GUIDE",)

def own_result(message, context):
    return ("OWN-RESULT-GUIDE",)

def _guide(target: str, name: str) -> PluginMessageGuideDocument:
    return PluginMessageGuideDocument(
        target=parse_message_name(target),
        contributor_id=name,
        contributor=PluginCallableReference(
            module="dev.perdura/plugin.py", attribute=name
        ),
        injection_rule="Says how an order is answered.",
    )

def register(ctx: PluginContext) -> None:
    posted = "communication.message_posted"
    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=(
                _guide(posted, "raises"),
                _guide(posted, "answers_late"),
                _guide(posted, "says_order"),
                _guide("plugin.orders.tool_result", "own_result"),
                _guide("event.timer_missed", "missed"),
            )
        )
    )
"""


def _package(root: Path) -> Path:
    (root / "dev.perdura").mkdir(parents=True)
    (root / "dev.perdura" / "plugin.py").write_text(_MODULE, encoding="utf-8")
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "orders",
                "version": "0.1.0",
                "description": "Says how orders are answered.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return root


async def test_a_guide_on_a_message_is_read_with_it_and_a_broken_one_costs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(
            store_root, monkeypatch, ("Answered.", "Answered again.")
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        inference.note_alone("opening")
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Answer orders.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        plugins=[_package(tmp_path / "orders")],
                    ),
                ),
                idempotency_key=IdempotencyKey("orders"),
            )
        ).unwrap()
        context_id = str(created.context_id)
        await converse(host, context_id, "seven chairs")
        await converse(host, context_id, "two tables")

    first, second = (
        str(payload["messages"][-1]["content"])
        for payload in inference.received_payloads
        if any(said in input_text(payload) for said in ("seven chairs", "two tables"))
    )
    for prompt, said in ((first, "seven chairs"), (second, "two tables")):
        assert prompt.index("[Input]") < prompt.index(f"orders: ORDER-GUIDE {said}")
        assert prompt.count("x" * 400) == 1
        assert "x" * 500 not in prompt
        assert not any(
            absent in prompt
            for absent in ("RAISED-GUIDE", "LATE-GUIDE", "OWN-RESULT-GUIDE")
        )


def test_validation_names_a_guide_that_never_runs_and_accepts_the_package(
    tmp_path: Path,
) -> None:
    (warning,) = validate_plugin(_package(tmp_path / "orders"))
    assert warning.rule_id is RuleId.SURFACE_GUIDE_NEVER_RUNS
    assert warning.severity is RuleSeverity.WARNING
    assert "plugin.orders.tool_result" in warning.remediation.problem
