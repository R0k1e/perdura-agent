# Changelog

## [0.2.0] - 2027-01-02

### Keep working while the Agent waits

You can ask for progress while the Agent waits for a decision. For
example, ask it to prepare two reports in separate workspaces. One
can finish while the other waits for your choice. Open **Receipts**
to see what each task delivered and which files it submitted.

### Conversations and automation

- You can ask the Agent another question in the same workspace while
  it waits for your answer. To answer the original question in the
  Dashboard, choose Reply on that message. The waiting code picks up
  where it left off. A restart interrupts that code. If you need the
  reply handled after a restart, ask the Agent to subscribe to it.
- A subscription could call a tool when a timer fired, a file changed
  or a webhook arrived. It can now run an async Python function and
  can also listen for incoming messages. The Agent can use a rule to
  handle routine messages without calling the model. When the rule
  needs a decision, the model receives the message and the reason.
### Recovery and visibility

- If Perdura stops while code is running, the Agent now sees the last
  recorded line and the operation each interrupted coroutine was waiting
  for. It can check which operations finished and which have an unknown
  outcome before deciding what to do next. As in 0.1.5, Perdura leaves
  interrupted code for the Agent to review.
- If a saved workspace is waiting for its model credentials at startup,
  you can use other workspaces while you supply them.
- The Dashboard now lets you inspect each model request within an
  inference. When the context fills up, the Agent continues the same
  work in a new inference after maintenance.
- A chat connection that ends without an error now reconnects in
  the background. A mailbox waiting for credentials at startup no
  longer holds up other accounts.
- A long email header could hide the sender or break a reply chain.
  When the first 1 MiB cuts off the header, Perdura asks the mail
  server for the sender and threading fields separately. This second
  read also has a 1 MiB limit and can still fail.
- If an MCP server does not answer the request to delete its session,
  Perdura now gives up waiting for that reply and releases local
  resources.
- On a narrow screen, the scroll controls could cover part of an
  approval card. They now sit below the conversation.
- An open approval card can still carry out the requested action
  after the Agent's code has ended. The card shows when the code
  is no longer waiting. Check the action before approving it.
- After three consecutive failures a subscription pauses. Check the
  reason and ask the Agent to resume it once the problem is fixed.
- A failed model request is visible in the Dashboard. If a task ends
  in failure, the original chat may receive no reply.
- The model temperature you set now applies to ordinary requests.
  Usage includes model calls made during retries and shows when a
  provider reported no token counts.
- If a Plugin check fails or times out before a tool runs, Perdura
  now refuses the call. A check that fails after the tool ran leaves
  its result in place.
- If a Host ignores a stop request, the supervisor now ends it
  after the 75-second shutdown budget and reports the forced exit.
- When a workspace has secret bindings and its secret store is
  missing, Perdura now refuses to export diagnostics. Check old
  errors before sharing a bundle if you have rotated or deleted a
  secret. Older text can still contain the previous value.
- The Dashboard now masks known credentials in the code execution
  list, error details and tracebacks. If the secret store cannot be
  read, Perdura withholds those error messages. The masking rules also
  recognize common token formats in diagnostics.

### Before upgrading from 0.1.5

- The first start backs up the stores before converting them. Leave room
  for the backup. Check `perdura status` for any gaps in it. For a
  tracked source installation, `perdura update --rollback` restores the
  previous version and its backed-up stores after a version switch.
- The upgrade cancels subscriptions that used the old `code` action,
  including any pending timer for that action. Perdura tells the Agent
  what the subscription ran the next time it works in that workspace.
  If you still need that automation, ask the Agent to set it up again.
  Subscriptions that sent a message or ran a command are converted
  automatically.
- A stored permission rule of level `none` now blocks access to services,
  secret bindings, MCP servers, channels, webhook endpoints, browser
  workspaces, the Plugin catalog and Python environments. Check these
  rules if an account disconnects after the upgrade. Workspace settings
  show the rule and its source. To lift a block, change the permissions
  at that source. Removing the rule lets the account reconnect.
  Old `none` rules from 0.1.4 and 0.1.5 on files, network addresses,
  Plugins, commands, workspaces and running work are dropped.
- Creating or editing `AGENTS.md` in a workspace now wakes its Agent
  even while the workspace is idle. This includes edits by the Agent.
- The `--code-context-keep-steps` setting for keeping recent code in
  full has been removed. Check scripts that set it before upgrading.

### For scripts that call the CLI

- `perdura run` no longer accepts `--goal` or `--args`. Pass the
  instructions for a new Agent as the task argument. With `--in personal`,
  that argument sends a message to Personal.
- A completed `perdura run` now reports `outcome` and `answer` in
  its JSON output. With `--non-interactive`, an open approval ends
  the run with `awaiting_answer` and exit status 3.
- For `session.start`, put instructions in `task` and remove `goal`
  and `args` from `spec`. To use Personal, attach to the existing
  Agent instead of creating another one. Read `result.stop` instead
  of `result.status` in `session.finished`.
- Trajectory archives now use format 3. Readers of format 1 should
  look for `canonical/inferences.jsonl`, `canonical/code_runs.jsonl`
  and `canonical/work_items.jsonl`. The former `steps.jsonl`,
  `completions.jsonl` and `result.json` files are gone.

## [0.1.5] - 2026-12-28

- Choosing "Local only" could leave the computer reachable from the internet
  when the page was closed or reloaded before the change was done. Perdura now
  continues the request after the page closes. Settings > Connection warns
  that your computer may still be reachable from the internet when a public
  mapping remains after a failed attempt or while approval is pending, or
  when Perdura cannot confirm whether access is closed. If the public address
  times out, choose "Anywhere" to retry or "Local only" to try to close access,
  then recheck. If another service owns the port, check the mapping in Tailscale.
  If you have ever used access from anywhere, open Settings > Connection
  after the update, while Tailscale is running, and check the setting. The
  update does not close access that an older version left open.
- A diagnostic bundle could contain API keys and other secrets in plain text
  when the file that stores them, or the API token of the Instance, could not
  be read. Perdura now makes no bundle in that case and says why. If you
  shared a bundle while Perdura had trouble reading its secrets, look through
  it and replace any key you find. Secrets kept in the keychain of the
  operating system, an optional setting, are still not looked up for masking:
  check a bundle before you share it if you use that setting.
- When an Agent answered a mail with `reply()` on the incoming message, the
  call reported success and no mail was sent. The mailbox hint and the
  refusal now tell the Agent to open the mail and use its `reply(body=...)`.
  Stored functions that call `reply()` on such a message now get this error.
  If an Agent answered mail for you, check that the answers were sent.
- An Agent that had suspended itself for a set time could sleep on for good
  when Perdura tidied its memory in between. It now wakes at the time it set.
- A message could stay unanswered when Perdura was stopped just as the Agent
  began to work on it. The next start now takes it up if the code had yet
  to run. A Step that finishes during shutdown keeps its result or error
  and saved variables. If shutdown cuts the code short, the Agent sees
  the recorded operations and what remains uncertain. Perdura does not
  rerun that code. Messages lost this way before the update need to be
  sent again.

## [0.1.4] - 2026-12-21

- Host startup and Context reads assemble stored Context state off the main
  event loop. Host readiness is reported to its supervisor before the startup
  announcement, and concurrent status checks no longer obstruct startup.
- Builtin Plugin upgrades preserve existing configuration, secret references
  and permission admissions. Configuration a release cannot accept stays
  recorded with its reason and can be restored by a compatible release.
  A messaging account that cannot connect reports the failure while other
  accounts and the Host continue running.
- Shell commands begin after their process group is set, and shell sessions
  stay open after strict shell options are enabled. Agent code can open
  directory descriptors, and concurrent file path resolution does not
  interrupt file access recording.
- An optional Claude routing cache trial supports a one-hour cache lifetime
  for the fixed routing boundary.
- Update Vite and semver to versions that address security advisories.
- Repository validation reclaims unused prepared Runtime build inputs within
  its cache budget, protecting inputs still leased by running tests.

## [0.1.3] - 2026-12-16

- Home loads the history needed by workspace activity cards, including after
  a Host restart. Code history compression applies its original source range
  and preserves Steps added after the plan was made.
- When a sandbox launcher exits before handing off its view, the Host reports
  its exit code and stderr.
- A healthy current source installation reports its update status without
  showing upgrade steps or taking an update snapshot. The Host also reclaims
  excess reusable Task build inputs.
- Markdown conversations and file previews use a consistent reading width.
- The Apple Silicon DMG has a dedicated drag-to-Applications layout. The
  desktop build seals the completed bundle and checks the copied app's
  signature before and after the Runtime smoke. The bundled site-packages
  exclude generated bytecode.

## [0.1.2] - 2026-12-16

- Source updates repair stale installed version metadata and a missing or
  incompatible Dashboard, even when the checkout is already current.
  Update checks honor GitHub's retry window when requests are rate limited.
- The source installer retries a GitHub artifact attestation refusal with
  an installer-scoped Mise bootstrap and the same pinned toolchain.
- Host startup and Channel replay read less retained Context history.
  Use `perdura stop` to stop the Host for the selected Instance.
- The Apple Silicon DMG includes the Runtime needed to prepare a Task
  environment after installation. The desktop CI check can verify the
  same candidate image on a separate runner before publication.
- Long Dashboard code blocks can wrap and fold. Runtime diagnostics
  report Agent prompt cache activity by Step type.

## [0.1.1] - 2026-12-15

- Source updates detect missing or incompatible Dashboard builds and repair them
  even when the checkout is already current. The upgrade check verifies the
  installed Dashboard contract before opening the Instance.
- Host startup reuses validated Context state. Debug logs time Builtin rebinding
  and permission migration, and early sandbox exits retain the launcher status
  and stderr. The supervisor also recovers from broker loss.
- Permission cards show the script being approved and scope the approval to its
  content. Dashboard settings explain the Workspace writable preset and network
  permission behavior. Declining a card returns an explicit declined result.
- Improve Anthropic prompt cache reuse, reduce repeated execution-state writes,
  and report the duration and ownership of Host event-loop stalls.
- Update the transitive filelock dependency to address the release dependency audit.

## [0.1.0]

First public release of Perdura Agent for macOS.

Perdura is a personal agent that runs on your computer. Give it a job once —
research, a watch, a recurring task, a small app — and it keeps working in a
workspace of its own, asks you only when the call is yours, and hands back the
result with a receipt of what it did.

### What you can do

- Hand over a job from Home. Perdura opens a workspace for it, plans, runs
  sandboxed Python, searches the web and keeps going.
- Work in your own folder: create a workspace on an existing folder, or let
  Perdura propose one and confirm it.
- Approve exactly what runs. Each approval names the command, file or site;
  allow it once, for this task or always, within a scope you choose. Root
  commands are approved each time.
- Know how things ended. Sends report success and failure; timer firings missed
  while the computer slept are reported, not replayed.
- Read Receipts: what you asked, what it waited for, what it delivered, time and
  cost, and every recorded step.
- Search workspaces, work items, conversations and files.
- Schedule a command. It runs in the workspace sandbox without a model call;
  after repeated failures it pauses until you or the Agent resume it.
- Ask for an App: a page Perdura builds in the workspace, opened from the link
  it gives you.
- Connect WeChat, Feishu / Lark, Telegram or email; add web browsing with an
  optional install (`./scripts/install.sh --with-browser`) and remote MCP
  servers from Plugins → tool-mcp.

### Install

- From source on macOS: `./scripts/install.sh`, then `perdura start`.
- A `perdura` CLI and a typed Remote SDK are included.

### Models

Connect an OpenAI-compatible endpoint (including OpenRouter), OpenAI Responses
or Anthropic Messages, or use an existing Codex or Claude Code subscription
login. Conversations, work, files and execution history stay under `~/.perdura`
on your computer.

### Documentation and reports

Start with [README.md](README.md) and [QUICKSTART.md](QUICKSTART.md); the
[usage guide](docs/usage.md) and [SDK guide](docs/sdk.md) cover the rest.
Report bugs and requests as GitHub Issues. Report a suspected vulnerability
privately as described in [SECURITY.md](SECURITY.md).
