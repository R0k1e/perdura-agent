# Memory Example

This is the canonical Plugin memory runtime example.

It covers:

- `ctx.declare_memory_surface(...)`
- external-memory runtime shape only
- `PluginMemorySurfaceDocument` carrying static name and injection metadata
- a package-local factory returning a fresh memory runtime on demand

Registration constructs no memory runtime. The Host selects the declared
provider and binds its returned object to the exact Context memory root.
