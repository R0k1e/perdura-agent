# Times that came while a workspace was paused, and all a person forbade

One store the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) wrote, packed as `instance.tar.xz`. `identities.json` names the
Contexts.

| Context | What was done with it |
| --- | --- |
| `personal_id` | Holds the eight refusals of credential files it was born with, and one of a folder the person added. |
| `forbidden_id` | The person stored a rule of level `none` for an object of every kind, and for each runtime resource a person answers for. |
| `asleep_id` | Its Agent suspended itself for 30 seconds; the person paused the workspace, and the time passed. |
| `watch_id` | Its Agent waits 30 seconds on one WorkItem and as long for the answer to a card on another; paused before both times passed. |
| `woken_id` | Its Agent suspended itself for five seconds, was woken and suspended itself again. |

## Capture

A clone of v0.1.4 at `/private/var/tmp/perdura-v014` captured it with the module
of `released_step_work_1/README.md` (its imports, `_store`, `_keep` and
`_reached`), with `ROOT` at `/private/var/tmp/perdura-lived` and the code below.

```python
async def _workspace(host: LaneHost, name: str) -> str:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": name},
        headers=headers(f"create-{name}", f"create-{name}"),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


def _control_revision(host: LaneHost, context_id: str) -> int:
    runtime = host_server_state(host.app).services.runtime
    return runtime.resident_state(ContextId(context_id)).record.control_revision


_TIMED = (
    "item = await work.create('Wait for the parcel', refs=[me.context], done_when='It is here.')\n"
    "await item.start()\n"
    "await item.wait(timeout=30.0)\n"
    "card = await me.dashboard.request_confirmation(title='Ship it?', body='Ship the report.')\n"
    "asked = await work.create('Wait for the answer', refs=[me.context], done_when='It is given.')\n"
    "await asked.start()\n"
    "await asked.wait(card, cel_condition='message.meta.name == \"communication.message_posted\"', timeout=30.0)\n"
    "await suspend()"
)


def _objects(context_id: str) -> dict[str, dict]:
    owner = {"scope": "instance", "owner_id": "instance"}
    account = {
        "kind": "messaging_account",
        "owner": owner,
        "platform": "example",
        "profile_name": "main",
        "account_identity": "account-one",
        "service_identity": "https://example.test/send",
    }
    named = {
        "file": {"kind": "filesystem", "namespace": "host", "owner_context_id": None, "path": "/srv/ledger", "extent": "directory"},
        "endpoint": {"kind": "network_endpoint", "namespace": "task", "host": "api.example.test", "port": 443},
        "plugin": {"kind": "plugin_binding", "context_id": context_id, "package_name": "mail-tools"},
        "command": {"kind": "execution_environment", "context_id": context_id, "boundary": "host", "principal_identity": "posix-euid:1000", "argv": ["deploy", "the site"], "cwd": "/srv", "input_digest": None},
        "sandbox": {"kind": "execution_environment", "context_id": context_id, "boundary": "sandbox", "principal_identity": "posix-euid:1000", "argv": [], "cwd": None, "input_digest": None},
        "context": {"kind": "context", "context_id": "blocked-conversation"},
        "channel": {"kind": "channel", "context_id": context_id, "channel_id": "conversation"},
        "account": account,
        "counterpart": {"kind": "messaging_counterpart", "account": account | {"instance_id": "local"}, "counterpart_kind": "email", "counterpart_id": "someone@example.test"},
        "browser": {"kind": "browser_workspace", "context_id": context_id, "profile_identity": "default"},
        "mcp": {"kind": "mcp_server", "owner": owner, "name": "tracker", "endpoint_identity": "https://mcp.example.test/tracker"},
        "catalog": {"kind": "plugin_catalog", "catalog_identity": "default"},
        "python": {"kind": "python_environment", "context_id": context_id, "environment_identity": "default"},
        "secret": {"kind": "secret_binding", "owner": owner, "name": "LEDGER_TOKEN", "binding_identity": "ledger-binding"},
        "webhook": {"kind": "webhook_endpoint", "owner": owner, "endpoint_identity": "orders"},
        "resource": {"kind": "runtime_resource", "context_id": context_id, "resource_kind": "job", "resource_identity": "nightly"},
        "service": {"kind": "service", "owner": owner, "service_identity": "ledger", "endpoint_identity": "https://ledger.example.test"},
        "all": {"kind": "all"},
    }
    # What a person answers on a card of the Agent that asks for it.
    for kind in (
        "workspace_folder",
        "workspace_deletion",
        "instance_credential_deletion",
        "instance_plugin_change",
        "instance_setting_change",
    ):
        named[kind] = named["resource"] | {"resource_kind": kind}
    return {name: {"instance_id": "local"} | value for name, value in named.items()}


async def _forbid(host: LaneHost, context_id: str, objects: list[dict]) -> None:
    """Add a rule of level none for each object to those the Agent has."""

    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    read = await host.http.get(path)
    assert read.status_code == 200, read.text
    kept = [
        {key: rule[key] for key in ("id", "object", "level", "lifetime")}
        for rule in read.json()["local_permissions"]["rules"]
    ]
    changed = await host.http.patch(
        path,
        json={
            "expected_revision": read.json()["revision"],
            "permissions": {
                "rules": [
                    *kept,
                    *(
                        {"object": item, "level": "none", "lifetime": "continuing"}
                        for item in objects
                    ),
                ]
            },
        },
        headers=headers(f"forbid-{context_id[:6]}", f"forbid-{context_id[:6]}"),
    )
    assert changed.status_code == 200, changed.text


async def _agent(host: LaneHost, inference, name: str, code: str) -> str:
    inference.enqueue_response(execute_python_turn("Wait.", code))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=f"{name} for a while.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(f"held-{name}"),
    )
    assert isinstance(created, Success), created
    context_id = str(created.unwrap().context_id)
    await _reached(
        host,
        context_id,
        lambda state: bool(state.runs) and state.runs[-1].phase is RunPhase.WAITING,
        f"{name} waiting",
    )
    return context_id


async def test_capture_paused_and_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """Times that came while a workspace was paused, and all a person forbade."""

    store = _store("paused_and_forbidden")
    async with scripted_inference(store, monkeypatch, ()) as inference:
        async with open_lane_host(store) as host:
            personal_id = await personal_context_id(host)
            forbidden = await _workspace(host, "Ledger")
            await _forbid(host, forbidden, list(_objects(forbidden).values()))
            await _forbid(host, personal_id, [_objects(personal_id)["file"]])
            woken = await _agent(host, inference, "Rest", "await suspend(timeout=5.0)")
            inference.enqueue_response(execute_python_turn("Go on.", "await suspend()"))
            await _reached(
                host,
                woken,
                lambda state: len(state.steps) == 2
                and state.runs[-1].phase is RunPhase.WAITING,
                "the woken Agent waiting again",
            )
            paused = {}
            for name, code in {
                "Sleep": "await suspend(timeout=30.0)",
                "Watch": _TIMED,
            }.items():
                context_id = await _agent(host, inference, name, code)
                paused[name] = context_id
                answer = await host.http.post(
                    f"/ui-api/v1/contexts/{context_id}:pause",
                    json={"expected_revision": _control_revision(host, context_id)},
                    headers=headers(f"pause-{name}", f"pause-{name}"),
                )
                assert answer.status_code == 200, answer.text
            for name, context_id in paused.items():
                await _reached(
                    host,
                    context_id,
                    lambda state: all(
                        schedule.phase.value == "fired"
                        for schedule in state.schedules.schedules
                    )
                    and bool(state.schedules.schedules),
                    f"the times of {name} to pass",
                )
            await anyio.sleep(3)
    _keep(
        store,
        "paused_and_forbidden",
        personal_id=personal_id,
        forbidden_id=forbidden,
        woken_id=woken,
        asleep_id=paused["Sleep"],
        watch_id=paused["Watch"],
    )
```

The store was taken with its WAL checkpointed, `journal_mode=DELETE` and
`VACUUM`; the `namespace`, `shared`, `resources` and `python-values` directories
of each Context, the resources of the Instance and its secrets were kept. The
one secret is the made-up key of the scripted model service.
