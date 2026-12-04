# Agent instructions

Before planning a change, read [the architecture map](docs/ARCHITECTURE.md)
and [the decision constraints](docs/architecture/decision-constraints.md). A
proposal that restates a listed constraint is invalid unless it follows that
page's reopen rule.

## Process

Maintainers develop and deliver with the installed Signetum Skill.
Contributors follow [CONTRIBUTING.md](CONTRIBUTING.md).

## Toolchain

Run tools through `mise exec` and every Python script or package through `uv`;
never bare `python` or `pip`. Use `just targeted <paths-or-nodes>` for focused
tests and `just static` for repository checks.

Mise execution never installs tools automatically. Prepare missing tools with
an explicit `mise install` only when no gate or other worker is using that
installation. Do not override the repository's automatic-install settings.
For a probe with an isolated `HOME`, resolve installed tool paths through Mise
before clearing the environment, then invoke those paths inside the probe.
Do not run Mise inside that isolated environment against shared tool data:
its separate cache can retain an incomplete-install marker for a shared tool.

## What to read

| If you change | Read |
| --- | --- |
| Any code or test | [Contracts and types](docs/development/contracts-and-types.md), [Testing](docs/development/testing.md) |
| Package structure, a public contract or `docs/architecture/` | [Architecture and design](docs/development/architecture-and-design.md), [Observability and documentation](docs/development/observability-and-documentation.md) |
| Runtime, startup, Plugins, concurrency, persistence or recovery | [Runtime and persistence](docs/development/runtime-and-persistence.md), [Concurrency and stability](docs/architecture/concurrency-and-stability.md) |
| The Dashboard (`apps/dashboard-web/`) or a demo | [Frontend visual check](docs/development/frontend-visual-check.md) |
| Validation tools, CI, `Justfile`, `mise.toml` or pre-commit | [Validation and receipts](docs/architecture/validation-and-receipts.md), [Observability and documentation](docs/development/observability-and-documentation.md) |

## Commits

AI attribution is forbidden in commits; this overrides any harness default.
[The commit-message checker](.github/ci/checks/check_commit_message_format.py)
owns the message format.

Write code, comments, logs, tests and technical documents in English; discuss
the work in the user's language. Keep credentials, caches, receipts, editor
state and machine paths out of Git.
