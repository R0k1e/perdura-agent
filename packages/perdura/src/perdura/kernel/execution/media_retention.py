"""Which raw media the conversation's prompts still replay.

Raw `file.show` inputs live in the Context's media-inputs root, written by any
Run of the Context and read by every prompt that retains them. Their reclaim
keeps exactly the media the conversation's newest recorded prompt names.
"""

from __future__ import annotations

from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.run.projections import StepProjection


def referenced_media_digests(
    steps: tuple[StepProjection, ...],
    step_prompts: StepPromptState,
) -> frozenset[str]:
    """Return the 16-hex media digest prefixes the conversation still replays.

    The newest Step of the conversation that recorded a prompt names it: a
    prompt record is written when its `model.infer` is requested, before the
    Provider call returns, so this holds whether or not the decision settled.
    That record's `media_digests` are its own mailbox and observation media
    plus every retained turn's -- exactly the media blocks the next Step's
    prompt still needs to reconstruct; anything else already left the
    retained window. `MediaRefBlock.sha256` is the same content digest
    `file.show`'s media artifact directories and the shared renderer's
    presentation directories are both named by (16-hex prefix):
    `perdura.plugins.builtin.file.file_ops._media_input_artifact_path` and
    `perdura.plugins.media_renderer.MediaRenderer._artifact_path`. A
    conversation that has not yet recorded a prompt has no referenced media.
    """

    for step in reversed(steps):
        prompt = step_prompts.get(step.step_id)
        if prompt is not None:
            return frozenset(prompt.media_digests)
    return frozenset()


__all__ = [
    "referenced_media_digests",
]
