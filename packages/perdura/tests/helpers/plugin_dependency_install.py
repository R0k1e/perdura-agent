"""Shared test setup for Plugin dependency installation on real Hosts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import zipfile
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, distributions, version
from pathlib import Path
from subprocess import DEVNULL

import anyio
import anyio.abc
import httpx
import pytest
from fastapi import FastAPI
from perdura.abi.execution.syscall import (
    HostOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.gateway import GatewayProfile, gateway_profile_id
from perdura.abi.plugin.im_profile import IMPluginConfig, IMPluginProfileConfig
from perdura.abi.plugin.implementation import PluginImplementationLoadError
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    BrowserWorkspacePermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.contracts.dashboard.plugins import (
    DashboardPluginDependencyView,
    PluginDependencyState,
)
from perdura.infra.config.paths import instance_secrets_dir
from perdura.infra.persistence.instance.store_layout import instance_plugin_python_root
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.persistence.security.secrets.factory import build_secret_backend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.dependency_installation import PLUGIN_DEPENDENCIES_INSTALL
from perdura.infra.runtime.builtin_plugin_packages import (
    shipped_builtin_plugin_packages,
)
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_SETTLEMENT,
    OPERATION,
    ContextTransaction,
)
from perdura.kernel.instance.plugins import InstancePluginConfiguration
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    SecretBindingId,
    SecretName,
)
from perdura.primitive.logging import HOST_LOG_RELATIVE_PATH
from perdura.primitive.secrets import SecretBackendKind

from helpers.host_state import host_server_state
from helpers.http_app import http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment

RELEASED_V014 = (
    Path(__file__).parents[1]
    / "fixtures/persisted/released_step_work_1/three_steps/instance"
)
DUMMY_FEISHU_APP_ID = "cli_test_feishu_app"
_DUMMY_FEISHU_SECRET = "dummy-feishu-secret-value"  # pragma: allowlist secret

_OFFLINE_UV = """#!{python}
import os, re, sys, time
from pathlib import Path
if "--target" not in sys.argv:
    os.execv({uv!r}, [{uv!r}, *sys.argv[1:]])
here = Path(__file__).parent
with (here / "runs").open("a") as runs:
    runs.write("x")
if (here / "offline").exists():
    sys.exit("error: the package index cannot be reached")
root = Path(sys.argv[sys.argv.index("--target") + 1])
name, version = re.match(r"([\\w-]+)[^\\d]*([\\d.]+)", sys.argv[-1]).groups()
(root / "half.py").write_text("")
if (here / "held").exists():
    (here / "waiting").touch()
    while (here / "held").exists():
        time.sleep(0.02)
(root / "half.py").rename(root / "whole.py")
(root / f"{{name.replace('-', '_')}}.py").write_text("")
info = root / f"{{name.replace('-', '_')}}-{{version}}.dist-info"
info.mkdir()
(info / "METADATA").write_text(f"Metadata-Version: 2.1\\nName: {{name}}\\nVersion: {{version}}\\n")
"""

_BUILDER_MOD = (
    "class _B:\n"
    "  def __getattr__(self, _n): return lambda *a, **k: self\n"
    "  def build(self): return self\n"
    "def __getattr__(_n):\n"
    "  return type(_n, (), {'builder': staticmethod(lambda: _B()), 'success': lambda s: True, 'code': 0, 'msg': 'ok', 'data': None})\n"
)

_FAKE_PLAYWRIGHT_FILES: dict[str, str] = {
    "playwright/__init__.py": '__version__ = "1.63.0"\n',
    "playwright/__main__.py": (
        "import os, sys\nfrom pathlib import Path\n"
        "if sys.argv[1:] != ['install', 'chromium']: raise SystemExit(2)\n"
        "root = Path(os.environ['PLAYWRIGHT_BROWSERS_PATH'])\n"
        "root.mkdir(parents=True, exist_ok=True)\n"
        "exe = root / 'chromium-test-bin'\n"
        "exe.write_text('#!/bin/sh\\nexit 0\\n', encoding='utf-8')\n"
        "exe.chmod(0o755)\n"
    ),
    "playwright/sync_api.py": (
        "import os\nfrom contextlib import contextmanager\nfrom pathlib import Path\n"
        "class Error(Exception): pass\n"
        "class _Browser:\n  def close(self): return None\n"
        "class _Chromium:\n"
        "  @property\n"
        "  def executable_path(self):\n"
        "    return str(Path(os.environ['PLAYWRIGHT_BROWSERS_PATH']) / 'chromium-test-bin')\n"
        "  def launch(self, *, headless=True, timeout=0):\n"
        "    if not Path(self.executable_path).exists(): raise Error('missing')\n"
        "    return _Browser()\n"
        "class Playwright:\n  def __init__(self): self.chromium = _Chromium()\n"
        "@contextmanager\ndef sync_playwright(): yield Playwright()\n"
    ),
    "playwright/async_api.py": (
        "from contextlib import asynccontextmanager\n"
        "from playwright.sync_api import Error, Playwright\n"
        "@asynccontextmanager\nasync def async_playwright(): yield Playwright()\n"
    ),
}

_FAKE_LARK_FILES: dict[str, str] = {
    "lark_oapi/__init__.py": (
        "import json\nfrom enum import IntEnum\nfrom types import SimpleNamespace\n"
        "class LogLevel(IntEnum): DEBUG, INFO, WARNING, ERROR = 10, 20, 30, 40\n"
        "class _R:\n  def __init__(self, d=None): self.code, self.msg, self.data = 0, 'ok', d\n  def success(self): return True\n"
        "class _CB:\n  def __init__(self): self._a = self._s = ''\n"
        "  def app_id(self, v): self._a = v; return self\n  def app_secret(self, v): self._s = v; return self\n"
        "  def timeout(self, _v): return self\n  def log_level(self, _v): return self\n"
        "  def build(self): return SimpleNamespace(config=SimpleNamespace(domain='https://open.feishu.cn', app_id=self._a, app_secret=self._s),"
        " im=SimpleNamespace(v1=SimpleNamespace(chat=SimpleNamespace(get=lambda _r: _R(SimpleNamespace(name='Chat')), list=lambda _r: _R(SimpleNamespace(items=[]))),"
        " message=SimpleNamespace(create=lambda _r: _R(SimpleNamespace(message_id='om_1', chat_id='oc_1')), get=lambda _r: _R(SimpleNamespace(items=[]))))),"
        " contact=SimpleNamespace(v3=SimpleNamespace(user=SimpleNamespace(get=lambda _r: _R(SimpleNamespace(user=SimpleNamespace(name='User')))))),"
        " auth=SimpleNamespace(v3=SimpleNamespace(tenant_access_token=SimpleNamespace(internal=lambda _r: _R(SimpleNamespace())))))\n"
        "class Client:\n  @staticmethod\n  def builder(): return _CB()\n"
        "class _H:\n  def __init__(self, fn): self._fn = fn\n"
        "  def do_without_validation(self, p: bytes):\n"
        "    d = json.loads(p.decode()); ev = d.get('event', {}); sid = ev.get('sender', {}).get('sender_id', {}); m = ev.get('message', {})\n"
        "    if self._fn: self._fn(SimpleNamespace(header=SimpleNamespace(**d.get('header', {})), event=SimpleNamespace("
        "sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=sid.get('open_id', ''), user_id=sid.get('user_id', ''))),"
        " message=SimpleNamespace(message_id=m.get('message_id', ''), chat_id=m.get('chat_id', ''), chat_type=m.get('chat_type', 'p2p'),"
        " message_type=m.get('message_type', 'text'), content=m.get('content', '{}'), parent_id=m.get('parent_id', ''), mentions=[]))))\n"
        "class _DB:\n  def __init__(self): self._fn = None\n"
        "  def register_p2_im_message_receive_v1(self, fn): self._fn = fn; return self\n"
        "  def register_p2_card_action_trigger(self, _fn): return self\n  def build(self): return _H(self._fn)\n"
        "class EventDispatcherHandler:\n  @staticmethod\n  def builder(_k, _t): return _DB()\n"
    ),
    "lark_oapi/api/__init__.py": "",
    "lark_oapi/api/auth/__init__.py": "",
    "lark_oapi/api/auth/v3/__init__.py": _BUILDER_MOD,
    "lark_oapi/api/contact/__init__.py": "",
    "lark_oapi/api/contact/v3/__init__.py": _BUILDER_MOD,
    "lark_oapi/api/im/__init__.py": "",
    "lark_oapi/api/im/v1/__init__.py": _BUILDER_MOD,
    "lark_oapi/core/__init__.py": "",
    "lark_oapi/core/enum.py": (
        "class AccessTokenType: TENANT = 'tenant'\nclass HttpMethod: GET = 'GET'\n"
    ),
    "lark_oapi/core/http.py": (
        "import json\nfrom types import SimpleNamespace\n"
        "class Transport:\n  @staticmethod\n  async def aexecute(_c, _r, _o):\n"
        "    return SimpleNamespace(content=json.dumps({'code': 0, 'bot': {'open_id': 'ou_bot', 'app_name': 'Local Bot'}}))\n"
    ),
    "lark_oapi/core/model.py": (
        "class RequestOption:\n  tenant_access_token = ''\n"
        "class BaseRequest: pass\nclass Config: pass\n"
    ),
    "lark_oapi/core/token.py": "def verify(_c, _r, opt): opt.tenant_access_token = 'tok'\n",
    "lark_oapi/event/__init__.py": "",
    "lark_oapi/event/callback/__init__.py": "",
    "lark_oapi/event/callback/model/__init__.py": "",
    "lark_oapi/event/callback/model/p2_card_action_trigger.py": (
        "class P2CardActionTrigger: pass\nclass P2CardActionTriggerResponse: pass\n"
    ),
    "lark_oapi/ws/__init__.py": "",
    "lark_oapi/ws/const.py": "INTERNAL_ERROR, SYSTEM_BUSY = 500, 503\n",
    "lark_oapi/ws/exception.py": (
        "class ServerException(Exception):\n"
        "  def __init__(self, code, msg=''): super().__init__(msg); self.code, self.msg = code, msg\n"
    ),
    "lark_oapi/ws/client.py": (
        "import asyncio, json, os\nloop = None\n_select = None\n"
        "class Client:\n"
        "  def __init__(self, app_id, _secret, *, event_handler): self._app_id, self._h, self._r, self._w = app_id, event_handler, None, None\n"
        "  async def _connect(self):\n"
        "    h, p = os.environ['PERDURA_TEST_FEISHU_ADDR'].rsplit(':', 1)\n"
        "    self._r, self._w = await asyncio.open_connection(h, int(p))\n"
        "    self._w.write(json.dumps({'app_id': self._app_id}).encode() + b'\\n'); await self._w.drain()\n"
        "  async def _disconnect(self):\n"
        "    if self._w is not None:\n"
        "      self._w.close()\n      try: await self._w.wait_closed()\n      except OSError: pass\n"
        "  async def _recv(self):\n"
        "    while line := await self._r.readline():\n"
        "      f = json.loads(line.decode()); self._h.do_without_validation(json.dumps(f['payload']).encode())\n"
        "      self._w.write(json.dumps({'ack': f['event_id']}).encode() + b'\\n'); await self._w.drain()\n"
        "  def start(self):\n"
        "    a = loop or asyncio.get_event_loop(); a.run_until_complete(self._connect()); t = a.create_task(self._recv())\n"
        "    if _select is not None: a.run_until_complete(_select()); t.cancel()\n    else: a.run_until_complete(t)\n"
    ),
}


def plugin_manifest(name: str) -> PluginManifest:
    return next(
        pkg.manifest
        for pkg in shipped_builtin_plugin_packages()
        if pkg.manifest.name == name
    )


def write_offline_uv(tools: Path) -> Path:
    if not tools.exists():
        tools.mkdir(parents=True)
        uv = tools / "uv"
        uv.write_text(_OFFLINE_UV.format(python=sys.executable, uv=shutil.which("uv")))
        uv.chmod(0o755)
        (tools / "runs").touch()
    return tools


def offline_uv_installer(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This process runs without the optional SDKs, and `uv` installs offline.

    The SDKs are installed beside the tests, so an account would load its own
    and connect to its vendor.
    """

    tools = write_offline_uv(root.parent / "tools")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
    monkeypatch.setattr(sys, "path", list(sys.path))

    def installed(package: str) -> str:
        if package not in {"lark-oapi", "playwright"}:
            return version(package)
        for found in distributions(
            name=package, path=[str(instance_plugin_python_root(root))]
        ):
            return found.version
        raise PackageNotFoundError(package)

    def missing_sdk(*_args: object, **_kwargs: object) -> object:
        raise PluginImplementationLoadError(
            plugin=PluginName("feishu"),
            module="live_adapter",
            cause="lark-oapi missing",
        )

    monkeypatch.setattr(
        "perdura.infra.plugin.validation_rules.distribution_version", installed
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.gateway.im_adapter_coordinator.build_restored_im_adapter",
        missing_sdk,
    )
    return tools


def dependency_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="http://perdura.test",
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {http_app_token(app)}"},
    )


async def ask_dependency(
    client: httpx.AsyncClient, plugin: str = "feishu", action: str = ""
) -> DashboardPluginDependencyView:
    path = f"/ui-api/v1/plugins/{plugin}/{plugin_manifest(plugin).version}/dependencies"
    response = (
        await client.post(
            f"{path}/{action}", headers={"Idempotency-Key": os.urandom(8).hex()}
        )
        if action
        else await client.get(path)
    )
    assert response.status_code == 200, response.text
    return DashboardPluginDependencyView.model_validate_json(response.content)


async def wait_until_install_settled(
    client: httpx.AsyncClient, plugin: str = "feishu"
) -> DashboardPluginDependencyView:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            view = await ask_dependency(client, plugin)
            if view.state is not PluginDependencyState.INSTALLING:
                return view
            await anyio.sleep(0.02)


async def wait_until(predicate: Callable[[], bool]) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not predicate():
            await anyio.sleep(0.02)


async def personal_install_rows(
    app: FastAPI, client: httpx.AsyncClient
) -> tuple[tuple[NativeOperationRecord, ...], int, int]:
    contexts = host_server_state(app).services.runtime.contexts
    personal = await client.get("/ui-api/v1/personal-context")
    context_id = ContextId(personal.json()["context_id"])
    return await contexts.read(
        context_id,
        lambda rows: (
            tuple(
                op
                for op in rows.all(OPERATION)
                if op.request.name == PLUGIN_DEPENDENCIES_INSTALL
            ),
            len(rows.all(CODE_RUN_CLAIM)),
            len(rows.all(CODE_RUN_SETTLEMENT)),
        ),
    )


def _build_wheel(
    directory: Path, *, name: str, version_str: str, files: dict[str, str]
) -> Path:
    dist = name.replace("-", "_")
    wheel_path = directory / f"{dist}-{version_str}-py3-none-any.whl"
    dist_info = f"{dist}-{version_str}.dist-info"
    entries: dict[str, bytes] = {k: v.encode("utf-8") for k, v in files.items()}
    entries[f"{dist_info}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version_str}\n"
    ).encode()
    entries[f"{dist_info}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: perdura-test\n"
        b"Root-Is-Purelib: true\nTag: py3-none-any\n"
    )
    lines = [
        f"{p},sha256={urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b'=').decode()},{len(raw)}"
        for p, raw in sorted(entries.items())
    ]
    lines.append(f"{dist_info}/RECORD,,")
    entries[f"{dist_info}/RECORD"] = ("\n".join(lines) + "\n").encode()
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, raw in sorted(entries.items()):
            archive.writestr(path, raw)
    return wheel_path


def build_no_extras_wheelhouse(root: Path) -> tuple[Path, Path]:
    """Create a verified Python venv without `lark-oapi`/`playwright` and local wheels."""

    venv_dir = root / "no-extras-venv"
    py_tag = f"python{sys.version_info.major}.{sys.version_info.minor}"
    bin_dir, site_dir = venv_dir / "bin", venv_dir / "lib" / py_tag / "site-packages"
    bin_dir.mkdir(parents=True)
    site_dir.mkdir(parents=True)
    shutil.copy2(Path(sys.prefix) / "pyvenv.cfg", venv_dir / "pyvenv.cfg")
    python_path = bin_dir / "python"
    python_path.symlink_to(Path(sys.executable).resolve())
    for entry in (Path(sys.prefix) / "lib" / py_tag / "site-packages").iterdir():
        if entry.name in {"lark_oapi", "playwright"} or entry.name.startswith(
            ("lark_oapi-", "playwright-")
        ):
            continue
        (site_dir / entry.name).symlink_to(entry)

    async def verify_absent() -> None:
        probe = (
            "import importlib.metadata, importlib.util, perdura\n"
            "assert importlib.util.find_spec('lark_oapi') is None\n"
            "assert importlib.util.find_spec('playwright') is None\n"
            "for pkg in ('lark-oapi', 'playwright'):\n"
            "  try:\n    importlib.metadata.version(pkg)\n"
            "  except importlib.metadata.PackageNotFoundError:\n    pass\n"
            "  else:\n    raise AssertionError(pkg)\n"
        )
        env = subprocess_environment()
        env.pop("PYTHONPATH", None)
        res = await anyio.run_process(
            [str(python_path), "-c", probe], env=env, check=False
        )
        assert res.returncode == 0, res.stderr.decode("utf-8", errors="replace")

    anyio.run(verify_absent)
    wheelhouse = root / "wheelhouse"
    wheelhouse.mkdir()
    _build_wheel(
        wheelhouse, name="lark-oapi", version_str="1.7.1", files=_FAKE_LARK_FILES
    )
    _build_wheel(
        wheelhouse,
        name="playwright",
        version_str="1.63.0",
        files=_FAKE_PLAYWRIGHT_FILES,
    )
    return python_path, wheelhouse


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def personal_context_db(instance_dir: Path) -> Path:
    dbs = sorted((instance_dir / "contexts").glob("*/domain.db"))
    assert dbs, f"no domain.db under {instance_dir / 'contexts'}"
    return dbs[0]


def _put_v014_record(
    db: sqlite3.Connection, partition: str, key: str, payload_json: str
) -> None:
    digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    db.execute(
        "INSERT OR REPLACE INTO actor_state_record "
        "(partition, record_key, ordinal, payload_json, payload_sha256, last_changed_position) "
        "VALUES (?, ?, 0, ?, ?, 1)",
        (partition, key, payload_json, digest),
    )


def seed_v014_feishu_store(dest: Path, *, enabled: bool = True) -> None:
    seed_v014_account_store(
        dest,
        "feishu",
        fields={"app_id": DUMMY_FEISHU_APP_ID},
        secrets={"app_secret": _DUMMY_FEISHU_SECRET},
        enabled=enabled,
    )


def seed_v014_account_store(
    dest: Path,
    platform: str,
    *,
    fields: dict[str, str],
    secrets: dict[str, str],
    enabled: bool = True,
) -> None:
    """A stored Instance with one account of `platform`, called main."""

    shutil.copytree(RELEASED_V014, dest)
    secret_refs = {
        field: OpaqueSecretRef(name=f"{platform}-main-{field.replace('_', '-')}")
        for field in secrets
    }
    backend = SecretOperationBackend(
        build_secret_backend(SecretBackendKind.LOCAL, instance_secrets_dir(dest))
    )
    secret_bindings = [
        InstanceSecretBinding(
            name=SecretName(ref.name),
            binding_identity=SecretBindingId(f"instance:{ref.name}"),
            revision=backend.set(
                CommandId(f"cmd-v014-{ref.name}"),
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.INSTANCE,
                    owner_id=str(LOCAL_INSTANCE_ID),
                    name=ref.name,
                ),
                secrets[field],
            ),
        )
        for field, ref in secret_refs.items()
    ]
    db = sqlite3.connect(dest / "_instance" / "db" / "domain.db")
    try:
        row = db.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'instance.plugin_binding' AND record_key = ?",
            (platform,),
        ).fetchone()
        assert row is not None
        digest = PluginContentDigest(json.loads(row[0])["content_digest"])
        profile = IMPluginProfileConfig(
            name="main",
            enabled=enabled,
            fields=dict(fields),
            secret_refs=secret_refs,
        )
        plugin_config = InstancePluginConfiguration(
            name=PluginName(platform),
            config=ValidatedPluginConfig(
                content_digest=digest,
                values=IMPluginConfig(profiles=(profile,)).model_dump(mode="json"),
            ),
            configuration_message_id=MessageId(f"msg-v014-{platform}-config"),
        )
        gateway = GatewayProfile(
            profile_id=gateway_profile_id(IMProfileOwner.instance(), platform, "main"),
            owner=IMProfileOwner.instance(),
            platform=platform,
            connection_name="main",
        )
        for binding in secret_bindings:
            _put_v014_record(
                db,
                "instance.settings_secret_binding",
                str(binding.name),
                binding.model_dump_json(),
            )
        _put_v014_record(
            db,
            "instance.plugin_configuration",
            platform,
            plugin_config.model_dump_json(),
        )
        _put_v014_record(
            db,
            "instance.gateway_profile",
            str(gateway.profile_id),
            gateway.model_dump_json(),
        )
        db.commit()
    finally:
        db.close()


def seed_v014_browser_store(dest: Path, *, evidence: str) -> None:
    shutil.copytree(RELEASED_V014, dest)
    db = sqlite3.connect(personal_context_db(dest))
    try:
        meta = db.execute(
            "SELECT payload_json FROM actor_state_record WHERE partition = 'context.metadata'"
        ).fetchone()
        assert meta is not None
        context_id = ContextId(json.loads(meta[0])["context_id"])
        if evidence == "permission":
            rule = ObjectPermissionRule(
                id="perm-v014-browser",
                object=BrowserWorkspacePermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    context_id=context_id,
                    profile_identity="default",
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=context_id,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
            _put_v014_record(
                db, "context.permission_rule", rule.id, rule.model_dump_json()
            )
        else:
            now = OccurredAt(1798090127.0)
            op = NativeOperationRecord(
                operation_id=OperationId("op-v014-browser-create"),
                context_id=context_id,
                run_id=None,
                origin=HostOperationOrigin(),
                request=SyscallRequest(
                    name=SyscallName("browser.create"),
                    arguments={"session": "default"},
                    result_authority=MessageAuthority.RUNTIME,
                ),
                request_message_id=MessageId("msg-v014-browser-op"),
                phase=OperationPhase.SETTLED,
                outcome=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value={}),
                requested_at=now,
                terminal_at=now,
                terminal_message_id=MessageId("msg-v014-browser-op-done"),
                deadline_at=None,
                host_handle_source_operation_id=None,
            )
            _put_v014_record(
                db, "context.operation", str(op.operation_id), op.model_dump_json()
            )
        db.commit()
    finally:
        db.close()


def stored_install_operations(instance_dir: Path) -> list[NativeOperationRecord]:
    db = sqlite3.connect(personal_context_db(instance_dir))
    try:
        rows = db.execute("SELECT body FROM object WHERE kind = 'operation'").fetchall()
    finally:
        db.close()
    return [
        record
        for (body,) in rows
        if (
            record := NativeOperationRecord.model_validate_json(
                unpack_record_payload(body)
            )
        ).request.name
        == PLUGIN_DEPENDENCIES_INSTALL
    ]


def put_operation(db_path: Path, op: NativeOperationRecord) -> None:
    db = sqlite3.connect(db_path)
    try:
        ContextTransaction(SQLiteRows(db, LogPosition(1)), LogPosition(1)).put(op)
        db.commit()
    finally:
        db.close()


class LocalFakeFeishuServer:
    def __init__(self) -> None:
        self.port = 0
        self.pending: list[tuple[str, dict[str, object]]] = []
        self.acked: list[str] = []
        self.connected_apps: list[str] = []
        self.acked_event = asyncio.Event()
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        assert self._server.sockets
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def close(self) -> None:
        for writer in list(self._writers):
            writer.close()
        self._writers.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def enqueue_text_message(self, event_id: str, text: str) -> None:
        self.pending.append(
            (
                event_id,
                {
                    "schema": "2.0",
                    "header": {
                        "event_type": "im.message.receive_v1",
                        "event_id": event_id,
                    },
                    "event": {
                        "sender": {"sender_id": {"open_id": "ou_test_user"}},
                        "message": {
                            "message_id": event_id,
                            "chat_id": "oc_test_chat",
                            "chat_type": "p2p",
                            "message_type": "text",
                            "content": json.dumps({"text": text}),
                        },
                    },
                },
            )
        )

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.append(writer)
        try:
            hello = await reader.readline()
            if not hello:
                return
            self.connected_apps.append(
                str(json.loads(hello.decode()).get("app_id", ""))
            )
            for event_id, payload in list(self.pending):
                if event_id not in self.acked:
                    writer.write(
                        json.dumps({"event_id": event_id, "payload": payload}).encode()
                        + b"\n"
                    )
                    await writer.drain()
            while line := await reader.readline():
                acked_id = json.loads(line.decode()).get("ack")
                if isinstance(acked_id, str):
                    self.acked.append(acked_id)
                    self.acked_event.set()
        except OSError:
            return
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            writer.close()


class SubprocessHost:
    def __init__(
        self, *, process: anyio.abc.Process, port: int, instance_dir: Path
    ) -> None:
        self.process = process
        self.base_url = f"http://127.0.0.1:{port}"
        self.instance_dir = instance_dir

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {InstanceApiToken(self.instance_dir).read()}"}

    def read_log(self) -> str:
        path = self.instance_dir / HOST_LOG_RELATIVE_PATH
        return (
            path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        )

    async def wait_healthy(self, client: httpx.AsyncClient) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                assert self.process.returncode is None, (
                    f"exited={self.process.returncode} log={self.read_log()[-1500:]}"
                )
                try:
                    if (await client.get(f"{self.base_url}/health")).status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await anyio.sleep(0.05)

    async def get_dependency(
        self, client: httpx.AsyncClient, plugin: str
    ) -> DashboardPluginDependencyView:
        res = await client.get(
            f"{self.base_url}/ui-api/v1/plugins/{plugin}/{plugin_manifest(plugin).version}/dependencies",
            headers=self.headers(),
        )
        assert res.status_code == 200, res.text
        return DashboardPluginDependencyView.model_validate_json(res.content)

    async def wait_dependency_state(
        self, client: httpx.AsyncClient, plugin: str, wanted: set[PluginDependencyState]
    ) -> DashboardPluginDependencyView:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                assert self.process.returncode is None, (
                    f"exited={self.process.returncode} log={self.read_log()[-1500:]}"
                )
                try:
                    view = await self.get_dependency(client, plugin)
                    if view.state in wanted:
                        return view
                except (httpx.HTTPError, OSError, AssertionError):
                    pass
                await anyio.sleep(0.05)

    async def stop(self) -> int:
        if self.process.stdin is not None:
            await self.process.stdin.aclose()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            return int(await self.process.wait())


def no_extras_env(
    python_path: Path,
    *,
    find_links: Path,
    browsers_path: Path,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    uv_bin = shutil.which("uv")
    assert uv_bin is not None
    parts = [str(python_path.parent), str(Path(uv_bin).parent)]
    for part in os.environ.get("PATH", "").split(os.pathsep):
        if part and part not in parts and part != str(Path(sys.executable).parent):
            parts.append(part)
    env = subprocess_environment(
        PATH=os.pathsep.join(parts),
        VIRTUAL_ENV=str(python_path.parent.parent),
        UV_NO_INDEX="1",
        UV_OFFLINE="1",
        UV_NO_CACHE="1",
        UV_FIND_LINKS=str(find_links),
        PLAYWRIGHT_BROWSERS_PATH=str(browsers_path),
    )
    env.pop("PYTHONPATH", None)
    if extra_env:
        env.update(extra_env)
    return env


@asynccontextmanager
async def run_real_host(
    python_path: Path,
    instance_dir: Path,
    *,
    find_links: Path,
    browsers_path: Path,
    extra_env: dict[str, str] | None = None,
) -> AsyncIterator[SubprocessHost]:
    port = free_port()
    env = no_extras_env(
        python_path,
        find_links=find_links,
        browsers_path=browsers_path,
        extra_env=extra_env,
    )
    async with await anyio.open_process(
        [
            str(python_path),
            "-m",
            "perdura",
            "--instance",
            str(instance_dir),
            "start",
            "--no-open",
            "--stop-on-stdin-eof",
            "--port",
            str(port),
        ],
        stdout=DEVNULL,
        stderr=DEVNULL,
        env=env,
    ) as process:
        host = SubprocessHost(process=process, port=port, instance_dir=instance_dir)
        try:
            yield host
        finally:
            if process.returncode is None:
                if process.stdin is not None:
                    await process.stdin.aclose()
                with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await process.wait()
                if process.returncode is None:
                    process.kill()
                    await process.wait()
