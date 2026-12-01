# Third-party licenses and notices

Perdura Agent's own code is Copyright 2025 The Perdura Agent Authors and licensed under
[Apache-2.0](LICENSE). Dependencies retain their upstream licenses and
copyright notices.

The source checkout keeps the dependency versions in [uv.lock](uv.lock),
[package-lock.json](package-lock.json), and the desktop
[Cargo.lock](apps/dashboard-desktop/src-tauri/Cargo.lock). The reviewed
[license policy](release/license-policy.json),
[Python license metadata](release/python-license-metadata.json), and
[Cargo license metadata](release/cargo-license-metadata.json) identify the
terms and artifact-bound inputs checked by the dependency license gate.

Checked-in upstream license material used by the desktop build is under
[apps/dashboard-desktop/third-party](apps/dashboard-desktop/third-party):

- [CPython and native libraries](apps/dashboard-desktop/third-party/python-build-standalone/source.json)
  list the upstream sources and individual license files in that directory.
- [Bundled uv and Rust dependencies](apps/dashboard-desktop/third-party/uv/source.json)
  identify the pinned source and [collected license texts](apps/dashboard-desktop/third-party/uv/crates.json).
- Supplemental Python distribution licenses are recorded for
  [antlr4-python3-runtime](apps/dashboard-desktop/third-party/python-distributions/antlr4-python3-runtime/source.json),
  [jieba](apps/dashboard-desktop/third-party/python-distributions/jieba/source.json),
  [loguru](apps/dashboard-desktop/third-party/python-distributions/loguru/source.json),
  and [tokenizers](apps/dashboard-desktop/third-party/python-distributions/tokenizers/source.json).
- [The notification sound](apps/dashboard-web/src/infra/notifications/sounds/source.json)
  is Kenney's CC0 Interface Sounds `glass_001`, transcoded to MP3.
- [Selected SPDX license texts](apps/dashboard-desktop/third-party/spdx/source.json)
  provide complete texts used by the notices generator.

Each `source.json` records upstream locations and digests for its material.
These files supplement license material supplied by the installed packages;
they are not an inventory of every installed dependency.

The email plugin ships a [Thunderbird ISPDB snapshot](packages/perdura/src/perdura/plugins/builtin/email/ispdb_snapshot.json)
for offline mailbox setup. The snapshot is licensed under the
[Mozilla Public License 2.0](https://www.mozilla.org/en-US/MPL/2.0/).
Its header records the upstream revision and links to the corresponding source
and license.

A built macOS app contains `Contents/Resources/LICENSE`,
`Contents/Resources/THIRD_PARTY_NOTICES.txt`, and the license material referenced
by those notices. The [notices generator](apps/dashboard-desktop/scripts/third-party-notices.mjs)
collects the actual bundled Python, npm, Rust, CPython, and uv components;
the release build verifies the notices and files in the final disk image.
The built Dashboard that the Python `perdura` package ships under
`perdura/assets/dashboard/` carries its own `THIRD_PARTY_NOTICES.txt` for
its npm packages, including the OFL-1.1 fonts (Young Serif, Inter, Geist
Mono) and the MIT Phosphor icons; the Dashboard build writes it with the same
generator and the Python release refuses a Runtime archive without it.
See the [release procedure](docs/architecture/installation-release-upgrade-and-rollback.md#manual-source-and-desktop-release).
