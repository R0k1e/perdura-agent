"""Receive the owned platform bootstrap view before releasing Task startup."""

from __future__ import annotations

import array
import fcntl
import os
import socket
import stat
import struct
import sys
from contextlib import ExitStack
from dataclasses import dataclass, field

import psutil
from loguru import logger
from perdura.infra.process.managed_process import ManagedProcess, ManagedProcessKind
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.infra.process.protocol import BrokerProcessId
from perdura.infra.runtime.sandbox.isolated_bootstrap import (
    LINUX_VIEW_EXPORT,
    ROOT_VIEW_EXPORT,
    VIEW_EXPORT_ACK,
)

_NS_GET_NSTYPE = 0xB703
_CLONE_NEWNS = 0x00020000
_CLONE_NEWUSER = 0x10000000


class _DescriptorLease:
    def __init__(self, descriptors: tuple[int, ...]) -> None:
        self.closed = False
        self._release = ExitStack()
        for descriptor in descriptors:
            self._release.callback(os.close, descriptor)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._release.close()


@dataclass(frozen=True)
class LinuxNamespaceView:
    """Kernel-typed namespaces exported by the authenticated Linux sender."""

    user_namespace: int
    mount_namespace: int


@dataclass(frozen=True)
class MacOSHostView:
    """The shared Host view reached through the private owned-spawn endpoint."""

    spawn_id: BrokerProcessId


@dataclass(frozen=True)
class BootstrapViewObservation:
    """Owned kernel observations, not a HOST/TASK mapping or policy proof."""

    sender: ProcessIdentity
    spawn: ProcessIdentity
    spawn_id: BrokerProcessId
    user_namespace: int | None
    mount_namespace: int | None
    root: int
    _lease: _DescriptorLease = field(repr=False, compare=False)

    @property
    def platform_view(self) -> LinuxNamespaceView | MacOSHostView:
        if self.user_namespace is not None and self.mount_namespace is not None:
            return LinuxNamespaceView(self.user_namespace, self.mount_namespace)
        if self.user_namespace is None and self.mount_namespace is None:
            return MacOSHostView(self.spawn_id)
        raise PermissionError("Bootstrap namespace observation is incomplete")

    def require_current(self) -> None:
        reason: str | None = None
        if self._lease.closed:
            reason = "descriptor_lease_closed"
        elif capture_process_identity(self.spawn.pid) != self.spawn:
            reason = "spawn_identity_changed"
        elif capture_process_identity(self.sender.pid) != self.sender:
            reason = "sender_identity_changed"
        elif not process_identity_still_alive(self.spawn):
            reason = "spawn_not_alive"
        elif not process_identity_still_alive(self.sender):
            reason = "sender_not_alive"
        if reason is not None:
            logger.warning(
                "[bootstrap.view] observation rejected reason={} spawn_id={} "
                "spawn_pid={} sender_pid={}",
                reason,
                self.spawn_id,
                self.spawn.pid,
                self.sender.pid,
            )
            raise PermissionError(
                "Bootstrap observation no longer belongs to its spawn"
            )
        # A released observation must not be usable for sealing or ACK.
        for descriptor in (self.user_namespace, self.mount_namespace, self.root):
            if descriptor is not None:
                os.fstat(descriptor)

    def close(self) -> None:
        self._lease.close()


# The macOS default of 8 KiB costs a large message two thousand wakeups on each
# side; past this size a 16 MiB message gets no faster.
_CHANNEL_BUFFER_BYTES = 256 * 1024


def bootstrap_view_channel() -> tuple[socket.socket, socket.socket]:
    """Create the private spawn channel, enabling Linux credentials early.

    It has no address, so only the spawned process holds the other end. After
    the view is acknowledged it carries every message between the two.
    """
    receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        for endpoint in (receiver, sender):
            for direction in (socket.SO_SNDBUF, socket.SO_RCVBUF):
                endpoint.setsockopt(socket.SOL_SOCKET, direction, _CHANNEL_BUFFER_BYTES)
        if sys.platform == "linux":
            receiver.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    except BaseException:
        receiver.close()
        sender.close()
        raise
    return receiver, sender


def receive_bootstrap_view(
    channel: socket.socket, *, process: ManagedProcess
) -> BootstrapViewObservation:
    """Receive without ACK; the owner must first verify its binding intent.

    Linux identifies the sender by credentials and the actual spawn's kernel
    ancestry. A nested bwrap child can create its own session, so a
    process-group comparison cannot establish or reject this relationship.
    macOS uses the private broker endpoint inherited only by its owned spawn;
    it exports before any Task startup and claims no Linux namespace isolation.
    No sender-provided PID, path or namespace label is trusted.
    The caller owns the timeout and must keep the child alive through sealing.
    """
    if sys.platform not in ("linux", "darwin"):
        raise RuntimeError("Native bootstrap observations require Linux or macOS")
    if process.kind is not ManagedProcessKind.AGENT_BOOTSTRAP:
        raise PermissionError("Bootstrap observation requires its actual spawn owner")
    descriptors: list[int] = []
    try:
        payload, ancillary, flags, _ = channel.recvmsg(
            len(LINUX_VIEW_EXPORT) + 1,
            socket.CMSG_SPACE(3 * array.array("i").itemsize)
            + socket.CMSG_SPACE(struct.calcsize("3i")),
            getattr(socket, "MSG_CMSG_CLOEXEC", 0),
        )
        credentials: list[tuple[int, int, int]] = []
        invalid_ancillary = False
        for level, kind, data in ancillary:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                received = array.array("i")
                received.frombytes(data[: len(data) - len(data) % received.itemsize])
                descriptors.extend(received)
            elif sys.platform == "linux" and (level, kind) == (
                socket.SOL_SOCKET,
                socket.SCM_CREDENTIALS,
            ):
                if len(data) != struct.calcsize("3i"):
                    invalid_ancillary = True
                else:
                    credentials.append(struct.unpack("3i", data))
            else:
                invalid_ancillary = True
        if invalid_ancillary:
            raise ValueError("Unexpected bootstrap ancillary message")
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise ValueError("Truncated bootstrap observation")
        # At the end of a stream Linux still attaches empty credentials.
        if not payload and not descriptors:
            raise ConnectionResetError(
                "Bootstrap exporter closed before sending a view"
            )
        spawn = process.identity
        if spawn is None:
            raise PermissionError(
                "Bootstrap observation requires its actual spawn owner"
            )
        if sys.platform == "darwin":
            # The broker gives this private endpoint only to this owned spawn;
            # sealed -I -S bootstrap exports before importing Task code. macOS
            # has one Host filesystem view, without Linux namespace claims.
            if payload != ROOT_VIEW_EXPORT or len(descriptors) != 1 or credentials:
                raise ValueError("Invalid macOS bootstrap observation")
            root = descriptors[0]
            os.set_inheritable(root, False)
            if not stat.S_ISDIR(os.fstat(root).st_mode):
                raise ValueError("Bootstrap root is not a directory")
            lease = _DescriptorLease(tuple(descriptors))
            observation = BootstrapViewObservation(
                spawn, spawn, process.process_id, None, None, root, lease
            )
            descriptors.clear()
            try:
                observation.require_current()
            except BaseException:
                observation.close()
                raise
            return observation
        if payload != LINUX_VIEW_EXPORT or len(descriptors) != 3:
            raise ValueError("Invalid bootstrap observation shape")
        if len(credentials) != 1:
            raise ValueError("Bootstrap observation lacks unique kernel credentials")
        sender_pid, _, _ = credentials[0]
        sender = capture_process_identity(sender_pid)
        if capture_process_identity(spawn.pid) != spawn or sender is None:
            raise PermissionError("Bootstrap observation belongs to another spawn")
        try:
            if sender != spawn and spawn not in tuple(
                capture_process_identity(parent.pid)
                for parent in psutil.Process(sender.pid).parents()
            ):
                raise PermissionError("Bootstrap sender is not a child of its spawn")
        except (psutil.NoSuchProcess, psutil.AccessDenied) as error:
            raise PermissionError("Bootstrap sender ancestry is unavailable") from error
        user_namespace, mount_namespace, root = descriptors
        if (
            fcntl.ioctl(user_namespace, _NS_GET_NSTYPE) != _CLONE_NEWUSER
            or fcntl.ioctl(mount_namespace, _NS_GET_NSTYPE) != _CLONE_NEWNS
            or not stat.S_ISDIR(os.fstat(root).st_mode)
        ):
            raise ValueError(
                "Bootstrap observation has invalid kernel descriptor types"
            )
        lease = _DescriptorLease(tuple(descriptors))
        observation = BootstrapViewObservation(
            sender,
            spawn,
            process.process_id,
            user_namespace,
            mount_namespace,
            root,
            lease,
        )
        descriptors.clear()
        try:
            observation.require_current()
        except BaseException:
            observation.close()
            raise
        return observation
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def acknowledge_bootstrap_view(
    channel: socket.socket, observation: BootstrapViewObservation
) -> None:
    """Release startup only after the caller has sealed its execution artifact."""
    observation.require_current()
    if channel.send(VIEW_EXPORT_ACK) != len(VIEW_EXPORT_ACK):
        raise RuntimeError("Bootstrap observation acknowledgement failed")
