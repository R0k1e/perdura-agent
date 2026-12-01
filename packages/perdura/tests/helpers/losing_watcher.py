"""Drop delivery hints while retaining actual native startup and shutdown.

The OS resource still arms and closes normally. This deterministically models
lost notification delivery without fabricating readiness or leaking a watcher.
"""

import anyio
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotifications,
)


class LosingNativeNotifications(NativeNotifications):
    """Retain real OS resources but never deliver their hints to the binding."""

    async def receive(self) -> tuple[NativeNotificationHint, ...]:
        await anyio.sleep_forever()
        raise AssertionError("Lost-hint receiver resumed without cancellation")


__all__ = ["LosingNativeNotifications"]
