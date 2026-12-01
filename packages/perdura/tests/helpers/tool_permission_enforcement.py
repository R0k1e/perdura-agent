"""Lookup helpers for runtime operation registrations."""

from collections.abc import Sequence

from perdura.abi.plugin.host_ports import KernelOperationRegistration


def registration_of(
    registrations: Sequence[KernelOperationRegistration],
    name: str,
) -> KernelOperationRegistration:
    """The one registration named *name*, or a located `StopIteration`."""

    return next(
        registration for registration in registrations if registration.name == name
    )


__all__ = ["registration_of"]
