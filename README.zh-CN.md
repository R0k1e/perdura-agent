<p><img src="apps/dashboard-desktop/src-tauri/icons/source/icon-macos.svg" width="72" height="72" alt="Perdura"></p>

# Perdura Agent

[English](README.md) · [项目主页](https://r0k1e.github.io/perdura-agent/zh/)

**交代一次，做完有据可查。**

Perdura 是跑在你 Mac 上的开源 Agent。需要等文件、等时间或等你拿主意的工作，可以先交给它。等到条件满足，它会接着做，交回结果和回执。你可以打开回执，查看交代的任务、执行过程和交付物。

<p><a href="https://r0k1e.github.io/perdura-agent/assets/perdura-launch.mp4"><img src="docs/assets/launch-video-cover.png" width="640" alt="Perdura 发布视频，23 秒。最后一帧：Tell it once. See what it did."></a><br><a href="https://r0k1e.github.io/perdura-agent/assets/perdura-launch.mp4">观看 23 秒视频</a></p>

> 接下来 10 分钟，每分钟查一次比特币价格，然后告诉我最高和最低，并画一张走势图发给我。

<p><img src="docs/assets/receipt-bitcoin.png" width="392" alt="一张 Perdura 回执：目标、折叠成一行记录的九次每分钟等待、活跃时间、Step 数、模型用量与成本，以及结局：已交付"></p>

这样一项工作，最后会交回上面这样的回执：九次每分钟的等待折叠成一行记录。想试一个要等文件的任务，可以[试跑一次 CSV 核对](QUICKSTART.md#try-a-job-that-waits)。

## 在 macOS 上安装

```bash
git clone https://github.com/R0k1e/perdura-agent.git
cd perdura-agent
./scripts/install.sh
```

打开一个新的终端，再运行 `perdura start`。它会在默认浏览器中打开 Dashboard，端口为 8420；加上 `--port 0` 可改用任意空闲端口，加上 `--no-open` 则只打印登录链接。

## 从首页开始

在 Dashboard 中连接模型，再从首页选择一项请求并发送。

- 接下来 10 分钟，每分钟查一次比特币价格，然后告诉我最高和最低，并画一张走势图发给我。
- 做一个 Hacker News App：页面显示首页前 10 条，每天早上 9 点自动更新，带一个立即刷新的按钮。
- 整理我的下载文件夹（~/Downloads）：能归类的先归类，删除任何东西之前先问我。
- 帮我连接飞书。

关掉窗口后，工作区中的任务可以继续。任务等待期间，请让 Host 在未休眠的 Mac 上运行。

## 你会拿回什么

- **该你定的，它来问。** 问完等你，然后接着做。
- **做完有回执。** 打开「回执」查看任务要求、等待和提问记录、交付物、用时与成本。
- **每一步都摊开。** 跑了什么代码、输出是什么。

## 工作原理

Perdura 是一个 CodeAct harness：模型只做决定，运行时保管任务的状态（调用的结果、程序的值、未完成的工作），并把这份状态投影给模型。多数 agent 框架只留一份对话记录，模型每一步都要从记录里重新推出眼下的情况。Perdura 的 agent 通过写代码来行动，任务的状态就是一个运行中程序的状态，所以运行时不用为每种任务专门设计状态格式就能把它保管下来，每一步给模型看的是这份状态的投影，而不是对话记录。

<p><img src="docs/assets/runtime-keeps-one-state.png" width="800" alt="模型生成一个 Python 动作。Perdura 运行时执行它：执行账本记录并结算对工具和资源的每一次调用，在这份记录上，这一步更新持久命名空间（值）和工作生命周期；等待期间不调用模型，直到唤醒事件到来。三者构成同一份执行状态，投影再由它和新消息生成模型的下一个上下文。"></p>

所以一项工作可以等一份文件等上几个小时，再从停下的地方接着做。Host 在任务中途停掉，工作会从保存的状态恢复；可能已经执行过的调用会如实标明，不会再发一次。

设计和评测详见论文 [*Perdura: The Model Decides, the Runtime Keeps State*](https://arxiv.org/abs/2612.05288)。

## 评测

在四个公开 agent 评测、两个模型上，8 个设置里有 7 个 Perdura 处在分数与成本的前沿上（2026 年 10 月）。去掉任何一项状态机制，强模型的分数不变，但成本高 11–38%。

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

## 基本信息

- **支持范围**：macOS。
- **自主选择模型**：本机已登录的 Claude Code 和 Codex 订阅，以及 Anthropic Messages、OpenAI Chat Completions（包括 OpenRouter 等兼容接口）和 OpenAI Responses。
- **在你的电脑上运行**：对话、工作、文件、凭据和执行历史保存在本机 `~/.perdura`。
- **沙箱与审批**：设置 → 权限。沙箱默认是工作区可写（`workspace-write`），审批默认是询问（`on-request`）。一次运行可以用 `perdura run --sandbox` 和 `--approval` 覆盖。详见[权限与沙箱](docs/usage.md#permissions-and-sandbox)。

## 引用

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

## 继续了解

[快速上手](QUICKSTART.md) · [使用指南](docs/usage.md) · [SDK](docs/sdk.md)

[参与贡献](CONTRIBUTING.md) · [安全政策](SECURITY.md) · [架构](docs/ARCHITECTURE.md)

Copyright 2025 The Perdura Agent Authors. [Apache-2.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
