"""A value one call returns is accepted by the next call an Agent makes with it.

One Context traverses the real public Context API against a real instance, a real
scripted inference peer, a real sandbox subprocess and a real Context MessageLog:

- code that does not parse is refused before the next block runs;
- `me.agentdir / name` and `me.agentdir / name` are path objects, and
  `show(path=)` takes both, the Context-shared file included;
- the reference `workspace.secrets.store` returns, and the one a row of
  `workspace.secrets.list()` carries, are accepted as a session spawn's `env`;
- a row of `events.list_subscriptions()` is cancelled through me.get(its id), a second
  cancel answers that it had ended, and an id of no subscription is refused.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_app import (
    read_test_context_state,
)
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    read_written_json_object,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
    SecretBindingPermissionObject,
)
from perdura.abi.tool.control_status import ControlState
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId as NativeContextId
from perdura.sdk import ContextId
from returns.result import Success

_NOTE_BODY = "instance note body"
_LOCAL_BODY = "run private body"
_HELD_VALUE = "twelve-chars"

_DOES_NOT_PARSE_CODE = "total = (1 +\nprint('never runs'"

_DOES_NOT_PARSE_PROGRAM = execute_python_turn(
    "Writing a block Python cannot parse.",
    _DOES_NOT_PARSE_CODE,
)

_STORE_PROGRAM = execute_python_turn(
    "Create the Context secret whose exact binding the operator will grant.",
    f'stored = await workspace.secrets.store("returned_value_probe", "{_HELD_VALUE}")',
)


class _SecretBindingInference(QueuedInferenceServer):
    def __init__(self):
        super().__init__(
            (
                _DOES_NOT_PARSE_PROGRAM,
                _STORE_PROGRAM,
                _CHAIN_PROGRAM,
                _RETURN_REPORT_PROGRAM,
            )
        )
        self._responses = deque(
            (
                _DOES_NOT_PARSE_PROGRAM,
                _STORE_PROGRAM,
                _CHAIN_PROGRAM,
                _RETURN_REPORT_PROGRAM,
            )
        )
        self.binding_ready = threading.Event()
        self.binding_granted = threading.Event()

    def _select_response(self):
        turn = self._responses.popleft()
        if turn is _CHAIN_PROGRAM:
            self.binding_ready.set()
            if not self.binding_granted.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("The exact new binding was not authorized")
        return turn


# The stored value never reaches the report: the command prints only how many
# characters its environment variable held.
_CHAIN_PROGRAM = execute_python_turn(
    "Passing each returned value to the call that takes it.",
    f"""note = me.agentdir / "returned-value-note.md"
note.write_text("{_NOTE_BODY}", encoding="utf-8")
shown_note = await show(path=note)
local = me.agentdir / "returned-value-local.txt"
local.write_text("{_LOCAL_BODY}", encoding="utf-8")
shown_local = await show(path=local)

session = await shell.new_session()
count_held = ["bash", "-c", 'printf %s "$HELD" | wc -c']
from_store = await (session.spawn(count_held, env={{"HELD": stored}}, timeout=30))
rows = await workspace.secrets.list()
from_rows = [
    (await (session.spawn(count_held, env={{"HELD": row["reference"]}}, timeout=30)))["exit_code"]
    for row in rows
]

subscription = await events.subscribe(
    source=events.source.timer.after(3600.0),
)
listed = [
    row for row in await events.list_subscriptions()
    if row["subscription_id"] == subscription.subscription_id
]
first_cancel = await me.get(listed[0]["subscription_id"]).unsubscribe()
second_cancel = await me.get(listed[0]["subscription_id"]).unsubscribe()
try:
    await me.get("event:no-such-subscription").unsubscribe()
    refused_as = None
except Exception as refusal:
    refused_as = type(refusal).__name__
after_all = await events.list_subscriptions()
after_cancel = [
    row["status"] for row in after_all
    if row["subscription_id"] == subscription.subscription_id
]

report = {{
    "path_types": [type(note).__name__, type(local).__name__],
    "shown_note": shown_note["text"],
    "shown_local": shown_local["text"],
    "stored_type": type(stored).__name__,
    "from_store": [from_store["exit_code"], from_store["stdout"].strip()],
    "row_refs_are_references": [
        row["reference"] == stored.model_dump(mode="json") and row["reference"]["name"] == row["name"]
        for row in rows
    ],
    "from_rows": from_rows,
    "secret_origins": [row["origin"]["context_id"] == me.context_id for row in rows],
    "listed": len(listed),
    "listed_origin": [row["origin"] for row in listed],
    "first_cancel": first_cancel,
    "second_cancel": second_cancel,
    "refused_as": refused_as,
    "after_cancel": after_cancel,
}}""",
)

_RETURN_REPORT_PROGRAM = execute_python_turn(
    "Returning what the previous code recorded.",
    """later = await (session.spawn(
    ["bash", "-c", 'printf %s "$HELD"'], env={"HELD": stored}, timeout=30
))
report["later_secret_read"] = [later["exit_code"], later["stdout"]]
"""
    + written_report_return(),
)


_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()


@pytest.mark.anyio
async def test_each_returned_value_is_accepted_by_the_call_that_takes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    with _SecretBindingInference() as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            try:
                created = await create_agent_context(
                    host.sdk,
                    "pass each returned value on",
                    permissions=_OWNED_CONTEXT_PERMISSIONS,
                )
                ready = await anyio.to_thread.run_sync(
                    inference.binding_ready.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                assert ready
                owner = NativeContextId(str(created.context_id))
                snapshot = await view_context(
                    host_server_state(host.app).services.runtime, owner
                )
                [binding] = [
                    item
                    for item in snapshot.record.declarations.secret_bindings
                    if item.name == "returned_value_probe"
                ]
                target = SecretBindingPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    owner=IMProfileOwner.context(owner),
                    name=binding.name,
                    binding_identity=binding.binding_identity,
                )
                path = f"/ui-api/v1/contexts/{owner}/permissions"
                current = await host.http.get(path)
                assert current.status_code == 200, current.text
                granted = await host.http.patch(
                    path,
                    headers={"Idempotency-Key": "grant-created-secret-binding-read"},
                    json={
                        "expected_revision": current.json()["revision"],
                        "permissions": {
                            "rules": [
                                {
                                    "object": target.model_dump(mode="json"),
                                    "level": "read",
                                    "lifetime": "task",
                                }
                            ]
                        },
                    },
                )
                assert granted.status_code == 200, granted.text
            finally:
                inference.binding_granted.set()
            completed = await wait_for_store_completion(
                host.store_root, ContextId(created.context_id)
            )
            assert isinstance(completed, Success), completed
            run = completed.unwrap()
            # Four scripted turns and the reply that ends the inference.
            assert inference.request_count == 5

            state = await read_test_context_state(
                store_root, NativeContextId(run.context_id)
            )
            # Code that does not parse runs as no CodeRun: its call is answered
            # with the refusal, and the three later blocks each run.
            settled = [
                state.code_run_end(record.code_run_id) for record in state.code_runs
            ]
            assert [None if item is None else item.outcome for item in settled] == [
                CodeRunOutcome.SUCCEEDED
            ] * 3, [
                None
                if item is None
                else (item.outcome, item.detail, item.exception_type, item.traceback)
                for item in settled
            ]
            refused = json.dumps(inference.received_payloads[1]["messages"][-1])
            assert "SyntaxError" in refused or "parse" in refused, refused

            report = await read_written_json_object(
                store_root,
                NativeContextId(run.context_id),
                context="the returned report",
            )
            assert report["path_types"] == ["PosixPath", "PosixPath"]
            assert report["shown_note"] == _NOTE_BODY
            assert report["shown_local"] == _LOCAL_BODY

            assert report["later_secret_read"] == [0, "[redacted-secret]"]
            assert report["stored_type"] == "OpaqueSecretRef"
            assert report["from_store"] == [0, str(len(_HELD_VALUE))]
            rows = report["row_refs_are_references"]
            assert isinstance(rows, list) and rows
            assert report["row_refs_are_references"] == [True] * len(rows)
            assert report["from_rows"] == [0] * len(rows)
            assert report["secret_origins"] == [True] * len(rows)

            assert report["listed"] == 1
            assert report["listed_origin"] == ["agent"]
            assert report["first_cancel"] == {"status": ControlState.CANCELLED.value}
            assert report["second_cancel"] == {
                "status": ControlState.ALREADY_ENDED.value
            }
            assert report["refused_as"] == "OperationFailed"
            assert report["after_cancel"] == ["cancelled"]


pytestmark = pytest.mark.contract_family("runtime.execution")
