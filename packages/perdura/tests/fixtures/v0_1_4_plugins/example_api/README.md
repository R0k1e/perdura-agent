# Port Example

This is the canonical host-facing Plugin port example.

It covers:

- `ctx.declare_port_surface(...)`
- `PluginPortSurfaceDocument` and `PluginPortProviderDocument`
- a package-local factory that returns a fresh port handler on runtime demand
- schema reference, auth mode, and ingress declaration

Registration stores `dev.perdura/plugin.py:build_port` as data; it does not
construct a handler. The factory receives `PluginRuntimeContext` separately.
