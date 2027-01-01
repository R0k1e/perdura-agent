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
uv run --no-sync python first_task.py --api-token-file "$(perdura api-token path | jq -r .path)"
```

A transport failure arrives as the SDK's `Failure`. Read what the workspace
wrote through its Channel (see [Messaging](#messaging)) and its files.

## Authentication

Every `/api/v1` request on loopback needs `Authorization: Bearer <token>`; the
SDK attaches the token you pass to every request. Public `/api/v1` is not
available through Tailscale Funnel.

- `perdura api-token path` prints a JSON object with the `path` of the owner-only token file for
  the selected instance.
  The remote CLI accepts `--api-token-file`.
- Remote clients must get the token through a channel you control. Never put a
  token in a URL, log, trace or export.
- `perdura api-token rotate` replaces the token while the Host runs and
  invalidates the old one. It prints the same JSON object. SDK callers can use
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

`client.contexts.list()` shows each Context's `layer` and parent. A Context that
cannot open is not among the `items` of this list or of
`client.workspaces.list()`: `unavailable` names it with its `cause`, and the
answer carries that field only then.

## Observe work

A task's outcome is on its WorkItem. A Context records none of its own:
`client.contexts.state` reads its
scheduling `status`: `working` while an Inference is active, `paused`, `failed`
when its latest Inference failed and needs attention, and `idle` otherwise.
A Context whose latest execution is a retained Run also reads `waiting` while
that Run waits for input or an event. Replies, files and
results arrive through its Channel and files.

`client.contexts.completion(context_id, wait=True)` answers when the Context
has stopped, or with a timeout problem at the Host's wait limit, after which it
can be asked again. `stop` says how it stopped, and is `null` while something
still runs or can still wake the Agent: running code or commands, a timer,
delegated work, a delivery on its way, input not yet read, or a question to a
person. Only a timer that ends by itself counts: one set for an instant or with
`max_fires`. `until_question=True` also ends the wait at an open question. A timer
without an end and a file or webhook watch do not hold a Context; `remaining`
lists the `kind` and `name` of each one left.

Missing usage counts are `null`, never zero, and time spent waiting for a person is not compute time.

## `perdura run`

`perdura run "<task>"`, local or with `--connect`, creates a workspace for the
task, waits until the workspace has stopped as defined above, and prints one
JSON result on standard output: `context_id`, `outcome`, `answer` (the text of
the Agent's last message in the run's conversation, or `null`), `error`,
`question` and `remaining`. Each entry of `remaining` is a trigger that can still
start the Agent, with `kind`, `name` and `stops_with_run`: true for a local run,
whose Host closes with it, and false with `--connect`. Waiting notices and refusals go to standard error.

| Exit status | `outcome` |
| --- | --- |
| 0 | `completed` |
| 1 | `failed`, `closed` |
| 2 | no result: the Context could not be created or read |
| 3 | `awaiting_answer` (only with `--non-interactive`), `paused`, `cancelled`, `interrupted` |

Without `--non-interactive` an open question is waited for until a person
answers it. A command that never ends keeps the run waiting. Ctrl-C or SIGTERM
ends the run and prints the result with the answer so far: a local run cancels
its work and reports `cancelled`; with `--connect` the work goes on and the
outcome is `interrupted`. `--in personal` sends
the task to Personal as a message and waits for Personal to stop, without
creating a workspace; Personal's timers and delegated work do not hold it.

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
