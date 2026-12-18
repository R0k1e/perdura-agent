# Independent agent inference and resident Python execution

Status: Accepted
Review date: 2026-12-16
Supersedes: None
Superseded by: ADR-0003 (in part: serialized top-level namespace writes)

## Context

The [sandbox constraint](../architecture/decision-constraints.md#sandbox)
reserves Agent waiting for Handles and explicit suspension until an approved
concurrency contract defines their lifetime. The current Step model couples
provider inference to the Python execution it proposes. Long code execution
must leave the same Workspace able to process a new user message.

## Decision

An accepted code submission names a durable execution and returns its receipt.
Runtime claims inference and code independently. Each active Agent owns one
resident Python process with the real asyncio event loop and a reusable Agent
namespace. The Runtime serializes top-level writes to that namespace; code may
perform concurrent I/O within a submission. Inference, durable operation
settlement, and user message ingestion proceed independently.

A Handle can be awaited where its owning execution is live. Standard asyncio
cancellation ends the local waiter; cancellation of an independently submitted
Operation follows its own command and authorization. Handle get remains a
read. WorkItem completion remains a business transition. Its committed result
can fulfill a live wait or trigger the same durable event mechanism used for
cross-execution continuation.

The durable job and subscription own cross-process continuation. Process loss
settles the active code attempt as interrupted with committed progress and known
or unknown Operation outcomes. A settled event can start a fresh execution
using its registered inputs. A typed request for judgment commits an inference
wake with evidence. Historical Step records remain readable during migration.

## Rejected alternatives

Keeping the model request open until its code returns couples conversation
availability to execution duration. A custom set of waiting combinators
duplicates asyncio. Restoring arbitrary Python stacks would make local
implementation details part of the persisted contract.

## Consequences

Python residency lasts across code submissions, within the existing Context
authority. Durable outcomes, progress and event identities remain owned by the
Context actor. A resident process and its in-memory variables can be lost
independently of that state.

## Enforcement

Exercise the real submit entrypoint with a long code job and a new conversation
message in the same Workspace. Cover one canceled waiter alongside a surviving
waiter, WorkItem completion, a duplicated event, interruption after a recorded
effect, and a typed inference wake. Retire the old concurrency constraint when
the first working slice updates the current execution contract.
