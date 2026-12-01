import { notifyManager, type QueryClient } from "@tanstack/react-query";
import { act } from "react";
import { expect, vi } from "vitest";

/**
 * Options for a `vi.waitFor` that waits for the page to show an observed state.
 *
 * The wait ends as soon as the assertion holds; the timeout is only a backstop
 * for a page that never gets there. Vitest's one-second default is too short on
 * a loaded machine, where a poll's answers can take longer to commit.
 */
export const untilObserved = { timeout: 30_000, interval: 20 } as const;

/**
 * Wait until every read and write the client started has answered and the
 * page has rendered the answers.
 *
 * It ends on that state, not after a fixed pause. Each turn is queued behind
 * the client's own pending notifications, so the components they update have
 * rendered; a read that rendering starts, such as one that depends on an
 * answer, is waited for in turn.
 */
export async function untilSettled(client: QueryClient): Promise<void> {
  const idle = () => client.isFetching() === 0 && client.isMutating() === 0;
  do {
    await act(async () => {
      await vi.waitFor(() => expect(idle()).toBe(true), untilObserved);
      await new Promise<void>((resolve) => { notifyManager.schedule(resolve); });
    });
  } while (!idle());
}
