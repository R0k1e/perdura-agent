# Two long conversations and their last requests

One Instance the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) wrote and stopped at rest, packed as `instance.tar.xz` with what the
release itself last asked the model in each conversation. `identities.json` names
the Contexts.

| Context | What its Agent went through |
| --- | --- |
| `compaction_failed` | Two Maintenance Steps, then three compactions that failed, then more work. No summary exists. |
| `compaction_then_more` | Two Maintenance Steps and a compaction that stored a summary; then four Maintenance Steps, three failed compactions and more work. |

`last_requests.json` in the archive holds, by the same names, the text of the last request
without its system message: what the Agent had before the upgrade. The rounds of
each conversation take turns: a file is written and read and a sum printed, a file
is written and read, code fails, and the Agent only answers.

## Capture

The installed release ran with its Instance under `/private/var/tmp/perdura-kept-work`,
a model window of 26000 tokens and a scripted model on the loopback interface. The
model ended every Maintenance Step with `return`. It answered a compaction with
`pass`, which the release refuses, or with the one assignment it asks for. The
texts are words drawn from a list. The package leaves out caches, the Python
environments and the runtime state, which the Host makes again.
