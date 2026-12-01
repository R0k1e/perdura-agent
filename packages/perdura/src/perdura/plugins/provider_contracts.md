# Provider Contracts

This document defines advanced provider and runtime-driver contracts under stable plugin manifest
spec blocks. Most plugins should use `tool` or `hook` first. Registration produces stored
declaration data during admission. Installed Plugins are trusted Host code;
admission checks shape and declarations, not isolation. The package digest owns
shared modules, while returned factory objects own Context and Run state.

## Management Metadata

Every plugin manifest may declare `admin` metadata. `admin` is the management
contract consumed by the Plugins page.

Use `admin` for:

- static operator summary
- stable operator facts
- documentation links
- external links surfaced from plugin detail

Do not use `admin` for:

- mutable runtime health
- setup progress
- provider credentials
- runtime UI mounts

Those belong to projection, config, or `ui`.

## Provider

Use `provider` when adding a default agent inference provider plugin.

The older auxiliary model-tool backend seam is deleted internal runtime machinery, not
part of the public plugin surface taxonomy.

Do:

- Declare one stable provider name and a package-local factory that returns its
  `ProviderSpec` implementation.
- Own auth resolution, request shaping, transport invocation, private stream
  assembly, usage extraction, and provider-specific diagnostics for that
  provider.
- Implement `ILLMService.complete(messages, *, deadline, **kwargs)` and return
  exactly one `Result[ModelCompletion, ProviderError]` terminal value. The
  required deadline is the enclosing operation's absolute deadline; providers
  must project its remaining time into their private transport and must not
  create a second total inference budget.
- Treat subscription-style providers the same way: `openai-codex` and
  `claude-code` are ordinary `provider` plugins whose private
  transport happens to use local subscription auth instead of an API-key HTTP
  client.
- Declare a package-local provider factory in `register(ctx)`; read setup-managed
  secrets from its `PluginRuntimeContext` when the returned implementation needs them.
- Register through `ctx.declare_provider_surface(...)`.

Do not:

- Expect `ctx.llm`; plugins do not receive direct host LLM access.
- Mutate hidden runtime state from provider calls.
- Hide provider selection behind global state.
- Expose transport deltas, token callbacks, or tuple-shaped completions across
  the Plugin ABI.
- Reclassify subscription providers as a separate plugin surface.
- Fold subscription transports into the `litellm` provider family just because
  they also resolve model completions.

Runtime boundary:

- Provider-owned service:
  - auth resolution
  - provider-private payload adaptation
  - transport execution
  - private streaming and usage parsing
  - complete `ModelCompletion` or typed `ProviderError` construction
- Runtime-owned reliability pipeline:
  - retry / backoff
  - total-deadline enforcement and timeout normalization
  - output-cap recovery
  - output acceptance

## Gateway

Use `gateway` when adding an IM platform transport.

`IMAdapter` owns only transport:

- `connect`
- `disconnect`
- `send`
- `events`

Perdura owns channel routing, session binding, ingress policy, connection
persistence, runtime restore, UI projection, and setup/config projection.

Declare the gateway metadata and a package-local factory through
`ctx.declare_gateway_surface(...)`; the runtime factory receives
`PluginRuntimeContext` and returns its `IMProviderSpec` implementation.

## Tool Driver

Runtime drivers are not public types. They are internal backing for `tool`.
Declare `tool` in the manifest and expose a tool or handle contract through
`ctx.declare_tool_surface(...)`. Runtime driver wiring remains an internal
host concern while the ABI closeout removes the old capability path.

Registering a driver alone does not create an agent-facing API. Expose a `Tool`
or handle contract when the agent should call the runtime driver.

Do:

- Define a stable `resource_type`.
- Implement `open`, `read`, `write`, and `close`.
- Return one closed typed result from each driver operation.
- Register typed effect preparation that freezes the actual target and input,
  declares canonical object and access-level requirements, and retains any
  Host-derived source and ownership evidence. Preparation performs no requested
  effect; prerequisite reads authorize their own objects first.
- Execute only the prepared input after authorization, and recheck current
  authority and source integrity at continuing I/O boundaries. Neither a Handle
  nor an earlier successful call grants access to a different object.
- Pair the driver with a tool or handle contract when the agent needs a clean
  call surface.

Do not:

- Mutate `AgentRecord` or runtime state directly.
- Register directly with the dispatcher.
- Treat a driver as a user-facing tool.
- Use a driver when a local `Tool` is enough.

## UI

The UI surface exposes built static assets plus an explicit host bridge ABI.
Plugins that need runtime UI declare a manifest `ui` view and package-local
port factories through `register(ctx)`. Runtime factories acquire their
capabilities from `PluginRuntimeContext`.

Use manifest `ui` metadata for:

- built asset entry points
- slot placement (`left`, `center`, `right`)
- bridge requirements (`context_port`, `apis`)
- static title and summary data shown by host projections

Do not use manifest `ui` metadata for:

- frontend package installation or build commands
- implicit runtime authority
- direct access to sandbox locals or Python in-memory state
- ad-hoc callback routes outside the plugin port bridge

Host surface split:

- `debug` consumes center dashboards for plugin diagnostics
- `workbench` consumes left/center/right dashboards and owns final layout policy

Runtime authority comes from owner-scoped access grants, not from a
manifest `types` list.
