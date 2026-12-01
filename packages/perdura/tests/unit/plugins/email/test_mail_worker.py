"""Cleanup failures stay observable without abandoning other owned clients."""

from loguru import logger
from perdura.plugins.builtin.email.mail_worker import MailConnectAttempt


def test_connect_cleanup_reports_failure_and_closes_remaining_clients() -> None:
    attempt = MailConnectAttempt(deadline_seconds=10)
    remaining: list[str] = []
    diagnostics: list[str] = []

    def failed() -> None:
        raise OSError("client close failed")

    attempt.opened(failed)
    attempt.opened(lambda: remaining.append("closed"))
    sink = logger.add(lambda message: diagnostics.append(str(message)))
    try:
        attempt.cancel()
    finally:
        logger.remove(sink)
    assert remaining == ["closed"]
    assert any("client close failed" in diagnostic for diagnostic in diagnostics)
