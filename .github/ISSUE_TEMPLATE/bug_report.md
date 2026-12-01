---
name: Bug report
about: Report a problem with Perdura
title: "[Bug] "
labels: bug
assignees: ""
---

Do not use this public template for a suspected vulnerability, exploit,
credential, token, or unredacted diagnostic. Use
[private vulnerability reporting](../../security/advisories/new) instead.

## Environment

- Perdura version (`perdura status` prints it):
- OS and architecture (for example macOS 15 arm64, Ubuntu 24.04 x86_64):
- Install type (source checkout or desktop app):
- Model provider (Claude Code subscription, Codex subscription, Anthropic,
  OpenAI Chat Completions, OpenAI Responses or another OpenAI-compatible
  endpoint):

## Describe the bug

A clear and concise description of what the bug is.

## Steps to reproduce

1.
2.
3.

## Expected behavior

What you expected to happen.

## Diagnostic bundle

Run this on the machine where the problem happened:

```text
perdura export diagnose
```

If the problem belongs to one workspace, add its Context id so the bundle also
holds that workspace's message log and run evidence:

```text
perdura export diagnose --context-id <context-id>
```

The command makes no network call. It writes one
`perdura-diagnosis-<time>.zip` into the current directory (`--output` chooses
another `.zip` path) with a manifest of the Perdura, Python and OS versions,
the recent Host logs, the recorded installation and health reports, the
Runtime diagnostics and trace spans, and, with `--context-id`, that workspace's
messages. Before writing, it replaces registered secrets, credential-named
values, Authorization and Cookie headers, your home directory (`~`) and your
login name (`<user>`).

Messages and logs can still contain your prompts, model replies and file
names. Open the ZIP and remove anything you do not want to publish before
attaching it here.

## Additional context

Anything else that might help (screenshots, when it started, etc.).
