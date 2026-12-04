<p><img src="apps/dashboard-desktop/src-tauri/icons/source/icon-macos.svg" width="72" height="72" alt="Perdura"></p>

# Perdura Agent

[简体中文](README.zh-CN.md) · [Project page](https://r0k1e.github.io/perdura-agent/)

**Tell it once. See what it did.**

Perdura is an open-source agent that stays responsible for the work you hand
it. Through hours or days, and through waits for a file, a time, or your
decision, it keeps following through, then hands back a receipt showing what
you asked, what happened, and what it delivered.

<p><a href="https://r0k1e.github.io/perdura-agent/assets/perdura-launch.mp4"><img src="docs/assets/launch-video-cover.png" width="640" alt="Perdura launch video, 23 seconds. Its last frame: Tell it once. See what it did."></a><br><a href="https://r0k1e.github.io/perdura-agent/assets/perdura-launch.mp4">Watch the 23-second video</a></p>

> For the next 10 minutes, check the Bitcoin price every minute, then tell me
> the high and the low and send me a chart of the trend.

<p><img src="docs/assets/receipt-bitcoin.png" width="392" alt="A Perdura receipt: the goal, nine one-minute waits folded into one record row, active time, Steps, model usage and cost, and the outcome Delivered."></p>

A job like this ends with a receipt like the one above: its nine one-minute
waits fold into one row of the record. For a job that waits on a file instead,
[try the two-CSV job](QUICKSTART.md#try-a-job-that-waits).

## Install

On macOS or Linux, clone the source and run the installer as your ordinary
user:

```bash
git clone https://github.com/R0k1e/perdura-agent.git
cd perdura-agent
./scripts/install.sh
```

On Linux, run `./scripts/install.sh --prepare-system` instead to also set up
the sandbox; it asks for sudo. Without it, jobs on Linux run without the
sandbox, under permission checks only.

Open a new terminal, then run `perdura start`. It opens the Dashboard in your default browser on port 8420; add `--port 0` to use any free port, or `--no-open` to print the sign-in link instead.

Connect a model in Dashboard setup: a Claude Code or Codex subscription
already signed in on your computer, or a provider that speaks Anthropic
Messages, OpenAI Chat Completions (including OpenRouter and other compatible
endpoints) or OpenAI Responses. Then select a starter on Home and send it:

- For the next 10 minutes, check the Bitcoin price every minute, then tell me the high and the low and send me a chart of the trend.
- Build me a Hacker News App: a page with the top 10 front-page stories, refreshed every morning at 9, with a Refresh button.
- Clean up my Downloads folder (~/Downloads). Sort what's obvious and ask me before deleting anything.
- Connect my Telegram.

A job continues after you close the window. Keep the Host running on an awake
computer while the job waits.

## What it does

- **It waits, then continues.** A file, a time, an event or your answer: it
  picks up when it can, even days later.
- **It asks when it's your call.** It asks, waits, then carries on.
- **A receipt for every job.** Open Receipts to review the request, wait and
  decision history, deliverables, time, and cost.
- **Every step, open.** The code it ran and what came out.
- **Apps it builds for you.** Ask for a page that refreshes on a schedule;
  the apps it builds stay in Apps.
- **Your chat apps.** Connect Telegram, Feishu or WeChat, and its questions
  and approval requests reach you there.
- **Your plugins.** Import the plugins and skills you use in Claude Code or
  Codex, upload your own, or add a remote MCP server.

## On your computer, under your control

Conversations, work, files, credentials and execution history stay under
`~/.perdura`. Tasks run in the operating system's sandbox and, by default,
write only inside their workspace; going further, or touching protected paths
such as `~/.ssh`, asks you first. Choose the sandbox and approval policy in
Settings → Permissions, or for one run with `perdura run --sandbox` and
`--approval`; see [Permissions and sandbox](docs/usage.md#permissions-and-sandbox).

Credentials kept in Settings → Secrets reach the agent only as references: the
value is filled in on your computer when a command runs and masked in its
output and records. Commands do not inherit your shell's environment
variables, so API keys you keep there stay out of reach.

## How it works

Perdura is a CodeAct harness: the model decides, and the runtime keeps the
task's state (the outcomes of its calls, the program's values and its
unfinished work) and shows the model a projection of it. Most agent harnesses
keep only a transcript and leave the model to work out, at every step, what
holds now. Because Perdura's agent acts by writing code, the state of a task
is the state of a running program, so the runtime keeps it for any task
without a format written for that task, and the projection takes the place of
the transcript.

<p><img src="docs/assets/runtime-keeps-one-state.png" width="800" alt="The model generates a Python action. The Perdura runtime runs it: the execution ledger records and settles every call to tools and resources, and on that record the step updates the persistent namespace of values and the work lifecycle, which waits without model calls until a wake event. Together they form one execution state; the projection builds the model's next context from it and from new messages."></p>

That is how a job waits hours for a file and picks up where it stopped. If
the Host stops mid-task, the job resumes from its stored state, and a call
that may already have run is reported as such, never sent twice.

The design and its evaluation are in the paper [*Perdura: The Model Decides,
the Runtime Keeps State*](https://arxiv.org/abs/2612.05288).

## Benchmarks

On four public agent benchmarks with two models, Perdura is on the
score–cost frontier in 7 of 8 settings (October 2026). Take away any one of
its state mechanisms and a strong model keeps its score but pays 11–38% more.

| | Codex | Claude Code | Hermes | OpenClaw | **Perdura** |
|---|---:|---:|---:|---:|---:|
| **GLM-5.3-Flash** | | | | | |
| Sentinel 100 | 41.33% | 67.00% | 60.67% | **67.33%** | 65.33% |
| ToolMaze 400 | 31.75% | 37.50% | 41.08% | 37.83% | **49.17%** |
| BEAM 400 | 34.43% | **49.29%** | 39.22% | 47.05% | 48.73% |
| WildClaw 60 | 43.86% | 47.21% | 51.26% | 53.78% | **55.34%** |
| Total cost | $12.83 | $11.37 | **$7.22** | $16.58 | $9.31 |
| **GPT-5.6 Terra** | | | | | |
| Sentinel 100 | **82.33%** | 80.00% | 70.33% | 67.67% | 76.33% |
| ToolMaze 400 | 29.25% | 32.25% | 43.50% | 24.75% | **44.00%** |
| BEAM 400 | 30.25% | 34.15% | 31.62% | 38.32% | **39.73%** |
| WildClaw 60 | 66.74% | 63.60% | **67.11%** | 62.06% | 63.98% |
| Total cost | $77.76 | $122.08 | $87.82 | $141.91 | **$64.91** |

## Citation

```bibtex
@misc{wang2026perdura,
  title         = {Perdura: The Model Decides, the Runtime Keeps State},
  author        = {Haoyu Wang and Zhen Wang and Zhiyu Yang and Hanqing Wang and Kaichen Huang and Shuo Wang and Bo An},
  year          = {2026},
  eprint        = {2612.05288},
  archivePrefix = {arXiv},
  primaryClass  = {cs.CL},
  url           = {https://arxiv.org/abs/2612.05288}
}
```

## Learn more

[Quickstart](QUICKSTART.md) · [Usage guide](docs/usage.md) · [SDK](docs/sdk.md)

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Architecture](docs/ARCHITECTURE.md)

Copyright 2025 The Perdura Agent Authors. [Apache-2.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
