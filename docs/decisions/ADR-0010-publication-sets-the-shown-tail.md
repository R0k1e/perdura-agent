# Publication sets the shown tail

Status: Accepted
Review date: 2026-12-28
Supersedes: None
Superseded by: None

## Context

The [Context budget](../architecture/decision-constraints.md#context-budget)
constraint was

> | Omit tail entries at the budget or write a Runtime summary for overflow | Maintenance handles both marks and provider overflow. Omission is reserved for the model window less the answer limit. |

An unread page stays in the tail after publication. Waiting for the input
limit to hide it fills the first request and then moves its beginning with
each new message. Raising the mark above that limit can also send a request
too large for the model.

## Decision

At the first request of a Context and the first after publication, take the
newest entries that fit within three quarters of the budget alongside the
other sections. Store the start with the frozen prefix. Name the earlier
entries there and keep them in the editable tail. Each Maintenance starts at
the oldest entry and only a page it showed can retire. The budget remains
the high mark. A crossing already handled by Maintenance lets work continue.

## Rejected alternatives

Recomputing the suffix on each request invalidates the cached prefix.
Removing unread entries deprives the Agent of the chance to record them.

## Consequences

Several publications can be needed to clear a backlog. Work continues
between them. When the fixed sections and the input alone need more than
three quarters, the tail yields its room to them.

## Enforcement

The Context budget row fixes the start between publications.
[Context lifecycle](../architecture/context-lifecycle-and-data-plane.md)
defines the visible suffix and the first Maintenance page.
