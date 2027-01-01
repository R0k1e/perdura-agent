# Secrets and credentials

## Responsibility boundary

This boundary owns secret references, owner scoping, plaintext persistence,
resolution, and provider credential adapters. It does not make authentication
policy decisions for external providers or store credentials in MessageLogs,
configuration documents, diagnostics, or architecture prose.

## Public contracts and authoritative state

The Instance operator API token is owned by
`perdura.infra.persistence.security.api_token.InstanceApiToken`. It is separate
from Context/provider secret bindings and lives at `<instance>/_instance/api-token`
as an owner-only regular file with mode `0600`. Creation and rotation serialize
across processes and publish cryptographically random values atomically;
the Host loads the value at startup and verifies requests with one constant-time
comparison against its resident value. Request verification performs no file
reads, cryptographic derivation, worker-thread dispatch or IPC. It is
not an Actor declaration, configuration field, or Agent-readable secret
reference. Public and non-browser Dashboard callers send it as a Bearer header.
Browser Dashboard sign-in exchanges a short-lived single-use code for a
persistent HttpOnly, SameSite=Strict cookie scoped to `/ui-api/v1`. A Funnel
phone scan uses a one-time pairing code and a desktop Allow confirmation; the
resulting cookie is bound to that device and can be revoked without rotating
the Instance token. The authority derives cookie credentials from the token;
normal verification still makes one resident comparison. Cookies are
Dashboard-only, survive Host restart with the same token, and are invalidated
by token rotation.
The Instance token is never disclosed to browser JavaScript or stored in its
storage. Browser cookie retention also depends on browser policy and user action.
Rotation uses `POST /api/v1/auth/token:rotate` on the running Host with the
current Bearer credential. The CLI uses that same operation. The authority
publishes the file before admitting the replacement in memory; the operation
returns no token. Rotation invalidates the previous token, browser sessions and
outstanding sign-in codes without a restart.
Direct file edits are not admitted by a running Host.

Secret plaintext lives only in the configured backend under
[`perdura.infra.persistence.security.secrets`](../../packages/perdura/src/perdura/infra/persistence/security/secrets/).
Domain and configuration state carry opaque secret references. Owner-scoped
bindings are canonical Instance administration or Context declarations. Contexts
carry a typed local bind/disable/inherit decision. A disabled local decision is not a
null revision and suppresses parent fallback. Environment names and provider
credential files remain boundary inputs rather than durable domain truth, and no
field Perdura owns falls back to a same-named environment variable. A Plugin that
honours another tool's published login contract reads that name inside its own
package, where the provider it serves is declared.

`SecretArg` marks explicitly secret-typed consumer input: a plaintext `str` is an
explicit value for the current call and `OpaqueSecretRef` resolves through the
owner-scoped resolver. Argument recording registers plaintext only in declared
`SecretArg` positions and `secret_args`; ordinary key names do not mark a value
as secret. Registered tool and Handle metadata derives those positions from the
callable signature, and the shared argument walker also masks resolved opaque
references. Shell env/input accepts `str | OpaqueSecretRef`: literals are
ordinary Agent-held data, and references resolve only on the Host with output
masking. Tool selectors and the sensitive-selector refusal remain enforced.
Plugin configuration uses `secret_args`; stored names
must be wrapped as `OpaqueSecretRef`. `OpaqueSecretRef` is also the only shape a
stored-secret reference takes inside a configuration value: an MCP server's
`env` entry and an IM profile's credential field carry the same model under
the same `perdura.abi.plugin.security.ConfigValueKind` discriminator, so one
extraction pass over an owner-scoped payload finds every reference a consumer
needs resolved. The placeholder string is detection-only; it names a leaked
reference in a sink and is never committed as a configuration value.

A Context-owned webhook endpoint stores only a secret name. A generated credential
uses URL-safe random material sized by the generator in
`infra/persistence/security/secrets/operation_backend.py`, written through the
existing secret operation at
Context scope; a supplied credential must already be an `OpaqueSecretRef` with
an effective Context binding. Ingress resolves the owner's current Context
configuration through `resolve_context_secrets`, including the exact selected
binding revision. An absent Context binding never falls through to Instance
credentials. The Agent sees the
reference and never the value; a delivery payload is masked for the exact
credential before it is committed.

MCP OAuth access and refresh tokens use the same owner-scoped secret backend.
The access token is a secret of the Personal Context, so an Agent resolves it by
the ordinary lineage rule: every workspace inherits it with the Instance's MCP
configuration, and one that disables its name does not have it. The refresh
token and the newest access token stay Instance secrets, which only the Host
uses. A renewal therefore changes no Context and ends no session: the secret an
Agent inherits says that it may use the sign-in, and the transport asks the Host
for the newest token of that sign-in before it sends one.

The Host renews a sign-in on its own: shortly before the lifetime that the
authorization server stated ends, and when the MCP server answers 401. One
refresh runs at a time for each server; callers that hold the same old token
share its result. A request that got a 401 did nothing, so the transport sends
it once more with the new token, after proving the Context's permission again.
Only a Context that still inherits the secret receives the newest token. A refused
refresh token ends the grant, and the error names the sign-in in Dashboard
Plugins; an authorization server that does not answer leaves the grant as it is.

The grant record and MCP configuration retain only generated
`OpaqueSecretRef` names; token plaintext is never a Plugin config value,
MessageLog field, Dashboard response, prompt input, URL, or query parameter.
The package owns the remote server audience and transport, while the operator
action owns whether the credential binding is present.

The package OAuth binding seam accepts only the qualified server identity and
an `OpaqueSecretRef` for the `Authorization` header. The concrete package
adapter reads the exact immutable package declaration and writes that one
reference through the existing `tool-mcp` configuration authority. It cannot receive or
rewrite the package command, URL, transport, cwd, timeout, or other launch
fields. After restart, the grant document and the owner-scoped secret backend
remain the authorities for the reference and value; no token is reconstructed
from a replayed MessageLog or projected into an Agent operation.

At the MCP transport boundary, the driver requires the resolved Bearer header
for a package's streamable HTTP/SSE server and for an ownerless one whose
configuration states an `Authorization` header, and maps HTTP 401 from any HTTP
server to `needs_authorization`. An ownerless server that states no header has
no credential to lose, so its own answer decides. Stdio does not enter this
OAuth gate. The header is produced only by the builtin
`tool-mcp` credential resolver from the opaque reference: package OAuth values
are stored as token plaintext in the secret backend and are materialized once
as `Bearer <token>` at the HTTP header boundary. A configured server's
`Authorization` reference resolves the same way when the stored value names no
scheme. Discovery candidates contain
neither vendor credentials nor vendor config secrets. OAuth does not resolve
or store a second copy of the secret.

Agent `request_secret` always returns opaque references; it never returns
plaintext to the Agent. The Agent-visible spelling of a reference is
`"${perdura.secret:name}"`. `workspace.secrets.store` is the Agent write for
standalone Context credentials. The Email setup writer stores supplied usernames
and passwords in the owner-scoped secret store. A Microsoft setup writes a
sign-in record with the provider account, tenant ID, mailbox kind and time,
and a separate refresh secret. Authentication evidence binds to the exact
sign-in revision. An access token lives in memory. Refresh rotation preserves
the sign-in revision, so retained delivery continues. A new sign-in replaces
the selected credential lifetime. Clearing the sign-in record or revoking the
grant blocks retained delivery. Email connection selects a saved profile through
`comms.email.connect(name=...)`.

The fresh Context format does not import retired Job/Task secret configuration.
Old deployment roots are refused before mutation; operator-selected fresh
initialization uses the current owner-scoped secret writer.

Local secret writes create each missing secret directory with mode 0700 and
create an unpredictable temporary file exclusively with mode 0600 before
writing plaintext. Closing the writer flushes that descriptor, then it publishes
by atomic replacement. LocalSecretBackend holds one sibling file lock over its
entire load, mutation and save, including independent backend objects and Host
processes; readers see either complete published version.

## Composition and implementation entrypoints

- [`perdura.app.secret_operations`](../../packages/perdura/src/perdura/app/secret_operations.py)
  owns typed secret operations and binding keys.
- [`perdura.app.config.owner_scoped_secrets`](../../packages/perdura/src/perdura/app/config/owner_scoped_secrets.py)
  owns scoped configuration projection.
- [`perdura.app.plugin_host.secret_resolver`](../../packages/perdura/src/perdura/app/plugin_host/secret_resolver.py)
  resolves Plugin-facing references.
- Provider-owned credential adapters live inside their Plugin packages.
- [`perdura.bootstrap.application_host`](../../packages/perdura/src/perdura/bootstrap/application_host.py)
  selects and injects the configured backend.
- [`perdura.infra.persistence.security.secrets.operation_backend`](../../packages/perdura/src/perdura/infra/persistence/security/secrets/operation_backend.py)
  stores each value under an immutable revision and holds no record of which
  revision is in force; committed Instance and Context state is the only one.
  The revision is an HMAC of the command, binding and value, keyed by a random
  secret of the same store, so repeating a command repeats its revision and
  another value under that command is refused by its commit receipt.
- [`perdura.infra.runtime.unreferenced_secrets`](../../packages/perdura/src/perdura/infra/runtime/unreferenced_secrets.py)
  deletes the values no committed state names: each one a write leaves while the
  Host runs, and at every Host start what an earlier process left.
- [`perdura.infra.persistence.security.mcp_oauth_state`](../../packages/perdura/src/perdura/infra/persistence/security/mcp_oauth_state.py)
  owns the owner-local MCP OAuth attempt and grant document behind the
  `McpOAuthStatePort` application port; it stores only `OpaqueSecretRef` names.

## Dependencies and downstream consumers

Providers, gateways, shell capabilities, model inference, Web, and Plugin
operations receive only the secret material their typed capability requires;
each accepts both plaintext and opaque arguments where the operation is secret-
capable. Diagnostics compose exact Instance API token, local-backend, keyring
and environment replacements before heuristic redaction, including unlabelled
occurrences in retained logs. When the token or a stored secret is there and
cannot be read, no archive is written and the person is told why; a failure
text of the Dashboard is withheld with that reason. If both backend files are
missing, the shared check looks for past bindings in the Instance and each
retained Context, including bindings set with a Plugin configuration. A binding
still counts after its removal. Disabling an unbound name does not establish
that a value was stored. A page does not wait
for a person: `InstanceTextMask` reads what must be masked beside the pages, once
for all rows of a page. The pages give that read one second; then they withhold
the text until the stored secrets can be read, and no later page waits for the
same read. The first page asked after it ended shows the text.
Diagnostic exports do not include the API token
file. The token never belongs in URLs, logs, traces, exports, or Git. Secret
resolution does not become a general configuration fallback.

An execution resolves admitted secret names only through their frozen owner and exact
revision. `ConfiguredContextSecretResolvers` reads that execution's canonical
admitted configuration even when its Plugin driver view is shared with a
later permission or metadata revision; a reused view cannot reuse an older
execution's secret authority. A name absent at admission may additionally resolve through
`SameRunSecretWrites`: the canonical latest successful own-execution
`agents.store_secret` Operation must name the current Context and return the
matching opaque reference. The current own-Context declaration must still bind
the lifetime that the shared stable command derivation gives that write. Missing,
disabled, removed or replaced bindings refuse resolution. The proof reads the
existing resident canonical state; it holds no grant map
and survives recovery only when that state survives. It neither changes
consumer permissions nor refreshes admitted MCP or IM configuration.

A secret reference may appear in any argument of a call the Host carries out.
`SecretResolver.resolve_allowed` is the Host fill: it names one allowed sink,
accepts an `OpaqueSecretRef` instance, a serialized `{kind, name}` object, a
`"${perdura.secret:name}"` placeholder in a string, and nested dict/list/tuple,
and returns plaintext only to that fill. It walks through
`perdura.abi.plugin.security.substitute_secret_references`. `secret_mask`
beside it builds the mask a caller applies to everything the call hands back:
each value, its percent-encodings and any form the caller derived from it are
replaced by the mark of `perdura.abi.plugin.upstream_error`. A plugin obtains
the Context-bound resolver from `PluginRuntimeContext.context_secret_resolver_factory`.

Masking is an honest-consumer safeguard over known substrings. It covers the
registered plaintext and the encodings or derived forms explicitly supplied to
the mask; arbitrary transformations, splitting, hashing, encryption and new
encodings are outside that replacement set. Code that receives plaintext can
transform or send it, and a malicious Plugin or Task can bypass a cooperating
consumer's masking. The existing sink restrictions limit where the Host fills
a reference; masking does not provide noninterference or prevent exfiltration
by adversarial code. The recorded-value guarantee assumes those consumers use
the resolver and apply its mask at their declared return boundaries.


The allowed sinks are closed. Adding one is a new security decision. The
current table is `web.request.headers`, `web.download.headers`,
`shell.spawn.env`, `shell.spawn.input`, `mcp.connect.env`,
`mcp.connect.headers`, `mcp.call.arguments`, `im.credential`, `im.send.text`,
and `browser.fill.value`. A sink that is not on the table still rejects a
reference. Persisted fills resolve the exact secret revisions selected by the
owning Context's effective configuration. The only binding owners are Instance
and Context. An execution-local resolver can also observe a newly committed
secret write from that same execution after checking its successful Operation
and current Context declaration; it does not confer
another owner's secret authority.

`web.request` also substitutes in `params`, `json`, `data`, `cookies`,
`files`, `auth` and the userinfo, path, query and fragment of the URL, and
`web.download` in its URL.
A reference never writes the method or the scheme, host or port of a URL,
because the destination is what the Network permission judges and what the
record shows. For cooperating consumers using the declared resolver and return mask, the
Agent-visible Operation record, Message, tool result, mailbox row and list row
carry the reference or a mask rather than registered plaintext.

## Decisions, specifications, and active plans

[Provider capability and inference](provider-capability-and-inference.md) owns
provider credential declarations. Active secret plans may change behavior only
after their specifications are approved and delivered.

## Validation entrypoints

- `packages/perdura/tests/unit/app/`
- `packages/perdura/tests/unit/infra/runtime/sandbox/test_shell_secret_injection.py`
- `packages/perdura/tests/unit/infra/runtime/effects/test_context_effects.py`
- `packages/perdura/tests/integration/api/test_http_sdk_settings_secrets_setup.py`

## TLS trust follows the execution configuration

The outbound TLS trust names — `SSL_CERT_FILE`, `SSL_CERT_DIR`,
`REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `RUSTLS_ROOT_CERTS_FILE`,
`NODE_EXTRA_CA_CERTS`, and `GIT_SSL_CAINFO` — are composable environment
inputs, not Host control names. The runtime validates the effective execution-local
paths, keeping file variables files and `SSL_CERT_DIR` a directory, and an
invalid or unreadable input fails before the process starts and before any
connection opens.

Two of them, `SSL_CERT_FILE` and `SSL_CERT_DIR`, are the OpenSSL spellings a
connection opened Host-side can consume, so an execution's own egress authority builds
one verification context per execution out of the execution's composed environment — the
startup Host snapshot, the Context shared-root `.env`, and the workdir `.env` — and presents it for
that execution's connections. Those layers are the execution's environment, so what they
declare reaches the Web and Browser tools and the execution Python process on the
same boundary it reaches a Shell child. A per-invocation environment stays an
override for one command and does not become execution-level trust. The remaining
names are the vocabularies of requests, curl, rustls, node, and git; they
continue to reach the child processes that understand them and mean nothing to a
connection the Host opens. An execution that declares neither OpenSSL name is
validated against the packaged public bundle and never against the Host process
store; that context is built when the execution first opens a TLS connection, so
an execution that opens none loads no bundle. An operator-configured connection keeps the certificate authority its own
configuration names, and neither owner reads the other's.

The Host trust environment is never rewritten, so a private CA one execution needs
changes neither what Perdura's own model client trusts nor what another execution
trusts. No gateway certificate authority exists: an execution's egress authorizes an
endpoint and carries opaque bytes, so TLS stays end-to-end between the execution and
its origin and no interception certificate is created, injected, or combined
with the execution's own trust.

## Operations

Secret recovery is rotation or re-entry through the owning setup/configuration
surface. A missing or unreadable credential produces a typed boundary failure;
the Runtime does not guess another owner or log plaintext for diagnosis. A
crash before the commit leaves the last committed revision in force and at most
an unreferenced value; a crash after the commit leaves the new revision in force
and at most the superseded value. The next Host start deletes either one.
Rotation and Instance removal delete the superseded value right after their
commit, and so does the Host when it disables a value it obtained itself, such as
the sign-in of an email grant that ended: that value is of no more use to anyone.
A Context binding that a person or an Agent disables or removes keeps its value
until the next Host start, because an execution admitted earlier resolves its
exact revision.
A keychain may answer only after a person did, so no secret write waits for the
store under the admission of the Instance.
[`perdura.app.secret_writes`](../../packages/perdura/src/perdura/app/secret_writes.py)
is the one way a command binds new values: it checks under the admission, gives
it back while the values are stored, and runs every check again under the
admission that commits.
Writes, deletions and reads of the store all run in a thread of their own, never
in one the Host shares, so a locked store keeps neither the stop of the Host nor
the end of its process waiting.

A read may wait for a person as well, so no read of the store runs on the event
loop of the Host.
[`perdura.app.secret_reads`](../../packages/perdura/src/perdura/app/secret_reads.py)
is the one way to a value. The store asks it for every read. On the event loop a
read happens only inside an attempt of `read_secrets`: the attempt ends where it
needs a value, gives back its hold, a thread of its own asks the store, and the
attempt runs again from its first check. An attempt therefore asks before its
first effect. A read on the event loop outside an attempt is refused before it
reaches the store. Only the use that needs the value waits; a use that is
cancelled leaves the answer to nobody, and a process ends without waiting for
it. A value stays with the use that read it and ends with that use.

A Plugin reads secrets with a call that answers at once. Before the Host calls a
package that took `secrets` or a Context secret resolver, it reads what that
package may ask for and keeps it for this call and the work this call starts. A
package that took neither waits for nothing. Other code of a package, such as a
task it started by itself, may read with the same call. The released port then
lets a thread ask the store and holds the event loop until it answers, for three
seconds at most; after that the read fails and says to use a worker thread,
which can wait for a person.

What only states whether a secret is there, such as the settings page and the
quick health check, reads committed bindings and asks the store nothing.

A write uses each value until it ends. A write that ends without having seen
committed state name its value, because it was refused, failed or cancelled,
gives the value to the Host, also when the store answers only after the caller
left. The Host then reads committed state and deletes the value if nothing names
it and no other write uses it. A crash leaves this to the next Host start, and
the keyring backend lists a name before it stores the value, so the start finds
every value.

## External prerequisites

The selected keyring or operation-backed secret service and any provider-owned
credential file must be available with operator-managed permissions. No secret
values or private filesystem locations are specified here.
