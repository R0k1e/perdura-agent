# Installation, release, upgrade, and rollback

## Responsibility boundary

This boundary owns source and wheel builds, distribution isolation,
installation, installed-artifact identity, release gates, and the handoff to
storage-generation upgrade. It does not own Message migration semantics or
invent a compatibility fallback.

## Public contracts and authoritative state

The release graph contains `perdura-abi`, `perdura`, `perdura-sdk`, and `perdura-cli`.
Checked-in package metadata, `uv.lock`, generated schemas/clients, the
packaged Dashboard resource, and the source-keyed Builtin declaration
documents define the artifact inputs. The declaration documents are a
gitignored build output of checkout preparation, source install, and Runtime
packaging, force-included into the Runtime wheel and sdist. A document written
while an optional package its Plugin declares was missing serves only until the
package is installed; a complete one also serves without it. A validation receipt is
evidence for one exact tree and toolchain, not a release artifact authority.
The tracked root `uv.lock` is the exact Python dependency-resolution authority.
Playwright package metadata declares compatibility, while the lock selects the
package version; the repository does not own a separate Chromium revision.
Playwright and the Feishu SDK are not part of the production closure: they are
extras of `perdura` (`browser`, `feishu`) that development environments sync
(`--all-extras`), and the Plugins that need them install them on demand (see
[Plugin system](plugin-system.md#external-prerequisites)). The release verifier
and the sealed desktop runtime therefore carry neither.

## Composition and implementation entrypoints

- [`scripts/install.sh`](../../scripts/install.sh) is the repository source
  install entrypoint. It synchronizes the locked production CLI closure with
  `uv sync --locked --package perdura-cli --no-default-groups` into the ignored
  checkout `.venv-production`, explicitly selecting it through
  `UV_PROJECT_ENVIRONMENT` for synchronization and subsequent `uv run --no-sync`
  operations. CLI validation, launcher selection and diagnostics use that same
  environment. Developer dependencies remain in `.venv` and belong to repository
  preparation. The CLI dependency synchronization runs independently of the Dashboard build, so `--skip-dashboard` leaves the CLI
  and its source Task execution path installable. A Dashboard build is still
  required for Host UI serving. There is no automated artifact installer.
  It provisions Python and uv at the versions declared in `mise.toml`, plus
  Node when the Dashboard build is enabled. `--skip-dashboard` requires no
  Node declaration. A failed toolchain download ends in the hosts it needs and
  the slow-network and proxy settings. Selected executables are resolved through `mise which`
  with the exact tool version; the installer runs those paths with a local
  PATH containing their executable directories and the selected Python as
  UV_PYTHON. The developer toolchain remains the full `mise.toml` selection.
  The existing managed shell PATH block also persists the selected uv directory
  for a new terminal. Reinstallation replaces that block in place, preserving
  unrelated text, dotfile symbolic links and file modes through atomic updates.
  Existing Bash login precedence is retained: the same block updates the first
  existing .bash_profile or .bash_login, without creating a priority file or
  changing user-owned sourcing relationships.
  `perdura status` observes the selected Instance lock and inspects store
  compatibility without creating or repairing the Instance. It reports the
  observed holder and listening origin independently of a requested display port.
  By default it prints a short labelled summary: version, Host, Dashboard,
  Instance, sandbox, Instance store and remote access, one line each;
  `perdura status --json` prints the same facts in full as one JSON object.
  The lock alone says who holds the Instance; the Host's health is then that
  holder's own `/health` answer, `running` or `not_answering`, and
  `not_running` when no Host holds the lock. Dashboard Recheck runs fresh
  runtime checks. There is no CLI `status --diagnose` option. Both the
  runtime checks and `perdura status` also run the read-only Instance store
  generation inspection now: a store this build refuses is an
  `instance-store` failure naming the refused paths and reasons, and the
  installer self-check then fails.
  A failed post-install diagnostic exits 1, names its diagnostic log, prints the
  log's last 40 lines to stderr as `[install] diagnostics:` lines and retains
  the selected usable CLI. Only a successful diagnostic operation permits the
  installation-completed message; optional capability absence retains its
  existing reported status.
  Missing or empty selected tool declarations fail before launcher replacement.
  Default installation is user-owned: it never requests sudo or installs OS
  packages, Tailscale or Chromium. Explicit `--prepare-system` provisions supported
  OS and native-build prerequisites before dependent synchronization/build,
  including system Python, bubblewrap and util-linux on Linux;
  preparation also installs the root-owned isolated namespace constructor and,
  where the user-namespace restriction is enforced, its repository-owned
  AppArmor profile. Only preparation elevates, and failure preserves the old launcher.
  After core validation and atomic launcher selection, `--with-browser` asks the
  `perdura plugin-deps install tool-browser` to install the Playwright
  package into the Instance and Chromium, and runs its bounded launch
  probe. Browser failure exits 1 with usable core retained. Omitted optional
  capabilities do not fail installation and are reported independently from
  core success. The installer prints `sandbox=available` or
  `sandbox=unavailable reason=<typed-code>` from the ordinary-user check.
  When it is unavailable, a confined sandbox mode continues as a managed
  process under Perdura's own write-scope checks.
  The recorded runtime status carries one `sandbox` summary of its state,
  statement and next action. The install check writes it, and each Host start
  replaces it with the boundary that Host resolved, keeping the recorded checks.
  The install summary projects it; `perdura status` does not treat a retained
  diagnostic file as a current capability observation. A Host whose sandbox is
  inactive still starts and logs one `[sandbox] mode=inactive backend=…
  reason=…` warning. It records its resolved mode beside the Instance lock,
  stamped with its lock runtime identity, and `perdura status` reports that mode
  (`active` or `inactive`, backend and reason) only while that same Host holds
  the Instance, else `unknown`.
  Preparation is offered only for a reason it repairs; a probe the kernel or
  container refuses after preparation names that refusal instead.
  The constructor runs on the system `python3`, so it stays loadable on 3.10.
  Rendered bwrap arguments stay valid on Ubuntu 22.04's bubblewrap 0.6, which
  refuses a `--symlink` where a mounted Host tree already shows the entry.
  The Host verifies the installed constructor bytes and ownership before
  probing. Construction binds gateway sockets and configures the fresh private
  network namespace before an incapable gateway exec. Its low-port threshold
  alone is set to zero; Host sysctls remain unchanged. The profile attaches only
  to the installed constructor, retains bwrap construction privileges and stacks
  ordinary payloads under capability and user-namespace denial. The elevated
  credential keeps UID 0 and installation capabilities under a separate payload
  profile. It drops DAC override, DAC read/search and mount-administration
  capabilities from every capability set: bwrap clears four sets and the system
  `setpriv` from util-linux, which system preparation installs, clears the
  bounding set before exec. File denial masks remain read-only, including directories
  containing restored permitted children.
  Missing build dependencies without system preparation fail with
  the dependency error and explicit preparation guidance. For a source
  checkout it validates the uv-generated `perdura-cli` console script and exact
  installed entry-point metadata before atomically selecting that executable at
  the user-visible launcher path. A missing or invalid generated command leaves
  the previously selected launcher unchanged. A source-backed launcher points
  into that checkout: synchronization and builds may already have changed its
  source, environment or assets on failure. Selection preservation is not a
  rollback; repair the reported failure and rerun the source installer.
  Printed next-step commands shell-escape the selected Instance path.
  `perdura update` switches the tracked source checkout through the version-switch
  transaction described under [Upgrade and rollback](#upgrade-and-rollback),
  relaying subprocess diagnostics and the failed step's exit code. Outside a
  checkout it prints the guided source upgrade path.
- `perdura.infra.setup.playwright_runtime_probe` starts and closes headless
  Chromium through the installed Python package. Installer verification,
  runtime readiness, and serial final CI reuse this probe; package
  importability or a browser cache hit alone is not readiness.
  Host composition runs the same bounded launch probe off the event loop;
  missing or broken Chromium withdraws the browser tool module while Host
  administration remains available. The executable-presence check remains the
  first stage inside the launch probe, not the final readiness authority.
  Runtime diagnosis also brackets the existing ProcessBoundaryResolver with
  ProcessRegistry cleanup and reports only the actual proven guarantees.
  CLI and Dashboard health project these shared checks. Setup completion and
  Instance execution settings show the same timestamped report, copy terminal
  preparation commands and explicitly recheck through the existing health API.
  Optional capabilities do not extend the working-model setup gate. There is
  no browser-install HTTP endpoint, background downloader or web sudo action.
- [`.github/ci/release/python_release.py`](../../.github/ci/release/python_release.py) builds Python
  distributions and the Dashboard resource, and owns distribution-isolation:
  each built wheel/sdist's metadata must identify exactly one workspace
  distribution, and the final artifact directory must match the manifest
  exactly, with no stray files. Every workspace wheel and sdist declares
  Apache-2.0 and License-File: LICENSE and carries the canonical root LICENSE
  bytes. Package-local LICENSE links point to that single source in a checkout;
  sdists materialize regular local LICENSE files for isolated wheel rebuilds.
  Archive verification is shared with installed-release verification.
  One shared packaging hook, `packages/perdura/hatch_build.py`, serves every
  workspace package; the other packages' `hatch_build.py` files are regular
  loaders, and their sdists carry the hook as `perdura_hatch_build.py` beside
  the loader. The hook materializes checkout license links as regular sdist
  inputs and converges automatic metadata inclusions with their configured
  destinations. The Runtime uses that same hook to recognize an
  extracted source distribution through its PKG-INFO and resolves checkout-external forced inclusions from their
  declared archived destinations. Those resources remain mandatory; wheel
  rebuilding never falls back to the original checkout.
  The Dashboard build (`npm --workspace perdura-dashboard-web run build`) ends
  with `scripts/emit-notices.mjs`, which writes `THIRD_PARTY_NOTICES.txt` for
  the Dashboard's npm production packages through the desktop notices
  generator; the Runtime wheel and sdist without
  `perdura/assets/dashboard/THIRD_PARTY_NOTICES.txt` are refused.
  The CLI wheel always reads its package-local installer resource path. In a
  checkout that path is a relative link to the canonical `scripts/install.sh`;
  the sdist force-includes the canonical file as regular bytes at the same
  package-local source path. The installed resource remains
  `perdura/resources/install.sh`; neither build context needs a CLI hook or
  alternate source lookup.
- [`.github/ci/release/verify_installed_release.py`](../../.github/ci/release/verify_installed_release.py)
  verifies installed identity and public behavior, including canonical regular
  LICENSE bytes for every first-party wheel in the isolated tool environment.
- `packages/perdura/pyproject.toml` states the release version.
  `desktop_release.py sync-version` carries it to the other workspace packages,
  to the exact versions the packages require of each other, and to the Cargo
  and Tauri manifests; `verify-version` refuses and names each place that
  differs. Both find the packages through the uv workspace. A checkout installs
  the workspace members whatever version they require of each other, so only
  this check or an installation from wheels shows a requirement left behind.
- [`apps/dashboard-desktop/scripts/build-desktop-release.mjs`](../../apps/dashboard-desktop/scripts/build-desktop-release.mjs)
  is the one desktop release build. It refuses a dirty tree or disagreeing
  versions (through `desktop_release.py verify-version`), reuses the Python
  release tool for the wheels, and emits one unsigned macOS arm64 `.dmg` whose
  app carries a uv-managed CPython, the installed `perdura-cli` graph, and
  `uv`. `release/public-distribution.json` `desktop_platforms` names the
  platforms; `desktop_release.py expected-artifacts` names each one's asset.
  The macOS arm64 asset is `Perdura_<version>_aarch64.dmg`; shell
  commands must quote its space-containing path.
  The build writes `Contents/Resources/THIRD_PARTY_NOTICES.txt` into the app,
  generated by the desktop package script `third-party-notices.mjs`, and copies
  the root LICENSE into the same Resources directory. Every bundled Python
  distribution resolves nonempty declared and RECORD-owned license material,
  retaining native notices and nested paths. Missing declarations fail rather
  than falling back. A distribution whose artifact has no material requires an
  exact-version, platform-bound upstream supplement with source and text
  SHA-256 pins under the existing third-party source.json contract; notice
  generation performs no network fetch. The notices record installed METADATA
  and RECORD digests and reference the material inside the app.
  The collector retains all six component inventories and expected notice and
  material digests before imaging. One content verifier checks the prepared
  app and the final recompressed DMG, mounted read-only at a unique temporary
  mountpoint. It checks canonical product LICENSE, exact generated notices and
  every referenced file and installed distribution identity, and always detaches
  the identified image. A failed
  mount, content check or detach prevents successful release output and hashes.
  `release/license-policy.json` owns the reviewed license ranking, legacy
  metadata normalizations and exact-version component choices. The shared
  `license-policy.mjs` expression evaluator retains AND obligations and WITH
  exceptions and chooses the most permissive allowed OR branch. Notices state
  the original and selected expressions, include complete selected-license
  texts beside upstream attribution, and name exact-version source locations
  for source-availability components. Crates use crates.io download URLs;
  bundled uv names its pinned source archive; Python uses locked PyPI sdists.
  Every first-party package.json, including private packages, declares
  Apache-2.0.
- [`.github/ci/checks/check_dependency_licenses.mjs`](../../.github/ci/checks/check_dependency_licenses.mjs)
  runs inside the existing static gate for member, batch and final scopes.
  It checks every non-dev Python workspace closure in uv.lock, including
  marker alternatives and optional extras, npm production dependency closures
  (including peer and optional edges), the complete desktop Cargo.lock graph
  and the pinned bundled uv graph. GPL, AGPL, LGPL-only, SSPL, BUSL,
  non-commercial and unknown terms fail unless the reviewed shared table
  selects an allowed branch. Dev-only Python/npm groups are excluded.
  Python metadata records bind exact versions to locked artifact URLs/hashes
  and upstream metadata digests; Cargo records bind the complete registry
  package set to the Cargo.lock digest. Missing or stale records fail offline,
  including on a CI host without a Cargo registry cache. The check and notices
  consume one selection authority; there is no second license classifier.
  To prepare metadata after a lock upgrade, run
  `mise exec -- node .github/ci/checks/check_dependency_licenses.mjs --refresh-metadata`
  after fetching the locked Cargo sources. This explicit preparation fetches
  upstream Python wheel metadata or source PKG-INFO, checks source archive
  digests, and writes reviewable version-bound records under `release/`.
  Review the inputs and any legacy normalization before committing; the static
  check never refreshes inputs or performs network fetches.
- CI under [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) owns
  validation orchestration. Release delivery is a manual tag and GitHub Release
  operation for the source checkout and its validated Python package inputs.

## Dependencies and downstream consumers

Release builds consume generated OpenAPI clients, the Dashboard build, package
metadata, and the pinned Python/Node toolchains. Installation feeds the CLI,
Runtime, SDK, and external Plugin authors. Storage upgrade is delegated to
[Event log and storage](event-log-and-storage.md).

Linux and macOS are supported Runtime hosts and serve the packaged Web UI
through `perdura start`. The source checkout, package metadata, and CI receipt
are the release inputs consumed by the manual source-release procedure. The
desktop app is a second install path on macOS Apple Silicon: an operator builds
its `.dmg` from the tagged tree and uploads it by hand to the tag's GitHub
Release, with its SHA-256 in the notes; no workflow builds, signs, or uploads
it, and it has no updater.
The app's Runtime uses the same default instance, `~/.perdura`, as a source
install; the instance lock admits one Runtime at a time. A second desktop
window or `perdura start` attaches to that Host when the Host holds the lock
and is the same product version; the held lock alone decides, with no health
probe. A starter that cannot reach the Host it attached to names the holder's
pid and origin and exits; it never starts a second Host. `perdura start`
without `--port` listens on `PERDURA_DASHBOARD_PORT`, else 8420.

## Uninstall

`perdura uninstall`
([`perdura.cli.composition.uninstall`](../../apps/perdura-cli/src/perdura/cli/composition/uninstall.py))
derives every footprint from the user's home and the selected Instance and
removes nothing else. It refuses while a live holder has the Instance lock. It
removes, after confirmation or `--yes`: the keyring entries the Instance's
`keyring_index.json` names, the Instance and its lock sidecar (both kept with
`--keep-data`), the installer's marked PATH block in each shell profile the
installer writes, `~/.local/bin/perdura` only when it links to a checkout's
`.venv-production/bin/perdura`. It never removes that checkout, whatever Git
reports: ignored files, stashes and tool state are the person's own, so the
checkout is listed as kept with the `rm -rf` command a person can run. An Instance path
that is or contains the home directory or the checkout is kept, not deleted.
It also removes the Host sandbox
and restart records beside the Instance (`<instance>.sandbox.json` and
`<instance>.restart.json`, kept with `--keep-data` like the lock), the installer's cache directory `~/.cache/perdura-install`
(the installer points the uv and npm caches of its own commands there, so a
shared cache is neither filled nor removed), the Plugin declaration
cache `~/.local/share/perdura/plugin-declarations` that releases up to 0.1.4
wrote (with its `perdura` directory once empty) and the install record
`~/.perdura.install`. The installer writes into that key=value record what it
creates outside the checkout and the Instance, each fact before it creates
what the fact names: the home directories it creates (the launcher directory,
`~/.cache`, `~/.local/share` and, with mise, the parents of mise's
directories), the shell profiles its PATH block creates, and, only when it
installs mise itself, the mise executable, its data directory, the state,
cache and sigstore trust cache directories that did not exist before, and the
install path of each tool version it installed for Perdura. When the record
names mise, uninstall removes that executable, its cache and sigstore cache,
and its data and state directories with the tool versions, their backend
records, version links, installs index and shims; when the data directory
also holds a tool version Perdura did not install, only Perdura's versions and
mise's downloads leave, and the data and state directories are kept with that
version. A profile the installer created goes when it holds nothing but the
PATH block, and a created directory goes once it is empty, deepest first.
Without the record, mise, its tools and its caches are left alone, and a later
installer run never turns a recorded installation into a pre-existing one.
Recorded paths outside the home are ignored. It prints the whole plan, the
`Remove:` and `Keep:` lines with paths, before removing anything, even with
`--yes`, then a `Removing:` line before each removal starts and a `Removed:`
line after it. The Instance holds read-only runtime trees, so it is removed
through this command, or after `chmod -R u+w`, never a plain `rm -rf`. It never elevates: the root-owned
Linux constructor and AppArmor profile, and the desktop app, are printed with
the commands that remove them.

## Public-tree privacy and pinned upstream content

`public_tree_violations()` in
[`.github/ci/checks/check_publish_facing_identity.py`](../../.github/ci/checks/check_publish_facing_identity.py)
is the one definition of the public-tree privacy rules: no developer home path
and no personal email address. It reads a binary file (a SQLite database, an
image or any file that is not UTF-8 text) byte for byte for home paths, so a
path a fixture recorded is judged like one in text. The quality gate runs it
over a member's changed paths and over every tracked file in final scope.
`just static` and `just targeted` need neither.

Vendored third-party content is judged like any other file, except where a pin
record fixes its exact bytes by SHA-256. The function reads only this record
contract:

- The pin record is the file named `source.json` in the same directory as the
  content. It is a JSON object; it is itself judged in full.
- A file reference is any object in `source.json` with a string `name` and a
  string `sha256` of 64 lowercase hexadecimal digits. A file of that `name`
  in the record's directory whose exact bytes have that SHA-256 is exempt
  from every privacy finding. The reference exempts no file of another name
  or directory, and a file whose record lists it without a `sha256` is judged.
- When `source.json` has a string `listing`, the file of that name in the same
  directory is an embedded-text listing. Each member of its top-level `texts`
  object whose key is the SHA-256 of the member's UTF-8 string value is exempt
  from every privacy finding.
- In that listing, a string in `crates[i].authors` of a crate whose `files` is
  an empty array is exempt from the personal-address finding only, and only
  while `source.json` has a `sources` entry with a `sha256`. Those strings are
  the crate's published Cargo `authors`, recorded as attribution when the
  crate ships no license file.
- Everything else in a listing is judged, including `texts` members under a
  key that is not their digest, crate names, versions, licenses, file
  references and copyright lines.

The desktop notices build writes and reads records in this shape; a record that
names a vendored file must give that file's `sha256` for the file to be exempt.

## Decisions, specifications, and active plans

Release plans may change gates or artifact policy only after approval. They do
not replace the checked-in scripts and workflows before delivery.

## Validation entrypoints

- `packages/perdura/tests/integration/test_source_install_cli_entrypoint.py`
- `apps/perdura-cli/tests/integration/test_an_upgrade_keeps_a_way_back.py`
- `uv run python .github/ci/release/verify_installed_release.py --help`

## Operations

### Manual source and desktop release

Releases use a reviewed source tag in `R0k1e/perdura-agent` and manually
published GitHub Release notes. There is no package-index publication or
automated release upload. The first release starts as a draft; the unreleased
changelog describes its candidate contents until publication.

The first public commit is the parentless export of one delivered product
commit. Private product development continues after that export. Tags and
Releases use the accepted public commit.

1. In the public repository, prepare the release on `main`. Update
   [CHANGELOG.md](../../CHANGELOG.md), including the intended publication date
   before the final candidate is validated. Set the version in
   `packages/perdura/pyproject.toml`, carry it on with
   `desktop_release.py sync-version`, and confirm that every manifest, the
   packages' requirements of each other, and the intended tag agree:

   ```bash
   mise install
   mise exec -- uv sync --all-packages --locked
   mise exec -- npm ci
   mise exec -- uv run python apps/dashboard-desktop/scripts/desktop_release.py verify-version --tag vX.Y.Z
   ```

2. Run the repository's local final gate on the exact candidate. Retain the
   candidate commit and validation receipt. Hosted CI can provide additional
   evidence and continues to follow the contribution workflow. Review the
   release notes and complete the local installation acceptance before publication.
3. With approval to publish, create the annotated tag on that accepted public
   commit and push that tag explicitly:

   ```bash
   git tag -a vX.Y.Z <accepted-public-commit> -m "Release vX.Y.Z"
   git push origin refs/tags/vX.Y.Z
   ```

4. On an Apple Silicon Mac with the declared toolchain and native build
   prerequisites, use a clean checkout of that exact tag, install dependencies
   as above, and build:

   ```bash
   mise exec -- npm --workspace perdura-dashboard-desktop run doctor:desktop
   mise exec -- npm --workspace perdura-dashboard-desktop run release:desktop -- --tag vX.Y.Z
   ```

   The builder attaches the final disk image read-only, verifies its license
   material, and copies the App to a temporary Applications directory. After
   detaching, it checks that Runtime links remain relative and resolve inside
   the installation. It checks the bundle version and runs the authenticated
   Runtime smoke from the copy. It uses the Host's bound loopback address,
   closes its standard-input lifeline, and checks that it exits and releases
   the Instance lock. It builds a sealed Task environment when no model
   is configured for the smoke. The JSON result names the commit, asset, SHA-256, and
   installed Runtime smoke result. Only `tagged: true` is suitable for release;
   an untagged build is a rehearsal. The App is ad-hoc signed without Developer ID notarization, bundles its own
   Runtime, and carries verified license material and notices.
   The bundled Runtime preserves files listed in the retained distributions'
   wheel records so the installed Host can construct sealed Task environments.
5. Validate the exact DMG locally on Apple Silicon. Verify its SHA-256, copy
   Perdura to an isolated Applications directory, and start the installed
   Runtime with a fresh Instance. Exercise model setup and complete a
   known-answer first Task with a local test provider or a configured
   provider. Quit and confirm the port and Instance lock are released.
   Rehearse the source path from the tagged checkout through the local source
   install check or by installing and starting a fresh Instance with
   `./scripts/install.sh`. Retain OS and hardware, source commit, DMG checksum,
   startup time, Task result and shutdown evidence. A separate macOS account
   and hosted model credential are optional.
6. Create a **draft** GitHub Release for the tag. Use the changelog entry as
   its description and attach `Perdura_X.Y.Z_aarch64.dmg`. List its SHA-256,
   exact commit, supported platforms, signing and notarization status, and
   [installation instructions](../../README.md#install). Link any hosted
   verification for the candidate. Verify that the uploaded asset matches
   the locally tested digest before publishing the Release.
7. After publication, verify that the repository, tag, installation links and
   asset are publicly accessible. Download the published asset and verify
   its SHA-256 against the local acceptance record. The optional
   **Desktop install smoke** workflow accepts `asset_source: candidate` to build
   and verify the tagged image or `asset_source: published` to independently
   check the uploaded asset. To exercise a model on the runner, supply its
   `model` input and configure `PERDURA_RELEASE_OPENAI_API_KEY`. To retest a
   candidate on a fresh runner without rebuilding, supply `candidate_run` and
   its recorded `sha256`.

### Upgrade and rollback

Source installation and Dashboard builds explicitly remind the operator to
restart any running Host, then reload or update its Dashboard clients. Updating
source or packaged assets does not replace a resident process's loaded contracts.
The Dashboard OpenAPI identity admission described in
[Dashboard build and delivery](dashboard-build-and-delivery.md) refuses mixed
contracts without changing stored data or process liveness.


Upgrade first verifies artifact identity, then applies only the storage
generation path documented by the persistence authority. Rollback is allowed
only when the target artifact can safely read the existing store; otherwise it
must refuse without mutation. Tags and publication are irreversible external
actions and require the repository's explicit approval flow.

[`perdura.cli.version_switch`](../../apps/perdura-cli/src/perdura/cli/version_switch.py)
runs one transaction for `perdura update` and `perdura update --rollback` on a
source checkout and the selected Instance. An update with matching installed
version and Dashboard identities can finish before the transaction if a
read-only Git remote observation confirms that the configured upstream branch
is exactly the unchanged local HEAD, the Instance lock is free and no
unfinished snapshot exists. Otherwise the switch uses the existing transaction:

1. It begins only while no Host holds the Instance. Under the Instance lock it
   takes the upgrade snapshot owned by
   [`upgrade_snapshot`](../../packages/perdura/src/perdura/infra/persistence/instance/upgrade_snapshot.py):
   every canonical Instance and Context store,
   copied through the SQLite backup API, with the commit to return to. A store
   SQLite cannot read is copied as its bytes lie.
2. It moves the checkout, a fast-forward pull for an update or a keeping reset
   to the recorded previous commit for a rollback, and reruns the source
   installer. When the pull leaves the commit unchanged, the Dashboard bundle
   is compatible and the installed product version matches the source
   manifest, it drops the snapshot and stops. An incompatible or missing
   Dashboard bundle or a stale installed version triggers a reinstall at the
   same revision even when the release lookup does not offer a newer version.
   A same-revision repair preserves the previous-version ref. The update check
   also reports a local Dashboard incompatibility or installed version mismatch.
3. It runs the installed `.venv-production` launcher's
   `perdura start --check-and-stop --port 0` on the Instance, holding its
   standard-input lifeline. The installed Host first checks that its Dashboard
   shell and OpenAPI identity are present and compatible. Port 0 lets the system assign a free port, so a
   Host of another Instance, or anything else listening on
   `PERDURA_DASHBOARD_PORT` or 8420, cannot fail the check. That start never
   attaches to another Host. Once its Host is ready, which follows the
   whole-Instance inspection, every registered store upgrade and the
   validation of every Instance and Context store, it opens every ready
   Context owner, prints the opened and refused Contexts as one JSON object
   and stops; it exits 1 when a Context cannot open. A Context that was already
   unreadable before the switch does not fail the check: the report lists it as
   `already_unreadable`, and the command prints a warning with its identity and
   cause.
   [`damage_before_switch`](../../packages/perdura/src/perdura/infra/persistence/instance/damage_before_switch.py)
   reads this from the snapshot, which names a store the version before
   could not read and holds a copy of every one: the bytes that refuse the
   Context, a record that does not match its digest or a corrupt SQLite page,
   are damaged there too. A Context store the installed version could not
   upgrade keeps its older format; it passes when its copy holds such damage
   anywhere, because the upgrade may read every record. Every other refusal
   fails the check, also a record the installed version does not understand
   and an upgrade step that fails on a store without damage. This relief starts
   with the version that brought it: an earlier version that runs the switch
   refuses to take the snapshot of an Instance with a damaged Context store. The switch is confirmed
   only when it exits 0. The command shows marked conversion progress. Each progress
   report or ten seconds of Host CPU time starts a new ten-minute wait. If neither
   arrives before the wait expires, the command stops the Host and fails the step.
   Every later version keeps this option, because the
   version that runs a switch confirms the version it installs through it.
4. When a step fails or the person interrupts it, the snapshot is restored
   (journal sidecars removed, each store atomically replaced), the checkout
   returns to the snapshot's commit, its installer runs again and that
   version is confirmed the same way. Then the snapshot is removed and the
   failed step's exit code is returned. A restore that cannot finish keeps the
   snapshot; `perdura update` refuses to begin until
   `perdura update --rollback` finishes that restore.
5. A confirmed switch removes the snapshot, keeps the backup when the installed
   version converted the stores, and records the commit it left as
   `refs/perdura/previous-version` in the checkout, replacing any earlier
   record. Without a backup to return to, `--rollback` returns to that commit on
   the current data and needs no
   release lookup; when that version cannot open the current stores, its start
   fails and the transaction restores and stays.

The installer itself does not roll back; the transaction around it does.

The snapshot ends with its switch. What stays is the
[`upgrade_backup`](../../packages/perdura/src/perdura/infra/persistence/instance/upgrade_backup.py),
which every start takes before it converts stores of an older format, whichever
way the version was installed:

- **When.** The start holds the Instance lock and has inspected every store. The
  upgrade publishes the Instance store first, so a start begins a conversion
  exactly when that store is of an older format. Only then it takes a backup; a
  start that goes on with a conversion a kill cut off keeps the one it began
  with. When the start runs inside a version switch, the backup links to the
  stores of the snapshot and copies none again, unless one was written since.
- **What.** Every store, a damaged one as its bytes lie; and links to the files a
  converted Instance may remove or replace while the older version reads them:
  stored content, `python-values`, namespaces and the secrets directory. The
  manifest names the version, the commit if a switch knows it, the damaged stores,
  the Contexts whose store was missing, and every file or folder that could not be
  read; it says so when the list of Contexts itself did not read. The announcement,
  `perdura status` and the question before a return state these gaps. An incomplete
  backup does not stop the start. Files in workspaces, `config.yml`,
  the API token, MCP sign-ins and `remote-access.json` are not part of it: the
  conversion does not change them, and the older version reads or ignores them.
  With the system keyring as secret backend the values are in the keyring, and one
  replaced since has to be entered again; the manifest records this, and the texts
  for a person say it instead of naming secrets as part of the backup.
- **Where.** `_instance/superseded/upgrade-backup`, readable by the owner only and
  closed to Task code like the rest of `_instance`. It holds the stored
  conversations, settings, values and secrets of the Instance, also of workspaces
  deleted since, and deserves the same care.
- **Failure.** A backup that cannot be completed, also for want of disk space,
  ends the start with one sentence and leaves every store as it was.
- **How long.** Until the next conversion has completed its own, or
  `perdura update --remove-backup`. It is never removed for its age. The start
  that took it, or the update, names it once; `perdura status` names it always.

`perdura update --rollback` returns to the backup when the last conversion is what
separates the Instance from the version before; after a later update that
converted nothing it first returns to the version that update left. It says what
is lost and asks, or needs `--yes` without a terminal. The present stores, changed
secrets and the workspaces created since move to
`_instance/superseded/set-aside-<time>`, the stores of the backup take their
place, the Instance store last, and the checkout returns to the recorded commit.
`restore.json` beside them records the return. While its stores are not all back
no Host of this version starts, and the older one refuses the newer Instance
store; the next `--rollback` goes on from there. Once the stores and the version
are back the return is complete, whatever the check of that version finds: a
workspace the backup names as damaged is a warning, any other failure is
reported with its cause and exit code. A backup from a direct start
knows no commit: the command restores the stores and names the version to
install, and starts nothing. `--remove-backup` removes what was set aside too.

A desktop app upgrades only by replacement with the next release's app. Its
Runtime upgrades `~/.perdura` forward like any other Runtime, so after a newer
app or source checkout has opened the store, an older app is refused by the
storage generation gate rather than rolled back. The backup is taken there too;
`perdura update --rollback` restores it, and the older app then opens it.

The Runtime answers product update-summary queries from its last successful
GitHub release lookup for six hours and from its last failed lookup for at
least 15 minutes. A rate-limit response can extend the wait to honor GitHub's
`Retry-After` and exhausted quota reset headers. `perdura update` runs in its
own process and looks up GitHub directly once per run.

The Runtime applies the same identity-first rule when handing a Host release to
a recovered Context: the source-checkout or installed-release seed records the
exact `perdura`/`perdura-abi` content identity on the sealed runtime it built,
and a new identity builds a new runtime the next sandbox starts on. The
Context venv holds only the Agent's own installs and is kept across releases
of the same Python minor version; a sandbox never starts on a stale runtime.

Storage formats carry revisions owned by their code declarations. A release
ships the format of its exported tree. The first release uses fresh Instances
for operators who ran pre-release builds. After publication, an incompatible
change requires an explicit decision with a migration. Storage admission and
registered upgrades belong to
[Event log and storage](event-log-and-storage.md#release-format-and-migrations).
Unsupported revisions are refused unchanged.

For browser-runtime repair, run `perdura plugin-deps install tool-browser`, or for
a source install `./scripts/install.sh --with-browser`: either installs the
Playwright package into the Instance, installs Chromium and (for the script)
launches the runtime probe.
A probe failure reports the resolved
Playwright package and launch context and leaves runtime readiness unsatisfied.

## External prerequisites

GitHub Release publication requires write access to `R0k1e/perdura-agent`. Installed
verification uses an isolated environment and must not rely on editable source
paths or local untracked assets.
