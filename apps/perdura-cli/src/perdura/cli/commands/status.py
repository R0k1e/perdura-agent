"""``perdura status`` CLI adapter."""

from perdura.cli.compositions import CLI_VERSION, RUN_STATUS
from perdura.cli.context import CliDependencies


def resolve_cli_version(dependencies: CliDependencies) -> str:
    return dependencies.compositions.resolve(CLI_VERSION)()


def run_status(dependencies: CliDependencies, *, port: int, json_output: bool) -> int:
    return dependencies.compositions.resolve(RUN_STATUS)(
        port=port, json_output=json_output
    )


__all__ = ["resolve_cli_version", "run_status"]
