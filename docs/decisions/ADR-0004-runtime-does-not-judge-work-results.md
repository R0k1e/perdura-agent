# The Runtime does not judge the content of a WorkItem result

Status: Accepted
Review date: 2026-12-24
Supersedes: None
Superseded by: None

## Context

`complete` refused a result holding filler text such as `TBD`, `...` or
`<value>`, beside checking the declared `returns` schema and the size bound.
The decision constraints carried the row:

> | Accept a schema-valid placeholder that only names what is missing as a WorkItem result | A result that contains the finished parts is a legal completion; `cancel(result="failed", note=...)` is only for a delegator who would have nothing usable |

The `because` argues for delivering finished parts, which is guidance on what
an Agent should return. It does not require the Runtime to read the returned
text. A word list cannot tell a placeholder from a real value: a document
titled `TODO`, an XML tag such as `<root>` or a literal `...` are refused,
while any other filler passes.

## Decision

1. The Runtime checks a returned value against the declared `returns` JSON
   Schema and the size bound, and performs no semantic check of its content.
2. Delivering the finished parts when one part cannot be produced stays a
   legal completion and stays in the `complete` text the Agent reads.
3. Whether a result is good enough is the delegator's judgment. It can declare
   a stricter `returns` schema or reopen the completed item.

## Rejected alternatives

A longer or configurable list of filler words keeps the Runtime guessing what
a value means.

## Consequences

A completion holding filler text succeeds when its shape is valid.

## Enforcement

The constraint row "Judge the content of a WorkItem result in the Runtime"
replaces the row quoted above.
