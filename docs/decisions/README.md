# Architecture decisions

This directory holds architecture decision proposals (`ADP-<slug>.md`) and
accepted architecture decisions (`ADR-NNNN-<slug>.md`). The log may be empty.

A decision supersedes only decisions in its own log. A rule that
current state already states (an architecture page, a constraint row, code)
is changed by a decision that changes the page stating it.

## Contribution and records

Discuss proposed behavior and durable architecture changes in an issue or pull
request before implementation. Fork contributors need no private decision
history or numbering workflow. Maintainers own acceptance and any additional
records; this directory may contain no records in a source export.

Where a decision record is included, its status distinguishes Proposed,
Accepted, Rejected and Superseded decisions. Proposals use `ADP-<slug>.md`;
numbered accepted records use `ADR-NNNN-<slug>.md`. A number identifies exactly
one decision. A later decision supersedes an earlier one through reciprocal
`Supersedes` and `Superseded by` links. The earlier record changes only its
status and supersession link.

## Decision boundary

A standalone decision is warranted when the choice survives deletion of one
implementation file and changes a durable authority, public contract, dependency direction, process
boundary, persistence model, recovery or idempotency rule, or security boundary.
Ordinary implementation choices, local refactors, and behavior already governed
by an accepted ADR do not get another decision record.

ADP and ADR files explain why a decision is proposed or accepted.
`docs/architecture/` describes how the current system works. The issue or pull
request describes the proposed change and its observable correctness.

Complete decision context, alternatives, and consequences belong only in the
independent decision file. A decision cites the current state it changes;
current state never cites a decision. Code, comments, documentation and tests
state the rule they rely on, with at most one reason, and the documentation
gate refuses a decision or change-package citation outside the decision log
and the change packages.

## Discovery

Query the decision files directly; no generated or manually maintained topic
index is committed:

```bash
uv run --no-sync python .github/ci/checks/check_doc_links.py query \
  --topic validation --format markdown
uv run --no-sync python .github/ci/checks/check_doc_links.py query \
  --topic delivery --status Accepted --format json
```

The working set of durable don'ts lives at
[`docs/architecture/decision-constraints.md`](../architecture/decision-constraints.md).
That page is not a topic index of this directory. Planning loads it before
proposing a change. Topic lookup of this log remains the query above.

## Record template

```markdown
# Decision title

Status: Proposed
Review date: YYYY-MM-DD
Supersedes: None
Superseded by: None

## Context

## Proposed decision

## Rejected alternatives

## Consequences

## Enforcement
```

Every new workflow decision also includes:

```markdown
## Workflow cost

| Measure | Before | After |
| --- | ---: | ---: |
| Success-path commands | N | N |
| Success-path full gates | N | N |
| New persistent authorities | N | N |
```

On acceptance, maintainers set `Status: Accepted` and replace
`Proposed decision` with `Decision`; maintainers own record identity and any
numbering.
