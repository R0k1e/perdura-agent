"""Read typed Inbox facts from the requests the native model received."""

import json

from helpers.queued_inference import QueuedInferenceServer


def native_current_inputs(inference: QueuedInferenceServer) -> list[dict[str, object]]:
    inputs: list[dict[str, object]] = []
    for payload in inference.received_payloads:
        assert isinstance(payload, dict)
        messages = payload["messages"]
        assert isinstance(messages, list)
        for message in messages:
            content = str(message["content"])
            if "[Input]\n" not in content:
                continue
            current, _ = json.JSONDecoder().raw_decode(
                content.rsplit("[Input]\n", 1)[1].lstrip()
            )
            assert isinstance(current, dict)
            inputs.append(current)
    return inputs


def native_input_facts(
    inference: QueuedInferenceServer,
    *,
    kinds: set[str],
) -> list[dict[str, object]]:
    facts: list[dict[str, object]] = []
    for current in native_current_inputs(inference):
        fact = current.get("input")
        if isinstance(fact, dict) and fact.get("kind") in kinds:
            facts.append(fact)
    return facts
