# HTTP planes

## Responsibility boundary

The HTTP host exposes five disjoint external planes. This boundary owns router
membership, plane policy, request identity, schemas, and composition. It does
not own the domain behavior invoked by a route or the generated client's source
templates.

## Public contracts and authoritative state

[`perdura.api.http.router_catalog`](../../packages/perdura/src/perdura/api/http/router_catalog.py)
is the single router-membership authority:

| Plane | Path family | Contract |
| --- | --- | --- |
| Public | `/api/v1` | stable programming API and Remote SDK source |
| Dashboard | `/ui-api/v1` | generated Dashboard client only |
| Ingress | `/ingress/v1` | authenticated provider webhook ingress |
| Bridge | `/bridge/v1` | capability-token Plugin ports and assets |
| Host | `/dashboard/*`, `/health`, `/host/openapi.json`, `/mcp/oauth/callback` | static assets, process-facing health and the return address of an MCP sign-in |

Request identity is pure ASGI middleware. It propagates or creates
`X-Request-ID`, binds trace/log correlation, adds the header when a response
exists, and returns structured unavailable when Host services are absent.
A non-streaming request owns a cancellation scope and a bounded request-body
relay. Client disconnect cancels that scope without requiring a response;
its WORK slot is released when the handler ends. Cancellation is cooperative:
synchronous projection work can stop only when it next yields. Commands
already admitted by an Actor retain their existing receipt and effect rules.
Streams retain their existing receive and lifetime ownership.

The HTTP Host registers every in-flight HTTP cancellation scope in one
lifetime. Its shutdown authority stops admission and cancels those scopes
before Uvicorn drains connections. A request whose response has not started
receives the typed unavailable envelope; a started stream closes its source
iterator and finishes the HTTP body. The drain is a short 2-second window
under a 3-second cap, never zero, which Uvicorn would report as an exceeded
graceful shutdown on every stop. That drain and the rest of Host teardown
share one 75-second stop clock marked when draining begins. The clock is not
restarted for residency cleanup.

An idle keep-alive connection stays open for `HTTP_KEEP_ALIVE_SECONDS`
(15 seconds), longer than the 5-second bound an httpx client, the SDK and CLI
included, reuses one for. A Host that closed at the client's own bound could
close a connection under a request the client had just sent on it, dropping
that request without a response. The served test Hosts use the same constant.

Each plane bounds requests in its handlers with a WORK budget and open
server-sent event streams with a separate STREAM budget.
Which endpoints stream is declared once, as `STREAMING_ROUTE_ENDPOINTS` in the
router catalog. The plane middleware resolves a request against
`PLANE_ROUTES`, the catalog's per-plane route table that `create_app` includes
and generates each plane's schema from, taking the first route that fully
matches, as the router does. It never reads the ASGI app it wraps, which is
whatever middleware comes next, nor FastAPI's application route table, which
holds each included router as one opaque branch.

Canonical state remains in the owning application and MessageLog boundaries.
HTTP DTOs and OpenAPI documents are projections.

The Dashboard projection stream (`/ui-api/v1/projections/events`) sends
`DashboardProjectionEvent` values. A change carries the `context_id` of the
Context that advanced and the families its committed Messages can change, taken
from the Message names the log records; a name the family table does not list
names every Context family. The global stream sends
one change per advanced Context in a coalescing window. A change without a
`context_id` belongs to no single Context: a Host administration change names only
the `backend` family, and any other concerns every Context-owned read. The
document's generated Dashboard client is the only reader.

Personal delegation progress is read for the operator's loaded request
identities. It joins the canonical Workspace handoff to its WorkItem and is
refreshed by the existing projection stream when Conversation or Progress
changes. Its cancellation route checks the request, Workspace and WorkItem
together under admission and submits the existing WorkItem cancel command.

Framework request-validation failures use `RemoteProblemEnvelope` with
`code=validation`, HTTP 400 and the middleware request ID. The existing
`boundary_problem_response` serializer owns the response; missing mutation
identity keeps precedence over body validation. `RequestValidationDetail`
contains typed location/category issues. Locations preserve route-declared field
names and numeric positions; dynamic keys become `*`. Categories come from the
framework's declared error vocabulary. Raw framework messages, inputs and
contexts are never serialized. Canonical client-problem response metadata owns
OpenAPI and generated client error schemas.

The Public plane works in three steps through shared application use cases:
create a Context with its `instructions`; delegate work to it (`task`,
`returns`, `inputs`), which returns the receiver's WorkItem id; and read that
WorkItem's result, optionally waiting for its terminal state. Context state and
message send/reply remain. A Public result is JSON; `returns` declares its
shape and completion validates against it. The Remote SDK projects only Public
contracts and has no execution capability. Context pause/resume/cancel, and the Dashboard-only retry, use the observed operator-control
revision; a stale operator mutation cannot override a later operator control.
Automatic execution does not consume that revision.

Only Dashboard read operations expose Inference and CodeRun ids for frozen
authority, usage, diagnostics, files, applications and code provenance. No plane
creates/controls by execution id. A CodeRun's title is the one its submitting
model wrote, with no rename route/editor. Context title rename uses one application authority through each
plane's own DTO. Channel communication and Dashboard invalidation streams keep
their own framing; live hints never replace canonical Context/result reads.

Where that stream resumes from is stated twice, and the two are ordered rather
than merged. An explicit `after_cursor` query parameter wins. With none, the
route resumes from the request's `Last-Event-ID`, the position a reconnecting
client retained from the `id:` this route wrote on its last delivered event.
Without that reading, a reconnect restarts at the current log position and
everything committed during the outage is never delivered. Both are
caller-controlled, so both are decoded at the HTTP boundary
(`resumed_stream_cursor`) before either crosses into the Application: a cursor
this Host did not issue is one 400, never a silent downgrade to the log head.
Neither appears as an operation parameter beyond `after_cursor` itself, because
the header is standard `text/event-stream` resumption a client sets for itself
rather than a call an SDK caller composes.

Plugin Catalog and Config remain Dashboard-only. The Catalog is written as well
as read there: `POST /ui-api/v1/plugins/package` admits one uploaded ZIP under
the plane's operator identity and reads the package's identity from canonical
or approved Claude Code/Codex foreign members, which is the exact inverse of the
`GET /ui-api/v1/plugins/{name}/{version}/package` export. No plugin upload route
exists on the Public or Bridge plane. Config package identity is
exact at its owning boundary. Global Instance configuration uses
`/ui-api/v1/plugins/{name}/{version}/config`. Context configuration uses
`/ui-api/v1/contexts/{context_id}/plugins/{name}/config`, resolved from that
Context's actual binding; an optional `run_id` selects the admitted frozen
configuration. Binding and configuration mutations target the live Context
with its observed revision. Their read-only projections include closed
ancestry, not merely an explicit execution selection.

Context Applications are read through
`GET /ui-api/v1/contexts/{context_id}/applications`, with optional `run_id`.
The returned application descriptor retains its real Context/binding ownership.
Bridge asset and port calls use the descriptor's capability token; the browser
does not infer an owner from a selected global package. The Context asset route
is `/bridge/v1/contexts/{bridge_token}/{context_id}/plugins/{name}/{file_path}`.
There is no global dashboards query with implicit Job/Task routing.

The Catalog `Import package` action opens a Dashboard selection dialog. Its
search mode calls `GET /ui-api/v1/plugins/import/candidates` for an ephemeral
Host candidate projection, bounded by optional server-side `query`, `source`,
and `kind` filters, and submits only checked opaque IDs to
`POST /ui-api/v1/plugins/import/selected`; an unavailable local CLI bridge is
reported explicitly. This one candidate projection always merges installed CLI
inventories and configured marketplace packages into a single filterable list
-- not a per-source fallback -- so the operator can import a marketplace
package without first installing the vendor plugin; each candidate's `kind`
(`installed` or `marketplace_package`) and `status` are
rendered as explicit badges rather than as separate tabs, because both modes
are the same search-and-select flow over one candidate list and differ only in
`kind`. A candidate that cannot be selected carries a typed
`reason`, and the row states it. Opening a row shows the candidate's source
facts; `GET /ui-api/v1/plugins/import/contents?candidate_id=` reads that
candidate's package in scratch exactly as an import would and returns which
Skills, commands and MCP servers an import keeps and which foreign components
it drops, or the refusal the import would state, admitting nothing and running
no code of the package. Its ZIP mode reuses the multipart package route and is
the fallback for remote Web deployments, since uploading a file is a
mechanically different flow from searching and selecting a candidate. After
either mutation succeeds, the selection dialog closes and a separate result
dialog lists each imported or failed item before the operator dismisses it.
Neither route accepts a browser path, vendor config, or credential value as
authority.

Remote MCP authorization is split across two fixed plane responsibilities:
`POST /ui-api/v1/mcp/oauth/{connect_id}/begin` is an operator-only Dashboard
mutation and returns a short-lived browser authorization URL;
`POST /ui-api/v1/mcp/oauth/{connect_id}/refresh` and
`POST /ui-api/v1/mcp/oauth/{connect_id}/step-up` are the corresponding
operator mutations for an existing grant; the callback is
`GET /mcp/oauth/callback` on the fixed Host plane, at the loopback address the
Host is bound to. `connect_id` is the name of a configured server or the
`<plugin>/<server>` name of a package server. No Public, Bridge, Agent, or
remote mutation route starts authorization. Callback state is single-use and
issuer-bound before the application exchanges a code.

Context creation uses each plane's own closed DTO and idempotent shared
provisioning authority. It records the Context's instructions and carries no
work, transfers authorized input/resources, and recovers its provisioning
once. A reused idempotency key with different normalized inputs conflicts.
Public creation accepts `spec.layer` as `workspace` (the default) or `child`.
A child gets its own empty workspace beneath Personal and inherits its model.
A supplied Context title is manual metadata. Dashboard and Public creation may name an existing
Host folder as the new workspace's directory, admitted by the same folder rule;
the folder is part of the normalized input. An existing Context receives
messages and delegations, and its creator may revise its instructions through
the metadata write; the revision reaches the Agent as an Inbox input. Work and
its settlement exist only as WorkItems.

GET `/api/v1/contexts/{context_id}/completion` reports the stop and the work
since `message_id`. A read without that parameter starts at the latest operator
request, or at creation for a new Context. Each delegation starts the receiver's
report at its request. The report gives the Context's own usage and settled
CodeRun count and the recursive totals, counting each Context once. If a
receiver is gone or unavailable, `missing_delegates` names it and the totals
cover only readable work. Reading a resting receiver leaves it at rest.
Retries are additional calls within a model request. Elapsed time spans the recorded
work of the requesting Context. Active time adds the receipt time of each
member. Changed files are the recorded Python writes. The summary is the
Agent's latest text or caption on its operator Channel for that work.
`perdura run` includes this evidence alongside the answer from the run's
conversation.

User workspace lifecycle uses explicit `:archive`, `:restore` and `:delete`
mutations on `/ui-api/v1/workspaces/{workspace_id}` and
`/api/v1/workspaces/{workspace_id}`, archive and restore with an observed
workspace revision; the Remote SDK projects them. List and lifecycle reads live
under `/workspaces`; lifecycle may wait with `wait_for_archived`. Nested agents
are not user-operable on those surfaces. `GET /api/v1/contexts` is the one
read that lists every Context, each with its parent and Agent layer
(`personal`, `workspace` or `child`). A read or command addressed to a
deleted Context answers `context_deleted` with HTTP 410. The application owns
descendant admission, draining and lifecycle conditions; HTTP does not rename
stores. Work pins are browser preferences, not a durable Instance ordering
mutation.

Native namespace inspection reads the Context's namespace snapshot as of one
exact CodeRun settlement: the variable observation with each name's type,
short value and writing CodeRun. The GUI uses that exact Context/CodeRun
reference; it does not merge namespaces across Contexts or reconstruct them
from transcript text.

Diagnostics expose separate Context and exact execution reads at
`GET /ui-api/v1/contexts/{context_id}/observability` and
the exact Inference or CodeRun observability read.
System, usage, attention and trace reads live under `/ui-api/v1/diagnostics`;
applicable queries accept explicit Context/execution filters. They project existing
canonical execution and diagnostic evidence through application services.
Neither a Plugin bridge port nor browser history reconstruction supplies a
second observability authority.

Pairing admission and its desktop decisions invalidate the backend query
family on the existing global Dashboard projection stream. The app shell
keeps the local `/ui-api/v1/backend/pairing` read active and renders one
pending-device Allow/Deny dialog independently of navigation. This read
projects the resident pairing authority without probing remote transport.
Allow/Deny return 204 after the same authority settles the admission, without
waiting for external status. A coalesced log hint retains
the backend invalidation revision, so unrelated Context activity cannot hide
a phone's request. Reconnect performs the ordinary full refresh. Phone
polling carries the admission's remaining code lifetime and ends at expiry.
The backend access projection resolves a remote cookie's own paired device
through the credential authority. Authenticated paired clients read the same authorized-device registry on web
and native surfaces: device ID, label, pairing time and last authenticated
activity. The current paired identity is identified separately. Authorization
and recent authentication do not establish online presence. Registry visibility
is independent of remote access phase or QR readiness. Raw User-Agent remains
local pending-admission evidence. The explicit `can_manage_devices` projection
uses the existing loopback operator decision; pairing codes, authorization URLs
and device mutations remain local management projections. Pairing
labels derive from the requesting User-Agent, independently of the short
verification code. Pending approvals show that label, request and latest poll
times, source address and User-Agent. Local device management shows the label,
pairing time and last authenticated activity, and permits an owner rename.
The credential authority updates activity in memory without request-time file
I/O, and persists its registry on management writes and graceful Host shutdown.
On startup, older code-labelled registry rows acquire their User-Agent label;
owner names in the current registry format are preserved.
An unchanged enabled Funnel mapping reuses its successful origin probe; a
changed mapping must pass readiness again before a QR is published. Opening
entries continue readiness checks until success or the existing deadline.

The live HTTP transport authority reader exposes the bound loopback URL, the
active `TailscaleFunnelController` observation, and the instance
`public_base_url`. The plane middleware compares the request `Host` with those
authorities before application logic:

- the loopback authority admits local routing without establishing identity;
- a non-empty `public_base_url` is admitted only on the Ingress plane and
  establishes no principal; a Tailscale identity header is neither required
  nor trusted on that path. Publish that address through a proxy that
  forwards only `/ingress/v1`;
- the exact active Funnel HTTPS host:8443 authority admits Dashboard and Host UI routing
  without trusting identity headers; Public `/api/v1` on that origin is
  refused;
- every unknown authority fails closed. An empty `public_base_url` admits
  nothing new.

Every Public request, including reads, streams, downloads and schema reads,
requires `Authorization: Bearer <token>`. Dashboard requests use Bearer or their
Dashboard session cookie. Missing or wrong
credentials return the typed unauthenticated response before application
admission. Each request performs a constant-time comparison against the
credential loaded by the Host at startup, without file I/O or thread/IPC hops.
`POST /api/v1/auth/token:rotate` authenticates with that credential, atomically
publishes its replacement and updates the same resident authority. It returns
204 without credential material and requires the standard `Idempotency-Key`
mutation identity header. The CLI and SDK use this operation; rotation requires
a running Host and invalidates previous credentials without restarting it. A valid token
establishes `local:operator` on either admitted routing authority. A bare
Tailscale header establishes no principal. Host health and static assets may
serve anonymously; neither the shell nor a bootstrap response discloses a
token. Bridge routes retain their exact Plugin capability-token authority,
and Ingress retains provider authentication.

`POST /ui-api/v1/auth/sign-in-codes` requires Bearer and returns one random
60-second single-use code. The CLI prints/opens it as the fragment of
`/dashboard/ui#code=...`. `POST /ui-api/v1/auth/session` authenticates
with that code and sets an HttpOnly, SameSite=Strict, host-only cookie scoped
to `/ui-api/v1`, with a persistent Max-Age (and Secure on HTTPS). Host and
Origin admission precedes both operations. `GET /ui-api/v1/auth/session` is an
authenticated, no-store 204 probe. The browser removes the code from history
before exchanging it. A browser without a valid session displays an instruction
to run `perdura dashboard`, with no token input.

Both authentication POSTs require the standard `Idempotency-Key` mutation
identity header, validated before issuing or consuming a code. A consumed code
remains single-use even when its exchange is repeated with the same key.
Dashboard OpenAPI publishes Bearer or cookie authentication by default, with
Bearer-only issuance and a session exchange requiring the code body without a
pre-existing credential. Public OpenAPI remains Bearer-only.

InstanceApiToken derives the purpose-specific cookie credential only at token
load or rotation; request authentication selects one resident credential and
performs one constant-time comparison. Explicit Authorization takes precedence,
with no cookie fallback after refusal. Public and code issuance never accept
cookies. Codes are ephemeral and bounded to 128 outstanding entries; issuance
evicts the oldest when full and exchange removes an entry before checking its
deadline. Rotation clears codes and changes the cookie credential. Sessions
survive browser and Host restart with the same token, subject to the browser's
cookie retention. There is no session database or request-time cryptography.
SameSite=Strict and the existing Host/Origin admission govern CSRF; no form token
is added.

The packaged desktop shell acquires its local token through trusted native IPC
and retains it in memory per selected origin. Native REST, downloads and
fetch-based SSE retain Bearer; browser transports send same-origin cookies.
The Instance token never enters URLs or browser persistent storage. Origin
changes do not transfer credentials. Authentication does not grant a dangerous sandbox capability: a mode
that releases isolation requires an explicit operator capability supplied by
a trusted adapter.

Ordinary browsers remain same-origin on Dashboard and Bridge. Packaged native
clients additionally admit only `http://tauri.localhost` and
`tauri://localhost`; arbitrary HTTPS, custom-scheme, or wildcard localhost
origins remain forbidden. CORS admission does not establish identity: the
request must still match an admitted authority and supply that plane's
credential. Public and Dashboard never admit wildcard origins.

Execution network access resolves a canonical endpoint object containing its
network namespace, normalized host and concrete port; it names no scheme, so
one grant covers every protocol to that endpoint. Its required level follows the prepared effect; arbitrary network actions
require read-write. The gateway does not intercept TLS to inspect payloads.
Whether an execution's loopback is this Host's is a platform fact the resolved process
boundary reports. Where the boundary proves `ISOLATED_TASK_NETWORK`, a strict
Shell session runs in its own network namespace; the gateway redirect carries a
loopback TCP connection to the gateway, which serves it from a socket listening
in that namespace when there is one and otherwise forwards it to this Host's
loopback after the Host authority admits it. The forward needs no Network
permission and follows the network setting. Where the boundary does not prove
it — macOS, where Seatbelt can neither translate an address nor create a second
loopback — the execution and this Host share one loopback. On both platforms an
execution command reaches every loopback service on this machine, these planes
included; on Linux only UDP to loopback stays in the execution's own namespace.
The Instance token remains required even on loopback;
an execution with unrestricted owner filesystem authority can read owner
credentials, so authentication does not replace process isolation. Execution
permissions come from its admitted Context configuration;
the HTTP transport principal is not an Agent egress grant. Sandbox control-plane Unix
IPC remains a distinct mechanism from external endpoint permission admission.

`GET /ui-api/v1/personal-context` resolves the personal Agent's ordinary
Context and responsible binding. Conversation uses the separate scoped
Channel routes. Global Home reads `/ui-api/v1/attention` for
reviewable attention, `/ui-api/v1/workspaces` for work discovery and
`GET /ui-api/v1/deliveries` for the messages Agents sent the person (`since`,
`until`, `limit` and an opaque `cursor`; unread first whatever the period, then the
period's read ones, newest first; `unread_count`, `period_count` and `incomplete`
state the totals). The read is a projection of the canonical Messages and the
Channel read cursor, derived once per communication value and held in the
per-Context directory rows, so a page never reads a Context's history. These are
application projections, not Home-role execution authorities or automatic
routing through a privileged Context. Exact Context and execution references remain
explicit in every scoped read and write.

Activity has one application read authority for work, WorkItem, event and global
timeline scopes. GET `/ui-api/v1/contexts/{context_id}/activity` accepts `filter`,
`limit`, an opaque scoped `cursor`, and mutually exclusive `work_item_id` or
`event_id`. Read-only POST `/ui-api/v1/activity/query` accepts a typed body with
`filter`, `limit` and a structured global `cursor`, using operator read authority
without an Idempotency-Key or any durable write. Filters are `work` (default),
`executions`, `events`, `results`, `decisions` and `all`. Work dynamics includes
canonical Work changes, interactions, submissions, event facts and unsuccessful
CodeRun settlements; Inferences and ordinary CodeRuns remain in the separate
execution filter.
Each item carries what names its object: a Work change its WorkItem's title
and, while it declares one, its `waiting_for` object (a card, a sent question,
an Operation or a child WorkItem) with that object's current state; an
interaction response its request's title and permissions; a CodeRun
settlement its id, title and state; an event fact its timer or file source.
These are read through the same scoped fact port, never from the loaded page.

GET `/ui-api/v1/contexts/{context_id}/summary` returns one Context's
totals read from its snapshots, with no paging: `created_at`,
`elapsed_seconds` (creation to `observed_at`), the counts of settled
Inferences and CodeRuns, the counts of open and settled WorkItems,
`request_count` and `open_request_count` (interaction requests made to the
person and those still awaiting an answer by the attention rule),
`waiting_on_person_seconds` (the union of the spans from each request to its
answer, or to `observed_at` for an open one), `active_seconds` (the measured
time of each settled Inference and CodeRun, plus the time so far of running
ones, as a union never above `elapsed_seconds`), `input_tokens` (cached
included), `output_tokens`, and the cost as `cost_basis` with `cost`. Tokens and
cost sum every request that reached a provider, Maintenance inferences
included, from the usage buckets. `failed_calls` states apart the provider
calls among them that gave no answer. `measured_cost` is the cost without the
`unmeasured_call_count` calls that reported no usage.
`cost_basis` is `billed` when every cost is a price-table charge and `estimated`
when any cost is a local estimate. The receipt and the usage panel keep recorded
costs and estimate unpriced usage from the current settings for the recorded
model IDs. If any request still has no cost, the receipt reports `unknown` with
`cost` null. These reads leave usage records intact. General wait time is not
reported because no recorded fact separates it from active time.

GET `/ui-api/v1/contexts/{context_id}/workspace-results` resolves any workspace
member to its workspace root and reads the current WorkItem result versions from
that root and every descendant. It returns `workspace_context_id`, `observed_at`, the
`sources` with each Context's own cursor, and newest-first `items` with their
actual owner and submission identities. Detail and resource reads continue to
address the item's owner. Personal has no workspace and this query refuses it.
Unavailable sources fail the read rather than silently reducing membership;
the source cursors describe separate owner observations, not an atomic
cross-store snapshot. There is no write or result-copy operation.

A file result view names its stable series and the exact version it represents.
The detail route accepts the version identity and returns the history. The
`primary_resource_id` names the file when it is Markdown or plain text.
Listing reads resource metadata. Result search matches a result's title or its primary file's content
through the authorized resource read.

A global sequence freezes READY Context membership, the Personal Agent included, in the selected
Instance and each owner's high-water. It orders by recorded time, Context
identity and source sequence descending. The vector is a set of per-owner
snapshots, not an atomic cross-store instant. Scoped work retains its explicit
creation anchor. Candidate reads use the declared MessageLog named-time index;
filtering can yield a short or empty page with a strictly advancing continuation.
Every page reauthorizes its frozen owners. An unavailable owner fails explicitly
instead of disappearing from the result. Global cursor data grows with the
directory and uses the existing Dashboard request-body boundary.

## Composition and implementation entrypoints

- [`perdura.api.http.app`](../../packages/perdura/src/perdura/api/http/app.py) creates the
  FastAPI application and per-plane schemas.
- [`perdura.api.http.plane_policy`](../../packages/perdura/src/perdura/api/http/plane_policy.py)
  enforces plane policy and establishes the transport principal.
- [`perdura.api.http.transport_authority`](../../packages/perdura/src/perdura/api/http/transport_authority.py)
  owns the read-only authority protocol and Host-state key.
- [`perdura.api.http.boundary`](../../packages/perdura/src/perdura/api/http/boundary.py)
  owns shared request-boundary validation.
- Plane routes live under
  [`perdura.api.http`](../../packages/perdura/src/perdura/api/http/).
- [`perdura.bootstrap.http_server`](../../packages/perdura/src/perdura/bootstrap/http_server.py)
  installs the application lifespan and live service dependencies.

## Dependencies and downstream consumers

Routes depend on typed application services, not repositories or actor
containers. Public OpenAPI generates `perdura-sdk`; Dashboard OpenAPI generates the
web client. Ingress authenticates before submitting typed application input.
Bridge requests require exact Plugin capabilities.

## Decisions, specifications, and active plans

[Plugin system](plugin-system.md) owns Bridge Plugin semantics.
[Communication topology](communication-topology.md) owns webhook-to-Message
routing. [Dashboard build and delivery](dashboard-build-and-delivery.md) owns
static asset production and native endpoint selection: a remote native client
reaches a Host only through a Tailscale Funnel HTTPS origin, and the frontend
connection repository is the one authority that selects it.

## Validation entrypoints

- `packages/perdura/tests/unit/api/test_http_boundary.py`
- `packages/perdura/tests/integration/api/test_http_transport_authority.py`
- `packages/perdura/tests/unit/api/test_http_app_import_contract.py`
- `packages/perdura/tests/integration/test_public_http_remote_sdk_contract.py`
- `packages/perdura/tests/integration/api/`
- `tools/perdura_development/scripts/generation/generate_boundary_openapi.py --check`
- `tools/perdura_development/scripts/generation/generate_remote_sdk.py --check`

## Operations

`X-Request-ID` is created or propagated by HTTP middleware. Boundary failures
remain plane-specific typed responses. `/health` reports process-facing health;
deeper diagnostic evidence is owned by the diagnostic bundle.

When a Context owner is quarantined, its directory entry remains durable
and runtime access raises `ContextRuntimeUnavailableError`. The application
normalizes that condition as `UNAVAILABLE`/HTTP 503 with its Context identity;
it is not changed to not-found and does not terminate the HTTP Host or sibling
Context access. An access denial remains a separate forbidden response.

## External prerequisites

Externally reachable Ingress and remote Public access require operator-owned
network and TLS configuration. Those deployment details and credentials remain
outside the repository architecture contract.

Dashboard reply file navigation uses read-only
`POST /ui-api/v1/contexts/{context_id}/files/links` with schemeless destinations
and an optional recorded `run_id`. It resolves each destination against the
Context's Files projection and returns its root-relative location, or an absolute
outside path when that path exists on the Host; an outside destination that names
nothing is left out. This operation has ordinary authenticated Context read authority.
`POST /ui-api/v1/filesystem/open` requires owner authentication, the mutation
identity header and the existing `loopback` transport classification. It accepts
only an absolute path, opens documents or reveals executable/unknown files, and
returns 204; remote requests return forbidden, relative paths return validation
errors, and missing files return not-found. Opening uses an injected system
opener so HTTP tests record effects without launching applications.
