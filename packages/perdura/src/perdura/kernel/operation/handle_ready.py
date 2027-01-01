"""The name of the Message that says an asynchronous Handle is ready."""

from perdura.abi.notice.message_name import parse_message_name

HANDLE_READY = parse_message_name("handle.ready")

__all__ = ["HANDLE_READY"]
