set shell := ["bash", "-cu"]

# Explicit, potentially online preparation. Checks only consume its artifacts.
prepare:
    mise exec -- uv sync --locked --all-extras --dev
    mise exec -- uv run --no-sync python tools/perdura_development/scripts/prepare_worktree.py --worktree .

# Recipes delegate to the existing validation authority and preserve its result.
targeted +targets:
    mise exec -- uv run --no-project --no-sync --no-python-downloads python tools/perdura_development/scripts/validation/prepared_environment.py materialize
    mise exec -- uv run --no-sync python tools/perdura_development/scripts/prepare_worktree.py --worktree . --check
    mise exec -- uv run --no-sync python tools/perdura_development/scripts/validation/test_gate.py targeted {{ targets }}

static:
    mise exec -- uv run --no-project --no-sync --no-python-downloads python tools/perdura_development/scripts/validation/prepared_environment.py materialize
    mise exec -- uv run --no-sync python tools/perdura_development/scripts/prepare_worktree.py --worktree . --check
    mise exec -- uv run --no-sync python tools/perdura_development/scripts/validation/test_gate.py static

performance:
    mise exec -- uv run --no-sync python tools/perdura_development/scripts/benchmarks/run_performance.py
