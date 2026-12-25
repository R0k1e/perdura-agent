"""Canonical Job event Messages and state reducer."""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name

EVENT_SUBSCRIPTION_REGISTERED = parse_message_name("event.subscription_registered")
EVENT_SUBSCRIPTION_UPDATED = parse_message_name("event.subscription_updated")
EVENT_SUBSCRIPTION_CANCELLED = parse_message_name("event.subscription_cancelled")
EVENT_SUBSCRIPTION_RESUMED = parse_message_name("event.subscription_resumed")
EVENT_FIRED = parse_message_name("event.fired")
EVENT_SOURCE_CONDITION_FAILED = parse_message_name("event.source_condition_failed")
EVENT_TIMER_MISSED = parse_message_name("event.timer_missed")


__all__ = [
    "EVENT_FIRED",
    "EVENT_SOURCE_CONDITION_FAILED",
    "EVENT_SUBSCRIPTION_CANCELLED",
    "EVENT_SUBSCRIPTION_REGISTERED",
    "EVENT_SUBSCRIPTION_RESUMED",
    "EVENT_SUBSCRIPTION_UPDATED",
    "EVENT_TIMER_MISSED",
]
