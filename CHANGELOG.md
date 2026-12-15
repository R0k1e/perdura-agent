# Changelog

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
