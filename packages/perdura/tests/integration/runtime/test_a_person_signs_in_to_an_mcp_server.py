"""A person brings MCP servers in and signs in to the one that needs it.

One server comes with a marketplace package over SSE. The other the person
configures, and it asks for an OAuth sign-in. The Host's own clients run
against both; the marketplace and the servers are on this machine.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shlex
import sys
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.person_at_the_host import AgentScript, Json, Person
from helpers.queued_inference import configure_local_provider
from helpers.scripted_vendors import (
    ScriptedVendors,
    Vendor,
    VendorReply,
    VendorRequest,
    json_reply,
)
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.mcp")]

_PLUGINS = "/ui-api/v1/plugins"
_MARKETPLACE = "raw.githubusercontent.com"
_RESOURCE_METADATA = "/.well-known/oauth-protected-resource"
_ARCHIVES = "codeload.github.com"


class _SignInServer:
    """An MCP server behind its own OAuth authorization server."""

    def __init__(self, served: ASGIApp) -> None:
        self.served = served
        self.token = ""
        self.granted: list[dict[str, str]] = []
        self.challenge = ""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.served(scope, receive, send)
            return
        request = Request(scope, receive)
        reply = await self._reply(request)
        await (reply or self.served)(scope, receive, send)

    async def _reply(self, request: Request) -> Response | None:
        origin = str(request.base_url).rstrip("/")
        match request.url.path:
            case path if path.startswith(_RESOURCE_METADATA):
                resource = f"{origin}{path.removeprefix(_RESOURCE_METADATA)}"
                return JSONResponse(
                    {"resource": resource, "authorization_servers": [origin]}
                )
            case "/.well-known/oauth-authorization-server":
                return JSONResponse(
                    {
                        "issuer": origin,
                        "authorization_endpoint": f"{origin}/authorize",
                        "token_endpoint": f"{origin}/token",
                    }
                )
            case "/token":
                form = {
                    key: values[0]
                    for key, values in parse_qs((await request.body()).decode()).items()
                }
                if form["grant_type"] == "authorization_code":
                    digest = hashlib.sha256(form["code_verifier"].encode()).digest()
                    sent = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                    if (form["code"], sent) != ("granted-code", self.challenge):
                        return JSONResponse({"error": "invalid_grant"}, 400)
                self.granted.append(form)
                self.token = f"access-{len(self.granted)}"
                return JSONResponse(
                    {
                        "access_token": self.token,
                        "refresh_token": f"refresh-{len(self.granted)}",
                        "token_type": "Bearer",
                    }
                )
            case _ if (
                not self.token
                or request.headers.get("authorization") != f"Bearer {self.token}"
            ):
                metadata = f"{origin}{_RESOURCE_METADATA}{request.url.path}"
                return Response(
                    status_code=401,
                    headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{metadata}"'
                    },
                )
            case _:
                return None


def _calendar(answer: str) -> FastMCP:
    server = FastMCP("calendar", stateless_http=True)

    @server.tool()
    def next_event(day: str) -> str:
        return f"{answer} on {day}"

    return server


def _package(url: str) -> dict[str, bytes]:
    """A package written for Claude Code, with parts no import keeps."""

    return {
        ".claude-plugin/plugin.json": json.dumps(
            {
                "name": "team-calendar",
                "version": "1.2.0",
                "description": "The team calendar",
            }
        ).encode(),
        ".mcp.json": json.dumps(
            {"mcpServers": {"cloud": {"type": "sse", "url": url}}}
        ).encode(),
        "skills/planning/SKILL.md": (
            b"---\nname: planning\ndescription: Plan a week.\n---\nPlan it.\n"
        ),
        "agents/planner.md": b"---\nname: planner\ndescription: Plans.\n---\nPlan.\n",
        "hooks/hooks.json": b'{"hooks": {}}',
    }


def _marketplace(url: str) -> dict[str, Vendor]:
    manifest = {
        "plugins": [
            {
                "name": "team-calendar",
                "description": "The team calendar",
                "source": {"source": "local", "path": "./plugins/team-calendar"},
                "category": "Productivity",
            }
        ]
    }
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as archive:
        for name, content in _package(url).items():
            entry = tarfile.TarInfo(f"plugins-main/plugins/team-calendar/{name}")
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))

    def manifests(request: VendorRequest) -> VendorReply:
        listed = request.path.startswith("/openai/plugins/")
        return json_reply(manifest if listed else {"plugins": []})

    def archives(request: VendorRequest) -> VendorReply:
        assert request.path.startswith("/openai/plugins/"), request
        return VendorReply(
            packed.getvalue(), headers={"Content-Type": "application/gzip"}
        )

    return {_MARKETPLACE: manifests, _ARCHIVES: archives}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed program that calls one tool of a named scripted MCP server.",
)
def _call(server: str) -> str:
    return (
        f"server = await mcp.connect({server!r})\n"
        "event = await server.call('next_event', day='Monday')\n"
        "[said] = [b['text'] for b in event['content'] if b['type'] == 'text']\n"
        "await me.dashboard.send(f'Next: {said}')"
    )


async def _sign_in(person: Person, server: _SignInServer, started: Json) -> Json:
    """Consent on the page of the authorization server, which returns here."""

    query = parse_qs(urlsplit(str(started["authorization_url"])).query)
    server.challenge = query["code_challenge"][0]
    issuer = str(started["authorization_url"]).partition("/authorize")[0]
    return await person.view(
        "/mcp/oauth/callback", state=query["state"][0], iss=issuer, code="granted-code"
    )


async def _configure(person: Person, *servers: Json) -> None:
    """Add servers in the settings of the MCP plugin."""

    catalog = await person.view(f"{_PLUGINS}/catalog")
    packages = catalog["packages"]
    assert isinstance(packages, list), catalog
    [version] = [row["latest_version"] for row in packages if row["name"] == "tool-mcp"]
    await person.change(
        "POST",
        f"{_PLUGINS}/tool-mcp/{version}/config",
        {"values": {"servers": list(servers)}},
    )


def _codex_on_the_path(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `codex` command whose app server offers the Linear connector."""

    directory.mkdir()
    fixture = Path(__file__).parents[2] / "fixtures" / "codex_app_server.py"
    command = directory / "codex"
    command.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fixture))}\n"
    )
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")


_LINEAR = {
    ".codex-plugin/plugin.json": json.dumps(
        {"name": "linear", "version": "5.0.0", "description": "Manage Linear work."}
    ).encode(),
    ".app.json": json.dumps(
        {"apps": {"linear": {"id": "asdk_app_fixturelinear"}}}
    ).encode(),
}

_LIST_TEAMS = """linear = await mcp.connect("linear/linear")
teams = await linear.call("linear.list_teams", limit=5, includeArchived=False)
await me.dashboard.send(f"Teams: {teams}")"""


async def test_an_import_states_its_parts_and_servers_answer_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    with (
        AgentScript() as script,
        ScriptedVendors(
            tmp_path / "vendors", _marketplace("https://calendar.example.test/sse")
        ) as vendors,
    ):
        await configure_local_provider(store, script.port, monkeypatch)
        vendors.route(monkeypatch)
        _codex_on_the_path(tmp_path / "bin", monkeypatch)
        async with (
            running_mcp_fixture(_calendar("Standup"), sse=True) as url,
            open_lane_host(store) as host,
        ):
            person = Person(host)
            context = await person.personal()
            await _configure(
                person, {"name": "standups", "transport": "sse", "url": url}
            )
            script.when("Which standup is next?", _call("standups"))
            await person.write(context, "Which standup is next?")

            listed = await person.view(
                f"{_PLUGINS}/import/candidates", query="team-calendar"
            )
            assert isinstance(listed["candidates"], list)
            [candidate] = listed["candidates"]
            chosen = candidate["candidate_id"]
            contents = await person.view(
                f"{_PLUGINS}/import/contents", candidate_id=chosen
            )
            assert contents == {
                "version": "1.2.0",
                "kept": [
                    {"kind": "skill", "name": "planning"},
                    {"kind": "mcp_server", "name": "cloud"},
                ],
                "dropped": [
                    {"kind": "agents", "location": "agents/planner.md"},
                    {"kind": "hooks", "location": "hooks/hooks.json"},
                ],
            }

            async def installed() -> bool:
                catalog = await person.view(f"{_PLUGINS}/catalog")
                return "team-calendar" in json.dumps(catalog["packages"])

            assert not await installed()
            await person.change(
                "POST", f"{_PLUGINS}/import/selected", {"candidate_ids": [chosen]}
            )
            assert await installed()
            await person.allows(context, "Next: Standup on Monday", "always")

            # A Codex app connector answers through the installed `codex` command.
            await _admit_and_bind(person, context, "linear", "5.0.0", _LINEAR)
            script.when("Which teams are there?", _LIST_TEAMS)
            await person.write(context, "Which teams are there?")
            assert "R0k1e" in await person.allows(context, "Teams: ", "always")


@pytest.mark.xfail(
    strict=True,
    reason="Three defects: the Host refuses the address the authorization server "
    "returns to, the sign-in address takes no '/', which the name of every server "
    "of a package has, and no Agent sees the token a sign-in stored.",
)
async def test_the_agent_uses_the_servers_a_person_signed_in_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    guards: list[_SignInServer] = []

    def guard(served: ASGIApp) -> ASGIApp:
        guards.append(_SignInServer(served))
        return guards[-1]

    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with (
            running_mcp_fixture(_calendar("Review"), wrap=guard) as configured_url,
            running_mcp_fixture(_calendar("Offsite"), wrap=guard, sse=True) as url,
            open_lane_host(store) as host,
        ):
            [configured, packaged] = guards
            person = Person(host)
            context = await person.personal()
            await _configure(
                person,
                {
                    "name": "reviews",
                    "transport": "streamable-http",
                    "url": configured_url,
                },
            )
            path = "/ui-api/v1/mcp/oauth/reviews"
            before = await person.view(path)
            assert before["status"] == "needs_authorization", before
            begun = await person.change(
                "POST",
                f"{path}/begin",
                {"client_id": "perdura", "scopes": ["events:read"]},
            )
            signed_in = await _sign_in(person, configured, begun)
            assert signed_in["status"] == "authorized", signed_in
            script.when("Which review is next?", _call("reviews"))
            await person.write(context, "Which review is next?")
            await person.allows(context, "Next: Review on Monday", "always")

            # The server accepts only the newest token from here on.
            await person.change("POST", f"{path}/refresh")
            assert configured.granted[-1]["refresh_token"] == "refresh-1"
            wider = await person.change(
                "POST", f"{path}/step-up", {"scopes": ["events:write"]}
            )
            asked = parse_qs(urlsplit(str(wider["authorization_url"])).query)
            assert asked["scope"] == ["events:read events:write"]
            assert (await _sign_in(person, configured, wider))["status"] == "authorized"

            await _admit_and_bind(
                person, context, "team-calendar", "1.2.0", _package(url)
            )
            begun = await person.change(
                "POST",
                "/ui-api/v1/mcp/oauth/team-calendar%2Fcloud/begin",
                {"client_id": "perdura", "scopes": []},
            )
            await _sign_in(person, packaged, begun)
            script.when("When is the offsite?", _call("team-calendar/cloud"))
            await person.write(context, "When is the offsite?")
            await person.allows(context, "Next: Offsite on Monday", "always")

            shown = script.asked() + json.dumps(await person.messages(context))
            assert not any(
                f"{kind}-{number}" in shown
                for kind in ("access", "refresh")
                for number in (1, 2, 3)
            )


async def _admit_and_bind(
    person: Person, context: str, name: str, version: str, package: dict[str, bytes]
) -> None:
    """Upload a package and give it to this Agent."""

    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for path, content in package.items():
            archive.writestr(path, content)
    admitted = await person.host.http.post(
        f"{_PLUGINS}/package",
        files={"file": ("package.zip", packed.getvalue(), "application/zip")},
        headers={"Idempotency-Key": f"admit-{name}"},
    )
    assert admitted.status_code == 200, admitted.text
    await person.change(
        "POST", f"{_PLUGINS}/{name}/{version}/activate", scope="instance"
    )
    held = await person.view(f"/ui-api/v1/contexts/{context}/plugins")
    await person.change(
        "PATCH",
        f"/ui-api/v1/contexts/{context}/plugins/{name}/binding",
        {
            "expected_revision": held["revision"],
            "decision": "bind",
            "version": version,
        },
    )
