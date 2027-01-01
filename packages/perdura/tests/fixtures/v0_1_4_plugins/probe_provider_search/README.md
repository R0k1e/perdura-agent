# probe-provider-search (v0.1.4 immutable fixture)

Written for and run on tag `v0.1.4`. Do not modify this package to match newer runtime changes.

It prepares a provider search with `prepare_provider_search` and then tries to send it. `v0.1.4` sent none of them:

| Way | Answer of `v0.1.4` |
| --- | --- |
| `invoke` without `bind` | Provider search requires its native Handle |
| `bind` its own call, `invoke` | Search requires its exact executing native Handle |
| `submit_handle_operation`, `bind`, `invoke` | Search requires its exact executing native Handle |
| `submit_search_handle` | Search admission requires an actual search source |
