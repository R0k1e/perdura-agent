"""What the LiteLLM provider declares, readable without loading litellm.

The provider declaration and the service both read these tables; keeping them
here lets registration declare the provider while `service` -- the module that
imports litellm -- is resolved only when a completion first needs it.
"""

from __future__ import annotations

from perdura.abi.plugin.media import MediaPresentationKind, ProviderMediaCapability
from perdura.abi.plugin.provider import ProviderModelMetadata, WireProtocol

LITELLM_TOKENIZER_LABEL = "litellm.token_counter"


# ── Media capability ───────────────────────────────────────────────────────
# What a litellm model accepts is litellm's own fact about that model
# (`litellm.get_model_info`), stated by the operator when litellm does not know
# the model or knows it wrongly (`ModelConfig.supports_image_input` /
# `supports_pdf_input`, resolved per configured model by `service`). The
# only media fact declared here is the answer for a model neither litellm nor
# the operator describes: the default of the protocol the provider name speaks.

DIRECT_IMAGE_MEDIA_CAPABILITY = ProviderMediaCapability(
    accepts=("image/*",),
    input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
    produces=("text/plain",),
)
DIRECT_AUDIO_MEDIA_CAPABILITY = ProviderMediaCapability(
    accepts=("audio/wav", "audio/wave", "audio/x-wav", "audio/mpeg", "audio/mp3"),
    input_presentations=(MediaPresentationKind.DIRECT_AUDIO,),
    produces=("text/plain",),
)
DIRECT_VIDEO_MEDIA_CAPABILITY = ProviderMediaCapability(
    accepts=("video/mp4",),
    input_presentations=(MediaPresentationKind.DIRECT_VIDEO,),
    produces=("text/plain",),
)
DIRECT_DOCUMENT_MEDIA_CAPABILITY = ProviderMediaCapability(
    accepts=("application/pdf",),
    input_presentations=(MediaPresentationKind.DIRECT_DOCUMENT,),
    produces=("text/plain",),
)

# Every litellm protocol reads an image and is offered a native PDF as a
# `file` content part, which litellm translates onto that protocol's wire. A
# deterministic rejection demotes media for that request and records refusal
# evidence in its completion. It leaves these defaults and upstream metadata intact.
LITELLM_PROTOCOL_DEFAULT_MEDIA_CAPABILITIES: dict[
    WireProtocol, tuple[ProviderMediaCapability, ...]
] = {
    protocol: (DIRECT_IMAGE_MEDIA_CAPABILITY, DIRECT_DOCUMENT_MEDIA_CAPABILITY)
    for protocol in (
        WireProtocol.ANTHROPIC_MESSAGES,
        WireProtocol.OPENAI_CHAT_COMPLETIONS,
        WireProtocol.OPENAI_RESPONSES,
    )
}

# The protocol each configured litellm provider name speaks. One authority,
# read by three consumers: the plugin entrypoint's own `ProviderCapability`
# declarations, the protocol default above, and the Chat request builder,
# which has to know which wire its body will actually reach. The
# non-catalogued neutral name (`custom`) declares no capability and so names no
# protocol here: a capability states the protocol it speaks, and a protocol
# claim nobody set is a defect.
LITELLM_WIRE_PROTOCOL_BY_PROVIDER: dict[str, WireProtocol] = {
    "anthropic": WireProtocol.ANTHROPIC_MESSAGES,
    "openai": WireProtocol.OPENAI_CHAT_COMPLETIONS,
    "responses": WireProtocol.OPENAI_RESPONSES,
}


_DEFAULT_API_BASE: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "responses": "https://api.openai.com/v1",
}


def configured_api_base(configuration: ProviderModelMetadata) -> str:
    """Where this model's requests go, for inference and search alike.

    The API base of the model, else the one its request parameters state, else
    the provider's own API. The process environment is not configuration.
    """

    stated = (configuration.api_base, configuration.args.get("base_url"))
    for base in stated:
        if isinstance(base, str) and base.strip():
            return base.strip()
    return _DEFAULT_API_BASE.get(configuration.provider.strip().casefold(), "")


def litellm_model_name(litellm_provider: str, model_name: str) -> str:
    """Keep the provider's declared protocol when naming a configured model."""
    if litellm_provider and not model_name.startswith(f"{litellm_provider}/"):
        return f"{litellm_provider}/{model_name}"
    return model_name


def protocol_default_media_capabilities(
    provider_name: str,
) -> tuple[ProviderMediaCapability, ...]:
    """The media a model nobody describes is assumed to accept, by protocol.

    A provider name that speaks no declared protocol assumes nothing.
    """
    protocol = LITELLM_WIRE_PROTOCOL_BY_PROVIDER.get(provider_name)
    if protocol is None:
        return ()
    return LITELLM_PROTOCOL_DEFAULT_MEDIA_CAPABILITIES[protocol]


__all__ = [
    "DIRECT_AUDIO_MEDIA_CAPABILITY",
    "DIRECT_DOCUMENT_MEDIA_CAPABILITY",
    "DIRECT_IMAGE_MEDIA_CAPABILITY",
    "DIRECT_VIDEO_MEDIA_CAPABILITY",
    "LITELLM_PROTOCOL_DEFAULT_MEDIA_CAPABILITIES",
    "LITELLM_TOKENIZER_LABEL",
    "LITELLM_WIRE_PROTOCOL_BY_PROVIDER",
    "configured_api_base",
    "litellm_model_name",
    "protocol_default_media_capabilities",
]
