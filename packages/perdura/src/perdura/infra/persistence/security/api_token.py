"""Owner-only Instance operator credential creation and atomic rotation."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
from base64 import urlsafe_b64encode
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from time import monotonic

from perdura.infra.persistence.instance.store_layout import (
    instance_api_token_lock_path,
    instance_api_token_path,
    instance_dashboard_devices_path,
)
from perdura.primitive.durable_io import make_directories

_OWNER_ONLY = 0o600
_TOKEN_BYTES = 32
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}\Z", re.ASCII)
_DEVICE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{22}\Z", re.ASCII)
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_SIGN_IN_CODE_LIFETIME_SECONDS = 60
_PAIRING_CODE_LIFETIME_SECONDS = 600
_MAX_PENDING_CODES = 128
_MAX_PENDING_PAIRINGS = 32
_PAIRING_RATE_LIMIT = 10
_PAIRING_RATE_WINDOW_SECONDS = 60.0
_DISPLAY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # pragma: allowlist secret
_DEVICE_COOKIE_PURPOSE = b"perdura.dashboard.device.v1"


class PairingBeginStatus(StrEnum):
    PENDING = "pending"
    INVALID = "invalid"
    RATE_LIMITED = "rate_limited"


@dataclass(frozen=True)
class DashboardPairingAdmission:
    pairing_id: str
    display_code: str
    user_agent: str
    source_address: str
    expires_at: float
    label: str
    created_at: str
    last_seen_at: str
    session: bytes | None = None

    @property
    def expires_in_seconds(self) -> float:
        return max(0, self.expires_at - monotonic())


@dataclass(frozen=True)
class DashboardDeviceRecord:
    device_id: str
    label: str
    created_at: str
    user_agent: str
    last_seen_at: str


def _device_label(user_agent: str) -> str:
    platforms = (
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Android", "Android"),
        ("Macintosh", "Mac"),
        ("Windows", "Windows"),
        ("Linux", "Linux"),
    )
    browsers = (
        ("Edg", "Edge"),
        ("OPR/", "Opera"),
        ("CriOS/", "Chrome"),
        ("Chrome/", "Chrome"),
        ("FxiOS/", "Firefox"),
        ("Firefox/", "Firefox"),
        ("Safari/", "Safari"),
    )
    platform = next(
        (label for marker, label in platforms if marker in user_agent), "Device"
    )
    browser = next(
        (label for marker, label in browsers if marker in user_agent), "Browser"
    )
    return f"{platform} · {browser}"


def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _validate_owner_file(descriptor: int) -> None:
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != _OWNER_ONLY
        or metadata.st_nlink != 1
    ):
        raise ValueError("The API credential must be an owner-only regular file.")


def _read_token(descriptor: int) -> str:
    _validate_owner_file(descriptor)
    encoded = os.read(descriptor, 128)
    try:
        token = encoded.decode("ascii").removesuffix("\n")
    except UnicodeDecodeError:
        raise ValueError("The API credential format is invalid.") from None
    if _TOKEN_PATTERN.fullmatch(token) is None:
        raise ValueError("The API credential format is invalid.")
    return token


def read_api_token_file(path: Path) -> str:
    """Read an explicitly selected owner credential without following symlinks."""

    descriptor = os.open(path, _READ_FLAGS)
    try:
        return _read_token(descriptor)
    finally:
        os.close(descriptor)


class InstanceApiToken:
    def __init__(self, store_root: Path) -> None:
        self._mutation_guard: Callable[[], None] | None = None
        resolved_root = store_root.expanduser().resolve(strict=False)
        self._path = instance_api_token_path(resolved_root)
        self._lock_path = instance_api_token_lock_path(resolved_root)
        self._devices_path = instance_dashboard_devices_path(resolved_root)
        self._credentials: tuple[bytes, bytes] | None = None
        self._codes: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._pairing_codes: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._pending: OrderedDict[str, DashboardPairingAdmission] = OrderedDict()
        self._devices: OrderedDict[str, DashboardDeviceRecord] = OrderedDict()
        self._pairing_attempts: dict[str, list[float]] = {}
        self._codes_lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def ensure(self) -> str:
        """Join concurrent acquisition and return one fully published credential."""

        with self._publication_lock() as directory:
            try:
                token = self._read_at(directory)
            except FileNotFoundError:
                token = self._publish(directory)
            self._load_credentials(token)
            return token

    def read(self) -> str:
        """Read the current credential; absence raises FileNotFoundError."""

        directory = self._open_directory()
        try:
            return self._read_at(directory)
        finally:
            os.close(directory)

    def rotate(self) -> str:
        """Publish the replacement before admitting it in this Host authority."""

        with self._publication_lock() as directory:
            try:
                self._read_at(directory)
            except FileNotFoundError:
                pass
            token = self._publish(directory)
            self._write_devices(OrderedDict())
            self._load_credentials(token)
            return token

    def _load_credentials(self, token: str) -> None:
        credential = token.encode("ascii")
        session = urlsafe_b64encode(
            hmac.digest(credential, b"perdura.dashboard.session.v1", hashlib.sha256)
        ).rstrip(b"=")
        with self._codes_lock:
            self._credentials = (credential, session)
            self._codes.clear()
            self._pairing_codes.clear()
            self._pending.clear()
            self._pairing_attempts.clear()
            self._devices = self._read_devices()

    def _device_session(self, device_id: str, session: bytes) -> str:
        material = urlsafe_b64encode(
            hmac.digest(
                session,
                _DEVICE_COOKIE_PURPOSE + device_id.encode("ascii"),
                hashlib.sha256,
            )
        ).rstrip(b"=")
        return f"{device_id}.{material.decode('ascii')}"

    def _read_devices(self) -> OrderedDict[str, DashboardDeviceRecord]:
        try:
            payload = json.loads(self._devices_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError, UnicodeDecodeError):
            return OrderedDict()
        if not isinstance(payload, dict):
            return OrderedDict()
        rows = payload.get("devices")
        if not isinstance(rows, list):
            return OrderedDict()
        devices: OrderedDict[str, DashboardDeviceRecord] = OrderedDict()
        for row in rows:
            if not isinstance(row, dict):
                continue
            device_id = row.get("device_id")
            label = row.get("label")
            created_at = row.get("created_at")
            user_agent = row.get("user_agent")
            last_seen_at = row.get("last_seen_at")
            if (
                not isinstance(device_id, str)
                or _DEVICE_ID_PATTERN.fullmatch(device_id) is None
                or not isinstance(label, str)
                or not isinstance(created_at, str)
                or not isinstance(user_agent, str)
            ):
                continue
            devices[device_id] = DashboardDeviceRecord(
                device_id=device_id,
                label=_device_label(user_agent) if last_seen_at is None else label,
                created_at=created_at,
                user_agent=user_agent,
                last_seen_at=last_seen_at
                if isinstance(last_seen_at, str)
                else created_at,
            )
        return devices

    def _write_devices(self, devices: OrderedDict[str, DashboardDeviceRecord]) -> None:
        if self._mutation_guard is not None:
            self._mutation_guard()
        make_directories(self._devices_path.parent)
        body = json.dumps(
            {
                "devices": [
                    {
                        "device_id": device.device_id,
                        "label": device.label,
                        "created_at": device.created_at,
                        "user_agent": device.user_agent,
                        "last_seen_at": device.last_seen_at,
                    }
                    for device in devices.values()
                ]
            },
            separators=(",", ":"),
        )
        temporary = self._devices_path.with_name(
            f".dashboard-devices.{secrets.token_hex(8)}.tmp"
        )
        temporary.write_text(body, encoding="utf-8")
        os.chmod(temporary, _OWNER_ONLY)
        temporary.replace(self._devices_path)

    def verify(self, candidate: str, *, dashboard_session: bool = False) -> bool:
        credentials = self._credentials
        if credentials is None:
            raise ValueError("The Instance API credential has not been loaded.")
        if not dashboard_session:
            if len(candidate) != 43:
                return False
            return secrets.compare_digest(credentials[0], candidate.encode("utf-8"))
        device_id, separator, _material = candidate.partition(".")
        if separator:
            if _DEVICE_ID_PATTERN.fullmatch(device_id) is None:
                return False
            expected = self._device_session(device_id, credentials[1])
            admitted = device_id in self._devices
            matched = secrets.compare_digest(
                expected.encode("ascii"), candidate.encode("utf-8")
            )
            if admitted and matched:
                with self._codes_lock:
                    device = self._devices.get(device_id)
                    if device is None:
                        return False
                    self._devices[device_id] = replace(device, last_seen_at=_now())
                return True
            return False
        if len(candidate) != 43:
            return False
        return secrets.compare_digest(credentials[1], candidate.encode("utf-8"))

    def dashboard_device(self, candidate: str) -> DashboardDeviceRecord | None:
        """Resolve a verified device session through the credential authority."""
        if not self.verify(candidate, dashboard_session=True):
            return None
        device_id, separator, _material = candidate.partition(".")
        return self._devices.get(device_id) if separator else None

    def issue_dashboard_code(self) -> str:
        with self._codes_lock:
            credentials = self._credentials
            if credentials is None:
                raise ValueError("The Instance API credential has not been loaded.")
            code = secrets.token_urlsafe(_TOKEN_BYTES)
            self._codes[code] = (
                monotonic() + _SIGN_IN_CODE_LIFETIME_SECONDS,
                credentials[1],
            )
            if len(self._codes) > _MAX_PENDING_CODES:
                self._codes.popitem(last=False)
            return code

    def exchange_dashboard_code(self, code: str) -> str | None:
        with self._codes_lock:
            issued = self._codes.pop(code, None)
            if issued is None or monotonic() >= issued[0]:
                return None
            return issued[1].decode("ascii")

    def _display_code(self) -> str:
        return "".join(secrets.choice(_DISPLAY_CODE_ALPHABET) for _ in range(4))

    def issue_pairing_code(self) -> tuple[str, str]:
        with self._codes_lock:
            if self._credentials is None:
                raise ValueError("The Instance API credential has not been loaded.")
            now = monotonic()
            expired = [
                key
                for key, (expires, _display) in self._pairing_codes.items()
                if now >= expires
            ]
            for key in expired:
                del self._pairing_codes[key]
            code = secrets.token_urlsafe(_TOKEN_BYTES)
            display = self._display_code()
            self._pairing_codes[code] = (now + _PAIRING_CODE_LIFETIME_SECONDS, display)
            if len(self._pairing_codes) > _MAX_PENDING_CODES:
                self._pairing_codes.popitem(last=False)
            return code, display

    def current_pairing(self) -> tuple[str, str] | None:
        with self._codes_lock:
            now = monotonic()
            for code, (expires, display) in reversed(self._pairing_codes.items()):
                if now < expires:
                    return code, display
            return None

    def begin_pairing(
        self,
        code: str,
        *,
        user_agent: str,
        source_address: str,
    ) -> tuple[PairingBeginStatus, DashboardPairingAdmission | None]:
        with self._codes_lock:
            now = monotonic()
            attempts = [
                stamp
                for stamp in self._pairing_attempts.get(source_address, ())
                if now - stamp < _PAIRING_RATE_WINDOW_SECONDS
            ]
            attempts.append(now)
            self._pairing_attempts[source_address] = attempts
            if len(attempts) > _PAIRING_RATE_LIMIT:
                return PairingBeginStatus.RATE_LIMITED, None
            issued = self._pairing_codes.pop(code, None)
            if issued is None or now >= issued[0]:
                return PairingBeginStatus.INVALID, None
            pairing_id = secrets.token_urlsafe(16)
            admission = DashboardPairingAdmission(
                pairing_id=pairing_id,
                display_code=issued[1],
                user_agent=user_agent,
                source_address=source_address,
                expires_at=issued[0],
                label=_device_label(user_agent),
                created_at=_now(),
                last_seen_at=_now(),
            )
            self._pending[pairing_id] = admission
            if len(self._pending) > _MAX_PENDING_PAIRINGS:
                self._pending.popitem(last=False)
            return PairingBeginStatus.PENDING, admission

    def pending_admissions(self) -> tuple[DashboardPairingAdmission, ...]:
        with self._codes_lock:
            now = monotonic()
            live = tuple(
                admission
                for admission in self._pending.values()
                if now < admission.expires_at and admission.session is None
            )
            return live

    def allow_pairing(self, pairing_id: str) -> DashboardDeviceRecord | None:
        with self._codes_lock:
            credentials = self._credentials
            if credentials is None:
                raise ValueError("The Instance API credential has not been loaded.")
            admission = self._pending.get(pairing_id)
            now = monotonic()
            if (
                admission is None
                or now >= admission.expires_at
                or admission.session is not None
            ):
                return None
            device_id = secrets.token_urlsafe(16)
            device = DashboardDeviceRecord(
                device_id=device_id,
                label=admission.label,
                created_at=_now(),
                last_seen_at=_now(),
                user_agent=admission.user_agent,
            )
            devices = OrderedDict(self._devices)
            devices[device_id] = device
            self._write_devices(devices)
            self._devices = devices
            cookie = self._device_session(device_id, credentials[1]).encode("ascii")
            self._pending[pairing_id] = replace(admission, session=cookie)
            return device

    def deny_pairing(self, pairing_id: str) -> bool:
        with self._codes_lock:
            return self._pending.pop(pairing_id, None) is not None

    def poll_pairing(self, pairing_id: str) -> str | DashboardPairingAdmission | None:
        """Return cookie material, the pending admission, or None when refused."""

        with self._codes_lock:
            admission = self._pending.get(pairing_id)
            if admission is None or monotonic() >= admission.expires_at:
                return None
            if admission.session is None:
                observed = replace(admission, last_seen_at=_now())
                self._pending[pairing_id] = observed
                return observed
            return admission.session.decode("ascii")

    def list_devices(self) -> tuple[DashboardDeviceRecord, ...]:
        with self._codes_lock:
            return tuple(self._devices.values())

    def flush_devices(self) -> None:
        """Retain observed activity at the Host shutdown boundary."""
        with self._codes_lock:
            self._write_devices(self._devices)

    def bind_mutation_guard(self, guard: Callable[[], None]) -> None:
        self._mutation_guard = guard

    def rename_device(self, device_id: str, label: str) -> bool:
        with self._codes_lock:
            device = self._devices.get(device_id)
            if device is None:
                return False
            devices = OrderedDict(self._devices)
            devices[device_id] = replace(device, label=label)
            self._write_devices(devices)
            self._devices = devices
            return True

    def revoke_device(self, device_id: str) -> bool:
        with self._codes_lock:
            if device_id not in self._devices:
                return False
            devices = OrderedDict(self._devices)
            del devices[device_id]
            self._write_devices(devices)
            self._devices = devices
            return True

    def _open_directory(self) -> int:
        descriptor = os.open(
            self._path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        if os.fstat(descriptor).st_uid != os.getuid():
            os.close(descriptor)
            raise ValueError("The API credential directory must belong to its owner.")
        return descriptor

    @contextmanager
    def _publication_lock(self) -> Iterator[int]:
        if self._mutation_guard is not None:
            self._mutation_guard()
        make_directories(self._path.parent)
        directory = self._open_directory()
        try:
            try:
                lock_descriptor = os.open(
                    self._lock_path.name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
                    _OWNER_ONLY,
                    dir_fd=directory,
                )
            except FileExistsError:
                lock_descriptor = os.open(
                    self._lock_path.name,
                    os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
            try:
                _validate_owner_file(lock_descriptor)
                fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
                try:
                    yield directory
                finally:
                    fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
            finally:
                os.close(lock_descriptor)
        finally:
            os.close(directory)

    def _read_at(self, directory: int) -> str:
        descriptor = os.open(self._path.name, _READ_FLAGS, dir_fd=directory)
        try:
            return _read_token(descriptor)
        finally:
            os.close(descriptor)

    def _publish(self, directory: int) -> str:
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        temporary_name = f".api-token.{secrets.token_hex(12)}.tmp"
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            _OWNER_ONLY,
            dir_fd=directory,
        )
        try:
            try:
                os.fchmod(descriptor, _OWNER_ONLY)
                with os.fdopen(descriptor, "wb", closefd=False) as stream:
                    stream.write(token.encode("ascii"))
                    stream.flush()
                    os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(
                temporary_name,
                self._path.name,
                src_dir_fd=directory,
                dst_dir_fd=directory,
            )
            os.fsync(directory)
        finally:
            try:
                os.unlink(temporary_name, dir_fd=directory)
            except FileNotFoundError:
                pass
        return token


__all__ = [
    "DashboardDeviceRecord",
    "DashboardPairingAdmission",
    "InstanceApiToken",
    "PairingBeginStatus",
    "read_api_token_file",
]
