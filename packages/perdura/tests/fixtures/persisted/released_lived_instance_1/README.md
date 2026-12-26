# An Instance a person lived with

One store the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) wrote, packed as `instance.tar.xz`. It holds the forms the other
released fixtures lack, as ordinary use leaves them. `identities.json` names the
Contexts.

| Context | What was done with it |
| --- | --- |
| Personal | Handed a tracker to a workspace of its own; the settings of the Instance, a webhook, chat accounts and an email connection belong to it. |
| `ledger_id` | Its own time zone, secrets (one disabled), a Plugin bound and one disabled, a reference to a file of another workspace. |
| `deleted_id` | Archived and deleted: the directory keeps its identities only. |
| `archived_id` | Archived. |
| `restored_id` | Archived and restored, renamed, its goal changed twice; it shares a file, and the model refused its turn, which was retried. |
| `opened_id` | Opened by Personal, waiting with open work, paused by the person. |
| `watch_id` | Timers of every kind, a file watch and a webhook: used up, cancelled, paused after failures and still running. WorkItems in every phase and with every wait. An open card, a file sent, Web requests and downloads, a helper that was given arguments and still owes a number, a Step that failed; paused, resumed and cancelled by the person. |
| `asleep_id` | Created with arguments; its Agent suspended itself for five days. |

One Plugin was added and removed, one added and switched off. Of three chat
accounts one was removed, one is refused by its service and one works. The
partition `instance.plugin_selection` is empty: no code of v0.1.4 writes it.

## Capture

A clone of v0.1.4 at `/private/var/tmp/perdura-v014` captured it with the module
of `released_step_work_1/README.md` (its imports, `_store`, `_keep`, `_reached`,
`_allow_host_commands` and `_record_settings`), with `ROOT` at
`/private/var/tmp/perdura-lived` and the code below. The test ends with the
complaint of the scripted model about the turns it was not given, after the store
is kept; those turns are the ones the model refuses.

```python
async def _workspace(host: LaneHost, name: str) -> str:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": name},
        headers=headers(f"create-{name}", f"create-{name}"),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def _change(host: LaneHost, workspace_id: str, action: str) -> None:
    """Archive, restore or delete a workspace as the Dashboard does."""

    path = f"/ui-api/v1/workspaces/{workspace_id}"
    key = f"{action}-{workspace_id[-12:]}"
    body = {}
    if action != "delete":
        lifecycle = await host.http.get(f"{path}/lifecycle", headers=headers(key, key))
        assert lifecycle.status_code == 200, lifecycle.text
        body = {"expected_revision": lifecycle.json()["revision"]}
    answer = await host.http.post(
        f"{path}:{action}",
        params={"wait_for_archived": "true"} if action == "archive" else {},
        json=body,
        headers=headers(key, key),
    )
    assert answer.status_code == 200, answer.text


from helpers.queued_inference import NamingAnswer
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.infra.plugin.package_archive import build_canonical_plugin_package

import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


_WATCHER = '''
import time
from pathlib import Path
tried = {}
async def attempt(name, make):
    try:
        value = await make()
        tried[name] = "ok"
        return value
    except Exception as error:
        tried[name] = f"{type(error).__name__}: {error}"[:300]
box = Path(me.workspace)
(box / "inbox").mkdir(exist_ok=True)
(box / "report.md").write_text("# Report\\n")
msg = events.action.msg
timer = events.source.timer
every = await attempt("every", lambda: events.subscribe(source=timer.every(3600.0, max_fires=5), action=msg("Look again."), name="hourly"))
cron = await attempt("cron", lambda: events.subscribe(source=timer.cron("0 9 * * *", max_fires=30), action=msg("Morning."), name="morning"))
once = await attempt("once", lambda: events.subscribe(source=timer.after(0.5), action=msg("Once."), name="once"))
at = await attempt("at", lambda: events.subscribe(source=timer.at(time.time() + 864000), action=msg("Later."), name="later"))
gone = await attempt("gone", lambda: events.subscribe(source=timer.every(7200.0, max_fires=5), action=msg("Never."), name="gone"))
if gone is not None:
    await attempt("cancel", lambda: events.unsubscribe(gone.subscription_id))
broken = await attempt("spawn_fails", lambda: events.subscribe(source=timer.every(1.0, max_fires=20), action=events.action.spawn(["false"]), name="broken"))
backup = await attempt("spawn_ok", lambda: events.subscribe(source=timer.every(86400.0, max_fires=3), action=events.action.spawn(["true"]), name="backup"))
files = await attempt("file", lambda: events.subscribe(source=events.source.file.watch(["inbox/*.txt"], changes=["created"]), action=msg("A file came."), name="inbox"))
endpoint = await attempt("webhook", lambda: events.webhook.register("orders", endpoint_id="lived-orders"))
if endpoint is not None:
    await attempt("webhook_sub", lambda: events.subscribe(source=events.source.webhook(endpoint["endpoint_id"]), action=msg("An order."), name="orders"))
async def item(name, goal):
    return await attempt(name, lambda: work.create(goal, refs=[me.context], done_when="It is done."))
ready = await item("ready", "Not begun yet")
done = await item("done", "Write the report")
await attempt("done_start", lambda: done.start())
await attempt("done_complete", lambda: done.complete(title="Report", files=[box / "report.md"]))
dropped = await item("dropped", "No longer wanted")
await attempt("dropped_cancel", lambda: dropped.cancel())
failed = await item("failed", "Reach the old server")
await attempt("failed_start", lambda: failed.start())
await attempt("failed_cancel", lambda: failed.cancel("failed", note="Every address refused."))
changed = await item("changed", "First wording")
await attempt("changed_update", lambda: changed.update(goal="Second wording", done_when="It reads well."))
later = await item("later_item", "Wait for a day")
await attempt("later_start", lambda: later.start())
await attempt("later_wait", lambda: later.wait(timeout=864000.0))
hourly = await item("event_item", "Wait for the hourly look")
await attempt("event_start", lambda: hourly.start())
await attempt("event_wait", lambda: hourly.wait(every))
card = await attempt("card", lambda: me.dashboard.request_confirmation(title="Ship it?", body="Ship the report."))
asked = await item("asked_item", "Wait for the answer")
await attempt("asked_start", lambda: asked.start())
await attempt("asked_wait", lambda: asked.wait(card, cel_condition='message.meta.name == "communication.message_posted"'))
await attempt("send_file", lambda: me.dashboard.send("The report.", files=[box / "report.md"]))
helper = await attempt("helper", lambda: agents.create("Count the pages.", args={"files": [f"chapter-{number:02d}.md" for number in range(40)], "skip": "the index"}, returns=int))
page = await attempt("request", lambda: web.request("GET", "__ORIGIN__/page"))
kept = await attempt("download", lambda: web.download("__ORIGIN__/plan.bin", filename="plan.bin"))
unread = await attempt("unread", lambda: web.download("__ORIGIN__/unread.bin", filename="unread.bin"))
refused = await attempt("absent", lambda: web.request("GET", "__ORIGIN__/absent"))
ran = await attempt("shell", lambda: shell.external(["/bin/echo", "kept"], justification="Show it."))
(box / "tried.txt").write_text(repr(tried))
await suspend()
'''


class _Pages(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        absent = self.path == "/absent"
        self.send_response(404 if absent else 200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "10")
        self.end_headers()
        self.wfile.write(b"The plan.\n")

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@asynccontextmanager
async def _origin():
    server = ThreadingHTTPServer(("0.0.0.0", 0), _Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://0.0.0.0:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


async def _ok(answer, what: str):
    if answer.status_code != 200:
        _problem(f"{what}: {answer.status_code} {answer.text[:300]}")
        return None
    return answer.json()


def _problem(text: str) -> None:
    print(text)



async def _patch(host, path, body, key):
    return await _ok(
        await host.http.patch(path, json=body, headers=headers(key, key)), key
    )


async def _post(host, path, body, key, **more):
    return await _ok(
        await host.http.post(path, json=body, headers=headers(key, key), **more), key
    )


def _revision(host: LaneHost, context_id: str) -> int:
    runtime = host_server_state(host.app).services.runtime
    return runtime.resident_state(ContextId(context_id)).record.revision


def _control_revision(host: LaneHost, context_id: str) -> int:
    runtime = host_server_state(host.app).services.runtime
    return runtime.resident_state(ContextId(context_id)).record.control_revision


async def _person_settings(host: LaneHost) -> None:
    where = "/ui-api/v1/settings/instance"
    for key, body in {
        "profile": {"profile": {"user_timezone": "Europe/Berlin"}},
        "notify": {
            "notifications": {
                "interaction_popup_enabled": True,
                "interaction_sound_enabled": False,
            }
        },
        "diagnose": {"diagnostics": {"trace_enabled": True, "retention_max_traces": 50}},
        "numbers": {
            "execution": {
                "temperature": 0.4,
                "seed": 7,
                "code_context_keep_steps": 6,
                "observation_window": 9000,
                "observation_window_ceiling": 20000,
                "subagents_enabled": True,
            }
        },
        "allow": {
            "execution": {
                "always_allow": [{"kind": "shell-external", "target": "make"}, {"kind": "network", "target": "*"}]
            }
        },
    }.items():
        await _patch(host, where, body, f"lived-{key}")


async def _workspace_settings(host: LaneHost, context_id: str) -> None:
    base = f"/ui-api/v1/contexts/{context_id}"
    for key, patch in {
        "zone": {"profile": {"user_timezone": "Asia/Tokyo"}},
    }.items():
        await _patch(
            host,
            f"{base}/settings",
            {"expected_revision": _revision(host, context_id), "patch": patch},
            f"lived-context-{key}",
        )
    for key, name, decision, value in (
        ("bind", "CONTEXT_TOKEN", "bind", "lived-context-secret-value"),
        ("bind2", "OLD_TOKEN", "bind", "lived-old-secret-value"),
        ("off", "OLD_TOKEN", "disable", None),
    ):
        body = {"expected_revision": _revision(host, context_id), "decision": decision}
        if value is not None:
            body["value"] = value
        await _patch(host, f"{base}/secrets/{name}", body, f"lived-secret-{key}")


async def _plugins(host: LaneHost, context_id: str, root: Path) -> None:
    catalog = await host.http.get("/ui-api/v1/plugins/catalog")
    versions = {
        item["name"]: item["latest_version"] for item in catalog.json()["packages"]
    }
    web = versions["tool-web"]
    await _post(
        host,
        f"/ui-api/v1/plugins/tool-web/{web}/config",
        {"values": {"providers": ["tavily"]}},
        "lived-web-config",
    )
    # One Plugin a person added and removed again, one still there, switched off.
    for name in ("notes", "habits"):
        source = root / name
        (source / "dev.perdura").mkdir(parents=True)
        (source / "plugin.json").write_text(
            _json.dumps(
                {
                    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                    "name": name,
                    "version": "1.0.0",
                    "description": "A small Plugin.",
                    "extensions": {
                        "dev.perdura": {
                            "abi": 1,
                            "entrypoint": "dev.perdura/plugin.py:register",
                        }
                    },
                }
            )
        )
        (source / "dev.perdura" / "plugin.py").write_text(
            "def register(ctx):\n    return None\n"
        )
        await _ok(
            await host.http.post(
                "/ui-api/v1/plugins/package",
                files={
                    "file": (
                        "package.zip",
                        build_canonical_plugin_package(source).content,
                        "application/zip",
                    )
                },
                headers=headers(f"lived-add-{name}", f"lived-add-{name}"),
            ),
            f"add {name}",
        )
        await _post(
            host,
            f"/ui-api/v1/plugins/{name}/1.0.0/activate",
            {},
            f"lived-on-{name}",
            params={"scope": "instance"},
        )
        await _post(
            host,
            f"/ui-api/v1/plugins/{name}/deactivate",
            {},
            f"lived-off-{name}",
            params={"scope": "instance"},
        )
    await _ok(
        await host.http.delete(
            "/ui-api/v1/plugins/notes/1.0.0",
            headers=headers("lived-remove-notes", "lived-remove-notes"),
        ),
        "remove notes",
    )
    path = f"/ui-api/v1/contexts/{context_id}/plugins"
    for name, decision in (
        ("tool-web", {"decision": "disable"}),
        ("habits", {"decision": "bind", "version": "1.0.0"}),
    ):
        await _patch(
            host,
            f"{path}/{name}/binding",
            {"expected_revision": _revision(host, context_id), **decision},
            f"lived-{name}-{decision['decision']}",
        )


async def _accounts(host: LaneHost, transport: ScriptedFeishuTransport) -> None:
    catalog = await host.http.get("/ui-api/v1/plugins/catalog")
    (version,) = [
        item["latest_version"]
        for item in catalog.json()["packages"]
        if item["name"] == "feishu"
    ]
    broken, works, old = [
        {
            "name": name,
            "enabled": True,
            "fields": {"app_id": application, "app_secret": f"lived-{name}-value"},
            "account_identity": {
                "principal": application,
                "service": "https://open.feishu.cn",
            },
        }
        for name, application in (
            ("broken", "lived-broken-application"),
            ("works", ScriptedFeishuTransport.app_id),
            ("old", "lived-old-application"),
        )
    ]
    for key, accounts in (("three", [broken, works, old]), ("two", [broken, works])):
        await _post(
            host,
            f"/ui-api/v1/plugins/feishu/{version}/config",
            {"values": {"profiles": accounts}},
            f"lived-accounts-{key}",
        )
        await anyio.sleep(3)
    with anyio.move_on_after(20):
        await transport.message("inbound", "Hello from the chat")
    await anyio.sleep(2)


async def _shares(host: LaneHost, source: str, reader: str) -> None:
    uploaded = await _ok(
        await host.http.post(
            f"/ui-api/v1/contexts/{source}/upload",
            files={"file": ("plan.txt", b"The plan.\n", "text/plain")},
            headers=headers("lived-upload", "lived-upload"),
        ),
        "upload",
    )
    if uploaded is None:
        return
    await _post(
        host,
        f"/ui-api/v1/contexts/{source}/exports",
        {
            "export_id": "shared",
            "resource_id": uploaded["resource_id"],
            "expected_version": None,
            "label": "Shared plan",
        },
        "lived-export",
    )
    await _patch(
        host,
        f"/ui-api/v1/contexts/{source}/resource-grants",
        {
            "expected_revision": _revision(host, source),
            "resource_grants": [
                {
                    "resource": "export",
                    "audience": "context",
                    "grantee_context_id": reader,
                    "export_id": "shared",
                    "access": "read_only",
                }
            ],
        },
        "lived-grant",
    )
    await _post(
        host,
        f"/ui-api/v1/contexts/{reader}/references",
        {
            "source_context_id": source,
            "export_id": "shared",
            "mode": "live",
            "version": None,
            "label": "Shared plan",
        },
        "lived-reference",
    )


async def _daily_use(host, personal_id, watch, restored, opened) -> None:
    ui = "/ui-api/v1/contexts"
    _problem("SUBMISSIONS")
    results = await _ok(
        await host.http.get(f"/ui-api/v1/results", headers=headers("res", "res")), "results"
    )
    _problem(f"RESULTS {len(results['items'])}")
    for item in results["items"]:
        await _post(
            host,
            f"{ui}/{item['context_id']}/seen",
            {"kind": "result", "subject": item["series_id"], "version": item["version"]},
            f"lived-seen-{item['result_id'][:6]}",
        )
    for target in (personal_id, watch):
        channels = await _ok(
            await host.http.get(f"{ui}/{target}/channels", headers=headers("ch", "ch")),
            "channels",
        )
        for channel in channels:
            base = f"{ui}/{target}/channels/{channel['channel_id']}"
            told = await _ok(
                await host.http.get(f"{base}/messages", headers=headers("ms", "ms")), "messages"
            )
            items = told if isinstance(told, list) else (told or {}).get("items") or (told or {}).get("messages") or []
            _problem("MESSAGES " + _json.dumps(told)[:200])
            if items:
                await _post(
                    host,
                    f"{base}/seen",
                    {"through_message_id": items[-1]["message_id"]},
                    f"lived-read-{channel['channel_id'][:6]}",
                )
    detail = await _ok(
        await host.http.get(f"{ui}/{restored}", headers=headers("det", "det")), "detail"
    )
    for key, body in {
        "title": {"title": "The garden"},
        "goal": {"goal": "Keep the garden watered."},
        "goal2": {"goal": "Keep the garden watered and weeded."},
    }.items():
        await _patch(
            host,
            f"{ui}/{restored}",
            {"expected_revision": _revision(host, restored), **body},
            f"lived-{key}",
        )
    # Nothing is scripted for this turn, so the model service refuses it.
    await post_directed_message(host, restored, "Water the roses.")
    with anyio.move_on_after(40):
        await _reached(
            host,
            restored,
            lambda state: bool(state.runs) and state.runs[-1].phase in _ENDED,
            "the refused turn",
        )
    for target, action in (
        (restored, "retry"),
        (opened, "pause"),
        (watch, "pause"),
        (watch, "resume"),
        (watch, "cancel"),
    ):
        await _post(
            host,
            f"{ui}/{target}:{action}",
            {"expected_revision": _control_revision(host, target)},
            f"lived-{action}-{target[:4]}",
        )
        await anyio.sleep(2)


def _opened_by(host: LaneHost, personal_id: str) -> list[str]:
    entries = host_server_state(host.app).services.runtime.state.contexts.entries
    return [
        str(entry.intent.context_id)
        for entry in entries
        if entry.intent.parent_context_id == ContextId(personal_id)
        and entry.opened_message_id is not None
    ]


async def test_capture_lived(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Host of a person who used what the Dashboard and the Agents offer."""

    store = _store("lived")
    store.mkdir()
    (store / "config.yml").write_text(
        "public_base_url: https://perdura.example\n", encoding="utf-8"
    )
    turns = (
        execute_python_turn(
            "Hand it off.", "ws = await workspace.open('Build a tracker.')\nreturn"
        ),
        execute_python_turn("Begin.", "await suspend()"),
    )
    transport = ScriptedFeishuTransport(monkeypatch)
    transport.refusals = {
        "lived-broken-application": PermissionError("the application was revoked")
    }
    async with scripted_inference(store, monkeypatch, turns) as inference:
        inference.naming_answers.extend(
            NamingAnswer(run_name=f"Look number {number}", context_title=title)
            for number, title in enumerate(
                ("Tracker", None, "Inbox watch", None, None, None), start=1
            )
        )
        async with _origin() as origin, open_lane_host(store) as host:
            personal_id = await personal_context_id(host)
            before = set(_opened_by(host, personal_id))
            await post_directed_message(host, personal_id, "Build me a tracker.")
            with anyio.fail_after(60):
                while not (found := set(_opened_by(host, personal_id)) - before):
                    await anyio.sleep(0.05)
            (opened,) = found
            await _reached(
                host,
                opened,
                lambda state: bool(state.runs)
                and state.runs[-1].phase in _ENDED
                and inference.unserved_turns == 0,
                "the opened workspace waiting",
            )
            await _person_settings(host)
            await _record_settings(host)
            await _allow_host_commands(host)
            ledger = await _workspace(host, "Ledger")
            deleted = await _workspace(host, "Trip")
            await _change(host, deleted, "archive")
            await _change(host, deleted, "delete")
            archived = await _workspace(host, "Winter")
            await _change(host, archived, "archive")
            restored = await _workspace(host, "Garden")
            await _change(host, restored, "archive")
            await _change(host, restored, "restore")
            await _workspace_settings(host, ledger)
            await _plugins(host, ledger, store.parent / "sources")
            await _shares(host, restored, ledger)
            try:
                inference.enqueue_response(
                    execute_python_turn("Sleep.", "await suspend(timeout=432000.0)")
                )
                asleep = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        goal="Look at the weather in five days.",
                        args={"city": "Kyoto"},
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("lived-asleep"),
                )
                assert isinstance(asleep, Success), asleep
                asleep_id = str(asleep.unwrap().context_id)
                await _reached(
                    host,
                    asleep_id,
                    lambda state: bool(state.runs)
                    and state.runs[-1].phase.value == "waiting",
                    "the sleeping workspace",
                )
                # The timer of the watching Agent wakes it, and each wake needs an answer.
                inference.enqueue_response(execute_python_turn(
                        "Set up the watch.", _WATCHER.replace("__ORIGIN__", origin)
                    ))
                inference.enqueue_response(
                    execute_python_turn("Read the old list.", "raise ValueError('no list')")
                )
                for _ in range(3):
                    inference.enqueue_response(execute_python_turn("Wait.", "await suspend()"))
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        goal="Watch the inbox and keep the report.",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("lived-watch"),
                )
                assert isinstance(created, Success), created
                watch = str(created.unwrap().context_id)
                await _reached(
                    host,
                    watch,
                    lambda state: any(
                        item.status.value == "paused" for item in state.events.subscriptions
                    ),
                    "the failing command paused",
                )
                with anyio.move_on_after(120):
                    while not list(store.rglob("tried.txt")):
                        await anyio.sleep(0.5)
                await anyio.sleep(3)
                for path in store.rglob("tried.txt"):
                    _problem(path.read_text().replace("', '", "\n"))
                    path.unlink()
                inference._responses.clear()
                _problem(f"UNSERVED {inference.unserved_turns}")
                await _accounts(host, transport)
                await _daily_use(host, personal_id, watch, restored, opened)
            except BaseException as error:
                _problem(f"BODY {type(error).__name__}: {error}"[:1500])
                raise
            finally:
                for _ in range(4):
                    transport.close()
        _keep(
            store,
            "lived",
            personal_id=personal_id,
            ledger_id=ledger,
            deleted_id=deleted,
            archived_id=archived,
            restored_id=restored,
            opened_id=opened,
            watch_id=watch,
            asleep_id=asleep_id,
        )
```

Each store was taken with its WAL checkpointed, `journal_mode=DELETE` and
`VACUUM`; the `namespace`, `shared`, `resources` and `python-values` directories
of each Context, the resources of the Instance and its secrets were kept. The
secrets are the made-up values of the code above and one webhook secret the
throwaway Host generated.
