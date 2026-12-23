"""The actual sandbox man page exposes the activation's greeting input."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_turn,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
)
from perdura.sdk import ContextId

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.gateway"),
]


async def test_the_real_activation_page_carries_the_callers_greeting(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    tmp_path: Path,
) -> None:
    lane_inference.load(
        (
            execute_python_turn(
                "Read the configured IM profile contract.",
                """page = await man("IMConfiguredProfileHandle")
provider_page = await man("comms.feishu")
report = {
    "kind": page.kind,
    "methods": [
        {"name": method.name, "signature": method.signature}
        for handle in page.handles
        for method in handle.methods
    ],
    "page": str(page),
    "provider_kind": provider_page.kind,
    "provider_page": str(provider_page),
}""",
            ),
            written_report_turn(),
        )
    )
    run = await execute_agent_program(
        host.sdk,
        "Read the shared IM activation contract",
    )
    context_id = ContextId(str(run.context_id))
    report = await host.read(
        read_written_json_object, context_id, context="IM activation man page"
    )
    assert report["kind"] == "handle"
    assert report["provider_kind"] == "module"
    methods = report["methods"]
    assert isinstance(methods, list)
    activation = next(
        method
        for method in methods
        if isinstance(method, dict) and method["name"] == "activate_for_context"
    )
    signature = activation["signature"]
    assert isinstance(signature, str)
    (function,) = ast.parse(signature + ":\n    pass").body
    assert isinstance(function, ast.FunctionDef)
    assert function.returns is not None
    assert ast.unparse(function.returns) == "IMActivationHandle"
    parameters = dict(
        zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True)
    )
    greeting = next(arg for arg in parameters if arg.arg == "greeting")
    assert parameters[greeting] is None
    rendered = report["page"]
    assert isinstance(rendered, str) and rendered
    (tmp_path / "im-activation-man.md").write_text(rendered, encoding="utf-8")
    provider_rendered = report["provider_page"]
    assert isinstance(provider_rendered, str) and provider_rendered
    (tmp_path / "feishu-man.md").write_text(provider_rendered, encoding="utf-8")
    steps = await host.read(read_test_context_steps, context_id)
    context = await host.read(
        read_test_context_step_context,
        context_id,
        steps[1].step_id,
    )
    prompt = "\n".join(
        row.content for row in context.full_context if isinstance(row.content, str)
    )
    # The code's result reaches the next request as its JSON tool result,
    # a long page folded after its head.
    assert _shown(rendered.splitlines()[0], prompt)
    assert _shown(provider_rendered.splitlines()[0], prompt)


def _shown(text: str, prompt: str) -> bool:
    return any(
        form in prompt
        for form in (
            text,
            json.dumps(text)[1:-1],
            json.dumps(text, ensure_ascii=False)[1:-1],
        )
    )


async def test_the_email_setup_manual_pages_distinguish_name_and_address(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    tmp_path: Path,
) -> None:
    lane_inference.load(
        (
            execute_python_turn(
                "Read the email onboarding manual.",
                """report = {}
for target in ("comms.email", "comms.email.setup", "IMSetupStateDict"):
    page = await man(target)
    report[target] = {"kind": page.kind, "text": str(page)}
""",
            ),
            written_report_turn(),
        )
    )
    run = await execute_agent_program(host.sdk, "Read the email setup manual")
    report = await host.read(
        read_written_json_object,
        ContextId(str(run.context_id)),
        context="email setup manual",
    )
    for target, kind, terms in (
        ("comms.email", "module", ("name='inbox'", "email_address=")),
        (
            "comms.email.setup",
            "module",
            ("profile name", "email_address", "mailbox address"),
        ),
        ("IMSetupStateDict", "shape", ("profile name", "missing_fields")),
    ):
        page = report[target]
        assert isinstance(page, dict) and page["kind"] == kind
        text = page["text"]
        assert isinstance(text, str)
        assert all(term in text for term in terms)
        (tmp_path / f"{target}.md").write_text(text, encoding="utf-8")
