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

The later rule for the visible tail was

> | Move the start of the shown tail between publications or write a Runtime summary for overflow | A publication leaves room for growth by fixing the visible suffix. The next Maintenance reads the oldest entries first, including those outside that suffix. |

A failed Maintenance leaves the published sections intact. If the visible
suffix stays fixed across that failure, an oversized entry can still hide
the next message or the result of the code that read it. A failed attempt
needs a new visible suffix for the same reason a publication does.

## Decision

Freeze the beginning at the first request and each publication. At either
end of Maintenance, select a new visible tail. Give the messages being
answered and the last step of continuing work bounded parts of the room
left by the other sections. Fill the rest newest first, up to three
quarters of that room. Keep the sender and a readable beginning even when
that requires more. Seal every addition until the next Maintenance ends.
Use the observation ceiling and budget for admission and the observation
window for retention.

## Rejected alternatives

Rebuilding the prefix on each request loses it whenever a fact changes.

## Consequences

The Agent receives changed facts in the tail and knows how many entries
will leave before it edits the frozen revision.

## Enforcement

The Context budget rows prohibit moving the tail start between Maintenance
endings and predicting relief. [Context lifecycle](../architecture/context-lifecycle-and-data-plane.md)
defines both marks and publication.
