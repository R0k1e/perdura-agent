from __future__ import annotations

from perdura.app.code_tool_contract import CODE_TOOL_NAME

MODEL_API_KEY = "PERDURA_MODEL_API_KEY"  # pragma: allowlist secret
# A connection test streams under the same idle guardrail as inference: the
# first chunk and every gap after it are bounded by the stream idle limit, not
# the whole answer, so a model that reasons before it answers still passes.
# This is only the backstop for a request that never settles at all, the same
# figure a non-streaming inference request is given.
SETUP_PROVIDER_TEST_BACKSTOP_SECONDS = 300
# The reply cap a connection test asks for: one short tool call plus room for
# a reasoning model's thinking, not a whole inference's answer. A model entry's own
# args.max_tokens still replaces it, as it does for inference.
SETUP_PROVIDER_TEST_MAX_OUTPUT_TOKENS = 4096
SETUP_PROVIDER_TEST_INSTRUCTIONS = (
    "You are validating a Perdura model configuration. "
    'Call execute_python once with the code: return "ok"'
)

SETUP_NATIVE_PROVIDER_TEST_INSTRUCTIONS = (
    "You are validating a Perdura model configuration. "
    f'Call {CODE_TOOL_NAME} once with the code: "ok"'
)

__all__ = [
    "MODEL_API_KEY",
    "SETUP_NATIVE_PROVIDER_TEST_INSTRUCTIONS",
    "SETUP_PROVIDER_TEST_BACKSTOP_SECONDS",
    "SETUP_PROVIDER_TEST_INSTRUCTIONS",
    "SETUP_PROVIDER_TEST_MAX_OUTPUT_TOKENS",
]
