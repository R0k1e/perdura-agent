import { useRef } from "react";
import type { UseQueryResult } from "@tanstack/react-query";

type ReadState<T> = Pick<UseQueryResult<T>, "data" | "error" | "isError" | "isPending" | "errorUpdatedAt">;

/** A read as a surface states it: what it holds, its failure, and whether it is still a first load. */
export type HeldRead<T> = Readonly<{ data: T | undefined; error: unknown; isError: boolean; isPending: boolean }>;

type Held = { errorUpdatedAt: number; error: unknown } | null;

function held<T>(query: ReadState<T>, last: Held): { read: HeldRead<T>; last: Held } {
  if (query.isError) return { read: query, last: { errorUpdatedAt: query.errorUpdatedAt, error: query.error } };
  if (!query.isPending) return { read: query, last: null };
  // A refetch of a read that failed and holds no data starts from pending in
  // react-query; the read keeps its failure until the refetch answers.
  // A failure newer than the one last shown was answered between renders.
  if (last !== null && query.errorUpdatedAt !== 0 && query.errorUpdatedAt >= last.errorUpdatedAt) {
    return { read: { data: query.data, error: last.error, isError: true, isPending: false }, last };
  }
  return { read: query, last: null };
}

/**
 * One read that holds still across refetches: a failed read without data
 * stays failed while it is fetched again, rather than turning back into a
 * first load and back on every poll.
 */
export function useHeldRead<T>(query: ReadState<T>): HeldRead<T> {
  const last = useRef<Held>(null);
  const next = held(query, last.current);
  last.current = next.last;
  return next.read;
}

/** The same rule for a list of reads whose length follows its inputs. */
export function useHeldReads<T>(queries: readonly ReadState<T>[]): HeldRead<T>[] {
  const last = useRef<Held[]>([]);
  const next = queries.map((query, index) => held(query, last.current[index] ?? null));
  last.current = next.map(item => item.last);
  return next.map(item => item.read);
}
