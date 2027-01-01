"""A Tailscale client of this test: files beside the script are its state.

`state.in` says the computer is signed in; `state.on` holds what the public
address serves. A test holds a command with `state.hold_<step>`: the command
then says `state.at_<step>` and waits until the file is gone.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_TAILSCALE = """#!/bin/sh
state="$(dirname "$0")/state"
hold() {
  if [ -f "$state.hold_$1" ]; then
    touch "$state.at_$1"
    while [ -f "$state.hold_$1" ]; do sleep 0.05; done
  fi
}
case "$1 $2" in
  "status --json")
    hold status
    if [ -f "$state.in" ]; then
      printf '{"BackendState":"Running","TailscaleIPs":["100.64.0.1"],'
      printf '"Self":{"UserID":1},"User":{"1":{"LoginName":"owner@example.test"}}}'
    else printf '{"BackendState":"NeedsLogin"}'; fi ;;
  "funnel status")
    hold funnel_status
    if [ -f "$state.fail_status" ]; then echo "no answer" >&2; exit 1; fi
    if [ -f "$state.on" ]; then
      printf '{"Web":{"desk.example.ts.net:8443":{"Handlers":{"/":{"Proxy":"%s"}}}},' \
        "$(cat "$state.on")"
      printf '"AllowFunnel":{"desk.example.ts.net:8443":true}}'
    else printf '{}'; fi ;;
  "funnel --yes")
    touch "$state.enable_tried"
    hold enable
    if [ -f "$state.fail_enable" ]; then
      echo "Funnel is not enabled on this tailnet" >&2
      exit 1
    fi
    for last; do :; done; printf '%s' "$last" > "$state.on"
    hold enabled ;;
  "funnel --https=8443")
    hold off
    if [ -f "$state.fail_off" ]; then echo "access denied" >&2; exit 1; fi
    rm -f "$state.on" ;;
  "up "*)
    echo "To authenticate, visit https://login.tailscale.com/a/ledger"
    while [ ! -f "$state.in" ]; do sleep 0.2; done
    hold up
    touch "$state.up_done" ;;
esac
"""


def install_tailscale(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the fixture client first on PATH and let nothing leave this machine."""

    bin_dir.mkdir()
    for name, script in (("tailscale", _TAILSCALE), ("sudo", '#!/bin/sh\nexec "$@"\n')):
        (bin_dir / name).write_text(script)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
