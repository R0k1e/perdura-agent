# Perdura Agent v0.1.0 for macOS

**Tell it once. See what it did.**

Perdura is an open-source personal agent that runs on your Mac. Give it a job
that needs a file, a time, or your decision. It picks up when it can continue
and hands back the result with a receipt.

## Install from source (macOS)

```bash
git clone https://github.com/R0k1e/perdura-agent.git
cd perdura-agent
git checkout v0.1.0
./scripts/install.sh
```

Open a new terminal and run `perdura start`. In Dashboard setup, connect a
model, then [try a job that waits](https://github.com/R0k1e/perdura-agent/blob/v0.1.0/QUICKSTART.md#try-a-job-that-waits).
Keep the Host running on an awake Mac while the job waits.

## Channels and tools

Connect WeChat, Feishu / Lark, Telegram or email to message Perdura. Web
browsing is an optional install (`./scripts/install.sh --with-browser`), and
remote MCP servers can be added from Plugins → tool-mcp.

## Models

OpenAI-compatible endpoints (including OpenRouter), OpenAI Responses and
Anthropic Messages, or an existing Codex or Claude Code subscription login.
Perdura's own state and files stay under `~/.perdura` on your computer.

## Documentation

[README](https://github.com/R0k1e/perdura-agent#readme) ·
[Quickstart](https://github.com/R0k1e/perdura-agent/blob/v0.1.0/QUICKSTART.md) ·
[Usage guide](https://github.com/R0k1e/perdura-agent/blob/v0.1.0/docs/usage.md) ·
[SDK](https://github.com/R0k1e/perdura-agent/blob/v0.1.0/docs/sdk.md)

## Reporting

Report bugs and feature requests in
[Issues](https://github.com/R0k1e/perdura-agent/issues). Report a suspected
vulnerability privately through
[GitHub Private Vulnerability Reporting](https://github.com/R0k1e/perdura-agent/security/advisories/new);
see [SECURITY.md](https://github.com/R0k1e/perdura-agent/blob/v0.1.0/SECURITY.md).

Release notes: [CHANGELOG](https://github.com/R0k1e/perdura-agent/blob/v0.1.0/CHANGELOG.md).
