# Messages from outside that a released build took in

Stores the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left after a normal stop. `identities.json` names the Context, and
the Messages of the first store by the first line of their text.

| Store | State the Host left |
| --- | --- |
| `mail_and_imported_history` | A Context created with an imported conversation of two Messages, then given a mail from `lin@example.test`, which its second Run read and did not answer. |
| `approval_answered` | A command outside the sandbox asked for an approval and the person gave it. The Step of the command failed; the next one read the answer, and the Run ended. |

v0.1.4 lets a Run read the answer to its card before it ends, also when the
code that waited for the approval returns in the same Step.

## Capture

A clone at the release tag added this module as
`packages/perdura/tests/integration/runtime/test_capture_messages.py` and ran it
with `RELEASED_CAPTURE_DIR=<directory> just targeted <module>`.

```python
"""Capture stores a released (v0.1.4) Host writes of Messages from outside."""

from __future__ import annotations

import json as _json
import os
import shutil as _shutil
from pathlib import Path

import perdura.bootstrap.application_host as _application_host
import perdura.infra.process.host_cli as _host_cli
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.email import EmailAddress, EmailEvent
from perdura.abi.plugin.gateway import GatewayProfile, GatewayProfileId
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_email_event,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.primitive.identities import ContextId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

OUT = Path(os.environ.get("RELEASED_CAPTURE_DIR", "/nonexistent"))
ROOT = Path("/private/var/tmp/perdura-released-messages")
_refusals = _application_host.default_file_refusals
_application_host.default_file_refusals = lambda *, host_home: _refusals(
    host_home=Path("/perdura-fixture-home")
)
_environment = _host_cli.HostCliExecutor.execution_environment


def _neutral_environment(self, *, instance_id, context_id):
    return _environment(
        self, instance_id=instance_id, context_id=context_id
    ).model_copy(update={"principal_identity": "posix-euid:1000"})


_host_cli.HostCliExecutor.execution_environment = _neutral_environment

_EFFECT = (
    "ran = shell.external(['/bin/sh', '-c', 'echo marked'], "
    "justification='Mark the ledger.')\n"
    "print((await ran)['stdout'])"
)
_REPLIES = "return 'Ready.'"


def _store(name: str) -> Path:
    if (ROOT / name).exists():
        _shutil.rmtree(ROOT / name)
    (ROOT / name).mkdir(parents=True)
    return ROOT / name / "instance"


def _keep(store: Path, name: str, **facts: object) -> None:
    target = OUT / name
    if target.exists():
        _shutil.rmtree(target)
    _shutil.copytree(
        store,
        target / "instance",
        symlinks=True,
        ignore=_shutil.ignore_patterns("*.lock", "*.lock.*", "cache", "runtime", "logs"),
    )
    (target / "identities.json").write_text(
        _json.dumps(facts, sort_keys=True, indent=2) + "\n"
    )


async def _create(host, **spec: object) -> str:
    created = await host.http.post(
        "/api/v1/contexts",
        json={
            "goal": "Answer whoever writes.",
            "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": [], **spec},
        },
        headers=headers("create", "create"),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def test_capture_mail_and_imported_history(monkeypatch) -> None:
    store = _store("mail_and_imported_history")
    turns = (
        execute_python_turn("Begin.", _REPLIES),
        execute_python_turn("Read the mail.", "return 'Read.'"),
    )
    async with scripted_inference(store, monkeypatch, turns):
        async with open_lane_host(store) as host:
            state = host_server_state(host.app)
            context_id = await _create(
                host,
                initial_channel_history=[
                    {"role": "user", "content": "Which day suits you?"},
                    {"role": "assistant", "content": "Let me look."},
                ],
            )
            await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda seen: bool(seen.runs)
                and seen.runs[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
                what="the first Run to end",
            )
            runtime = state.services.plugin_library_runtime
            envelope = normalize_email_event(
                GatewayProfile(
                    profile_id=GatewayProfileId("email:work"),
                    owner=IMProfileOwner.instance(),
                    platform="email",
                    connection_name="work",
                ),
                EmailEvent(
                    uidvalidity="1",
                    imap_uid="7",
                    folder="INBOX",
                    subject="Which day?",
                    sender=EmailAddress(name="Lin", address="lin@example.test"),
                ),
                occurred_at=OccurredAt(runtime.command_time()),
            )
            await CommunicationIngressService(
                runtime, goal_grants=GoalApprovalGrants()
            ).ingest_bound(
                envelope,
                context_id=ContextId(context_id),
                channel_id=operator_channel_id(ContextId(context_id)),
            )
            seen = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda seen: len(seen.runs) == 2
                and seen.runs[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
                what="the Run that read the mail to end",
            )
            ids = {
                getattr(m.content, "text", "").split("\n")[0]: str(m.message_id)
                for m in seen.communication.messages
            }
    _keep(store, "mail_and_imported_history", context_id=context_id, messages=ids)


async def test_capture_approval_answered(monkeypatch) -> None:
    store = _store("approval_answered")
    turns = (
        execute_python_turn("Mark.", _EFFECT),
        execute_python_turn("Report.", _REPLIES),
    )
    async with scripted_inference(store, monkeypatch, turns):
        async with open_lane_host(store) as host:
            state = host_server_state(host.app)
            context_id = await _create(host)
            asked = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda seen: any(
                    getattr(m.content, "request", None) is not None
                    for m in seen.communication.messages
                ),
                what="the approval card",
            )
            card = next(
                m
                for m in asked.communication.messages
                if getattr(m.content, "request", None) is not None
            )
            answered = await host.http.post(
                f"/api/v1/contexts/{context_id}/channels/messages/respond",
                json={
                    "channel_id": str(operator_channel_id(ContextId(context_id))),
                    "reply_to_message_id": str(card.message_id),
                    "response": {"intent": "approval", "decision": "for_task"},
                },
                headers=headers("answer", "answer"),
            )
            assert answered.status_code == 200, answered.text
            await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda seen: bool(seen.runs)
                and seen.runs[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
                what="the Run to end",
            )
    _keep(store, "approval_answered", context_id=context_id, card_id=str(card.message_id))
```

The extraction of `released_step_work_1/README.md` kept each store, and left out
the same files.
