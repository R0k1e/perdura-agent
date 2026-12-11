# Mark the Anthropic cache prefix before the latest assistant call

Status: Accepted
Review date: 2026-12-12
Supersedes: None
Superseded by: None

## Context

Both Anthropic Messages routes (the Claude Code provider and LiteLLM
`anthropic`) replay signed thinking only for the latest assistant call being
answered, as
[provider capability and inference](../architecture/provider-capability-and-inference.md)
states. Their cache markers were the Kernel's directive boundaries only:
routing, extended on the Claude Code route, and the retained tail, which ends
after the latest assistant call.

Anthropic writes one cache entry per marker, hashing the whole prefix that
ends there, and a later request reads only an entry an earlier request wrote.
The retained-tail entry written in Step N therefore hashes the latest
assistant's thinking. In Step N+1 that assistant is no longer the latest, its
thinking is stripped, and the entry is never read again. Consecutive Steps
with thinking fall back to the routing prefix.

Measured on the PM Context (`claude-opus-5-5`, Steps 1017-1045): reads stayed
at the 17,481-token routing prefix while each Step rewrote 55-85k tokens; one
Step read nothing and wrote 96,729. Replaying those requests with Anthropic's
documented write and 20-block lookback rules reproduced the observed usage
within 4% and gave a 75.8% cache-hit share. Adding one marker before the latest
assistant call gave about 93% in the same simulation (93.1%).

This changes the marker set that
[provider capability and inference](../architecture/provider-capability-and-inference.md)
and
[context lifecycle and data plane](../architecture/context-lifecycle-and-data-plane.md)
state. No row of the
[decision constraints](../architecture/decision-constraints.md) covers cache
markers or thinking replay, so none is reopened.

## Decision

Keep thinking replay unchanged: only the latest assistant call keeps its
signed thinking. Both Anthropic routes also mark the last block before the
latest assistant message, a positional marker beside the directive
boundaries, which stay as they are. The entry written there holds no thinking
that a later request strips, and the next Step's prefix runs through it
unchanged, so each Step rewrites only its last call-and-result segments.

The positional marker is placed after the directive boundaries and only into
the budget they leave, so a request at Anthropic's limit of four markers drops
it first and keeps every directive boundary. A normal Step sends three
markers and a round-start Step with an extended boundary sends four.

## Rejected alternatives

- Replay every earlier signed thinking block. The prefix is stable and it is
  Anthropic's recommended form, but every Step's input grows by all retained
  thinking (2.2k-14.3k tokens per Step on the PM Context).
- Move the retained-tail marker before the latest assistant instead of adding
  one. It scored 92.1% in the same simulation and changes a Kernel boundary
  the Dashboard draws.
- Strip all thinking, including the latest call's. Anthropic requires the
  latest call's thinking inside a tool-use turn, and every Perdura Step after a
  call is one.

## Consequences

A Step after the first with thinking writes its last two segments: the
previous assistant call, now without thinking, its result, the latest call
with its thinking and the latest result. In a seven-Step live loop on
`claude-opus-5-5` the write stayed at about 4.6k tokens per Step, while the
request shape without the marker wrote 4.6k, 7.0k, 9.3k and 11.6k on
successive Steps and read only the prefix written before any thinking.

The LiteLLM `anthropic` route gains its first marker beyond routing without a
live run on that route; LiteLLM forwards `cache_control` on user content
blocks and tool results unchanged.

## Enforcement

`AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT` in
`perdura-abi/plugin/provider.py` and the `realize` sets of both Anthropic
routes. `test_anthropic_cache_breakpoints.py` covers placement, the marker
count on normal, round-start and thinking-free Steps, the drop order at the
limit, and that Step N's marked prefix is byte-identical in Step N+1. The
LiteLLM route test covers that route's marker.
