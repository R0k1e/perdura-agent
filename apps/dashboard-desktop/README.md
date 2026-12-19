# Dashboard desktop app

## Install the desktop app

The desktop app is for macOS with Apple Silicon (macOS 11 or newer).
Download `Perdura_<version>_aarch64.dmg` from the
[GitHub Releases](https://github.com/R0k1e/perdura-agent/releases) page and
check it against the SHA-256 in the release notes. The app carries its own
Perdura Runtime, so nothing else needs to be installed.

For releases identified as signed and notarized, open the DMG, drag **Perdura**
to **Applications**, then open **Perdura** from Applications.

Then connect a model in the Dashboard setup and send a starter from Home, as in
the [Quickstart](../../QUICKSTART.md). The app uses the same `~/.perdura`
instance as a source install, which admits one Runtime at a time. Its Runtime
listens on `127.0.0.1:8765`, not on the 8420 that `perdura start` uses by
default. The app has no automatic updater: to update, quit it and replace it
with the next release's app. Quitting the app
stops its Runtime.

## Developer notes

This package is the macOS desktop shell around the unified Dashboard web app.
The released app carries its own Perdura Runtime: a uv-managed CPython with the
`perdura-cli` dependency graph installed, plus the pinned `uv`, under
`Contents/Resources/runtime`. The shell starts that Runtime and opens the
Dashboard against it.

## Development

Install the repository's Node dependency graph from the repository root:

```bash
mise exec -- npm ci
```

Run component commands from the repository root:

```bash
mise exec -- npm --workspace perdura-dashboard-desktop run doctor:desktop
mise exec -- npm --workspace perdura-dashboard-desktop run test:scripts
mise exec -- cargo test --manifest-path apps/dashboard-desktop/src-tauri/Cargo.toml
mise exec -- npm --workspace perdura-dashboard-desktop run tauri:dev
```

`tauri:dev` starts this checkout's `perdura` (through `scripts/dev-runtime.sh`)
with the same arguments the released app gives its bundled Runtime. The
repository selector runs the cargo and script tests for any change under this
directory.

## App icon

The vector sources live in `src-tauri/icons/source/`. `icon-macos.svg` (deep
green tile with a transparent margin) is the source of the raster set;
`icon-macos-light.svg`, `icon.svg` and `icon-light.svg` are kept variants, and
`favicon.svg` is the small-size mark inlined as the Dashboard tab icon in
`apps/dashboard-web/index.html`. Regenerate every raster file in
`src-tauri/icons/` from the repository root:

```bash
mise exec -- uv run --no-sync python apps/dashboard-desktop/scripts/generate_icons.py
```

The script renders `icon-macos.svg` to a transparent 1024 px PNG with headless
Chromium and runs `tauri icon` on it. Edit `favicon.svg` and the inline icon
link together.

## Release build

```bash
mise exec -- npm --workspace perdura-dashboard-desktop run release:desktop -- --tag vX.Y.Z
```

Build prerequisites, release checks, and manual upload are described in the
[release procedure](../../docs/architecture/installation-release-upgrade-and-rollback.md#manual-source-and-desktop-release).

## Shell boundaries

- The browser Dashboard remains the canonical Web UI source.
- The shell owns the Runtime's port, `127.0.0.1:8765`, and hands that origin to
  the Dashboard before its scripts run. The CSP names the same origin.
- The Dashboard's local entry is always the Runtime this shell started: when it
  exits, the Dashboard shows its output instead of connecting elsewhere.
- The webview is granted core IPC, deep links, notifications, and the fixed
  no-argument commands `notification_settings_available` and `open_app_notification_settings`. On macOS it opens the system Notifications pane; the person
  selects Perdura there. Other targets keep manual instructions and recheck.
  It accepts no URL or package. The webview
  cannot start processes, and remote content receives no native IPC.
- The app has no updater. The Dashboard's update dialog tells the user to
  download the next release.
- Native frontend assets are staged under `src-tauri/target/native-frontend`.

### Public macOS distribution

The local build applies an ad-hoc signature after all resources have been
installed. For a public build set `PERDURA_MACOS_SIGNING_IDENTITY` to the
Developer ID Application identity and `PERDURA_MACOS_NOTARY_PROFILE` to an
existing `notarytool` keychain profile. The builder signs native Runtime
code and the completed App, signs and notarizes the final DMG, staples its
ticket and verifies the installed App through Gatekeeper.

For the GitHub candidate build enable `public_distribution` on **Desktop
install smoke**. Configure the repository variable
`PERDURA_MACOS_SIGNING_IDENTITY` and the secrets
`PERDURA_MACOS_CERTIFICATE` (base64-encoded PKCS#12),
`PERDURA_MACOS_CERTIFICATE_PASSWORD`, `PERDURA_MACOS_NOTARY_KEY` (PEM),
`PERDURA_MACOS_NOTARY_KEY_ID` and `PERDURA_MACOS_NOTARY_ISSUER`.
Use the resulting exact DMG SHA-256 and its public distribution smoke
evidence when reviewing the release.
