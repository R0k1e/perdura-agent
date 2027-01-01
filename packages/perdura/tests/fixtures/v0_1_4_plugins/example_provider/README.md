# Provider Example

This is the canonical default agent inference Provider example.

It covers:

- `ctx.declare_provider_surface(...)`
- provider name registration for settings/runtime selection
- static `PluginProviderMetadata` and its callback inventory
- a package-local runtime factory returning `ProviderSpec`, including the
  provider-owned `ILLMService` factory and account-usage callback
- provider-owned account-usage metadata

Registration emits a `PluginProviderSurfaceDocument` containing metadata and a
factory reference. It creates no service and calls no provider callback. The
runtime factory reconstructs capabilities from the same static metadata.

`llm.run` needs no provider-specific code: the host runs each call in the
background through the provider's `ILLMService.complete`, so declaring the factory
above is sufficient for a provider to support auxiliary inference.
