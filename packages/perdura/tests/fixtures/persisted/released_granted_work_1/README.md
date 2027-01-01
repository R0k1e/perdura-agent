# A conversation under a Skill, with permission requests

One Instance the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) wrote and stopped at rest, packed as `instance.tar.xz` with what the
release itself last asked the model in the conversation. `identities.json` names
the Context.

`reviewer` is a workspace Agent. In the order it happened:

| Step | What it did |
| --- | --- |
| 0 | Wrote `AGENTS.md` and the Skill `invoice-review` into its workspace. |
| 2 | Installed the Skill. The person was asked and answered Always. |
| 4 | Listed the Skills and activated `invoice-review`; `plugin-authoring` stayed inactive. |
| 6, 8, 10 | Asked to change the Plugins `email`, `weixin` and `telegram`. The person answered Allow once, Deny and Always. |
| 12 | Asked to change the Plugin `discord`. Nobody answered. |
| 13, 14 | Wrote a file, read it and answered the person. |

`last_requests.json` in the archive holds, under `reviewer`, the text of the last
request without its system message. The store holds the system message, as
`static_prompt_content` of the `context.prompt_definition` record, letter for
letter as it was sent.

## Capture

The installed release ran with its Instance under `/private/var/tmp/perdura-granted-work`
and a scripted model on the loopback interface. The texts are words drawn from a
list. The package leaves out caches, the Python environments and the runtime
state, which the Host makes again.
