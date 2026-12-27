# Maintenance publishes the context prefix

Status: Accepted
Review date: 2026-12-27
Supersedes: None
Superseded by: None

## Context

The [Context budget](../architecture/decision-constraints.md#context-budget)
constraints were

> | Answer a provider context overflow on a path of its own, or write a Runtime summary for it | Maintenance is the one context remedy and runs over budget; if the context still exceeds it, rendering omits the oldest tail entries, names their ids and requests Maintenance again, and `me.history` reads every omitted record back |
> | Gate over-budget Maintenance on its predicted relief, or give it a ratio, target size or margin | What the Agent keeps is its decision, and such a gate is what left an unbounded window unmaintained |

Omitting entries at the budget changes bytes already sent, so a later
request loses the cached prefix. The Agent can choose what to record
without choosing the size of the recent window. The two marks bound
that window while every budget crossing still requests Maintenance.

## Decision

Keep the sent prefix until Maintenance publishes. Use the observation
ceiling and budget for admission and the observation window for retention.
Reserve omission for the model input limit.

## Rejected alternatives

Rebuilding the prefix on each request loses it whenever a fact changes.

## Consequences

The Agent receives changed facts in the tail and knows how many entries
will leave before it edits the frozen revision.

## Enforcement

The Context budget rows now prohibit early omission and predicted relief
gates. [Context lifecycle](../architecture/context-lifecycle-and-data-plane.md)
defines both marks and publication.
