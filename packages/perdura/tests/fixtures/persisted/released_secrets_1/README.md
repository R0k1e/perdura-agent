# Secrets a released build bound

The store the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left once an operator had bound secrets. `identities.json` names the
Context. Every value is made up for this fixture.

| Value | State |
| --- | --- |
| `fixture-context` | Bound as the Context's `LEDGER_TOKEN`, after replacing `fixture-context-old`. |
| `fixture-instance` | Bound as the Instance's `SHARED_TOKEN`. |
| `fixture-uncommitted` | Written, but its command never committed. |

`secrets/operations.json` is the receipts file that release kept beside the
values. The API token, configuration, traces and caches were left out.

## Capture

A checkout of the release tag, with its own environment and its Builtin
declaration documents generated, ran this script with an empty Home, the
`packages/perdura/tests` directory on `PYTHONPATH`,
`PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring` and
`RELEASED_CAPTURE_DIR=<directory>`. It fixes the Instance root, the Home of the
default File refusals and the Host principal, so the store carries no value of
the machine that wrote it.

```python
"""Capture the store a released (v0.1.4) Host leaves once secrets are bound."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import perdura.bootstrap.application_host as application_host
import perdura.infra.process.host_cli as host_cli
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.config.paths import (
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId

OUT = Path(os.environ["RELEASED_CAPTURE_DIR"])
ROOT = Path("/private/var/tmp/perdura-released")
_refusals = application_host.default_file_refusals
application_host.default_file_refusals = lambda *, host_home: _refusals(
    host_home=Path("/perdura-fixture-home")
)
_environment = host_cli.HostCliExecutor.execution_environment


def _neutral_environment(self, *, instance_id, context_id):
    return _environment(
        self, instance_id=instance_id, context_id=context_id
    ).model_copy(update={"principal_identity": "posix-euid:1000"})


host_cli.HostCliExecutor.execution_environment = _neutral_environment


async def capture() -> None:
    shutil.rmtree(ROOT / "bound_secrets", ignore_errors=True)
    store = ROOT / "bound_secrets" / "instance"
    store.parent.mkdir(parents=True)
    async with open_lane_host(store) as host:
        created = await host.http.post(
            "/ui-api/v1/contexts",
            json={"name": "Ledger"},
            headers=headers("create", "create"),
        )
        assert created.status_code == 200, created.text
        context_id = created.json()["context_id"]
        settings = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/settings", headers=headers("read")
        )
        revision = settings.json()["revision"]
        for offset, value in enumerate(("fixture-context-old", "fixture-context")):
            written = await host.http.patch(
                f"/ui-api/v1/contexts/{context_id}/secrets/LEDGER_TOKEN",
                json={
                    "expected_revision": revision + offset,
                    "decision": "bind",
                    "value": value,
                },
                headers=headers(f"write-{offset}", f"write-{offset}"),
            )
            assert written.status_code == 200, written.text
        services = host_server_state(host.app).services
        await services.settings.write_instance_secret(
            services.runtime,
            "SHARED_TOKEN",
            "fixture-instance",
            IdempotencyKey("write-instance"),
        )
    # The value of a write whose Host died before its command committed.
    SecretOperationBackend(
        instance_secrets_operations_path(store),
        LocalSecretBackend(instance_secrets_dir(store) / "secrets.json"),
    ).set(
        CommandId("never-committed"),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=context_id,
            name="UNCOMMITTED_TOKEN",
        ),
        "fixture-uncommitted",
    )
    target = OUT / "released_secrets_1"
    for kept in (
        "_instance/db/domain.db",
        *(str(p.relative_to(store)) for p in store.glob("contexts/*/domain.db")),
        "secrets/operations.json",
        "secrets/secrets.json",
    ):
        (target / "instance" / kept).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(store / kept, target / "instance" / kept)
    (target / "identities.json").write_text(
        json.dumps({"context_id": context_id}, indent=2) + "\n"
    )


asyncio.run(capture())
```
