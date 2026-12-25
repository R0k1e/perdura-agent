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
import re
import shlex
import sys
import tarfile
import zipfile
from pathlib import Path
from time import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from helpers.http_sdk_lane_app import open_lane_host, open_served_lane_host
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
from helpers.served_http_app import open_loopback_listener
from loguru import logger
from mcp.server.fastmcp import FastMCP
from pydantic import TypeAdapter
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
        self.returns_to = ""
        # How long each token lasts, as the token answer states it.
        self.lasts: int | None = None
        # The status of the token endpoint while it does not refresh.
        self.refuses = 0
        self.refused_calls = 0

    def expire(self) -> None:
        """End the newest token before the Host expects it."""

        self.token = "expired"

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
                    if (form["code"], sent, form["redirect_uri"]) != (
                        "granted-code",
                        self.challenge,
                        self.returns_to,
                    ):
                        return JSONResponse({"error": "invalid_grant"}, 400)
                elif self.refuses:
                    return JSONResponse({"error": "invalid_grant"}, self.refuses)
                elif form["refresh_token"] != f"refresh-{len(self.granted)}":
                    # Each refresh token is good for one use.
                    return JSONResponse({"error": "invalid_grant"}, 400)
                self.granted.append(form)
                self.token = f"access-{len(self.granted)}"
                return JSONResponse(
                    {
                        "access_token": self.token,
                        "refresh_token": f"refresh-{len(self.granted)}",
                        "token_type": "Bearer",
                        **({} if self.lasts is None else {"expires_in": self.lasts}),
                    }
                )
            case _ if (
                not self.token
                or request.headers.get("authorization") != f"Bearer {self.token}"
            ):
                self.refused_calls += "authorization" in request.headers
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
def _call(server: str, day: str = "Monday") -> str:
    return (
        f"server = await mcp.connect({server!r})\n"
        f"event = await server.call('next_event', day={day!r})\n"
        "[said] = [b['text'] for b in event['content'] if b['type'] == 'text']\n"
        "await me.dashboard.send(f'Next: {said}')"
    )


_TRY_REVIEWS = """try:
    await mcp.connect("reviews")
except OperationFailed as error:
    await me.dashboard.send(f"Refused: {error}")"""


# A command id such as `mcp-oauth-access-4k2…` is no token.
_TOKEN = re.compile(r"\b(access|refresh)-\d+\b")


def _keep_log_lines(lines: list[str]) -> int:
    """Take every line as the product's own sinks do, without variable values."""

    return logger.add(
        lambda line: lines.append(str(line)), level=0, backtrace=False, diagnose=False
    )


def _where_tokens_stand(**texts: str) -> list[str]:
    """Each place that shows a token: the text, its last traceback frame, the field."""

    places = []
    for name, text in texts.items():
        for found in _TOKEN.finditer(text):
            frames = re.findall(
                r'File "[^"]+", line \d+, in \S+', text[: found.start()]
            )
            around = text[max(0, found.start() - 160) : found.end() + 40]
            places.append(f"{name}: {frames[-1:]} {_TOKEN.sub('<token>', around)!r}")
    return places


async def _sign_in(person: Person, server: _SignInServer, started: Json) -> Json:
    """Consent on the page of the authorization server, which returns here."""

    query = parse_qs(urlsplit(str(started["authorization_url"])).query)
    server.challenge = query["code_challenge"][0]
    server.returns_to = query["redirect_uri"][0]
    assert server.returns_to == f"{person.host.base_url}/mcp/oauth/callback"
    issuer = str(started["authorization_url"]).partition("/authorize")[0]
    answer = {"state": query["state"][0], "iss": issuer, "code": "granted-code"}

    async def returned(**changed: str) -> httpx.Response:
        # The browser follows a link of another site and holds no Host token.
        async with httpx.AsyncClient() as browser:
            return await browser.get(
                server.returns_to,
                params={**answer, **changed},
                headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
            )

    grants = len(server.granted)
    unknown = await returned(state="another-state")
    assert unknown.status_code >= 400, unknown.text
    signed_in = await returned()
    assert signed_in.status_code == 200, signed_in.text
    again = await returned()
    assert again.status_code >= 400, again.text
    assert len(server.granted) == grants + 1
    shown = unknown.text + signed_in.text + again.text
    assert "access-" not in shown and "refresh-" not in shown, shown
    return TypeAdapter(dict[str, object]).validate_json(signed_in.content)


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


async def test_the_agent_uses_the_servers_a_person_signed_in_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    guards: list[_SignInServer] = []
    logged: list[str] = []

    def guard(served: ASGIApp) -> ASGIApp:
        guards.append(_SignInServer(served))
        return guards[-1]

    async def ask(
        person: Person, context: str, server: str, title: str, day: str
    ) -> None:
        script.when(f"What is on {day}?", _call(server, day))
        await person.write(context, f"What is on {day}?")
        # Allowed once each time, so no standing rule answers for a later question.
        await person.allows(context, f"Next: {title} on {day}")

    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with (
            running_mcp_fixture(_calendar("Review"), wrap=guard) as configured_url,
            running_mcp_fixture(_calendar("Offsite"), wrap=guard, sse=True) as url,
        ):
            [configured, packaged] = guards
            path = "/ui-api/v1/mcp/oauth/reviews"
            async with open_served_lane_host(
                store, listener=open_loopback_listener()
            ) as host:
                sink = _keep_log_lines(logged)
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
                before = await person.view(path)
                assert before["status"] == "needs_authorization", before
                for closed in ("/mcp/oauth", "/mcp/oauth/callback/more"):
                    assert (await host.http.get(closed)).status_code == 404
                begun = await person.change(
                    "POST",
                    f"{path}/begin",
                    {"client_id": "perdura", "scopes": ["events:read"]},
                )
                signed_in = await _sign_in(person, configured, begun)
                assert signed_in["status"] == "authorized", signed_in
                await ask(person, context, "reviews", "Review", "Monday")

                # The server accepts only the newest token from here on.
                for number, day in ((1, "Tuesday"), (2, "Wednesday")):
                    await person.change("POST", f"{path}/refresh")
                    assert configured.granted[-1]["refresh_token"] == (
                        f"refresh-{number}"
                    )
                    await ask(person, context, "reviews", "Review", day)

                await _admit_and_bind(
                    person, context, "team-calendar", "1.2.0", _package(url)
                )
                begun = await person.change(
                    "POST",
                    "/ui-api/v1/mcp/oauth/team-calendar%2Fcloud/begin",
                    {"client_id": "perdura", "scopes": []},
                )
                await _sign_in(person, packaged, begun)
                await ask(person, context, "team-calendar/cloud", "Offsite", "Thursday")

                # A second sign-in keeps what the other server signed in with.
                wider = await person.change(
                    "POST", f"{path}/step-up", {"scopes": ["events:write"]}
                )
                asked = parse_qs(urlsplit(str(wider["authorization_url"])).query)
                assert asked["scope"] == ["events:read events:write"]
                signed_in = await _sign_in(person, configured, wider)
                assert signed_in["status"] == "authorized"

                # A workspace inherits the token like any secret of its parent,
                # also without the package the other credential belongs to.
                other = await person.workspace("Notes")
                script.when("What is on Friday?", _call("reviews", "Friday"))
                await person.write(other, "What is on Friday?")
                await person.allows(other, "Next: Review on Friday")

                # Disabling the name there takes it away from that workspace only.
                settings = await person.view(f"/ui-api/v1/contexts/{context}/settings")
                names = set(
                    re.findall(r"mcp\.oauth\.\w+\.access", json.dumps(settings))
                )
                assert len(names) == 2, settings
                for name in names:
                    held = await person.view(f"/ui-api/v1/contexts/{other}/settings")
                    await person.change(
                        "PATCH",
                        f"/ui-api/v1/contexts/{other}/secrets/{name}",
                        {"expected_revision": held["revision"], "decision": "disable"},
                    )
                script.when("What is left?", _TRY_REVIEWS)
                await person.write(other, "What is left?")
                refused = await person.told(other, "Refused: ")
                assert "no exact committed binding" in refused
                await ask(person, context, "reviews", "Review", "Friday")
                shown = json.dumps(
                    [await person.messages(item) for item in (context, other)]
                )
                logger.remove(sink)

            async with open_served_lane_host(store) as host:
                person = Person(host)
                assert (await person.view(path))["status"] == "authorized"
                await ask(person, context, "reviews", "Review", "Saturday")
                await ask(person, context, "team-calendar/cloud", "Offsite", "Sunday")
                shown += json.dumps(await person.messages(context))

        assert logged
        assert not _where_tokens_stand(
            messages=shown, prompts=script.asked(), log="".join(logged)
        )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed program that calls one tool twice around a pause of the test.",
)
def _call_twice(server: str) -> str:
    return (
        "import asyncio\n"
        f"server = await mcp.connect({server!r})\n"
        "async def ask(day):\n"
        "    event = await server.call('next_event', day=day)\n"
        "    [said] = [b['text'] for b in event['content'] if b['type'] == 'text']\n"
        "    return said\n"
        "said = [await ask('Monday')]\n"
        "await me.dashboard.send(f'First: {said}')\n"
        "said = await asyncio.gather(ask('Tuesday'), ask('Friday'))\n"
        f"await mcp.connect({server!r})\n"
        "await me.dashboard.send(f'Then: {said}')"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed program that reports how one call to a scripted server ended.",
)
def _try(server: str, label: str) -> str:
    return (
        "try:\n"
        f"    server = await mcp.connect({server!r})\n"
        "    await server.call('next_event', day='Sunday')\n"
        "except OperationFailed as error:\n"
        f"    await me.dashboard.send(f'{label}: {{error}}')"
    )


@pytest.mark.parametrize("sse", (False, True), ids=("streamable-http", "sse"))
async def test_the_host_renews_a_sign_in_that_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sse: bool
) -> None:
    store = tmp_path / "instance"
    guards: list[_SignInServer] = []
    logged: list[str] = []
    asked: list[str] = []

    def guard(served: ASGIApp) -> ASGIApp:
        guards.append(_SignInServer(served))
        return guards[-1]

    calendar = FastMCP("calendar", stateless_http=True)

    @calendar.tool()
    def next_event(day: str) -> str:
        asked.append(day)
        if day == "Monday":
            # The token ends while the session that sent it stays open.
            server.expire()
        return f"Review on {day}"

    path = "/ui-api/v1/mcp/oauth/reviews"
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with (
            running_mcp_fixture(calendar, wrap=guard, sse=sse) as url,
            open_served_lane_host(store, listener=open_loopback_listener()) as host,
        ):
            [server] = guards
            sink = _keep_log_lines(logged)
            person = Person(host)
            context = await person.personal()
            transport = "sse" if sse else "streamable-http"
            await _configure(
                person, {"name": "reviews", "transport": transport, "url": url}
            )

            async def signs_in() -> None:
                begun = await person.change(
                    "POST", f"{path}/begin", {"client_id": "perdura", "scopes": []}
                )
                assert (await _sign_in(person, server, begun))["status"] == "authorized"

            await signs_in()

            # Two calls find the token ended: one refresh, and each runs once.
            script.when("Compare the days.", _call_twice("reviews"))
            await person.write(context, "Compare the days.")
            await person.allows(
                context, "Then: ['Review on Tuesday', 'Review on Friday']", "always"
            )
            assert sorted(asked) == ["Friday", "Monday", "Tuesday"]
            assert len(server.granted) == 2

            # A token about to end is renewed before the server refuses it.
            server.lasts = 1
            await person.change("POST", f"{path}/refresh")
            server.lasts = None
            granted, refusals = len(server.granted), server.refused_calls
            ends = time() + 1

            async def ended() -> bool | None:
                return time() >= ends or None

            await person.until(ended, "the end of the token", context=context)
            script.when("What is on Saturday?", _call("reviews", "Saturday"))
            await person.write(context, "What is on Saturday?")
            await person.told(context, "Next: Review on Saturday")
            assert len(server.granted) == granted + 1
            assert server.refused_calls == refusals

            # An authorization server that is down does not end the sign-in.
            server.expire()
            server.refuses = 503
            script.when("Is it down?", _try("reviews", "Down"))
            await person.write(context, "Is it down?")
            told = await person.told(context, "Down: ")
            assert "did not renew it" in told, told
            assert (await person.view(path))["status"] == "authorized"

            # A refused refresh token does, and the message says where to go.
            server.refuses = 400
            script.when("Is it over?", _try("reviews", "Over"))
            await person.write(context, "Is it over?")
            told = await person.told(context, "Over: ")
            assert "requires operator authorization" in told, told
            assert "entry in Dashboard Plugins" in told, told
            assert (await person.view(path))["status"] == "needs_authorization"
            assert "Sunday" not in asked

            server.refuses = 0
            await signs_in()
            script.when("What is on Thursday?", _call("reviews", "Thursday"))
            await person.write(context, "What is on Thursday?")
            await person.told(context, "Next: Review on Thursday")
            shown = json.dumps(await person.messages(context))
            logger.remove(sink)

        assert not _where_tokens_stand(
            messages=shown, prompts=script.asked(), log="".join(logged)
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
