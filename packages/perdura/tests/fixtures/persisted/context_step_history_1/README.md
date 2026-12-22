# Step-era Context stores

Two single-Context stores written by the Step runtime's `helpers/aging_context.py`
at producer commit `fa2c075c8245f7ae513059b6fd5f64ddd6d30a53`, through a real
ContextActor on SQLite. Both are generation 5. The capture script is
reproduced below; it ran against the producer commit's sources.

- `held_steps/domain.db`: two timer wakes, each read in one decided Step that
  returns. Every current Step keeps its execution record, as revision 2 kept it.
- `failed_backlog/domain.db`: one decided wake that returns, then four wakes
  that fail before reading. Every settled execution keeps the deliveries
  carried into it, as stores before revision 2 kept them.

```python
async def held_steps(root):
    with patch("perdura.kernel.context.state.step_is_executing", lambda *_: True):
        async with open_aging_context(root) as context:
            await context.read_wake("first", decided=True)
            await context.read_wake("second", decided=True)


async def failed_backlog(root):
    with patch(
        "perdura.kernel.context.reduced_message.release_ended_run_carries",
        lambda state, run_id: state,
    ):
        async with open_aging_context(root) as context:
            await context.read_wake("settled", decided=True)
            for index in range(4):
                await context.failing_wake(f"failing-{index}")
```

Upgrade tests copy a store, rewrite it to the earlier revision they test, and
upgrade it with the current code.
