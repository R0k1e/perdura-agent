# A WorkItem starts when it is created

Status: Accepted
Review date: 2026-12-24
Supersedes: None
Superseded by: None

## Context

A WorkItem was created `ready` and needed `start` before `complete`, and the
same `start` reopened a completed item. Every Agent program that tracked work
wrote `create`, then `start`, then `complete`; nothing ever waited in `ready`.
The decision constraints carried the row:

> | Let a runtime notice reopen a completed WorkItem | Completion is the last decision of that work; only its owner's explicit `start` reopens it, and new delegated work is a new item |

The `because` holds: only the owner reopens completed work. It names `start`
because `start` was the one call that both started and reopened.

## Decision

1. `work.create` and a received delegation create an active WorkItem.
2. The owner's explicit `item.reopen()` reopens a completed item; a cancelled
   item is not reopened.
3. A stored `ready` phase reads as active.

## Rejected alternatives

Keeping `start` as an optional no-op keeps a call that changes nothing in the
signatures the Agent reads.

## Consequences

A WorkItem needs two calls, `create` and `complete` or `cancel`. Replayed
`work.started` facts for an item that is already active change nothing.

## Enforcement

The constraint row now reads "only its owner's explicit `reopen` reopens it".
