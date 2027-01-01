# Idle Maintenance waits for a tail worth folding

Status: Accepted
Review date: 2026-12-24
Supersedes: None
Superseded by: None

## Context

Maintenance ran after every idle period with any tail, and every completed or
cancelled WorkItem requested it as a milestone. Each run is a whole inference
over the full prompt, so a short tail cost more to fold than to keep. The
decision constraints carried the row:

> | Gate Maintenance on its predicted relief, or give it a ratio, target size or margin | What the Agent keeps is its decision, and such a gate is what left an unbounded window unmaintained |

The `because` is about Maintenance under budget pressure: a gate there let the
window grow without bound. Idle Maintenance is not a remedy; the window it
skips is under budget, and budget pressure still requests Maintenance at once.

## Decision

1. Idle Maintenance without a recorded request starts only when the tail
   holds at least `maintenance_idle_min_tail_chars` characters (default
   16000).
2. A completed or cancelled WorkItem no longer requests Maintenance; a change
   of a WorkItem a standing or history entry cites still does.
3. Over-budget Maintenance, the Agent's own request and source changes keep
   no size gate.

## Rejected alternatives

Removing idle Maintenance leaves a quiet Agent's tail unfolded until budget
pressure forces a larger Maintenance.

## Consequences

An Agent with little new tail spends no inference while idle.

## Enforcement

The constraint row now reads "Gate over-budget Maintenance on its predicted
relief, or give it a ratio, target size or margin".
