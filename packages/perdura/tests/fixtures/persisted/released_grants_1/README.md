# Grants and blocks a released build stored

A store the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left after a person set the rules of its personal Agent, before the
next start turned the grants into always-allow entries. `identities.json`
names the Context.

| Store | State the Host left |
| --- | --- |
| `grants_and_blocks` | Beside the seeded credential blocks: a write grant on a folder, a network endpoint, a Plugin change, one whole command outside the sandbox, a block on an MCP server and a block on a conversation. |
| `removed_grant` | An Agent created through the Public API got a grant on `api.example.test:443` and a Plugin grant on `mail-tools`, Personal a write grant on `/srv/ledger`; the Agent was archived. The next v0.1.4 start stored the three entries and cleared Personal's rules (the archived Agent kept its rules); the person then removed every entry but `mail-tools` in Settings. A third v0.1.4 start kept exactly `mail-tools`. `identities.json` names `personal_id` and `archived_id`. |

A plain restart of v0.1.4 stored four always-allow entries for it: writing in
`/srv/ledger`, `api.example.test:443`, changing `mail-tools`, and the command
`deploy 'the site'` in `/srv`. It then deleted every rule of the Context.

## Capture

The clone and module of `released_step_work_1/README.md` captured it, with
this test added to the module:

```python
def _granted(instance_id: str, context_id: str) -> list[dict[str, object]]:
    def rule(target: dict[str, object], level: str = "read_write") -> dict[str, object]:
        return {
            "object": {"instance_id": instance_id, **target},
            "level": level,
            "lifetime": "continuing",
        }

    return [
        rule({"kind": "filesystem", "namespace": "host", "owner_context_id": None,
              "path": "/srv/ledger", "extent": "directory"}),
        rule({"kind": "network_endpoint", "namespace": "task",
              "host": "api.example.test", "port": 443}),
        rule({"kind": "plugin_binding", "context_id": context_id,
              "package_name": "mail-tools"}),
        rule({"kind": "execution_environment", "context_id": context_id,
              "boundary": "host", "principal_identity": "posix-euid:1000",
              "argv": ["deploy", "the site"], "cwd": "/srv"}),
        rule({"kind": "mcp_server", "owner": {"scope": "instance", "owner_id": "instance"},
              "name": "tracker", "endpoint_identity": "https://mcp.example.test/tracker"},
             "none"),
        rule({"kind": "context", "context_id": "blocked-conversation"}, "none"),
    ]


async def test_capture_grants_and_blocks() -> None:
    store = _store("grants_and_blocks")
    async with open_lane_host(store) as host:
        context_id = await personal_context_id(host)
        path = f"/ui-api/v1/contexts/{context_id}/permissions"
        current = await host.http.get(path)
        held = current.json()["local_permissions"]["rules"]
        instance_id = held[0]["object"]["instance_id"]
        changed = await host.http.patch(
            path,
            json={
                "expected_revision": current.json()["revision"],
                "permissions": {
                    "rules": [
                        {key: rule[key] for key in ("id", "object", "level", "lifetime")}
                        for rule in held
                    ]
                    + _granted(instance_id, context_id)
                },
            },
            headers=headers("grants-and-blocks", "grants-and-blocks"),
        )
        assert len(changed.json()["local_permissions"]["rules"]) == len(held) + 6
    _keep(store, "grants_and_blocks", context_id=context_id)
```

The Host stopped normally. The copy is made as for `released_step_work_1`.

`removed_grant` was captured by `test_capture_removed_grant` in the same module: two Host starts, the permission patches of
`grants_and_blocks`, `POST /ui-api/v1/workspaces/{id}:archive?wait_for_archived=true`, and `PATCH /ui-api/v1/settings/instance` with
`{"execution": {"always_allow": [<the mail-tools entry>]}}`.
