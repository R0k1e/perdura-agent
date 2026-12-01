import { useMemo, useState } from "react";

type OrderEntry = Readonly<{ activity: number | null; position: number }>;
type RecentOrder<T> = Readonly<{
  items: readonly T[];
  identify: (item: T) => string;
  activityAt: (item: T) => number | null;
  entries: ReadonlyMap<string, OrderEntry>;
  ids: readonly string[];
}>;

function orderEntry(entries: ReadonlyMap<string, OrderEntry>, id: string): OrderEntry {
  const entry = entries.get(id);
  if (entry === undefined) throw new Error("Recent item order requires a current identity");
  return entry;
}

function updateOrder<T>(items: readonly T[], identify: (item: T) => string, activityAt: (item: T) => number | null, previous?: RecentOrder<T>): RecentOrder<T> {
  const entries = new Map(items.map((item, position) => [identify(item), { activity: activityAt(item), position }]));
  const compare = (leftId: string, rightId: string) => {
    const left = orderEntry(entries, leftId); const right = orderEntry(entries, rightId);
    if (left.activity === null && right.activity !== null) return 1;
    if (left.activity !== null && right.activity === null) return -1;
    if (left.activity !== null && right.activity !== null && left.activity !== right.activity) return right.activity - left.activity;
    return left.position - right.position;
  };
  if (previous === undefined) return { items, identify, activityAt, entries, ids: [...entries.keys()].sort(compare) };
  const changed = new Set<string>();
  for (const [id, entry] of entries) {
    const earlier = previous.entries.get(id);
    if (earlier === undefined || earlier.activity !== entry.activity) changed.add(id);
  }
  const removed = previous.ids.some((id) => !entries.has(id));
  const tiesMoved = previous.ids.some((id, index) => index > 0 && entries.has(id) && entries.has(previous.ids[index - 1]) && !changed.has(id) && !changed.has(previous.ids[index - 1]) && compare(previous.ids[index - 1], id) > 0);
  if (changed.size === 0 && !removed && !tiesMoved) return { items, identify, activityAt, entries, ids: previous.ids };
  const ids = previous.ids.filter((id) => entries.has(id) && !changed.has(id));
  const insert = (id: string, end = ids.length) => {
    const last = ids[end - 1];
    if (last === undefined || compare(last, id) <= 0) { ids.splice(end, 0, id); return; }
    let low = 0; let high = end;
    while (low < high) {
      const middle = Math.floor((low + high) / 2);
      if (compare(ids[middle], id) <= 0) low = middle + 1;
      else high = middle;
    }
    ids.splice(low, 0, id);
  };
  for (let index = 1; index < ids.length; index += 1) {
    if (compare(ids[index - 1], ids[index]) > 0) {
      const [id] = ids.splice(index, 1);
      insert(id, index);
    }
  }
  for (const id of changed) insert(id);
  return { items, identify, activityAt, entries, ids };
}

export function useRecentItems<T>(items: readonly T[], identify: (item: T) => string, activityAt: (item: T) => number | null): readonly T[] {
  const [stored, setStored] = useState(() => updateOrder(items, identify, activityAt));
  const sameOrdering = stored.identify === identify && stored.activityAt === activityAt;
  const order = stored.items === items && sameOrdering ? stored : updateOrder(items, identify, activityAt, sameOrdering ? stored : undefined);
  if (order !== stored) setStored(order);
  return useMemo(() => order.ids.map((id) => items[orderEntry(order.entries, id).position]), [items, order]);
}
