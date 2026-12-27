"""The visible part of a growing tail between Maintenance endings."""

from random import Random

from perdura.kernel.context.context_sections import ContextEntry
from perdura.kernel.execution.inference_prompt import entry_chars, render_tail
from perdura.kernel.execution.tail_room import choose_tail


def test_tail_across_publications_and_refusals() -> None:
    rng = Random(20261227)
    for window in (8000, 16000, 32000, 64000, 100000, 200000):
        budget = 3 * (window - min(window // 2, 32000))
        entries: list[ContextEntry] = []
        prefix = b""
        sealed = used = 0
        blocks = ()
        fixed = budget // 2
        room = budget - fixed
        growth = 0
        for turn in range(180):
            count = rng.randint(1, 3)
            first = len(entries)
            messages = tuple(range(first, first + count))
            step = (first + count, first + count + 1)
            for i in (*messages, *step):
                size = rng.choice((80, 280, 700, 1500, rng.randrange(2000, 190000)))
                entries.append(
                    ContextEntry(
                        id=f"e_{turn}_{i}",
                        kind="message" if i in messages else "code",
                        text=f"from the person:\n{i} ".ljust(size, "x"),
                        sources=(f"m_{i}",),
                    )
                )
            sizes = tuple(map(entry_chars, entries))
            added = sum(sizes[first:])
            state = rng.randrange(0, min(500, room // 8))
            crossing = bool(prefix) and used + added + state > room
            reset = crossing or not prefix or turn % 40 == 0
            if crossing:
                assert growth + added + state >= room // 4
            if reset:
                if rng.choice((True, False)):
                    cut = rng.randrange(first + 1)
                    entries = entries[cut:]
                    sizes = sizes[cut:]
                    messages = tuple(i - cut for i in messages)
                    step = tuple(i - cut for i in step)
                    fixed = rng.randrange(budget // 4, budget // 2)
                room = budget - fixed - state
                prefix = b""
                blocks = ()
                used = sealed = growth = 0
            else:
                growth += added
            chosen = choose_tail(
                sizes,
                messages,
                step,
                sealed=sealed,
                room=room - used,
                limit=room - used,
                reset=reset,
            )
            shown = dict(chosen)
            blocks = (*blocks, chosen)
            rendered, omitted = render_tail(tuple(entries), blocks)
            if reset:
                assert omitted == tuple(
                    e.id for i, e in enumerate(entries) if i not in shown
                )
                if omitted:
                    line = rendered[0]
                    assert str(len(omitted)) in line and "me.context.tail" in line
                    assert omitted[0] in line and omitted[-1] in line
                assert sum(shown.values()) <= max(
                    room * 3 // 4, sum(min(1000, sizes[i]) for i in (*messages, *step))
                )
            else:
                assert set(shown) == set(range(sealed, len(entries)))
            before = prefix
            prefix = "\n".join(rendered).encode()
            assert prefix.startswith(before)
            for i in (*messages, *step):
                assert entries[i].text[:30].encode() in prefix
                if sizes[i] <= 1000:
                    assert entries[i].text.encode() in prefix
                elif shown[i] < sizes[i]:
                    assert (
                        f"me.history(refs=['{entries[i].sources[0]}'])".encode()
                        in prefix
                    )
            used += sum(shown.values())
            assert used <= room
            assert len(prefix) + fixed <= budget
            sealed = len(entries)
