# Tool Example

This is the canonical Plugin tool example.

It covers:

- `ctx.declare_tool_surface(...)`
- a typed status tool and reusable session handle with declared kernel operations
- a package-local runtime driver factory that receives the owner's secret service
- runtime `ctx.secrets.configured(...)` through the owner-scoped secret channel

Registration contains contracts and factory references only. Calling
`await example_status()` reads the current runtime owner's status, without
copying secret state into module globals or returning a secret value. The
session is illustrative and holds no external transport lease.

Use this example when the agent should call the surface directly.
Keep public surface declaration thin. Runtime mutation belongs in a typed ACTION
provider that returns one Actor Command; visible messages belong in exact
package-owned MessageDefinitions.
