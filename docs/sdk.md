# SDK and programmatic runs

The Public HTTP API under `/api/v1` is the programming interface. `perdura-sdk`
is its typed Python client; it talks to a running Host and never starts one.
Start the Host with `perdura start --no-open`; its default port is 8420.

## Minimal example

After connecting the model `primary` in setup, save this script as
`first_task.py`. It creates a Context (the unit that owns a task), waits for it
to stop and prints the answer or the recorded failure:

```python
import argparse
import asyncio
from pathlib import Path
from uuid import uuid4

from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, ContextId, IdempotencyKey
from returns.result import Failure


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-token-file", type=Path, required=True)
    parser.add_argument("--url", default="http://127.0.0.1:8420")
    options = parser.parse_args()
    api_token = options.api_token_file.read_text(encoding="ascii").strip()

    async with Client.connect(options.url, token=api_token) as client:
        creation = await client.contexts.create(
            ContextCreateRequest(
                goal="Compute 2+2 and return the answer",
                args={},
                spec=ContextCreateSpec(
                    model_id="primary",
                    mcp_servers=(),
                    user_timezone="UTC",
                    interaction_mode="non_interactive",
                ),
            ),
            idempotency_key=IdempotencyKey(uuid4().hex),
        )
        if isinstance(creation, Failure):
            print("Creation failed:", creation.failure())
            raise SystemExit(1)
        created = creation.unwrap()
        completion = await client.contexts.completion(
            ContextId(created.context_id), wait_for_result=True
        )
        if isinstance(completion, Failure):
            print("Completion request failed:", completion.failure())
            raise SystemExit(1)
        report = completion.unwrap()
        print(report.model_dump_json(indent=2))
        if report.status == "returned":
            print("Answer:", report.output)
        elif report.error is not None or report.execution_error is not None:
            print("Task failed:", report.error or report.execution_error)
            raise SystemExit(1)
        else:
            print("Goal is pending; inspect execution_status and interaction before continuing.")


if __name__ == "__main__":
    asyncio.run(main())
```

With the Host running, execute it from the source checkout:

```bash
uv run --no-sync python first_task.py --api-token-file "$(perdura api-token path | jq -r '.path')"
```

The completion report shows execution failures such as `authentication_failed` in `execution_error` even while the goal is `pending`; a transport failure arrives as the SDK's `Failure`.

## Authentication

Every `/api/v1` request on loopback needs `Authorization: Bearer <token>`; the
SDK attaches the token you pass to every request. Public `/api/v1` is not
available through Tailscale Funnel.

- `perdura api-token path` prints JSON with the path of the owner-only token
  file for the selected instance; the command above reads its `path` field.
  The remote CLI accepts `--api-token-file`.
- Remote clients must get the token through a channel you control. Never put a
  token in a URL, log, trace or export.
- `perdura api-token rotate` replaces the token while the Host runs and
  invalidates the old one. SDK callers can use
  `await client.rotate_api_token(idempotency_key=...)`; it returns no
  credential, so read the new one from the token file and reconnect.

## Create a task

`client.contexts.create(request, idempotency_key=...)` returns the Context and
Channel identity and a message cursor. Repeating a call with the same
idempotency key and input creates nothing new. The Context owns the goal and its
arguments; you may revise the goal text later.

To give a task existing files, set `ContextCreateSpec(folder=...)` (or
`"folder"` in the `perdura session` `session.start` spec) to a folder on the
Host. The workspace uses it as its working directory and keeps its memory in
`.perdura/memory/`; deleting the workspace leaves the folder. Creation fails with a
validation error for a missing path, a system directory, the instance
directory or any other folder a Dashboard workspace refuses.

`ContextCreateSpec(layer=...)` chooses where the task runs:

| `layer` | What happens | CLI |
| --- | --- | --- |
| `workspace` (default) | A workspace under Personal runs the task. | `perdura run` |
| `child` | The task gets an empty workspace of its own, and the returned Context is the worker beneath it. `folder` applies to that workspace. | `perdura run --worker` |
| `personal` | Nothing is created; the goal goes to the existing Personal as a message, as in the Dashboard. The request takes only the required `model_id`: no `args`, MCP servers or other declarations. | `perdura run --in personal` |

`client.contexts.list()` shows each Context's `layer` and parent.

## Read results

A goal's output is a non-null JSON value that the Agent must return explicitly;
a bare `return` or `return None` is rejected and the goal stays `pending`.
Chat replies never count as the return. A
new actionable message reopens a completed, returned or failed goal to
`pending`; it does not change the creation arguments. A new function call
creates a new Context.

`contexts.result` returns the goal projection (`ContextGoalResult`);
`contexts.completion` returns a fuller report with statistics, files and usage.
Both accept `wait_for_result=True` and return at the same stop: an outcome, a
close, a pause, a failed execution nothing will replace, or an unattended wait
nothing will answer. A timeout only ends that wait; observe again to keep
waiting.

`ContextGoalResult.status` is one of:

| Status | Meaning |
| --- | --- |
| `pending` | No outcome yet. The work may be running, waiting, paused or failed in a way a retry can fix; check `execution_status` and `execution_error`. |
| `completed` | The goal was completed without a return value. |
| `returned` | The goal returned `output`. |
| `failed` | The goal failed; `error` says why. `run_failure` means the Agent reported the goal unusable; `infra_failure` a runtime, provider or sandbox fault; `limit_killed` a declared limit. A retry or a new actionable message reopens it to `pending`. |
| `closed` | The Context was closed before its goal had an outcome, because a person archived it or an Agent above closed it. Only ever read, never recorded. |

Personal's goal never settles. A task sent to Personal reads `pending`, with
the end of the turn in `execution_status`; a failed turn leaves it `pending`
too and sets `error` to that turn's failure, the same as `execution_error` in
the completion report.

Missing usage counts are `null`, never zero, and time spent waiting for a person is not compute time. For benchmark scoring, use the goal result and the Context's aggregate usage rather than a single execution or a reply's text.

## `perdura run`

`perdura run "<goal>"`, local or with `--connect`, creates a Context and waits
until it stops. If the Host's per-request wait limit passes first, it prints
`{"context_id": ..., "status": "working", "waiting": true}` to standard error
and keeps waiting. The exit status comes from the goal status:

| Exit | Meaning |
| --- | --- |
| 0 | The goal returned or completed. |
| 1 | The goal failed or closed, or is `pending` with an `execution_error`. |
| 2 | The Context could not be created or observed. |
| 3 | Parked: the goal is unsettled and its execution is waiting for input or an event, such as an unanswered request, a pause, or Personal after any turn. |

## Messaging

Send text and files through the Channel returned at creation:
`client.channels.send_message(context_id, channel_id, MessageRequest(...),
idempotency_key=...)`. Watch the reply thread or the Channel stream for the reply
to your MessageId. A message never supplies a second goal, and replies have no
return schema. An Agent without a pending return shape can reply and then end
its work with a bare `return`, which completes the goal without a value.

## Pause, resume, cancel and rename

`client.contexts.state` reads the Context's state; `pause`, `resume` and
`cancel` take `PublicContextControlRequest(expected_revision=...)` with the
revision you last observed. A stale revision is refused rather than applied over
a later control. To rename, send `ContextMetadataPatchRequest` through
`client.contexts.patch_metadata` with `title` (or `goal`).

## Unattended runs

For unattended CLI work:

```bash
perdura run "compute the benchmark answer" --sandbox full-access --approval never
```

`sandbox` and `approval` in the creation spec apply to the first Run created
for that request, and its system recovery; an omitted field uses the instance
setting, and a later independent Run in the same Context goes back to instance
settings. They create no workspace override, and an Agent cannot set them. See
[Permissions and sandbox](usage.md#permissions-and-sandbox).

`full-access` does not imply `--non-interactive`. That flag answers plain
confirmation requests, never a sandbox approval, and never invents free text,
secrets or choices; a report awaiting such input keeps the pending request for
a person to answer.
