"""An observation body is rendered once and never changed while its turn is retained.

Stdout/`show` produced in Step N cannot appear on Step N (the code has not
run yet). They are rendered in full on the first Step that can see them and
every later request that retains that turn carries the same bytes, whatever
the body's size (OBS-001, an-observation-is-never-rewritten). A snapshot
recorded at contract version 16 or earlier still folds to a ledger pointer from
Step N+2, so its Full Context is what the Provider received (OBS-003).
"""

from __future__ import annotations
