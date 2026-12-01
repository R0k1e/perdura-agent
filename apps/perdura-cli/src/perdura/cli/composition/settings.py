"""Read the same exact-current settings snapshot used by provider inspection."""

from __future__ import annotations

from perdura.cli.composition.state_snapshot import read_instance_state
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.infra.config.paths import resolve_perdura_paths


def read_instance_settings() -> int:
    state = read_instance_state(resolve_perdura_paths().instance_dir)
    print(state.settings.model_dump_json(indent=2), file=protocol_stdout())
    return 0
