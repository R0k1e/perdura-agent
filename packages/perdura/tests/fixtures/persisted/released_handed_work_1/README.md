# A conversation that handed work over, and its last request

One Instance the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) wrote and stopped at rest, packed as `instance.tar.xz` with what the
release itself last asked the model in the conversation. `identities.json` names
the Contexts.

| Context | What it did |
| --- | --- |
| `delegator` | Gave work to three helpers and went on with rounds of notes and answers. It was maintained four times and summed up once, with Maintenance after the summary; the summary stands for Steps 0 to 10. |
| `ledger` | Got its task and returned its result before the summary. |
| `freight` | Got its task before the summary, suspended, and returned its result after it, when the delegator wrote to it. |
| `customs` | Got its task before the summary, suspended, and was still open when the Host stopped. |

For each helper the delegator created an Agent and a WorkItem that waited for it,
read the result into a variable, told the person and completed the WorkItem. The
WorkItem of `customs` is active and waits.

`last_requests.json` in the archive holds, under `delegator`, the text of the last
request without its system message: what the Agent had before the upgrade.

## Capture

The installed release ran with its Instance under `/private/var/tmp/perdura-handed-work`,
a model window of 26000 tokens and a scripted model on the loopback interface. The
model ended every Maintenance Step with `return` and answered the compaction with
the one assignment it asks for. The texts are words drawn from a list. The package
leaves out caches, the Python environments and the runtime state, which the Host
makes again.
