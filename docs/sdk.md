# SDK and programmatic runs

The Public HTTP API under `/api/v1` is the programming interface. `perdura-sdk`
is its typed Python client; it talks to a running Host and never starts one.
Start the Host with `perdura start --no-open`; its default port is 8420.

## Minimal example

After connecting the model `primary` in setup, save this script as
`first_task.py`. It creates a workspace Context from its instructions and
watches its scheduling state until its work stops:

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
                instructions="Compute 2+2 and post the answer in the Channel.",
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
        started = False
        while True:
            observed = await client.contexts.state(ContextId(created.context_id))
            if isinstance(observed, Failure):
                print("State request failed:", observed.failure())
                raise SystemExit(1)
            state = observed.unwrap()
            if state.status == "working":
                started = True
            elif started or state.status != "idle":
                break
            await asyncio.sleep(1)
        print("Context", created.context_id, "is", state.status)


if __name__ == "__main__":
    asyncio.run(main())
```

With the Host running, execute it from the source checkout:

```bash
uv run --no-sync python first_task.py --api-token-file "$(perdura api-token path | jq -r '.path')"
```

A transport failure arrives as the SDK's `Failure`. Read what the workspace
wrote through its Channel (see [Messaging](#messaging)) and its files.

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

`client.contexts.create(request, idempotency_key=...)` creates a workspace
under Personal and returns the Context and Channel identity and a message
cursor. Repeating a call with the same idempotency key and input creates
nothing new. The request carries the workspace's `instructions`: who it is and
what it answers for. Creation gives it no work item; it starts its first Run
on its instructions. You may revise the instructions later.

`client.contexts.delegate(context_id, WorkItemDelegateRequest(task=...),
idempotency_key=...)` gives the workspace a task and returns its
`work_item_id`. `returns` is an optional JSON Schema the result must match,
`inputs` an optional JSON object handed over with the task, and `done_when`
the conditions it is finished by. Repeating a call with the same idempotency
key returns the same WorkItem. `client.contexts.work_item(context_id,
work_item_id, wait=True)` waits for the task to end, up to the server's
deadline, and reads `phase`, `outcome` (`completed`, `failed` or `abandoned`),
`result`, `note` and `files`.

To give a task existing files, set `ContextCreateSpec(folder=...)` (or
`"folder"` in the `perdura session` `session.start` spec) to a folder on the
Host. The workspace uses it as its working directory and keeps its memory in
`.perdura/memory/`; deleting the workspace leaves the folder. Creation fails with a
validation error for a missing path, a system directory, the instance
directory or any other folder a Dashboard workspace refuses.

`client.contexts.list()` shows each Context's `layer` and parent.

## Observe work

A task's outcome is on its WorkItem. A Context records none of its own:
`client.contexts.state` reads its
scheduling `status`: `working` while an Inference is active, `paused`, `failed`
when its latest Inference failed and needs attention, and `idle` otherwise.
A Context whose latest execution is a retained Run also reads `waiting` while
that Run waits for input or an event. Replies, files and
results arrive through its Channel and files.

Missing usage counts are `null`, never zero, and time spent waiting for a person is not compute time.

## `perdura run`

`perdura run "<instructions>"`, local or with `--connect`, creates a workspace
and prints its creation receipt (`context_id`, `channel_id`,
`message_cursor`) as JSON on standard output. It does not wait for the work.
It exits 0 once the workspace exists and 2 when it could not be created.

## Messaging

Send text and files through the Channel returned at creation:
`client.channels.send_message(context_id, channel_id, MessageRequest(...),
idempotency_key=...)`. Watch the reply thread or the Channel stream for the reply
to your MessageId. Replies have no return schema; an Agent ends a turn with a
bare `return`, which records no value on the Context.

## Pause, resume, cancel and rename

`client.contexts.state` reads the Context's state; `pause`, `resume` and
`cancel` take `PublicContextControlRequest(expected_revision=...)` with the
revision you last observed. A stale revision is refused rather than applied over
a later control. To rename, send `ContextMetadataPatchRequest` through
`client.contexts.patch_metadata` with `title` (or `instructions`).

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
