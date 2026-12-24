"""An Agent works on the person's Claude Code and Codex subscriptions.

The person connects each sign-in this computer already holds. The Host's own
provider clients run; the vendors answer at their own addresses on this machine.
"""

from __future__ import annotations

import base64
import json
from io import BytesIO
from pathlib import Path

import httpx
import pypdfium2 as pdfium
import pytest
from helpers.anthropic_messages_endpoint import messages_reply
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import ExecutePythonTurn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_vendors import (
    ScriptedVendors,
    VendorReply,
    VendorRequest,
    json_reply,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.provider")]

_CLAUDE_SIGN_IN = "scripted-claude-sign-in"  # pragma: allowlist secret
_CODEX_SIGN_IN = "scripted-codex-sign-in"  # pragma: allowlist secret
_BRAVE_KEY = "scripted-brave-key"  # pragma: allowlist secret
_SERPAPI_KEY = "scripted-serpapi-key"  # pragma: allowlist secret

_SEARCH = """found = await web.search("tide table", num_results=1)
[row] = found["results"]
await me.dashboard.send(f"Found {row['title']} at {row['url']}")"""


def _one_page() -> bytes:
    document = pdfium.PdfDocument.new()
    document.new_page(200, 200)
    written = BytesIO()
    document.save(written)
    return written.getvalue()


def _sse(*events: dict[str, object]) -> VendorReply:
    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )
    return VendorReply(body.encode(), headers={"Content-Type": "text/event-stream"})


class _Claude:
    """The Anthropic API as a Claude Code sign-in reaches it."""

    def __init__(self, script: AgentScript) -> None:
        self.script = script
        self.sign_ins: set[str] = set()
        self.payloads: list[dict[str, object]] = []

    def __call__(self, request: VendorRequest) -> VendorReply:
        if request.path != "/v1/messages":
            return json_reply({"data": []})
        self.sign_ins.add(request.headers["authorization"])
        payload = request.json()
        tools = payload.get("tools")
        if isinstance(tools, list) and any(
            tool.get("name") == "web_search" for tool in tools
        ):
            return _sse(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "web_search_tool_result",
                        "content": [
                            {
                                "type": "web_search_result",
                                "title": "Claude tides",
                                "url": "https://tides.example.test/claude",
                            }
                        ],
                    },
                },
                {"type": "message_stop"},
            )
        self.payloads.append(payload)
        turn = self.script.answer(payload)
        code = turn.code if isinstance(turn, ExecutePythonTurn) else None
        reply = messages_reply(
            httpx.Request("POST", "https://api.anthropic.com/v1/messages"),
            payload,
            sequence=len(self.payloads),
            text=None if code else str(turn),
            code=code,
        )
        return VendorReply(
            reply.content,
            reply.status_code,
            {"Content-Type": reply.headers["content-type"]},
        )


async def test_a_claude_code_and_a_codex_sign_in_each_run_an_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text(
        json.dumps(
            {"tokens": {"access_token": _CODEX_SIGN_IN, "account_id": "account-1"}}
        )
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_SIGN_IN)
    codex_sign_ins: set[tuple[str, str | None]] = set()

    with AgentScript() as script:
        claude = _Claude(script)

        def codex(request: VendorRequest) -> VendorReply:
            if not request.path.endswith("/codex/responses"):
                return json_reply({"models": []})
            codex_sign_ins.add(
                (
                    request.headers["authorization"],
                    request.headers.get("chatgpt-account-id"),
                )
            )
            answered = httpx.post(
                f"http://127.0.0.1:{script.port}/v1/responses",
                content=request.body,
                trust_env=False,
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            return VendorReply(
                answered.content,
                answered.status_code,
                {"Content-Type": answered.headers["content-type"]},
            )

        def brave(request: VendorRequest) -> VendorReply:
            assert request.headers["x-subscription-token"] == _BRAVE_KEY
            return json_reply(
                {
                    "web": {
                        "results": [
                            {
                                "title": "Brave tides",
                                "url": "https://tides.example.test/brave",
                                "description": request.query["q"],
                            }
                        ]
                    }
                }
            )

        def serpapi(request: VendorRequest) -> VendorReply:
            assert request.query["api_key"] == _SERPAPI_KEY
            return json_reply(
                {
                    "organic_results": [
                        {
                            "position": 1,
                            "title": "SerpAPI tides",
                            "link": "https://tides.example.test/serpapi",
                            "snippet": request.query["q"],
                        }
                    ]
                }
            )

        with ScriptedVendors(
            tmp_path / "vendors",
            {
                "api.anthropic.com": claude,
                "chatgpt.com": codex,
                "api.search.brave.com": brave,
                "serpapi.com": serpapi,
            },
        ) as vendors:
            vendors.route(monkeypatch)
            async with open_lane_host(tmp_path / "instance") as host:
                person = Person(host)
                connected = await person.change(
                    "POST",
                    "/ui-api/v1/setup/complete",
                    {
                        "models": {
                            "default_model_id": "claude",
                            "models": [
                                {
                                    "model_id": "claude",
                                    "model_name": "claude-opus-5-5",
                                    "protocol": "claude-code",
                                    "supports_pdf_input": True,
                                },
                                {
                                    "model_id": "codex",
                                    "model_name": "gpt-5.5-codex",
                                    "protocol": "openai-codex",
                                },
                            ],
                        }
                    },
                )
                assert connected["completed"] is True, connected

                on_claude = await person.personal()
                script.when("When is high tide?", _SEARCH)
                await person.write(on_claude, "When is high tide?")
                assert (
                    await person.allows(on_claude, "Found ", "always")
                    == "Found Claude tides at https://tides.example.test/claude"
                )

                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Read the tide table on Codex.",
                        spec=ContextCreateSpec(model_id="codex", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("on-codex"),
                )
                on_codex = str(created.unwrap().context_id)
                script.when("Search on Codex", _SEARCH)
                await person.write(on_codex, "Search on Codex")
                assert (
                    await person.allows(on_codex, "Found ", "always")
                    == "Found Fixture Search at https://search.example/result"
                )

                pdf = _one_page()
                # The person reads a PDF with the Agent.
                script.when(
                    "Read this file",
                    "from pathlib import Path\n"
                    f"Path('tides.pdf').write_bytes({pdf!r})\n"
                    "await show('tides.pdf')",
                )
                await person.write(on_claude, "Read this file")

                async def shown() -> bool | None:
                    sent = base64.b64encode(pdf).decode()
                    return sent in json.dumps(claude.payloads) or None

                await person.until(shown, "the PDF at the model", context=on_claude)

                workspace = f"/ui-api/v1/contexts/{on_claude}"
                config = f"{workspace}/plugins/tool-web/config"
                for provider, title, name, key in (
                    ("brave", "Brave", "BRAVE_API_KEY", _BRAVE_KEY),
                    ("serpapi", "SerpAPI", "SERPAPI_API_KEY", _SERPAPI_KEY),
                ):
                    settings = await person.view(f"{workspace}/settings")
                    await person.change(
                        "PATCH",
                        f"{workspace}/secrets/{name}",
                        {
                            "expected_revision": settings["revision"],
                            "decision": "bind",
                            "value": key,
                        },
                    )
                    configured = await person.view(config)
                    await person.change(
                        "PATCH",
                        config,
                        {
                            "expected_revision": configured["revision"],
                            "values": {"providers": [provider]},
                            "removals": [],
                        },
                    )
                    script.when(f"Ask {title}", _SEARCH)
                    await person.write(on_claude, f"Ask {title}")
                    await person.allows(
                        on_claude,
                        f"Found {title} tides at https://tides.example.test/{provider}",
                        "always",
                    )
            assert claude.sign_ins == {f"Bearer {_CLAUDE_SIGN_IN}"}
            assert codex_sign_ins == {(f"Bearer {_CODEX_SIGN_IN}", "account-1")}
            assert not vendors.refused
