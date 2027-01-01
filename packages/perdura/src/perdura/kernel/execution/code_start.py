"""Why code's process cannot start now, in words for its Agent."""


class CodeCannotStart(Exception):
    """Code's process cannot start now, and the text tells its Agent why."""


__all__ = ["CodeCannotStart"]
