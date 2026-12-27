# What the Dashboard of a release offered a person

`instance.tar.xz` holds an Instance the released Perdura v0.1.4
(`b3077220f66d1c591f11afe37a3d3dac3a27e76a`, revision 1) wrote and stopped, and
under `dashboard/` what that release answered its Dashboard after one plain
restart: a JSON object by path below `/ui-api/v1/`, for five Instances.

| File | Instance |
| --- | --- |
| `asked.json` | the one packed here |
| `lived.json` | `released_lived_instance_1` |
| `handed.json` | `released_handed_work_1` |
| `granted.json` | `released_granted_work_1` |
| `long.json` | `released_long_conversations_1` |

`identities.json` names the Contexts of the Instance packed here:

| Context | What it did |
| --- | --- |
| `asking` | Asked for a confirmation, an input, one choice, several choices, a secret and a permission, began the setup of a mailbox, and rested. Nobody answered. |
| `answered` | Asked for a confirmation and a permission. The person confirmed the one and denied the other. |
| `ended` | Asked for a confirmation and a permission, and its code returned. Nobody answered. |
| `cut_off` | Its code waited for the permission to install a Plugin when the Host stopped. |

After its restart v0.1.4 offered all nine unanswered requests. An answer to each
of them woke the Agent, which read it, the one of `cut_off` too. A second answer
was refused with status 409.

## Capture

The installed release ran with its Instance under
`/private/var/tmp/perdura-asked-work`, for the answers under
`/private/var/tmp/perdura-answers`, and a scripted model on the loopback
interface. No other address was reached. The package leaves out caches, the
Python environments and the runtime state, which the Host makes again. The
secrets are made up.

The paths asked are the keys of each answer. `released_lived_instance_1` was
packed without `secrets/operations.json`, the index v0.1.4 finds a secret by, so
it was written again for this recording: each entry of `secrets/secrets.json`
names the hash of its owner and name, and the revision. That Instance had been
stopped for a day, so its due timers fired at the start, and its chat accounts
had no network.
