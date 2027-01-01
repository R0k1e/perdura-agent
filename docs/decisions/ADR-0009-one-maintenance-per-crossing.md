# One Maintenance per crossing

Status: Accepted
Review date: 2026-12-27
Supersedes: None
Superseded by: None

## Context

The [Context budget](../architecture/decision-constraints.md#context-budget)
constraint was

> | Gate Maintenance on predicted relief | Either high mark triggers Maintenance. The low mark determines what stays at publication. |

A retained step or the fixed instructions alone can exceed the budget.
Starting Maintenance at the same mark after publication can then prevent
the Agent from ever answering. A message that leaves the tail but travels
with the input still takes room.

## Decision

Measure the first request after either outcome. Require growth by a quarter
of the budget from that size and a crossing of the budget. On the first
request of an inference, use the actual retention cut and notes allowance
to skip size Maintenance when nothing can leave or shorten. An inline
result can be fitted anew on continuation.

## Rejected alternatives

Restoring the budget alone after publication repeats the same crossing.

## Consequences

A large request can proceed to the model input limit. The step ceiling and
provider refusal retain their own triggers.

## Enforcement

The Context budget row excludes prediction of Agent edits.
[Context lifecycle](../architecture/context-lifecycle-and-data-plane.md)
defines the mark and the publication allowance.
