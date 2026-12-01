"""Sandbox-side entropy bridge for agent-code deterministic entropy.

Once per step, the sandbox fetches an entropy pool through the ordinary
``entropy.bytes`` syscall and stores it on ``ctx.entropy_pool``. The host owns
recorded outcome resolution; the sandbox owns no durable operation state.

During agent-code execution, ``os.urandom`` and ``random``'s entropy source
(``random._urandom``) are monkeypatched (in ``patches.py``) to draw
synchronously from this pool via ``take_entropy_bytes`` instead of touching
real entropy. ``os.getrandom`` is patched only on interpreters that natively
expose it. Outside ``ctx.in_agent_exec``, those guarded Python functions
delegate to their original real entropy functions. C libraries and sandbox
infrastructure also keep access to real ``getrandom`` when the platform has
it, plus ``/dev/urandom``, so startup/import cannot abort before agent code
runs.

A step that draws more entropy than the pool holds fails closed
(``EntropyPoolExhausted``) rather than silently falling back to unrecorded
entropy.
"""

from __future__ import annotations

import base64
import random

from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import sys_call
from perdura.infra.runtime.sandbox.syscall_result import validate_syscall_result_object

_DEFAULT_ENTROPY_POOL_BYTES = 4096
_SEED_BYTES = 32


class EntropyPoolExhausted(RuntimeError):
    """A step drew more entropy than its recorded per-step pool provided.

    Raised by ``take_entropy_bytes`` instead of falling back to real,
    unrecorded entropy: the step fails closed and is reported like any other
    step exception, with no unrecorded external effect.
    """

    def __init__(self, *, step_id: str, requested: int, remaining: int) -> None:
        self.step_id = step_id
        self.requested = requested
        self.remaining = remaining
        super().__init__(
            "[entropy_bridge] recorded entropy pool exhausted: "
            f"step_id={step_id!r} requested={requested} bytes but only "
            f"{remaining} remain. Refusing to fall back to unrecorded host "
            "entropy — increase SecurityConfig.entropy_pool_bytes if this step "
            "legitimately needs more entropy."
        )


def _decode_entropy_result(result: object) -> bytes:
    data = validate_syscall_result_object(result, context="entropy.bytes result")
    encoded = data.get("data_b64")
    if not isinstance(encoded, str):
        raise TypeError(
            "[entropy_bridge] entropy.bytes result missing string 'data_b64': "
            f"got {data!r}"
        )
    return base64.b64decode(encoded, validate=True)


async def refill_entropy_pool(ctx: SandboxProcessContext) -> None:
    """Fetch a fresh recorded entropy pool for the current step.

    Must be called exactly once per step, before the step's code executes and
    after ``ctx.begin_step_identity`` (the call_id derives from
    ``ctx.current_step_id``). The first ``_SEED_BYTES`` of the pool
    deterministically reseed ``random``'s default global instance (undoing the
    real-entropy seed it received at interpreter/module-import time, which
    would otherwise depend on interpreter initialization);
    the remainder backs patched Python entropy reads for the rest of the step
    via ``take_entropy_bytes``.
    """
    pool_size_raw = ctx.patch.get("entropy_pool_bytes", _DEFAULT_ENTROPY_POOL_BYTES)
    pool_size = int(pool_size_raw) if pool_size_raw else _DEFAULT_ENTROPY_POOL_BYTES
    if pool_size <= _SEED_BYTES:
        raise ValueError(
            "[entropy_bridge] entropy_pool_bytes must be > "
            f"{_SEED_BYTES} (reseed budget), got {pool_size}"
        )
    result = await sys_call(ctx, "entropy.bytes", {"n": pool_size})
    pool = _decode_entropy_result(result)
    ctx.entropy_pool = pool
    ctx.entropy_offset = 0
    seed_bytes = take_entropy_bytes(ctx, _SEED_BYTES)
    random.seed(a=int.from_bytes(seed_bytes, "big"))


def take_entropy_bytes(ctx: SandboxProcessContext, n: int) -> bytes:
    """Synchronously pop ``n`` bytes from the current step's recorded pool.

    Backs the patched ``os.urandom``/optional ``os.getrandom``/``random._urandom``
    (see ``patches._install_entropy_patches``). Raises
    ``EntropyPoolExhausted`` if fewer than ``n`` bytes remain rather than
    reading real entropy.
    """
    if n < 0:
        raise ValueError(
            f"[entropy_bridge] take_entropy_bytes: n must be >= 0, got {n}"
        )
    available = len(ctx.entropy_pool) - ctx.entropy_offset
    if n > available:
        step_id = ctx.current_step_id
        if step_id is None:
            raise RuntimeError(
                "[entropy_bridge] take_entropy_bytes: current_step_id is missing"
            )
        raise EntropyPoolExhausted(
            step_id=str(step_id), requested=n, remaining=available
        )
    start = ctx.entropy_offset
    end = start + n
    ctx.entropy_offset = end
    return ctx.entropy_pool[start:end]


__all__ = [
    "EntropyPoolExhausted",
    "refill_entropy_pool",
    "take_entropy_bytes",
]
