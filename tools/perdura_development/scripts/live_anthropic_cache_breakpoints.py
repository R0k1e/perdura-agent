"""Measure Anthropic prompt-cache usage across a live thinking tool loop.

Runs consecutive Steps through the Claude Code provider's own request path
(directive realization, payload building, streaming and the production
credential resolver) and prints one Markdown usage table per run. The script
never reads or prints the credential; it only passes the service's own
request through.

    mise exec -- uv run --no-sync python \
        tools/perdura_development/scripts/live_anthropic_cache_breakpoints.py \
        --steps 7 --mode both

`--mode baseline` removes the marker before the latest assistant, which is the
request shape before that marker existed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

from perdura.abi.plugin.provider import (
    AnthropicCacheBoundaryKind,
    LLMMessage,
    PromptCacheBoundary,
    PromptCacheDirective,
    ProviderInferenceConfig,
    ProviderModelConfig,
    fingerprint_prompt_cache_prefix,
    fingerprint_prompt_cache_retained_tail,
    prompt_cache_leading_text,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider import service as service_module
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
    HttpxClaudeCodeMessagesClient,
)
from returns.result import Failure

SYSTEM = (
    "You drive a checksum loop. In every reply call the record_step tool "
    "exactly once and never answer in plain text. The first call uses n = 1. "
    "Every later call uses n = (the sum of the measurement values in the five "
    "rows numbered .7, .23, .41, .66 and .98 of the most recent tool result) "
    "modulo 997. Work the arithmetic out carefully before calling."
)
TOOLS = [
    {
        "type": "function",
        "name": "record_step",
        "description": "Record that the given step number was reached.",
        "parameters": {
            "type": "object",
            "properties": {"n": {"type": "integer"}},
            "required": ["n"],
        },
    }
]


def _padding(lines: int) -> str:
    """Fixed reference text that makes the routing prefix cacheable."""

    return "\n".join(
        f"Reference line {index:05d}: the archive entry for shelf {index % 97} "
        f"lists volume {index * 7 % 1013} beside catalogue mark {index * 13 % 389}."
        for index in range(lines)
    )


def _tool_result(step: int, lines: int) -> str:
    rows = "\n".join(
        f"row {step}.{index}: measurement {step * 31 + index * 17} units "
        f"at station {index % 11}"
        for index in range(lines)
    )
    return f"recorded step {step}\n{rows}"


@dataclass
class StepUsage:
    step: int
    markers: int
    replayed_thinking: int
    input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    five_minute_write_tokens: int | None = None
    one_hour_write_tokens: int | None = None


# The service module's binding the baseline run replaces for its duration.
_MARKING_FUNCTION = "apply_anthropic_prompt_cache_directive"


def _count(usage: object, key: str) -> int | None:
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if isinstance(value, int) else None


class RecordingClient:
    """Pass the service's own request through, recording payload facts and
    the provider's reported input usage."""

    def __init__(self, inner: HttpxClaudeCodeMessagesClient) -> None:
        self._inner = inner
        self.steps: list[StepUsage] = []

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> AsyncIterator[dict[str, object]]:
        encoded = json.dumps(payload)
        record = StepUsage(
            step=len(self.steps) + 1,
            markers=encoded.count('"cache_control"'),
            replayed_thinking=encoded.count('"type": "thinking"')
            + encoded.count('"type": "redacted_thinking"'),
        )
        self.steps.append(record)
        async for event in self._inner.stream_events(
            access_token=access_token, payload=payload, timeout=timeout
        ):
            message = event.get("message")
            if event.get("type") == "message_start" and isinstance(message, dict):
                usage = message.get("usage")
                if isinstance(usage, dict):
                    record.input_tokens = _count(usage, "input_tokens")
                    record.cache_read_input_tokens = _count(
                        usage, "cache_read_input_tokens"
                    )
                    record.cache_creation_input_tokens = _count(
                        usage, "cache_creation_input_tokens"
                    )
                    creation = usage.get("cache_creation")
                    record.five_minute_write_tokens = _count(
                        creation, "ephemeral_5m_input_tokens"
                    )
                    record.one_hour_write_tokens = _count(
                        creation, "ephemeral_1h_input_tokens"
                    )
            yield event

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def _directive(messages: Sequence[LLMMessage], routing: str) -> PromptCacheDirective:
    """Routing on the first user message and, once a tool result exists, a
    retained tail on the latest one, as Agent Steps project them."""

    system = messages[0]["content"]
    if not isinstance(system, str):
        raise TypeError("the system message must be text")
    tool_indexes = [
        index for index, message in enumerate(messages) if message["role"] == "tool"
    ]
    retained_tail = None
    if tool_indexes:
        tail = tool_indexes[-1]
        through: list[tuple[str, str]] = []
        for message in messages[1 : tail + 1]:
            text = prompt_cache_leading_text(message["content"])
            if text is None:
                raise TypeError("every retained message must lead with text")
            through.append((message["role"], text))
        retained_tail = PromptCacheBoundary(
            message_index=tail,
            content_characters=len(through[-1][1]),
            fingerprint=fingerprint_prompt_cache_retained_tail(
                system_role="system",
                system_content=system,
                messages_through_boundary=tuple(through),
            ),
        )
    return PromptCacheDirective(
        message_index=1,
        content_characters=len(routing),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system", system_content=system, first_user_prefix=routing
        ),
        retained_tail=retained_tail,
    )


async def _run(
    *,
    model: str,
    effort: str,
    steps: int,
    baseline: bool,
    padding_lines: int,
    routing_cache_ttl: str,
    second_step_delay: float,
) -> list[StepUsage]:
    client = RecordingClient(HttpxClaudeCodeMessagesClient(host_configured_egress))
    config = ProviderInferenceConfig(
        default_model_id="live",
        seed=0,
        models={
            "live": ProviderModelConfig(
                model_name=model,
                provider=CLAUDE_CODE_PROVIDER,
                stream=True,
                reasoning_effort=effort,
                anthropic_cache_markers_proven=True,
                args={"max_tokens": 4096, "routing_cache_ttl": routing_cache_ttl},
            )
        },
    )
    service = ClaudeCodeSubscriptionService(config, "live", http_client=client)
    # A fresh nonce keeps each run's cache entries its own.
    routing = f"[Run {secrets.token_hex(8)}]\n{_padding(padding_lines)}"
    messages: list[LLMMessage] = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"{routing}\n\n[Task]\nStart at step 1."},
    ]
    original = service_module.apply_anthropic_prompt_cache_directive

    def without_positional_marker(
        messages: Sequence[LLMMessage],
        directive: PromptCacheDirective,
        *,
        realize: frozenset[AnthropicCacheBoundaryKind],
        routing_one_hour: bool = False,
    ) -> tuple[LLMMessage, ...]:
        return original(
            messages,
            directive,
            realize=realize - {AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT},
            routing_one_hour=routing_one_hour,
        )

    if baseline:
        setattr(service_module, _MARKING_FUNCTION, without_positional_marker)
    try:
        for step in range(1, steps + 1):
            if step == 2 and second_step_delay:
                print(
                    f"Waiting {second_step_delay:g}s before the second request.",
                    flush=True,
                )
                await asyncio.sleep(second_step_delay)
            result = await service.complete(
                messages,
                deadline=create_local_deadline(300.0),
                stream_idle_timeout_seconds=300.0,
                model_name="live",
                request_kwargs={
                    "tools": TOOLS,
                    "prompt_cache_directive": _directive(messages, routing),
                },
            )
            if isinstance(result, Failure):
                error = result.failure()
                raise SystemExit(
                    f"Step {step}: {error.code.value} ({error.category.value}, "
                    f"provider_called={error.provider_called})"
                )
            completion = result.unwrap()
            if not completion.tool_calls:
                raise RuntimeError(f"step {step} returned no tool call")
            call = completion.tool_calls[0]
            messages.append(
                {
                    "role": "assistant",
                    "content": completion.content,
                    "tool_calls": [
                        {
                            "id": call.call_id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(call.arguments),
                            },
                        }
                    ],
                    **(
                        {"reasoning_continuity": completion.reasoning_continuity}
                        if completion.reasoning_continuity is not None
                        else {}
                    ),
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.call_id,
                    "content": _tool_result(step, 120),
                }
            )
            messages.append(
                {"role": "user", "content": f"[State Changes]\nStep {step} recorded."}
            )
    finally:
        setattr(service_module, _MARKING_FUNCTION, original)
    return client.steps


def _table(title: str, rows: list[StepUsage]) -> str:
    lines = [
        f"### {title}",
        "",
        "| Step | cache_control markers | replayed thinking blocks | input_tokens "
        "| cache_read_input_tokens | cache_creation_input_tokens | 5m writes | 1h writes |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    lines.extend(
        f"| {row.step} | {row.markers} | {row.replayed_thinking} "
        f"| {row.input_tokens} | {row.cache_read_input_tokens} "
        f"| {row.cache_creation_input_tokens} | {row.five_minute_write_tokens} | {row.one_hour_write_tokens} |"
        for row in rows
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--steps", type=int, default=7)
    parser.add_argument("--padding-lines", type=int, default=800)
    parser.add_argument(
        "--mode", choices=("marker", "baseline", "both"), default="both"
    )
    parser.add_argument("--routing-cache-ttl", choices=("5m", "1h"), default="5m")
    parser.add_argument("--second-step-delay", type=float, default=0)
    args = parser.parse_args()
    if args.second_step_delay < 0:
        parser.error("--second-step-delay must be nonnegative")
    runs = (
        [("With the marker before the latest assistant", False)]
        if args.mode == "marker"
        else [("Baseline without that marker", True)]
        if args.mode == "baseline"
        else [
            ("With the marker before the latest assistant", False),
            ("Baseline without that marker", True),
        ]
    )
    print(f"Model: {args.model}; effort: {args.effort}\n")
    for title, baseline in runs:
        rows = asyncio.run(
            _run(
                model=args.model,
                effort=args.effort,
                steps=args.steps,
                baseline=baseline,
                padding_lines=args.padding_lines,
                routing_cache_ttl=args.routing_cache_ttl,
                second_step_delay=args.second_step_delay,
            )
        )
        print(_table(title, rows) + "\n")


if __name__ == "__main__":
    main()
