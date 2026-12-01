# Config Example

This is the canonical Plugin configuration contract example.

It covers:

- manifest `extensions."dev.perdura".config.optional` (non-secret configuration fields)
- a typed `config_state` tool that crosses the declared kernel operation
- a package-local runtime driver factory receiving `PluginRuntimeContext`
- runtime `ctx.secrets.configured(...)` and `ctx.secrets.read(...)` through the
  owner-scoped secret channel; secrets are never declared as config fields

Registration records the tool and driver contracts without reading secrets.
Each driver retains its own runtime secret service; no configuration is copied
into shared class attributes. Calling `await config_state()` returns status
flags and never returns secret values.
