# Dashboard build and delivery

## Responsibility boundary

`apps/dashboard-web` is the single Dashboard source and build authority. This
boundary owns generated client freshness, the Vite build, packaged static
assets, and Host delivery. It does not own Dashboard domain state or define a
second HTTP contract.

## Public contracts and authoritative state

Dashboard API schemas come from the `/ui-api/v1` OpenAPI authority. Generated
TypeScript clients in the ignored `src/generated` output directory must be
reproducible; they are never a release or merge input. The single
[`generate:api:ensure` implementation](../../apps/dashboard-web/scripts/ensure-generated-api.mjs)
fingerprints the OpenAPI documents,
Orval configuration, finalizer, package manifests, and pinned Node toolchain,
then generates the clients only when that fingerprint or an output is missing.
Preparation joins an operating-system-owned lock through the existing Dashboard
release-input authority. Freshness is checked after acquiring ownership, and
generation failure or changed inputs leave no completed fingerprint. The npm
entrance owns the generation process lifetime; its cancellation or death stops
the generation process group before ownership is released. Source edits during
an already running frontend consumer require a new preparation.
The deterministic Dashboard OpenAPI document also supplies its SHA-256 contract
identity. Host app creation freezes that identity from its loaded route contracts;
Vite embeds the digest of the same exported document in browser and native builds
and writes `contract-identity` beside the packaged index. Host shell delivery
refuses a missing or different packaged identity with a readable restart page.
The shared API client admits the frozen OpenAPI identity from the existing
bodyless authenticated session response before protected Dashboard use, coalescing
concurrent callers within that client. Credential
changes invalidate admission; cancelled callers release their participation and
the last departure cancels preparation. Each mutation obtains fresh admission.
The request states its expected identity, which the server checks after
authentication and before dispatch. A mismatch uses the existing quiet failure
presentation with restart/reload or native update instructions. A legacy Host
without identity support is refused before protected use; a legacy replacement
between preflight and dispatch cannot supply the new server's atomic guard.
Public, Ingress, Bridge and process liveness keep their independent contracts.

The built package resource under
`packages/perdura/src/perdura/assets/dashboard` is a release input, not domain state.
It is mandatory in the standard `perdura` wheel and source distribution consumed
by the Host and published releases. The source-checkout Task seed is the one
intentional exception: its internal `task-runtime` wheel profile omits this UI
resource because that isolated environment executes Tasks and never serves the
Host Dashboard.

The native projection SSE stream is the Dashboard-wide live subscription per
backend connection. Its global full-refresh events and Context query families
invalidate the existing query cache. Channel communication and execution
remain separate typed streams; the browser does not infer execution changes
from chat text. `openManagedEventSource` owns one multiplexed HTTP response per browser and
backend origin, independently of tab or workspace count. A Web Lock leader
aggregates resource subscriptions over BroadcastChannel and posts them to
`/ui-api/v1/events/stream`. That route reuses the canonical resource producers
and their SSE framing through the resource router authority; the browser never
opens an HTTP response for each resource URL. Each resource retains its cursor.
Membership changes cancel the previous reader before replacing the response;
Last-Event-ID and the subscription cursor vector resume the appropriate owners.
Peer lifetime locks release subscriptions when a document exits. A new leader
collects live peer snapshots and resumes their cursors without a heartbeat.
Exact query/cache and navigation ownership is described in the
[Dashboard state model](dashboard-state-model.md).

Interaction notifications reconcile actual pending requests from that
connection's Attention query. The same canonical Instance Settings fields
independently control popup and sound. A connection-local coordinator
deduplicates by connection, Context, and Message identity; unknown preferences
remain unresolved until the real document arrives. Visibility restoration
refreshes the same Attention query, without another stream or polling loop.
Platform adapter failures surface through the existing notice tray. A typed
local popup capability refusal reports once until a successful popup proves
recovery; ordinary delivery failures remain individually observable. Failed
popups are not replayed, and the independent sound preference still applies.

## Composition and implementation entrypoints

- [`apps/dashboard-web`](../../apps/dashboard-web/) owns React source,
  Orval configuration, the fingerprinted generated-client preparation,
  lint, typecheck, tests, and Vite build.
- [`perdura.api.http.dashboard.assets`](../../packages/perdura/src/perdura/api/http/dashboard/assets.py)
  owns Dashboard asset API behavior.
- [`perdura.api.http.host.root`](../../packages/perdura/src/perdura/api/http/host/root.py)
  serves the packaged application shell.
- `apps/dashboard-desktop` consumes the same hosted web resource; it is not a
  second Dashboard implementation.
- [`context-work-review.md`](context-work-review.md) records the current
  Context/execution work review and its frontend validation authority. Native routes
  compose the single ProductPage contract; this document remains the build and
  packaged-asset authority.

## Dependencies and downstream consumers

The web build consumes the generated Dashboard client and package-managed Node
dependencies. The `perdura` wheel and source distribution include the emitted
resource. Native build scripts use the same Vite source and absolute
`/dashboard/app/assets` URL contract, but emit those files under
`src-tauri/target/native-frontend/dashboard/app/assets` so the Tauri asset
resolver and the HTTP Host each expose the same URL without duplicating a
source tree. The HTTP Host consumes its release input without rebuilding at
runtime. Vite emits Brotli and gzip companions for every emitted asset. The
single asset route negotiates these bytes through Accept-Encoding, declares
Vary, and retains the original media type with the selected byte length.
Content-hashed filenames under `/dashboard/app/assets` are public immutable
for one year; the HTML shell and unversioned resources remain no-store. Linux and macOS Runtime installations serve the same packaged resource
in a browser, and the native shell consumes that resource without owning a
second frontend.

The Host stylesheet and published Plugin theme compose their chip and badge
skins from `src/styles/capsules.css`. The public Host `.chip`/`.badge` names and
Plugin `.pl-chip`/`.pl-badge` names remain distinct contracts, while geometry,
typography, and semantic tone declarations have one source authority.

The Dashboard orders its cascade as reset, tokens, layout, text, and
components. Its React style wrappers apply classes to semantic HTML. The
Dashboard and `/dashboard/theme.css` import the same vendored Web Awesome CSS
layout and text utilities, with variables supplied by `src/styles/tokens.css`.
Dashboard layout wrappers own recurring flex and grid arrangements. Shared
components own card, row and preview geometry, and pages supply their tracks
and responsive composition. Stylelint checks token use and requires parent
layouts to own spacing between components. Markdown retains its reading flow.

The desktop app carries its own Runtime rather than a frozen binary. The one
release build, `apps/dashboard-desktop/scripts/build-desktop-release.mjs`,
builds the Python wheels (and with them the packaged Dashboard resource)
through the Python release tool, installs them with the `uv.lock` pins into a
uv-managed CPython, adds the pinned `uv`, and maps that tree into the bundle
as `Contents/Resources/runtime`. Before bundling it removes the interpreter's
test suites and build-only tooling that nothing imports at runtime (test
directories, PyObjCTest, Cython, pip), keeping sources and bytecode, and it
ships the `.dmg` as an LZMA (ULMO) image. The minimum supported macOS version
is declared by `apps/dashboard-desktop/src-tauri/tauri.conf.json`. The
shell starts the bundled interpreter with `-m perdura start --no-open
--stop-on-stdin-eof` and the loopback port declared by `DESKTOP_RUNTIME_PORT`
in `apps/dashboard-desktop/src-tauri/src/main.rs`, with the
bundle's `uv` and interpreter ahead of the system directories on PATH, so the
Runtime's process broker, sandboxes, and Task environments use a real
interpreter and uv exactly as a source install does. A build is accepted only
after the Runtime, started from inside the built app with the system PATH and
a temporary home and instance, reaches the resident-service-ready event,
returns a valid startup health profile whose `runtime.phase` item is ok, and
reports the app's version. A blank instance may report aggregate
`health.status` failed because it has no default model; that aggregate is not
the smoke verdict. After readiness the smoke reads that Instance's owner-only
API credential through the
bundled Runtime's `InstanceApiToken.read()` authority and sends it as a Bearer
header, using the same local credential handoff as the desktop shell. Credential
bytes remain in memory and are never part of release output.
The shell refuses to start the Runtime while macOS runs the app from an App
Translocation path, and stops it with SIGTERM and a bounded wait on quit.
The Runtime's stdin is a pipe whose write end only the shell holds, and
`--stop-on-stdin-eof` makes its end of file request the same graceful exit as
SIGTERM, so a shell that is killed, crashes, or exits without its quit handler
still stops its Runtime; `perdura start` without the flag ignores stdin.

The product host identity is the generated `ProductSurfaceKind` contract with
the values `web-browser`, `desktop-app`, `mobile-app`, `demo-standalone`, and
`cli`. It is independent from viewport width and network reachability. Compact
touch layout is a Dashboard presentation concern at the breakpoints declared
in `apps/dashboard-web/src/styles/domains/personal.css` and the shared shell
styles. The personal sidebar remains visible at compact widths and becomes a
navigation drawer at the declared narrow breakpoint. Neither changes the product
host value. Desktop and Android Tauri
composition inject their explicit host identity, while a served browser is
always `web-browser`.

The frontend connection repository is the only native endpoint-selection
authority. A browser has one immutable same-origin entry. A desktop app has one
stable, non-removable loopback entry, whose origin is the one the shell injects
for the Runtime it started, and may persist validated remote Funnel Dashboard
origins. The desktop startup gate follows the shell's Runtime status: a refused
launch or an exit of that Runtime is shown as such, whatever answers on the
port. While that Runtime runs the gate keeps waiting, and it opens as soon as
the Runtime answers the startup health check, whatever the report says, so a
fresh instance reaches the setup flow. A mobile app has remote entries only and renders
onboarding without issuing a backend request when none is selected. Manual
entry and `perdura://connect` deep-link ingress use the same strict parser and
validate startup health plus the Backend section before one local-storage
commit. Only HTTPS `*.ts.net` roots or their `/dashboard/ui` URLs are accepted.
Parsing preserves an explicit port from the remote URL; it does not choose a
listener port. The Host's active Funnel authority supplies port 8443 and
admits that exact origin.

Connection persistence contains origins and preferences, never API credentials.
Native Dashboard credentials remain in memory per selected origin; the desktop
shell acquires its local Instance token through trusted native IPC and sends
Bearer on REST, fetch-based SSE and downloads. Browsers exchange the CLI's
single-use URL fragment code for a Dashboard-only persistent HttpOnly cookie
and clear that fragment from history. A retained cookie signs in automatically
after reopening; missing authentication shows the dashboard CLI instruction
without an input form. Rotation invalidates the cookie and native token.
No Instance token is injected into the hosted shell or carried in connection
URLs, QR codes or deep links.

The staged Tailscale prerequisite component is the single frontend authority
for target-device selection and official iOS, Android, Windows, macOS, and
Linux download URLs. It requires explicit installation, same-tailnet sign-in,
and backend-device visibility confirmations before rendering its final
consumer in native onboarding. Its sign-in step gives an action specific to
the selected device kind — the GUI platforms are told their installed app
prompts sign-in automatically, Linux is given the `tailscale up` terminal
command. It has no host projection to read an account or device identity from,
so sign-in and device verification use generic instructions. Device visibility is a user
confirmation against the Tailscale client; the Dashboard does not invent a
peer-membership projection or poll Tailscale. The signed-in account itself is
a bounded, unpersisted observation of the host's own `tailscale status --json`
output; it is never derived from or merged with the per-request
`Tailscale-User-Login` header, which establishes no Perdura identity.

Host Settings renders a browser pairing QR and the pending-device approvals,
paired devices and revocation controls. It uses the shared QR and account
identity presentation without the native prerequisite guide.

All REST, SSE, Plugin asset/frame, and Bridge URLs derive from the active API
client. A packaged document origin is never used to resolve a remote Plugin
resource. The Tauri webview is granted only core IPC, deep links, notifications, and
the fixed no-argument commands `notification_settings_available` and `open_app_notification_settings`. On macOS it opens
the system Notifications pane, where the person selects Perdura. Other targets
keep manual instructions and recheck. It accepts no URL or package from the webview. The webview has no process
spawn; its CSP admits every loopback Host origin through
`http://127.0.0.1:*` and HTTPS `*.ts.net`, and remotely served content receives no Tauri IPC
capability. The shell has no updater: the desktop surface receives the same
guided product-update plan as every other surface.

The native PersonalProductShell owns one persistent sidebar and the compact
navigation drawer. ProductPage owns flow/fill allocation and its explicit
scroll contract, with shared geometry and semantic type roles in tokens.css.
Primary sidebar destinations use shared personal-sidebar geometry. The Personal
space footer shows the observed connection state and every structured quota
window of the Instance's configured default model account. Remaining percentages,
meters and reset details share their presentation with Models Settings. Refresh
uses the same Backend section query; loading, unsupported, setup and unavailable
states remain explicit, and a failed refresh retains cached windows for that
connection with a status note. The separate footer menu opens Settings, Help and
the update check. Connection selection, management and access live on the
Settings Connection surface, and diagnostics on Runtime diagnostics. The shell has no right-column panel catalog or per-page Workbench toolbar.
Context and execution evidence opens in the shared native detail layer. Container
composition and retained rich evidence are described in
[Work review](context-work-review.md).

Channel rendering uses matching TanStack Query pages as its paginated baseline
and overlays one volatile, owner-scoped SSE delta. It never mirrors query pages
into component state. The baseline is indexed once per read, a frame costs a
lookup against that index, and a newer canonical observation absorbs every frame
it covers for that Message. The composer owns its draft, so a keystroke renders the composer
and not the conversation. Exact Message location can report absence only after the
matching query owner has successfully exhausted canonical history; loading,
placeholder data, query failure, and the render that first publishes a
successful page are not absence evidence.

Compact touch reach is a layer distinct from control size. Every control keeps
its wide-layout visual box; the `Button` primitive's root classes carry an
`::after` hit area that grows to `--touch-target-min` only in the axis where
the control is smaller. Consequently `::after` on a Button-rendered control
belongs to that hit area, and decoration on such a control uses `::before`.

These are presentation projections and introduce no alternate route, cache,
domain DTO, or lifecycle state.

## Decisions, specifications, and active plans

[HTTP planes](http-planes.md) owns the Dashboard HTTP contract. Feature plans
and specifications may change UI behavior but never become the build authority.

## Validation entrypoints

- `mise exec -- npm --prefix apps/dashboard-web run generate:api:check`
- `mise exec -- npm --prefix apps/dashboard-web run test`
- `mise exec -- npm --prefix apps/dashboard-web run build`
- `mise exec -- npm --workspace perdura-dashboard-desktop run build:frontend`
- `mise exec -- cargo test --manifest-path apps/dashboard-desktop/src-tauri/Cargo.toml`
- `mise exec -- npm --workspace perdura-dashboard-desktop run release:desktop -- --tag vX.Y.Z`
- `packages/perdura/tests/unit/ui/dashboard/test_dashboard_paths.py`
- `apps/dashboard-web/src/infra/platform/connectionBook.native.test.ts`
- `apps/dashboard-web/src/app/NativeConnectionDeepLinkGate.test.tsx`
- `apps/dashboard-web/src/dashboard/DashboardFrame.test.tsx`

The serial final test shard consumes the emitted release input for real browser
and Plugin Frame behavior. It rejects a missing `index.html` at the gate
boundary; CI installs the root lockfile with `npm ci` and runs the build command
above before invoking that shard.

## Operations

A release build must ensure the generated client before building static assets.
Missing or stale packaged assets fail build and installed-release verification;
the Host must not substitute a development tree or a second fallback bundle.
The generated client tree is not checked into Git, and no tracked-client diff
check or merge driver exists. OpenAPI documents, the Python Remote SDK, and the
secret baseline retain their existing release and audit checks.

## External prerequisites

Dashboard development and builds use the repository-pinned Node toolchain and
workspace lockfile. Runtime serving requires no Node process.
