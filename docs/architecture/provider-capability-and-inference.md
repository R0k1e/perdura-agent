# Provider Capability and Inference

An inference provider is one plugin package. Everything the host needs to know
about a provider — its identity, how it authenticates, which media it
transforms, whether it can run server-side search, how it lists models,
estimates tokens, and mutates sandbox env — is declared once as a
`perdura.abi.plugin.provider.ProviderSpec` inside that plugin. Provider-specific
transport, endpoints, tokens, and model strings remain inside the Plugin.
Builtin admission also names allowed provider Plugin package names at
the composition boundary. This document owns that current declaration and
composition path.

## Single-authority invariant

Provider knowledge lives in the provider plugin. Every other layer consumes it
through typed fields on `perdura.abi.plugin.provider.ProviderCapability`,
resolved by name through `perdura.app.plugin_host.provider_registry.ProviderRegistry`.

- A plugin registers exactly one `ProviderSpec` per provider family.
  `perdura.app.plugin_host.provider_registry.ProviderRegistry.register` rejects a
  duplicate spec name or a duplicate provider name, so each configured provider
  name resolves to a single spec.
- Consumers never branch on a provider name. They call
  `perdura.app.plugin_host.provider_registry.ProviderRegistry.require` (or `get`) for
  the spec and read the typed capability via
  `perdura.app.plugin_host.provider_registry.ProviderRegistry.resolve_capability`,
  which delegates to
  `perdura.abi.plugin.provider.ProviderSpec.capability_for`.
- The registry is built once at the composition root through
  `perdura.infra.runtime.builtin_plugin_registry` from package-owned builtin specs and
  injected into consumers. It is not reconstructed downstream.

The builtin registry admits only package names listed by
`perdura.infra.runtime.builtin_plugin_registry.BUILTIN_PROVIDER_PLUGIN_NAMES`.
Adding or renaming a builtin provider therefore changes both its Plugin package
and that composition allowlist. Provider-specific application configuration,
when it exists, is also registered explicitly by the application composition
root. Those composition facts do not move provider transport or credential
knowledge out of the Plugin. The default LiteLLM catalog is intentionally
minimal: `anthropic`, `openai`, and `responses`. Provider names resolve through
the registered declarations; `custom` is not a synthetic provider or a
credential-profile fallback. `default_base_url` reads the provider declaration.

## Declaration surface

`perdura.abi.plugin.provider.ProviderSpec` is the whole surface a plugin
declares:

| Field | Purpose |
|---|---|
| `name` | Unique spec identity within the registry |
| `provider_names` | Configured provider names this spec owns |
| `catalog_provider_names` | Names surfaced in the setup catalog when they differ from `provider_names` |
| `capabilities` | Per-provider `ProviderCapability`, one per owned name |
| `factory` | The `ProviderServiceFactory` that builds the inference service |
| `token_estimator` | Optional provider token estimation |
| `sandbox_env_mutator` | Optional sandbox environment injection |
| `implementations` | What the first request needs, loaded once the Host is ready |

Per-provider behavior is carried on
`perdura.abi.plugin.provider.ProviderCapability`:

- credential and auth shape: `credential_mode`, `auth_label`, `auth_copy`,
  `requires_api_key`, `accepts_auth_file`; <!-- pragma: allowlist secret -->
- setup guidance: `login_hint`, `quick_setup_hint`;
- auth readiness projection: `auth_state_resolver` and `auth_status_provider`;
- account usage and model listing: `account_usage_fetcher`, `model_lister`;
- media transforms: `media_capabilities`;
- model price: `model_price_resolver`, read offline per 1M tokens and only
  from the price table bundled with the locked LiteLLM. A model name that table
  has no entry of its own for has no price, never a zero or a neighbouring
  model's price. Only then does the lookup consult the repository's
  `SUPPLEMENTAL_MODEL_PRICES`, by bare model name; a test fails once the bundled
  table describes a supplemented name, and its entry is then deleted;
- server-side web search: `search_executor`;
- declared wire protocols: `wire_protocol` (what this capability's own
  inference requests speak) and `search_protocol` (what its `search_executor`
  speaks, non-None exactly when that executor is);
- provider endpoint metadata for inspection and request projections:
  `debug_request_path`, derived from `wire_protocol` rather than declared, and
  `debug_default_base_url`. This metadata does not execute setup connectivity
  tests.

There is no opaque provider application configuration for the minimal default
provider set. If a future provider needs one, it must live with that provider
Plugin and be registered explicitly rather than added as a host-wide field.

`sandbox_env_mutator` is the provider's only hook into a process environment the
Host builds: `perdura.infra.runtime.sandbox.process_env` applies every registered
mutator while assembling the sandbox environment. It does not reach the Host
process, where a provider library may read a variable while it is being
imported. Bootstrap fixes SDK import inputs once before workers or Plugin modules start,
including LiteLLM production mode, the local model cost map and tokenizer cache
directories. Provider imports consume those fixed values without mutating the
Host environment.

## Two-axis media capability

Media capability is a transform declaration, not an operation taxonomy. Each
`perdura.abi.plugin.media.ProviderMediaCapability` maps `accepts` (input
media types) to `produces` (output media types) for a model, with
`input_presentations` naming how each non-text input is fed to the model. The
only presentation vocabulary is
`perdura.abi.plugin.media.MediaPresentationKind`; there is no separate
operation or modality enum.

The layering is:

- `perdura.abi.plugin.media_capabilities.MediaCapabilityRegistry` is a projection of
  one provider's declared capabilities under its canonical name. A provider's
  input assembler builds it with
  `perdura.abi.plugin.media_capabilities.MediaCapabilityRegistry.from_capabilities`.
- `perdura.abi.plugin.media_planner.MediaPresentationPlanner` resolves an input's
  media type against the registry into a
  `perdura.abi.plugin.media_models.MediaPresentationPlan` — the chosen
  `MediaPresentationKind` or `UNSUPPORTED`. A PDF degrades to what the provider
  reads and is never `UNSUPPORTED`: a declared presentation first, else the
  selected pages as images when the provider declares `DIRECT_IMAGE`, else their
  extracted markdown, which every provider reads. Every PDF plan, declared or
  derived, carries exactly the requested page (`show`'s `page`, default 1);
  a reference without a page takes page 1, or at most the stated media item
  budget, and is never the whole document. A native document is realized as a
  PDF holding only the planned pages, extracted by the shared renderer; the
  source goes as it is only when the plan selects every page.
- A provider whose answer depends on the model declares
  `perdura.abi.plugin.provider.ProviderCapability.media_capability_resolver`;
  `media_capabilities_for(model_config)` is how every reader asks for one
  configured model, and the file boundary asks for the active model. LiteLLM's
  answer is one provider-owned projection of its typed model info and raw
  `supported_modalities`: that model entry's explicit image/PDF/audio/video
  statements take precedence, then LiteLLM's metadata, then the protocol
  default declared once in `plugins/builtin/litellm/capabilities.py`. Explicit
  statements are resolved per configured entry and are never registered into
  LiteLLM's process-wide table, so entries sharing an upstream model name stay
  independent. Audio and video have no provider default: they are available
  only when the model table or an explicit model statement supports them and
  the selected Chat Completions route has the corresponding encoder. The
  adapter realizes WAV/MP3 as `input_audio` parts and declared MP4 video as
  `video_url` parts; the Responses input projection does not realize
  either part. Unknown audio formats and routes without the corresponding
  encoder are not sent. Codex advertises only media presentations its adapter implements.
  A native PDF reaches litellm as a `file` content part, and one deterministic
  client rejection of a request carrying media is answered by sending the
  request once more.
  For every model, items no accepted request has carried go one fallback down;
  items accepted before are sent as they were, and the
  completion reports which items it sent and which it withheld, with the
  provider's own status and message
  (`perdura.abi.plugin.media_delivery.MediaDeliveryReport` on
  `ModelCompletion.media_delivery`). That completion is the inference's committed
  record. Before each inference request
  `perdura.kernel.execution.media_history.media_history` folds the reports of
  the earlier inferences for the request's model into a
  `perdura.abi.plugin.media_delivery.MediaHistory`, which the adapter takes
  from the request's values: an item a provider refused is planned below the
  refused presentation and its place carries the provider's error, an item it
  accepted keeps being sent, and a showing made after the last report is new.
  The planner reads an item's refused presentations from
  `MediaPlanningContext.refused_presentations`; `file.show` reads none of this.
  When the planner returns `UNSUPPORTED`, `file.show` returns text that the
  active model cannot attach the type and that no content from the file is
  included, publishes no shown fact, and does not count as a show for a later
  write.
  A raster the active model can attach still has to decode before a shown fact
  is published.
- Each provider adapter owns its wire shape and realizes a plan into the
  artifact that provider sends. The PDF renderer is shared:
  `perdura.plugins.media_renderer` extracts text and pages and rasterizes pages
  for every built-in adapter, and only an implementation module imports
  it, so plugin registration never loads `pypdfium2`. Claude Code sends the
  shown PDF page as a Messages `document` block, and a text note in its place
  when the page cannot be prepared.
- The Codex, Claude Code and LiteLLM Responses projections refuse content their
  protocol cannot carry before any upstream
  call; none leaves the content out. The Kernel writes only text and
  `media_ref` blocks, and `media_ref` only in user and tool messages. Codex and
  the LiteLLM Responses route share one projection of the conversation,
  `perdura.plugins.provider_responses.project_responses_input`.

Request media preparation runs in bounded workers. The shared renderer reuses
immutable source bytes, digests and base64 through a process-owned cache bounded
to 32 MiB and 128 entries; file identity includes the canonical path, device,
inode, size, modification and change timestamps. Concurrent preparation joins
one attempt per identity, while unrelated files progress independently. PDF
presentations are reused by artifact root, source identity and presentation
parameters, with at most 128 completed entries and artifact identity checks.
Native PDF work is serialized because the PDF library is not thread safe.

Provider adapters (for example
`perdura.plugins.builtin.openai_codex_provider.media_inputs`) consume the registry
projection; they never redeclare which media a model accepts.

## Inference paths

Every path that reaches a provider resolves authority through the registry and
the provider factory; none embeds provider-specific transport.

The public inference boundary is exactly
`ILLMService.complete(messages, *, deadline, **kwargs) -> Result[ModelCompletion, ProviderError]`.
The required `deadline` is the enclosing operation's process-local absolute
deadline; it is not reconstructed from a provider configuration or reset for
an attempt. A successful call returns one complete content/usage/finish-reason
value; a failed call returns one typed Provider error and no completion. Either
carries what the provider billed: the usage the settling call measured (on a
failure, `None` when it measured nothing, and never estimated), the earlier
calls of the same request as `prior_attempts`, and, on a failure,
`provider_called`, which is false when no upstream request was made, including
an expired operation deadline or local request-preparation failure. A preparation
failure after an earlier request retains that earlier call in `prior_attempts`. Adapters retain private fallback calls through `ProviderError.calls()`;
`RetryWrappedLLMService` prepends earlier outer calls in order without replacing
the adapter history. The recorded `model.infer` operation keeps them, and
`perdura.kernel.execution.usage` counts every call of every settled request.
The built-in adapters read the rules they have in common from two modules:
`perdura.plugins.provider_inference` (request options, reported counts, the
category of each failure code, HTTP refusals, re-reading a rejected login) and
`perdura.plugins.provider_http` (login probe, model list fetch, search login).
An adapter keeps its wire shapes, its login and its upstream error vocabulary.
Provider adapters consume upstream streams privately; deltas and token callbacks
never cross the Plugin ABI. Claude requires `message_stop`, and Responses
requires its completed/incomplete terminal event unless a caller-declared local
stop deliberately ends generation. Ordinary EOF before termination is a provider
failure with any measured usage retained. A terminal event ends
consumption immediately. LiteLLM inference and search use one shielded, bounded
stream owner to close the iterator and its transport response holders on every
exit. Text and tool arguments collect chunks, and stop-sequence matching reads
only the new chunk with bounded trailing overlap. They project only the remaining deadline
into SDK and transport arguments and report phase diagnostics when a transport
guardrail or the operation deadline expires. Deterministic code extraction and
validation happen after this boundary and cannot rewrite a successful
completion as a Provider failure.

No adapter counts native calls. Each reads the calls it received in model
order (Responses output order, Chat `tool_calls[i].index`, Anthropic
content-block order) and hands them to `perdura.abi.plugin.native_calls`: the
first becomes `ModelCompletion.tool_calls`, every later one a
`ModelAdditionalCall` kept as received. Only the first is validated; a
malformed first call is preserved as `ModelCompletion.malformed_call` for completion classification. A Responses
completion's items come from `assemble_responses_output_items`: the items
`response.output_item.done` surfaced, in `output_index` order, then each
terminal-snapshot item whose identity (`call_id`, else `id`) the stream did not
surface; a repeated identity counts once. The `llm.request` span records how
many calls the reply carried and their ids.

Agent inferences pass one frozen `PromptCacheDirective` through the existing kwargs
boundary. It names the first-user message index, an exact character offset, and
the Kernel fingerprint; no provider wire field crosses the ABI. The configured
ChatGPT Codex subscription route realizes none of it: it sends the message list
exactly as the Kernel projected it, with no boundary split, no
`prompt_cache_key`, and neither unsupported `prompt_cache_breakpoint` nor
`prompt_cache_options`. A separately proven Responses route may realize the same directive
with the documented explicit content-block fields. A route without a proven
realization fails before network I/O; it never retries after deleting cache
controls. A call without a directive sends no application cache key. LiteLLM
follows the same absence rule and derives a key only when it receives the
directive; caller-supplied keys are rejected. Provider usage maps
`cached_tokens` and `cache_write_tokens` to the immutable `UsageMetrics`
breakdown, with writes constrained to uncached input.

What that route reads from instead is the conversation a request names. A
request serving an Agent inference carries the `session_id` header, whose value is
`derive_prompt_session_id`'s opaque `perdura:v1:` digest of the ContextId and
the effective model identity -- constant across every inference of the Context
on one model, distinct across Contexts
and models, and never a body field. The Context inference adapter is the sole producer, carrying
it in `request_kwargs` under `PROMPT_SESSION_ID_KEY`. The direct Codex adapter,
the litellm Responses route, and the litellm Chat Completions route each
consume that key and map it onto the header, the latter two merging it into
`extra_headers` where a configured `session_id` of any case wins.

One wire carries no such header: Anthropic Messages. Both routes that speak it
consume the key and send nothing -- the Claude Code adapter, and litellm's own
`anthropic` provider, whose request `_build_completion_kwargs` shapes like a
Chat body although litellm translates it onto the Messages wire.
`LITELLM_WIRE_PROTOCOL_BY_PROVIDER` is the one place that mapping is stated,
read by the plugin entrypoint's capability declarations and by that builder.
A single-shot call -- Glance, setup provider testing, or media
preparation -- never carries an identity on any route, because it has no second
request to share a conversation with.
Glance's completion stays closed: no token streaming.

Both Anthropic Messages routes send an inference's
`NativeToolChoicePolicy.REQUIRED_SINGLE` as the Messages tool choice `auto`
with parallel tool use disabled, as `anthropic_messages_tool_choice` in the
provider ABI states once: Anthropic
refuses the forcing choices `any` and `tool` for current models with HTTP 400.
LiteLLM receives it as `tool_choice="auto"` and `parallel_tool_calls=False`,
which it translates onto that object. A reply that still carries no call is the
runtime's bounded same-decision correction, as on any route that does
not honour a required choice. Chat Completions and Responses routes keep
`required`. An ordinary inference offers the code tool with
`NativeToolChoicePolicy.SINGLE`: the same Anthropic object, and
`parallel_tool_calls=False` alone on Chat Completions and Responses routes, so
an answer carries at most one call.

Claude and Codex inference and search resolve the model-selected auth file
through the same credential authority, off the event loop. Codex reads token
and account metadata together on each credential read. Claude provider
registration owns one resolver shared by inference, search, model discovery
and account usage. Environment and
file inputs remain live per request. The Keychain read names the login
Keychain file under the process's home and spawns no lookup when that file is
absent, so a process given another home reads no Keychain; successful Keychain
reads are reused for
at most 60 seconds or their earlier declared expiry. Concurrent callers join
one read, and authentication refusal invalidates its exact token snapshot.

On HTTP 401 or 403, both subscription providers reread the selected sign-in
and resend the same request once if the stored access token differs. They
only read the sign-in. Native search rechecks its admitted model source
before rereading the sign-in. Inference and search retain their original deadlines.
LiteLLM forwards the Agent's tool even when its model table does not list
`tools` for a model, so the endpoint takes it or refuses the request. A model
argument that would send the request without the tool is refused before the call.
Both fail the connection test.
A stream event that is not valid JSON ends the attempt as a transport failure
that keeps the usage already reported, because the lost part may be text or
arguments of the reply.
The transports check the HTTP status before consuming SSE, so an open stream
cannot trigger a credential resend. A refused inference call counts as a
provider attempt with no measured usage. The generic inference retry treats
the resulting authentication failure as final.

Subscription HTTP refusals classify authentication, configuration, context
overflow and transient capacity at the provider boundary. The Claude Code
adapter presents one client identity, `CLAUDE_CODE_USER_AGENT`, tracking a
current Claude Code release; a refusal whose error object states
`details.error_code = claude_code_version_too_old` is `CLIENT_OUTDATED`, a
non-retried configuration failure answered by updating Perdura rather than the
model's settings. On every route an HTTP 5xx the upstream itself answered is
`capacity/unavailable`, retried like other capacity pressure; LiteLLM's own
status on a broken connection, or on a mid-stream failure with no original
error, stays `transport_failed`. The shared retry
honors valid Retry-After hints and applies bounded jitter within the enclosing
absolute operation deadline. Diagnostic request projections contain bounded
metadata, not prompt/media bodies or raw operator arguments. Failure text uses
the request's credential mask before entering diagnostics or logs.

Model requests do not replay earlier reasoning. Earlier inferences and
in-inference format corrections carry assistant text, calls and results only. Both Responses
routes (direct Codex and LiteLLM `responses`) omit reasoning input items and
set `reasoning.context` to `current_turn` explicitly. They carry reasoning
effort in that same object. On the LiteLLM route an effort already present
on the merged reasoning object, model args overlaid by the call, wins over
the configured default; otherwise the configured effort is written there, and
the request does not also send `reasoning_effort`. Chat Completions keeps
sending `reasoning_effort` as its own field. Responses routes do not request
encrypted content for replay. There is no model setting to enable continuity.
This bounds input cost across providers whose reasoning preservation defaults
and behavior differ. `ModelCompletion.reasoning_content`, the inference
record and trajectory export still retain the provider's reasoning text.

Only a provider's request-validity requirement permits replay. Anthropic
Messages merges adjacent USER messages: TOOL(result) followed by the next
inference's USER text still answers the preceding assistant's tool_use. Both the
direct Messages adapter and LiteLLM Anthropic therefore retain complete signed
thinking/redacted-thinking blocks only for the latest assistant call being
answered. Older calls, text-only replies and format corrections carry none;
a different model identity also drops them. See
[Anthropic Messages](https://platform.claude.com/docs/en/api/messages/stream)
and [thinking with tools](https://platform.claude.com/docs/en/build-with-claude/thinking#preserving-thinking-blocks).
A cache entry hashes the whole prefix ending at its marker, so an entry
written after the latest assistant holds thinking the next inference strips, and
no later request reads it. Both Anthropic routes therefore also mark the last
block before the latest assistant message: that entry holds no replayed
thinking, and the next inference's prefix runs through it unchanged. An
inference's cache write is then its last two call-and-result segments instead of
everything after the routing prefix. This positional marker is placed after
the directive boundaries and only into the budget they leave, so a request at
Anthropic's limit of four markers drops it first. It is also omitted where
that block already carries a marker, a one-hour marker follows it, or the
block is not a user text, image or document block or a tool result. See
[prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).
For a Claude Code route with proven breakpoint support, the model argument
`routing_cache_ttl: "1h"` opts the fixed routing prefix into the longer cache.
The default and later boundaries keep the provider's five-minute lifetime.
If an existing short marker would precede the routing marker, routing keeps
the short lifetime so the request retains valid ordering. A route trial
compares provider reads and writes before the longer lifetime becomes a default.
DeepSeek's tools-enabled thinking contract requires all prior native
`reasoning_content`, including before a new USER and in replies without calls.
The shipped `openai` Chat route to `api.deepseek.com` retains that field for the same model; thinking
disabled or tools absent removes the exception. See
[DeepSeek thinking tool calls](https://api-docs.deepseek.com/guides/thinking_mode/#tool-calls).
The native continuity carrier and its persistence exist solely for these
validity requirements. Neither exception replays Responses reasoning items.

Provider adapters retain their external finish-reason vocabulary at this
boundary. `perdura.abi.plugin.provider_finish_reason.normalize_finish_reason`
is the single finish-reason mapping: `completed` and `end_turn` become `stop`,
and `max_tokens` and `model_context_window_exceeded` become `length`.
`ModelCompletion` preserves empty replies as evidence;
`perdura.infra.runtime.inference.reliability.SingleCallInferenceService` applies it
before completion persistence and Dashboard projection. Consumers test
canonical values and never add provider-name or provider-reason exceptions.

A first call withheld by the Messages API at the output limit may have empty input; it remains length evidence rather than a malformed reply.

A reply cut at the output limit is read by
`perdura.abi.plugin.native_calls.output_limit_calls`, which every streaming
adapter (Claude Code, Codex, LiteLLM Chat and Responses) shares: a whole first
call stays the call, and a cut one becomes its raw argument text as content,
never an executable call. A Responses stream holds a function call from its
`output_item.added` event and argument deltas
(`perdura.abi.plugin.responses_output.record_streamed_function_call`) until
its done event replaces it, so a call the limit cut before that event, and
that a thin terminal snapshot omits, is still read. The runtime runs nothing
from a length reply; `perdura.infra.runtime.execution.output_limit_code`
decodes the cut `code` string leniently, and the result recorded for that call
states that the reply was cut at the output limit and not executed, followed by the
beginning of that code, bounded by `OUTPUT_LIMIT_EXCERPT_CHARS`.

Every Agent inference request carries an output cap, so a provider that degenerates
into repetition stops at the cap instead of writing until its own maximum.
`perdura.abi.plugin.output_cap.resolve_reply_output_tokens` is the one rule for
the Claude Code and LiteLLM (Chat, Responses and Anthropic Messages)
adapters: the request's own cap, which the output-cap retry lowers, wins over
the model entry's `args.max_tokens`, which wins over the default. The default
is `runtime.execution.max_output_tokens` (32,000 shipped in
`defaults.yml`), reaching adapters as `ProviderInferenceConfig.max_output_tokens`,
and it is lowered to the model's stated maximum when that is smaller. Claude
Code discovery reads each Anthropic `/v1/models` entry's `max_tokens` into its
immutable `ProviderModelOption.max_output_tokens`, frozen when a service is
constructed; LiteLLM reads `get_model_info().max_output_tokens`. An unknown model
gets the default. The cap includes reasoning
tokens where a provider counts them (Responses and Messages do); 32,000 leaves
room for reasoning and a long program, and an operator who runs a model that
reasons longer raises the setting. A reply cut at the cap follows the
output-limit path above.

The Codex subscription adapter sends no output cap. Its gateway rejects request
parameters it does not list (a live request has been answered with HTTP 400
Unsupported parameter), and nothing recorded shows it accepts `max_output_tokens`, so a refusal would fail every
inference. A cap there needs a recorded live acceptance first.

- **Main-loop inference** (`ctx.infer`) resolves the configured provider through
  the registry to the spec `factory`, which builds the provider service. The
  media boundary is applied before the provider call. A configured model's
  canonical `reasoning_effort` is projected through `ModelConfig` and
  `ProviderModelConfig`. Direct subscription adapters map that value to their
  native payloads; LiteLLM binds it into both Chat Completions and Responses
  kwargs before provider-profile normalization. A non-null model value wins
  over opaque provider args and profile defaults. Null delegates effort to the
  provider path and is not replaced in durable settings.
- **Context inference** (`RegistryCodeInference` in
  `perdura.infra.runtime.execution.code_inference`) sends the prompt
  `perdura.kernel.execution.inference_prompt.render_inference_prompt` builds
  from the Context's state snapshot. Each `code` call submits a CodeRun; a
  completion without a call ends the inference with `InferenceEnded`, whose
  text is kept as the Agent's own note and is posted to no Channel.
- **Agent delegation** is owned by `agents.create`, when that entrance is shown,
  and the child AgentHandle; it is not a provider-specific inference route. The Agent catalog has no model
  tool module. A CodeRun's kernel context carries the Agent's selected
  model metadata, read from the Instance settings
  (`perdura.infra.runtime.inference.registry.selected_provider_model_metadata`), and a
  capability resolver bound to the native Context/execution authority
  (`ProviderRegistry.resolve_capability`); the file and web tools read both.
- **Setup provider testing** overlays the complete unsaved model entry on the
  effective Instance inference configuration, then calls the same
  `LLMRegistry` and registered provider adapter used by normal inference. It
  sends the request an inference sends -- the `code` tool, from
  `code_tool_request_kwargs` in
  `perdura.app.code_tool_contract` -- with a tiny
  prompt, so it is refused exactly where an inference would be. It keeps its own
  bounded probe deadline and accepts success only after the shared retry and
  output-processing path returns a completion, with or without a call. A
  failure carries the provider code and the upstream's own masked text, and the
  response states it as a typed `model_failure`: the code and category, the HTTP
  status and the provider's masked answer when the adapter stated one, and the
  address called (the entry's base, or the capability's declared default, with
  the protocol's request path). Every configured credential, the entry's own
  key included, is masked out of the address and the answer before they leave
  the Host; the Dashboard shows them collapsed in Setup and the model editor
  through the same technical-details presentation a failed run uses. The
  capability's debug endpoint metadata is not an alternate inference route.
- **Synchronous provider contracts** (model discovery and account usage) reach
  the Host egress through the blocking client of `perdura.plugins.network_httpx`.
  An egress connection failure, a failing upstream proxy included, surfaces as
  `httpx.ConnectError`, which each lister answers as its typed
  `transport_failed` result; a policy denial stays `NetworkEgressDenied`.
  The asynchronous route through the Host's upstream proxy states its
  failures the same way httpx's own transport does: a refused tunnel is
  `httpx.ConnectError`, and a response stream cut or timed out midway is the
  matching `httpx` transport error, so a streaming adapter classifies it as
  `transport_failed` or `timeout` and the shared retry retries it.
- **A configured key reaches only the configured endpoint**: the model's API
  base, else the one the provider's own variable states, else the provider's
  own API. Codex and Claude Code send
  through a Host client that is closed over that one endpoint and follows no
  redirect. LiteLLM picks the host itself, from the model name, the request
  parameters and the environment, so
  `perdura.plugins.builtin.litellm.endpoint` checks the final scheme, host and
  port of each request and redirect in the `httpx` clients LiteLLM sends
  through. A request for another host is not sent: it ends as
  `invalid_configuration`, naming both hosts. A redirect within the host is
  followed. The check reads the request's own address, so an environment proxy
  is unaffected. The `aiohttp_openai` route does not use `httpx` and is refused.
  A model without a key uses the provider's own key variable at the provider's
  own API or at the base from its variable. At any other base the request is
  sent without a key, and one that would carry another provider's key is
  refused.
- **Server-side web search** is a provider capability. When a provider declares
  `search_executor` on its `ProviderCapability`, the web plugin runs it through
  the `ProviderSearchExecutor` contract in `perdura.abi.plugin.provider_search`,
  handing a `perdura.abi.plugin.provider_search.ProviderSearchRequest` that
  already carries the effective model's `model`, `api_base`, and `api_key`,
  and consuming the returned
  `perdura.abi.plugin.provider_search.ProviderSearchRow` tuples. That HTTP
  request has the same identity as the capability's inference `complete()`
  request: same model, same wire protocol, same `api_base`, same auth, same
  client stack. The body is a search-only payload. Codex and Claude Code keep
  Host `host_configured_client`, matching their `complete()` adapters, and
  resolve the endpoint with the same base URL as inference. LiteLLM search
  calls `litellm.aresponses` / `litellm.acompletion`, matching
  `LiteLLMService.complete`, not a second Host httpx client. Rows are
  collected through the provider-agnostic helpers in
  `perdura.abi.plugin.provider_search`. The web plugin holds no provider
  endpoint, token, or search-model name; the active model provider alone
  decides whether server-side search is available.

  `web.search` is an asynchronous Handle operation with one selected route:
  empty `providers` uses the active model's `search_executor` only, and a
  single configured API-key backend is that backend only. A keyed failure
  does not fall through to the model API. Missing key or a model that does
  not declare search is refused at prepare, before the call has its
  Handle.
  Awaiting the `WebSearchHandle` returns the query and its ranked `WebSearchItem`
  rows on every route, and nothing about the route. A row's `snippet` is
  `None` when the route gave none.

  A provider executor hands the shared collectors plain event mappings whose
  `type` is the wire string; the LiteLLM executor converts litellm's event
  objects, enum-typed discriminators included, where they enter. The search
  driver remembers a provider route as unsupported, and stops sending it
  requests, only after the upstream refused the request with HTTP 400, 404,
  or 422. A response from which no result could be extracted fails that one
  search and leaves the route to be asked again.

  The two OpenAI Responses executors ask for `web_search_call.results` and
  build rows from them in upstream order: title, URL, and the snippet with
  its upstream control prefix removed and its length bounded. When the
  upstream gave no results, the rows are the call's sources and the
  message's citations, one per URL once tracking query parameters are
  removed, titled by the citation and with no snippet. An upstream that
  refuses the request with HTTP 400, 404, or 422 is asked once more without
  that include entry, and only the second answer is classified. Anthropic
  Messages and Chat Completions routes carry a title and a URL; keyed
  backends fill all three.

  A streamed provider search does not read the model's whole response. The
  shared collectors report each completed hosted search call to
  `SearchStreamState`, and the first one that leaves a complete row finishes
  the search: every executor asks `SearchStreamState.finished` after each
  event, stops, and closes its upstream stream without reading the rest. A
  complete row is one nothing later changes, which is a Responses `results`
  entry or an Anthropic Messages `web_search_result`. A completed call that
  leaves none, such as an open-page action or a search without hits, does
  not stop the read. Where rows are not complete until the end, the read
  goes to the end as before: a Responses call that carried only sources is
  titled by the final message's citations, a Chat Completions citation is an
  annotation on the answer text, and a whole response object has no
  remainder. An Anthropic Messages request allows one search (`max_uses` 1).
  The LiteLLM executor reads an Anthropic result block from the chunk
  litellm puts it on, `provider_specific_fields.web_search_results`.

  Every capability declares a `search_executor` speaking its own
  `wire_protocol`, so `search_protocol == wire_protocol` at every declaration
  site. `resolve_effective_provider_search_fallback` withholds an
  executor only when those two differ and a custom `api_base` is configured:
  the capability's own primary route is what vouches for an overridden
  address, and it claims that address serves `wire_protocol` alone. Whether a
  particular deployment behind an `api_base` implements the hosted web-search
  request of the protocol it declares is not probed; a deployment that does
  not fails through the ordinary provider-failure path.

A subscription provider charges nothing per call, so the call records an
estimate when the model has prices and the provider reports the needed token
counts. Connecting a subscription model with both prices at zero looks up its
equivalent API model (the provider's declared `equivalent_api_provider`) in
LiteLLM's offline table, then checks the repository supplement for a missing
entry. Registration keeps any prices already stored. The Dashboard uses the
current prices for unpriced historical usage when it reads overall cost.

## Attachment materialization boundary

Inbound provider bytes are framed by
`perdura.plugins.gateway.common.attachments.frame_inbound_attachment` and remain
volatile until routing resolves the owning Job. The application resource
service then registers immutable bytes and commits their ResourceId before a
communication Message references them. Media references remain typed across
the Message presentation and provider-input boundaries.

## Adding a provider

1. Create one plugin package under `perdura.plugins.builtin`.
2. Register a `PluginProviderSurfaceDocument` with provider metadata and a
   package-local factory reference. Its runtime factory receives
   `PluginRuntimeContext` and returns a `ProviderSpec`; declare one
   `ProviderCapability` per name with the credential, auth, media, search,
   model-listing and debug fields the provider needs.
3. Put transport and credentials inside the package (a `credentials` module for
   tokens and headers, a `search` module if it runs server-side search, a
   `media_inputs` module if it adapts media).
4. Implement `ILLMService.complete` so the adapter assembles any private
   upstream stream into one `ModelCompletion` and maps every terminal transport
   failure to `ProviderError`.
5. Add the builtin package name to
   `perdura.infra.runtime.builtin_plugin_registry.BUILTIN_PROVIDER_PLUGIN_NAMES`.
6. If the provider owns namespaced application configuration, register that
   configuration at `perdura.bootstrap.application_host`.

No kernel, API, SDK, or generic provider-branch change is required. The builtin
composition path reads the admitted provider metadata and resolves the
package-owned factory at first demand; consumers retain the same typed fields.

## Not modeled

There is no operation/modality media taxonomy and no named search-backend enum.
Media capability is `accepts` → `produces` with `MediaPresentationKind`; search
availability is the presence of a `search_executor`. Reintroducing a parallel
taxonomy or a backend enum would re-create the dual authority this design
removes.

## Responsibility boundary

This document owns provider declaration, builtin provider composition, media
capability planning, inference, provider-owned credentials, and provider search.
Gateway delivery and channel topology belong to
[Communication topology](communication-topology.md).

Provider metadata comes from admitted declaration documents. Host startup does
not import a provider implementation; what one declares in `implementations` is
loaded in the background after the Host is ready, as
[startup](startup-and-configuration.md) states. First demand acquires its factory
in a worker through the package digest's shared module loader; concurrent callers
join one completed load, and a failed load may retry at later demand. Bootstrap
fixes LiteLLM and tokenizer import settings once before workers and captures them
in the Host environment snapshot. Provider imports do not mutate the environment.

## Composition and implementation entrypoints

- [`perdura.app.plugin_host.provider_registry`](../../packages/perdura/src/perdura/app/plugin_host/provider_registry.py)
  owns provider uniqueness and capability resolution.
- [`perdura.infra.runtime.builtin_plugin_registry`](../../packages/perdura/src/perdura/infra/runtime/builtin_plugin_registry.py)
  owns builtin provider package admission.
- [`perdura.infra.runtime.inference`](../../packages/perdura/src/perdura/infra/runtime/inference/)
  consumes the registry for Runtime inference.
- [`perdura.bootstrap.application_host`](../../packages/perdura/src/perdura/bootstrap/application_host.py)
  composes provider application configuration and injects the registry.

## Dependencies and downstream consumers

Provider Plugins depend only on ABI contracts and their private transport
libraries. Main-loop inference, setup testing, account usage, model discovery,
media planning, and provider search consume the registry.

## Decisions, specifications, and active plans

[Plugin system](plugin-system.md) owns package admission.
[Secrets and credentials](secrets-and-credentials.md) owns plaintext and opaque
reference boundaries. A future package-only provider-registration change
requires an approved decision and implementation; it is not current behavior.

## Validation entrypoints

- `.github/ci/checks/check_architecture_boundaries.py` (`raw-media-boundary`)
- `packages/perdura/tests/unit/subsystem/execution/test_inference_module_boundary.py`
- `packages/perdura/tests/unit/host/inference/`
- `apps/perdura-cli/tests/integration/test_external_run_contract.py`
- `packages/perdura/tests/unit/kernel/instance/test_provider_settings_replay.py`
- `packages/perdura/tests/integration/runtime/test_primitive_model_public_boundaries.py`

## Operations

Setup resolves one declared provider capability and validates its credential
mode. A connection test uses the normal model configuration, credential
resolution, provider registry, adapter transport, retry policy and output
processing; it does not call the capability's debug endpoint. While the
legacy and native execution paths coexist, setup offers the same model tool
and tool-choice policy as the selected runtime. A successful provider
completion suffices; the probe leaves its answer as data. Missing
credentials or unsupported media return typed failures. Setup testing mints its
own deadline for its probe, while runtime inference receives the deadline of
its own operation from the caller: the inference operation deadline, or that of
the internal media/Glance call. Provider transport values are
projections of the remaining runtime budget, so no provider setting creates a
second total deadline. Runtime inference never selects a fallback provider by
name.
Provider configuration and both transient and saved-model connection tests
share `provider_accepts_api_base`. An omitted endpoint or the exact default
returned by the provider's `resolve_default_base_url` is accepted; any other
endpoint requires that provider's `supports_custom_base_url` capability. The
Dashboard imports the declared default rather than maintaining provider endpoint
knowledge itself.
Connection checks address inference with the registered model ID; the provider's
model name remains inside that model's configuration, including when the two
names differ.
`perdura provider set --model-id <id> --effort <level>` changes the model-scoped
effort; `default` clears the canonical override. This setting is intentionally
absent from the execution contract.

## External prerequisites

Each enabled provider requires its declared network endpoint and authentication
material. Live-provider tests remain explicit opt-in validation.
