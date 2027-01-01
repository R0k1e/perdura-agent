# An Agent hears of the end of its background work

Status: Accepted
Review date: 2026-12-27
Supersedes: None
Superseded by: None

## Context

A call that gives a Handle goes on after the code that made it. Nothing told
the Agent of its end: only code that awaited it, or a WorkItem that declared
the wait, was woken. An Agent that started a command and rested slept on when
the command ended or was lost in a crash. The decision constraints carried the
row:

> | Restore a Perdura `wait()`, `suspend()`, parking, `HandleNotReady`, `handle.ready` or a `get()` that waits | Code is never interrupted for an unready result; every object with an end is awaited with native asyncio, and cancelling the waiter leaves the work running |

The `because` is about code that waits, and it stands. It says nothing for an
Agent whose code has ended: no code is interrupted by an input, and an input is
no second way to wait. The row was also read to forbid telling an end. That
part no longer holds.

## Decision

1. The end of a call that outlived its code is one input of the Agent whose
   code made it: succeeded, failed, cancelled by the Host or unknown.
2. It wakes the Agent as every input does that nothing took. Code that awaits
   the call, or reads its result first, takes the input.
3. The `notify` setting of the code that made the call decides, as it does for
   the settlement of that code. Maintenance is told nothing.
4. A call the Agent took back, and one that ends after a person cancelled the
   work, is not told. A call that ends before its code is named by the
   settlement of that code.
5. The settlement names a call that still runs under its Handle as `running`.
   That is no uncertain outcome, so it is no reason to tell the settlement.

## Rejected alternatives

A timer that looks for ended work adds a second way of waking. A list of calls
whose end counts would need an entry for each new kind of work. Telling every
end of a subscription's calls would wake an Agent at each firing, whose good
settlement is deliberately silent.

## Consequences

An Agent may start long work and rest. Code submitted with `never` leaves its
running calls untold as well, which the code tool states.

## Enforcement

The constraint row now forbids `handle.ready` as a way to wait for a result,
and says that the end of a call that outlived its code is an ordinary input.
