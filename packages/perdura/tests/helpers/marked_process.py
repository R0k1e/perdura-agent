"""Tell the process of a CodeRun from the process of a later one.

A process id does not: under bubblewrap each sandbox has its own PID
namespace, so the code process has the same id in all of them. A mark on an
imported module is not part of the namespace a Context keeps, so only the
process that set it has it.
"""

from __future__ import annotations

MARK_THIS_PROCESS = "import sys\nsys.marked_by_test = True\n"

# One expression, so that a program can use it inside a larger one.
IS_THE_MARKED_PROCESS = "hasattr(__import__('sys'), 'marked_by_test')"
