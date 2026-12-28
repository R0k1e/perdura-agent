# Usage guide

Connect a model and send a request from Home. Return to Home to see what needs your attention and use Receipts to review what came back.

## Providers and models

Dashboard setup offers detected Codex and Claude Code subscription logins and
API providers. Choose a subscription model, or select **Connect a model** and
enter a provider, model and API key. Connecting sends a real test request to
the model before saving it as the default, then setup sends one more request
through the saved default and finishes only when that succeeds too. Use
**Settings → Models** to change models later.

Supported API protocols are OpenAI Chat Completions, OpenAI Responses and
Anthropic Messages. For OpenAI-compatible services such as OpenRouter, enter
the provider API root (for example `https://openrouter.ai/api/v1`), rather than
a completion endpoint; an Anthropic base such as `https://api.anthropic.com` has
no `/v1`. Model availability depends on your provider account.

A model's API key is sent only to its API base. When the base is empty, the
provider's own variable gives it (`OPENAI_BASE_URL`, then `OPENAI_API_BASE`;
`ANTHROPIC_API_BASE`, then `ANTHROPIC_BASE_URL`), and otherwise it is the
provider's own API. The connection test shows the address it called.

A model without an API key uses `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY` and then
`ANTHROPIC_AUTH_TOKEN`, only at the provider's own API or at the base from its
variable. At any other API base it sends no key, as a local server expects. If
an endpoint redirects to another host, enter that host as the API base.

To use a subscription, sign in with `codex login` or `claude login` first, then
select **Check for subscriptions again** in setup. Perdura reads the local
login without modifying it.

The model is the exact name the provider's API expects. The model ID is
Perdura's own name for the entry, used by the default model, the CLI and the
SDK, and is never sent to the provider.

For CLI configuration, stop Perdura first. Replace `<model>` and the key with
yours:

```bash
export OPENAI_API_KEY='...'
perdura provider set --protocol openai --model '<model>' --model-id primary \
  --api-key-env OPENAI_API_KEY --default
```

For a subscription, use `--protocol openai-codex` or `--protocol claude-code`
and omit the API key option. Add `--auth-file /path/to/auth.json` to select an
explicit credential file. `perdura provider list` reads configured providers
while Perdura runs. Keep credentials out of source control and `config.yml`.

## `config.yml`

The optional `~/.perdura/config.yml` sets options that take effect after a
restart. Models and credentials belong in Dashboard settings, not this file.

| Key | Use |
| --- | --- |
| `runtime` | Execution, security, access and webhook limits |
| `otel` | Optional telemetry exporter and endpoint |
| `public_base_url` | External callback base URL |

Unknown top-level keys prevent startup. The default sandbox and approval settings are:

```yaml
runtime:
  security:
    sandbox: workspace-write
    approval: on-request
    network: true
```

A Task inherits only basic Host variables (`PATH`, `HOME`, locale names and the
like), because a variable's name does not say whether its value is secret. To
pass one on, name it under `runtime.security.host_execution.filters`:

```yaml
runtime:
  security:
    host_execution:
      filters:
        - {pattern: "OPENROUTER_*", action: include}
```

Prefer **Settings → Secrets** for credentials: a secret is injected by
reference and masked in output.

## Local state

Perdura stores conversations, work, files, credentials and execution records
under `~/.perdura`. Use `perdura --instance /absolute/path start --port 0` for
a separate instance; never run two services against the same directory.
Archiving a workspace stops its activity and keeps its records; restore it
from **Work → Archived**. Deleting an archived workspace removes its
retained state, so export anything you need first.

## How work continues

Tell Perdura what you want, what you want back and how often you want updates. Continuing work gets its own
workspace. **Home** shows the current state of each workspace and takes you
through pending decisions one at a time. Use the side conversation to send
new requests. Opening a workspace with unread messages starts its conversation
at the first unread message.

Every conversation opens in **Conversation only** view, showing messages,
decisions and created work. Flip the switch at the top of the conversation to
**Full detail** to inspect the Agent's code executions interleaved between
messages in recorded order. Neighbouring executions group into one collapsed
row showing their aggregate status, count and server-measured duration; open
the group by clicking it or pressing Enter or Space to inspect each execution's
wake origin (message, subscription or code), title (or **Not recorded** when
absent), leading call, duration, failure mark, variable/handle changes and
external-effect operations. Consecutive silent executions fold into one count
row, while executions without recorded change counts stay visible as **Not
recorded**. Select any execution row to open its full CodeRun detail.

**Receipts** lists Work across workspaces. Pick Today, Yesterday, Last 7 days
or a custom day or range at the page title. The list includes Work that
started, delivered or ended in the period, and Today also includes Work still
open. The time, code runs and cost cover the selected dates. The summary links
open **Activity** with the same dates and the matching filter.

A workspace's **Overview** shows its own Work, receipts and submitted files
beside its conversation, together with what the workspace's code currently holds:
its variables (name, type, size, safe short preview and whether each is saved
across restarts) and its open Handles (what each stands for, its current state
and since when). Secrets and protected values stay hidden. The Unread filter
includes both new messages and new deliveries. Reading a conversation clears
its message unread status. Opening a receipt or submitted file clears the
corresponding delivery mark. Work item completion with files creates results.
Files sent in conversation appear as message attachments.

In **Settings → Runtime diagnostics**, opening a workspace shows its executions
over time along with the same held variables and open Handles. Opening one
execution shows its model calls in order across three channels: context sent
(with the cached part), output tokens, and model-call plus code duration.
Pointing at or focusing a bar reads its numbers and selecting it opens that
record; failed, cancelled and running states differ by pattern and marker as
well as colour, and unrecorded values appear as a dash rather than zero. The
totals below the chart come directly from the Host and match **Usage** and
`perdura observe`.

Perdura can wait for a time, event or answer and continue when it arrives.
Keep the computer awake and Perdura running when it needs to act; closing the
Dashboard does not stop work. After a restart, it reloads committed records.
Check an interrupted external action's outcome before retrying it.

When Perdura needs input or approval, answer in the Dashboard. Connected
messaging channels offer other ways to communicate and require their own setup.

## Permissions and sandbox

Open **Settings → Permissions** to choose the sandbox and the approval policy.
The sandbox sets the file boundary; approval decides whether crossing it asks
you. Both apply to the whole instance, not to one workspace, and Dashboard
values override `config.yml`. Network access is allowed by default.

| Sandbox | File access |
| --- | --- |
| `read-only` | Read files outside protected paths; write the Agent directory, this Context's package cache and `/tmp` |
| `workspace-write` (default) | Also write the workspace, Personal directory and roots owned with read-write authority |
| `full-access` | Run without the OS sandbox or a file boundary |

Protected paths are `~/.ssh`, `~/.aws`, `~/.gnupg`, system keychains, the
instance's `_instance/` directory, which holds private data such as API tokens,
and five credential files: `~/.netrc`, `~/.git-credentials`,
`~/.docker/config.json`, `~/.codex/auth.json` and
`~/.claude/.credentials.json`. In the first two modes, reading or writing one
needs approval; the other files in those folders do not. A shell command in the
sandbox cannot open a protected path at all, so when git, docker, codex or
claude needs its login, the Agent asks to run that command outside the sandbox.

With `on-request` (default), allowed operations run at once. Crossing the
boundary posts an approval card on the Dashboard and on connected messaging
channels, and the call waits for your answer. An approved call runs once, also
when you answer after the code that made it has ended; the Agent is then told
what it did. With `never`, the card is posted but nothing waits and the call is
refused. The five
boundary crossings are:

- Writing outside writable roots.
- Reading a protected path.
- Using `shell.external` or sudo.
- Installing or enabling a plugin.
- Accessing the network when the network setting is off.

`full-access` removes the file boundary, so the first two never apply.

A card's title names the one action asked for, and the card shows its exact
object: a command with its directory, who it runs as (you, or root) and the
Agent's reason; a file with its path and access; a web request with its method
and URL. Messaging channels receive the same facts as text. A card offers four
choices:

- **Allow once** lets only the item shown run, for the call that asked. A
  later call asks again, even for the same item. On a card that asks
  for a watch, it covers that watch on every change until the watch is
  cancelled or that Agent closes.
- **Allow, don't ask again in this task** covers the item for that workspace
  or helper Agent, including its scheduled continuations, and is kept when the
  Host restarts, when a Run ends and when its instructions change. It ends
  when that Agent closes or when you revoke it in **Settings → Permissions**
  (where per-task grants appear below permanently allowed actions, grouped by
  open workspace or helper Agent). Revoking one takes effect immediately—future
  calls ask again, and running code, open connections or file watches that
  depended on it behave the same as when a permanently allowed action is
  revoked. A helper Agent started afterwards does not inherit a revoked grant;
  one already running keeps its own separate entry until you revoke it or that
  helper closes.
- **Allow, never ask again** is stored on the instance, works under either
  policy and can be revoked in Permissions settings.
- **Deny, tell the Agent what to do instead…** ends the pending call without
  storing anything; what you write reaches the Agent with the refusal. The same
  request is refused without a new card until the Agent finishes what it is
  doing or its instructions change.

The two lasting choices cover the item itself unless you widen the scope with
the picker beside them: a folder that contains the path (never your home
folder, a filesystem root or protected storage), the whole host of a web
address, or the commands that start with the same leading words (at least two)
in the same directory. A command's card shows the script it pipes on standard
input or passes as an interpreter's inline program, and that input is part of
the item: allowing one script for this task does not allow a different one. A
program that runs any code it is given (a shell, a language interpreter, an
Agent CLI or a package runner's `run`) offers only **Allow once**, **Allow,
don't ask again in this task** for that exact command and input, and deny. A
`shell.sudo` command offers only **Allow once** and deny. Requests
that arrive while a card for the same run is waiting join that card as a
checklist; unticked items are denied. A denied or cancelled card stays as
history, and you can still grant that permission from it for later work; the
stopped attempt stays stopped.

| Preset | Sandbox | Approval |
| --- | --- | --- |
| Auto | `workspace-write` | `on-request` |
| Read-only | `read-only` | `on-request` |
| Unattended | `workspace-write` | `never` |
| Full access | `full-access` | `never` |

A workspace App presents a UI and runs its declared commands in the workspace
sandbox. Commands use current file and Network permissions. A click that
requires additional authority returns a refusal. An operator can grant
authority and try again. App data stays with the workspace when the App is
upgraded or removed.

Override one run with `perdura run --sandbox read-only --approval on-request`.
`perdura settings set` changes instance settings with `--sandbox`,
`--approval` and `--network` / `--no-network`; `--subagents-enabled` /
`--no-subagents-enabled` shows or hides the worker `agents.create` tool
independently of them. `--non-interactive` answers plain confirmations but never
an approval: a run with an open approval ends with exit status 3. See
[`perdura run`](sdk.md#perdura-run) for its result.

If the OS sandbox is unavailable, the Host warns and continues without it;
Perdura's own write checks stay active. Home and Permissions show the status
and the fix, `./scripts/install.sh --prepare-system`. See
[Security](../SECURITY.md) for the supported boundary.

Messaging accounts and counterparts need their own approval. Sandbox settings
and sandbox **Always allow** never cover them. A missing one asks on the same
card, and the call continues once you grant it. A refusal blocks setup,
attaching, sending, replying and receiving through that account or counterpart
until you change the rule, and **Allow once** does not override it; the card
shows what the change affects first. An account you have just signed in to can
be used for that sign-in's conversation; if the login later changes, sign in
again.

## Network access

Enabled tools, plugins and messaging channels contact their configured services.
External telemetry export is off unless you configure an exporter. Update checks
contact GitHub Releases; `perdura update --check` checks without installing, and
`perdura update --yes` updates the tracked source checkout when a newer release
is available. [Update](../QUICKSTART.md#5-update) says how your data is backed up
and how to go back.

### What a Task can reach on this computer

With the network setting on, code a Task runs reaches services listening on this
computer's loopback (`localhost`, `127.0.0.1`), such as a local model server, a
database, a development server or a local proxy. It needs no approval, and
the network setting off turns it off with everything else. A server the Task
starts itself is reached at the same address; if it listens on a port this
computer's own service also uses, the Task's own server answers while it runs.
This computer's own Perdura HTTP planes are on the loopback too,
and they still require the Instance token. Destinations that are not loopback
need their own Network permission as before.

### Using a local proxy

If your network reaches the internet only through a proxy running on this
computer (for example Clash or V2Ray at `127.0.0.1:7890`), export it before you
start Perdura, in the shell that starts it:

```sh
export HTTPS_PROXY=http://127.0.0.1:7890     # or socks5h://127.0.0.1:7890
export NO_PROXY=localhost,127.0.0.1,.internal.example
```

- Perdura reads `HTTPS_PROXY`, then `HTTP_PROXY`, then `ALL_PROXY` (upper or
  lower case); the first one set is used. It falls back to the System Settings proxy.
- The endpoint is `http://`, `socks5://` or `socks5h://`, optionally
  `user:password@host:port` (percent-encode special characters). With
  `socks5h` the proxy resolves names; with `socks5` this computer does.
- `NO_PROXY` lists hosts, domain suffixes, IP addresses, CIDR ranges or `*` that
  are reached directly. `localhost` is always direct.
- Programs the Agent runs, its web tools and its browser all go through the
  proxy. They never see its address: a Task's own proxy variables point at the
  Host's gateway, and the Host dials the proxy.
- To override the environment, set `runtime.security.task_egress_proxy` in
  `config.yml` to `direct` or to one endpoint, then restart. A proxy that
  fails is not bypassed.
- Credentials are never written to logs.

### Remote Dashboard

Local access binds to loopback. To prepare remote access:

```bash
perdura remote-access status
perdura remote-access daemon
perdura remote-access setup
perdura remote-access login
```

Open **Settings → Connection** and enable access from anywhere. Follow the
Tailscale Funnel approval link if shown, then enable again. When the connection
is ready, scan the QR in a phone browser, compare the code on both devices and
allow the phone on your computer. Retry with a new QR if the code expires.
Manage or revoke devices from the computer's Connection settings.
If the Host cannot read the access status, neither scope is selected. The
computer may still be reachable. Choose **Local only** to request closure.
A missing or stopped Tailscale client leaves **Local only** selected.

Choose **Local only** to end access. If Tailscale does not confirm it, the page
says that the computer may still be public and Perdura keeps trying, also after
a restart.

Funnel uses `https://<device>.<tailnet>.ts.net:8443/dashboard/ui`; resolve any
conflicting port-8443 mapping yourself. Public `/api/v1` is unavailable through
Funnel. Direct LAN listeners and unrelated reverse proxies are unsupported.
For a new local sign-in link, run `perdura dashboard --no-open`.

## What the Host prints

The console shows `INFO` and above. On a healthy start it prints the Dashboard
address, that the listener is loopback-only (remote access is provided by
Funnel), one line each for the process boundary, remote access and the
browser module, and a line that the resident services are ready. Requests,
model calls, code execution and the sandbox's own progress are not printed. The
first start of a version that stores an Instance in a new format also says that it
backs the Instance up and which store of how many it converts. Start with `perdura --debug start` to print everything, including
each HTTP request, at `DEBUG`. A console line shows an identifier such as the
Context or Run only when it has one; the Host log file keeps every field.

Notes you may see at start:

- `the browser module is ready` (`INFO`): Chromium is installed and starts.
- `Access from anywhere is not installed on this host.` (`INFO`): remote access
  is optional. Run `perdura remote-access setup` to enable it.
- `the browser module is not installed` (`INFO`): the Agent has no browser until
  you run `./scripts/install.sh --with-browser`.
- `the browser module is withdrawn: ...` (`WARNING`): Chromium is installed but
  could not start. The reason follows; fix it, then restart.
- `[process-boundary] ... Tasks can reach services on this computer's loopback`
  (`INFO`, macOS): a Task can reach services listening on this computer's
  loopback (localhost), including this Host. This is intended, so an Agent can
  use the local services you run.
- `shipped Builtin declaration documents do not match the installed sources`
  (`WARNING`, or `INFO` when reused from your cache): the source checkout's
  shipped documents are out of date, so this start rebuilt them, which takes
  seconds. Run `just prepare` to regenerate them.
- `http.access ... status=4xx` (`INFO`) and `status=5xx` (`WARNING`): a request
  the Host refused or failed. Routine successful requests are `DEBUG`.

## Messaging accounts and email

Ask an Agent to connect a messaging app or a mailbox and it starts the setup
for you. For an app signed in by QR code, it shows you the code; scan it and
confirm, and the account is ready once you have. For a mailbox, it asks for the
address and server details. You complete each step yourself; a setup that is
not completed in time ends and says why. If Perdura restarts while a setup
waits for you, the setup ends: as connected when the account was made in the
meantime, otherwise with a note to set it up again. The Agent can then reply in the
conversation you choose and read or send mail through the account, within the
messaging approvals described under Permissions.

A Microsoft mailbox connected through Microsoft sign-in sends through
Microsoft's mail interface.

## Python packages

An Agent installs the Python packages its code needs into its own
environment, and its later code imports them. Under the `read-only` sandbox,
installing or removing a package is a write outside the sandbox: it asks first
with `on-request` and is refused with `never`.

## Remote MCP servers

In **Plugins → tool-mcp → Add MCP server**, enter a name, transport
(`streamable-http` or `sse`) and URL. Store credentials in **Settings → Secrets**
and reference them in headers. These settings apply to workspaces on their
next run; a workspace can override them. Bind required secrets in that workspace
if the connection reports `needs_authorization`. See the [SDK guide](sdk.md)
for per-run MCP configuration.

## FAQ

**Can a job last several days?** Yes. Scheduled work and watches wait between
periods of activity and continue from saved records. The Dashboard need not stay
open; Perdura must keep running on an awake computer.

**Where is my result?** In **Receipts**, choose when the Work delivered and
open the file on its row. You can also find it on the workspace's **Overview**.

**What if model setup fails?** Check the reported reason, model availability,
provider URL and credentials, then retry the connection test.

**How do I remove Perdura?** See [Quickstart](../QUICKSTART.md#6-uninstall).
`perdura uninstall` lists what it will remove before removing it and never
deletes the source checkout you installed from; it prints the command
(`rm -rf <checkout>`) that removes it if you want it gone. `~/.perdura` holds
read-only runtime trees, so remove it with `perdura uninstall`, or run
`chmod -R u+w ~/.perdura` before a plain `rm -rf`.
