# Gateway Example

This is the canonical Plugin gateway example.

Use it when adding a new IM transport plugin. The plugin owns transport only;
the host still owns routing, binding, ingress policy, and restore.

It covers:

- `ctx.declare_gateway_surface(...)`
- `PluginGatewaySurfaceDocument` with static gateway metadata
- a package-local runtime factory that binds startup and restored adapter builders
- ingress declaration and transport capabilities
- setup-facing secret fields and operator guidance

Registration stores the factory reference without constructing a gateway or
adapter. Runtime adapter state belongs to the objects the builders return.
