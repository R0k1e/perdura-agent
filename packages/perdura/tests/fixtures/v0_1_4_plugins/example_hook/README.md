# Hook Example

This is the canonical Plugin hook surface example.

It covers:

- a `tool.pre_use` binding that names the tool it gates
- a policy refusal returned as a `HookRefusal`
- code-defined hook bindings that return only the public hook verdict
- `PluginHookDocument` carrying a package-local factory reference instead of
  an initialized hook

Registration records the hook name, phase, and tool selection as data. The
factory receives `PluginRuntimeContext` and creates the runtime hook on demand.

Semantic rule:

- the host triggers the hook at a fixed phase, for the tools the binding named
- the hook returns a `HookResult`
- a `HookResult` whose `refusal` is `None` allows the call; a `HookRefusal`
  refuses it and becomes that tool call's recorded failure

Security rule:

- hook contributions may refuse a tool call, but they may not mint or request runtime
  access
- access requests must originate from a real runtime denial instead of a hook
  declaration
