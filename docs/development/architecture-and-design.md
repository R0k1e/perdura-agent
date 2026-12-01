# Architecture and design

[The architecture map](../ARCHITECTURE.md) is the discovery map and
current-fact authority. Read its linked responsibility documents before
proposing a design. Do not copy current architecture facts into this page.

Before proposing a plan, read
[the decision constraints](../architecture/decision-constraints.md), the
working set of durable don'ts. A proposal that restates a listed don't is
invalid unless it follows the reopen rule that page states.

- Performance comes first. Next comes a simple, explicit architecture: one
  path for each behavior, with no side path, hidden fallback or special case
  beside it.
- Use case boundaries own business policy; mechanisms remain reusable and
  strategy is configuration or data rather than a branch forest.
- Follow the documented onion dependency direction. Core mechanisms do not
  depend on adapters. Compose behavior with `typing.Protocol`; do not add
  inheritance when a protocol boundary is sufficient.
- Prefer event-driven state transitions and bounded anyio streams. Do not poll.
  Use `transitions` FSMs for complex lifecycles so illegal transitions cannot
  be represented.
- Keep domain control flow separate from observability. Logging, tracing, and
  metrics may be transparent decorators or middleware; retries, branches, and
  exception routing are control flow and belong in the owning use case.
- Extend the existing abstraction after a repository-wide search. If a
  duplicate authority is found, converge callers and delete the old path in
  the same change.
- Agree durable architecture decisions before implementation, through the
  process [the Agent entry](../../AGENTS.md) selects for this checkout.
  Maintainers own any decision records and their numbering.
