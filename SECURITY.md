# Security Policy

Security fixes are developed against the latest tagged release.

## Reporting a vulnerability

Do not open a public Issue for an unpatched vulnerability. Use GitHub Private
Vulnerability Reporting at:

<https://github.com/R0k1e/perdura-agent/security/advisories/new>

Include the affected version, a minimal reproduction, impact, and any relevant
logs or diagnostics after removing credentials and other private data. Do not
attach tokens, API keys, private workspaces, or unredacted diagnostic bundles.

We will acknowledge a report, assess its impact, coordinate a fix, and decide
the disclosure timeline with the reporter.

## Supported exposure boundary

Perdura listens only on your computer's loopback address. The one supported
way to reach it from elsewhere is the Dashboard through an authenticated
Tailscale Funnel origin. The public `/api/v1` is available on loopback only,
not through Funnel. Exposing Perdura through a direct public listener, a LAN
listener or your own reverse proxy is not supported.

## Protected files

In the `read-only` and `workspace-write` sandboxes an Agent opens your key and
credential stores only with your approval, and never when the approval policy
is `never`. They are `~/.ssh`, `~/.aws`, `~/.gnupg`, the system keychains,
Perdura's own private data, and the files `~/.netrc`, `~/.git-credentials`,
`~/.docker/config.json`, `~/.codex/auth.json` and
`~/.claude/.credentials.json`. Other files of your home, including credentials
that other programs keep elsewhere, are readable without a question, as is a
second hard link to a protected file. `full-access` protects none of them.

For ordinary bugs and feature requests, use GitHub Issues. See [CONTRIBUTING.md](CONTRIBUTING.md) for project workflow.
