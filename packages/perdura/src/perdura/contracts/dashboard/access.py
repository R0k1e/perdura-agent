"""Cross-boundary dashboard access constants.

The port default is shared by the CLI options and the runtime's environment
fallback. Keeping one declaration means a change cannot land in only one of
them, which is how three separate literals came to disagree before.
"""

from __future__ import annotations

DEFAULT_DASHBOARD_PORT = 8420

__all__ = ["DEFAULT_DASHBOARD_PORT"]
