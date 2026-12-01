"""Remote SDK transport, resolved only when a command connects."""

from pathlib import Path

from perdura.infra.persistence.security.api_token import (
    InstanceApiToken,
    read_api_token_file,
)
from perdura.sdk import Client


def connect_remote_client(
    base_url: str, *, token_file: Path | None, instance_root: Path
):
    token = (
        InstanceApiToken(instance_root).read()
        if token_file is None
        else read_api_token_file(token_file)
    )
    return Client.connect(base_url, token=token)
