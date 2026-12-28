"""Choose the entries and lengths of the next sealed block."""

from collections.abc import Callable

Block = tuple[tuple[int, int], ...]


def choose_tail(
    sizes: tuple[int, ...],
    messages: tuple[int, ...],
    step: tuple[int, ...],
    *,
    sealed: int,
    room: int,
    limit: int,
    reset: bool,
    notice: Callable[[int], int],
) -> Block:
    """Fit the work first, then the newest suffix or the entire addition."""
    messages = tuple(sorted(messages))
    needed = sum(min(1000, sizes[i]) for i in (*messages, *step))
    if reset and len(messages) > 1 and needed > limit:
        while len(messages) > 1 and needed + notice(messages[0]) > limit:
            needed -= min(1000, sizes[messages[0]])
            messages = messages[1:]
        limit -= notice(messages[0])
    groups = [group for group in (messages, step) if group]
    available = max(0, min(limit, max(room * 3 // 4 if reset else room, needed)))
    chosen: dict[int, int] = {}
    for n, group in enumerate(sorted(groups, key=lambda g: sum(sizes[i] for i in g))):
        share = available // (len(groups) - n)
        if reset:
            share = min(share, max(needed, room * 3 // 8))
        for j, index in enumerate(sorted(group, key=sizes.__getitem__)):
            length = min(sizes[index], share // (len(group) - j))
            chosen[index] = length
            share -= length
            available -= length
    for index in range(len(sizes) - 1, sealed - 1, -1):
        if index in chosen:
            continue
        if reset and sizes[index] > available and chosen:
            break
        chosen[index] = min(sizes[index], max(0, available))
        available -= chosen[index]
    return tuple(sorted(chosen.items()))
