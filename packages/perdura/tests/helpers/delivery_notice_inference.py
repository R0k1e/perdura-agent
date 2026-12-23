"""Read a native delivery result from the actual provider input."""

import json


def delivery_inputs(payloads: list[object]) -> list[dict[str, object]]:
    """Read delivery outcomes only from the model's current input section.

    An outcome is the input itself, or one the inference claimed beside it.
    """
    inputs = []
    for payload in payloads:
        assert isinstance(payload, dict)
        for message in payload["messages"]:
            content = message["content"]
            if not isinstance(content, str | list):
                continue
            blocks = (
                [content]
                if isinstance(content, str)
                else [block.get("text", "") for block in content]
            )
            for text in blocks:
                if "[Input]\n" not in text:
                    continue
                body, _ = json.JSONDecoder().raw_decode(text.split("[Input]\n", 1)[1])
                for item in (body, *body.get("claimed", ())):
                    notice = item.get("input") if isinstance(item, dict) else None
                    if isinstance(notice, dict) and notice["kind"] in {
                        "communication.delivery_succeeded",
                        "communication.delivery_abandoned",
                    }:
                        inputs.append(notice)
    return inputs
