"""An isolated temporary Perdura Host for validation tooling.

Every Host runs from the repository checkout under ``env -i`` with a temporary
``HOME``, an explicit ``PATH`` holding ``uv`` and ``mise``, an explicit Task
environment cache and a failing keyring backend, so no real home, login,
Keychain item or Instance can be reached. It listens on an allocated loopback
port that is never the product default, and it never opens a browser.

The validation helper reaches the Host only through the public CLI (``provider set``,
``api-token path``, ``start``, ``export trajectory``), the HTTP planes and the
documented ``config.yml`` overlay, plus signals to the process group it
started itself.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO

import anyio
import httpx
import yaml
from anyio.abc import Process
from pydantic import BaseModel, ConfigDict, Field

PRODUCT_DEFAULT_PORT = 8420
KEYRING_BACKEND_ENV = "PYTHON_KEYRING_BACKEND"
FAILING_KEYRING_BACKEND = "keyring.backends.fail.Keyring"
TASK_ENVIRONMENT_CACHE_ENV = "PERDURA_TASK_ENVIRONMENT_CACHE_DIR"
UV_PYTHON_INSTALL_DIR_ENV = "UV_PYTHON_INSTALL_DIR"
_SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
_READY_SECONDS = 300.0
_STOP_SECONDS = 120.0
_CLI_SECONDS = 600.0
_READY_PROBE_INTERVAL_SECONDS = 0.25


class ProviderConfiguration(BaseModel):
    """The model a validation Host infers with.

    ``api_key_env`` names a variable of the harness's own environment. Its value
    is handed only to ``perdura provider set``, which stores it in the
    temporary Instance; it is never printed or written to results.
    ``effort`` is the reasoning effort ``perdura provider set --effort``
    records for the model; ``None`` leaves the model's own default.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    protocol: str = Field(min_length=1)
    model: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    api_base: str | None = None
    api_key_env: str | None = None
    effort: str | None = None

    def public_view(self) -> dict[str, str | None]:
        """What a result may state about the provider: no credential value."""

        return {
            "protocol": self.protocol,
            "model": self.model,
            "model_id": self.model_id,
            "api_base": self.api_base,
            "api_key_env": self.api_key_env,
            "effort": self.effort,
        }


class HostFailure(RuntimeError):
    """A Host this harness owns could not do what an experiment needs."""


def allocate_port() -> int:
    """An ephemeral loopback port, never the product default."""

    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = int(probe.getsockname()[1])
        if port != PRODUCT_DEFAULT_PORT:
            return port


def _required_executable(name: str) -> Path:
    found = shutil.which(name)
    if found is None:
        raise HostFailure(f"the harness needs `{name}` on PATH to start a Host")
    return Path(found).resolve()


def _uv_python_install_dir(uv: Path) -> str:
    completed = subprocess.run(
        (str(uv), "python", "dir"),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


class HostEnvironment(BaseModel):
    """The one stated environment every Host and CLI call of a run receives."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repository_root: Path
    uv: Path
    variables: dict[str, str]

    @classmethod
    def build(
        cls,
        *,
        repository_root: Path,
        home: Path,
        task_environment_cache: Path,
    ) -> HostEnvironment:
        uv = _required_executable("uv")
        mise = _required_executable("mise")
        path_entries: list[str] = []
        for entry in (str(uv.parent), str(mise.parent), *_SYSTEM_PATH):
            if entry not in path_entries:
                path_entries.append(entry)
        home.mkdir(parents=True, exist_ok=True)
        task_environment_cache.mkdir(parents=True, exist_ok=True)
        return cls(
            repository_root=repository_root,
            uv=uv,
            variables={
                "HOME": str(home),
                "PATH": os.pathsep.join(path_entries),
                TASK_ENVIRONMENT_CACHE_ENV: str(task_environment_cache),
                KEYRING_BACKEND_ENV: FAILING_KEYRING_BACKEND,
                # The interpreter the checkout's environment links to lives in
                # uv's managed install directory; a fresh HOME would hide it
                # from a Task environment seed.
                UV_PYTHON_INSTALL_DIR_ENV: _uv_python_install_dir(uv),
            },
        )

    def perdura_argv(self, instance_dir: Path, *arguments: str) -> list[str]:
        return [
            str(self.uv),
            "run",
            "--no-sync",
            "perdura",
            "--instance",
            str(instance_dir),
            *arguments,
        ]


def _scrubbed(text: str, secret: str | None) -> str:
    if secret:
        return text.replace(secret, "<redacted>")
    return text


class TemporaryHost:
    """One temporary Instance and the successive Host processes serving it."""

    def __init__(self, *, root: Path, environment: HostEnvironment) -> None:
        self.root = root
        self.instance_dir = root / "instance"
        self.environment = environment
        self.port = allocate_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.starts = 0
        self._process: Process | None = None
        self._log: IO[bytes] | None = None
        self._token: str | None = None

    @property
    def token(self) -> str:
        if self._token is None:
            raise HostFailure("the Instance API token has not been read yet")
        return self._token

    async def _cli(
        self,
        arguments: Sequence[str],
        *,
        extra: Mapping[str, str] | None = None,
        secret: str | None = None,
    ) -> str:
        environment = dict(self.environment.variables)
        if extra:
            environment.update(extra)
        with anyio.fail_after(_CLI_SECONDS):
            completed = await anyio.run_process(
                self.environment.perdura_argv(self.instance_dir, *arguments),
                cwd=self.environment.repository_root,
                env=environment,
                check=False,
            )
        stdout = completed.stdout.decode("utf-8", errors="replace")
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", errors="replace")
            raise HostFailure(
                f"perdura {arguments[0]} exited {completed.returncode}: "
                + _scrubbed(stderr[-2000:], secret)
            )
        return stdout

    def write_overlay(self, runtime_overlay: Mapping[str, object]) -> None:
        """Write the restart-required overlay, the same document prepare uses."""

        self.instance_dir.mkdir(parents=True, exist_ok=True)
        if not runtime_overlay:
            return
        (self.instance_dir / "config.yml").write_text(
            yaml.safe_dump({"runtime": dict(runtime_overlay)}, sort_keys=True),
            encoding="utf-8",
        )

    async def read_token(self) -> str:
        """Read the Instance API token through the public CLI."""

        token_path = json.loads(await self._cli(["api-token", "path"]))["path"]
        token = Path(token_path).read_text(encoding="utf-8").strip()
        if not token:
            raise HostFailure("the Instance API token is empty")
        self._token = token
        return token

    def import_prepared_instance(self, source: Path) -> None:
        """Copy one completed instance. The copy is independent of the source."""

        if self.instance_dir.exists() or self.instance_dir.is_symlink():
            raise HostFailure("the instance directory already exists")
        if source.is_symlink() or not source.is_dir():
            raise HostFailure("the prepared instance is not a real directory")
        shutil.copytree(source, self.instance_dir, symlinks=False)

    async def prepare(
        self,
        provider: ProviderConfiguration,
        runtime_overlay: Mapping[str, object],
    ) -> None:
        """Write the restart-required overlay and the model, before any start."""

        self.write_overlay(runtime_overlay)
        arguments = [
            "provider",
            "set",
            "--protocol",
            provider.protocol,
            "--model",
            provider.model,
            "--model-id",
            provider.model_id,
            "--default",
        ]
        if provider.api_base:
            arguments += ["--api-base", provider.api_base]
        if provider.effort:
            arguments += ["--effort", provider.effort]
        extra: dict[str, str] = {}
        secret: str | None = None
        if provider.api_key_env:
            secret = os.environ.get(provider.api_key_env)
            if not secret:
                raise HostFailure(
                    f"the provider credential variable {provider.api_key_env} is unset"
                )
            extra[provider.api_key_env] = secret
            arguments += ["--api-key-env", provider.api_key_env]
        await self._cli(arguments, extra=extra, secret=secret)
        await self.read_token()

    async def start(self) -> None:
        if self._process is not None:
            raise HostFailure("this Host is already running")
        self.starts += 1
        self._log = (self.root / f"host-{self.starts}.log").open("ab")
        self._process = await anyio.open_process(
            self.environment.perdura_argv(
                self.instance_dir,
                "start",
                "--no-open",
                "--port",
                str(self.port),
            ),
            cwd=self.environment.repository_root,
            env=dict(self.environment.variables),
            stdin=subprocess.DEVNULL,
            stdout=self._log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        await self._wait_ready()

    async def _wait_ready(self) -> None:
        process = self._require_process()
        async with httpx.AsyncClient(base_url=self.base_url, timeout=5.0) as client:
            with anyio.fail_after(_READY_SECONDS):
                while True:
                    if process.returncode is not None:
                        raise HostFailure(
                            f"the Host exited {process.returncode} before it was "
                            f"ready; see {self.root / f'host-{self.starts}.log'}"
                        )
                    try:
                        response = await client.get("/health")
                    except httpx.TransportError:
                        response = None
                    if response is not None and response.status_code == 200:
                        return
                    await anyio.sleep(_READY_PROBE_INTERVAL_SECONDS)

    def _require_process(self) -> Process:
        if self._process is None:
            raise HostFailure("this Host is not running")
        return self._process

    async def kill(self) -> None:
        """SIGKILL the whole process group this Host was started in."""

        process = self._require_process()
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        self._release()

    async def stop(self) -> None:
        """Ask the Host to shut down; kill its group if it outlives the bound."""

        process = self._process
        if process is None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        with anyio.move_on_after(_STOP_SECONDS) as scope:
            await process.wait()
        if scope.cancelled_caught:
            await self.kill()
            return
        self._release()

    def _release(self) -> None:
        self._process = None
        if self._log is not None:
            self._log.close()
            self._log = None
