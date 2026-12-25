import { describe, expect, it, vi } from "vitest";
import {
  flattenChannelActivityPages,
  flattenChannelMessagePages,
  indexChannelMessages,
  liveChannelMessagesNotServed,
  overlayChannelMessages,
  receiveLiveChannelMessage,
} from "./channelMessagePagination";
import type {
  ChannelMessageViewOutput,
  DashboardChannelActivityItemOutput,
  ChannelMessagePageOutput,
} from "@/generated/ui/schemas";

const DEMO_CURSOR_PREFIX = "demo:";

// Serves the shape `messages_for_channel` serves, newest-first within the page
// included: a fixture that handed out oldest-first pages would let a consumer
// that misreads the real order pass every test it has.
function paginateDemoChannelMessages(
  messages: readonly ChannelMessageViewOutput[],
  cursor: string | null,
  limit: number,
): ChannelMessagePageOutput {
  const start = decodeDemoCursor(cursor);
  const end = Math.max(messages.length - start, 0);
  const begin = Math.max(end - limit, 0);
  const pageMessages = messages.slice(begin, end).reverse();
  const nextIndex = start + pageMessages.length;
  return {
    messages: pageMessages,
    has_more: nextIndex < messages.length,
    next_cursor: nextIndex < messages.length ? `${DEMO_CURSOR_PREFIX}${nextIndex}` : null,
    stream_cursor: "ml1.MA",
  };
}


function decodeDemoCursor(cursor: string | null): number {
  if (cursor === null) {
    return 0;
  }
  if (!cursor.startsWith(DEMO_CURSOR_PREFIX)) {
    return 0;
  }
  const start = Number(cursor.slice(DEMO_CURSOR_PREFIX.length));
  return Number.isInteger(start) && start >= 0 ? start : 0;
}


function message(messageId: string, createdAt: number): ChannelMessageViewOutput {
  return {
    channel: "channel",
    observation_position: 1,
    message_id: messageId,
    meta: {
      name: "communication.message_posted",
      origin: null,
      sender_endpoint_id: "task:planner",
      sender_name: "Planner",
      sender_is_user: false,
      sender_identity: {
        endpoint_id: "task:planner",
        endpoint_kind: "task",
        display_name: "Planner",
        transport_label: null,
        avatar_label: "PL",
        is_user: false,
        is_operator: false,
      },
    },
    data: { kind: "text", text: "ready" },
    attachments: [],
    inference_inbox_deliveries: [],
    created_at: createdAt,
  };
}

const messages: ChannelMessageViewOutput[] = [
  message("m-1", 1),
  message("m-2", 2),
  message("m-3", 3),
];

describe("channel message pagination", () => {
  // The fixture serves the shape the runtime serves, newest-first within a page
  // included. A fixture that served oldest-first pages would let a consumer that
  // misreads the real order pass every test it has.
  it("loads the newest demo messages first and advances toward older messages", () => {
    const newest = paginateDemoChannelMessages(messages, null, 2);
    expect((newest.messages ?? []).map((message) => message.message_id)).toEqual(["m-3", "m-2"]);
    expect(newest.has_more).toBe(true);
    expect(newest.next_cursor).toBe("demo:2");

    const older = paginateDemoChannelMessages(messages, newest.next_cursor ?? null, 2);
    expect((older.messages ?? []).map((message) => message.message_id)).toEqual(["m-1"]);
    expect(older.has_more).toBe(false);
    expect(older.next_cursor).toBeNull();
  });

  // The served page order, stated once. `messages_for_channel` pages newest-first
  // from a `before_message_id` cursor, so page 0 holds the newest Messages, each
  // page holds its own newest-first, and page N+1 holds older Messages than N.
  // A conversation reads oldest-first, so flattening reverses both axes.
  it("concatenates newest-first pages into one oldest-first conversation", () => {
    const flattened = flattenChannelMessagePages([
      {
        messages: [messages[2]!, messages[1]!],
        has_more: true,
        next_cursor: "m-2",
        stream_cursor: "ml1.MA",
      },
      {
        messages: [messages[1]!, messages[0]!],
        has_more: false,
        next_cursor: null,
        stream_cursor: "ml1.MA",
      },
    ]);
    expect(flattened.messages.map((message) => message.message_id)).toEqual(["m-1", "m-2", "m-3"]);
  });

  it("puts the newest Message last when only one page is loaded", () => {
    const flattened = flattenChannelMessagePages([
      {
        messages: [messages[2]!, messages[1]!, messages[0]!],
        has_more: false,
        next_cursor: null,
        stream_cursor: "ml1.MA",
      },
    ]);
    expect(flattened.messages.map((message) => message.message_id)).toEqual(["m-1", "m-2", "m-3"]);
  });

  // `created_at` is the clock of whichever producer made the Message. Two Agents
  // in two sandboxes answering one ancestor carry two clocks, so a client that
  // sorts by it can render an order the runtime never committed.
  it("keeps the served sequence when the producer clocks disagree with it", () => {
    const servedFirst = message("m-late-clock", 900);
    const servedSecond = message("m-early-clock", 100);

    expect(
      indexChannelMessages([[servedFirst, servedSecond]]).messages.map(
        (entry) => entry.message_id,
      ),
    ).toEqual(["m-late-clock", "m-early-clock"]);
  });

  it("appends an unseen live frame after the baseline, whatever its clock says", () => {
    const liveFrame = message("m-live", 0);

    expect(
      overlayChannelMessages(indexChannelMessages([messages]), [liveFrame]).map(
        (entry) => entry.message_id,
      ),
    ).toEqual(["m-1", "m-2", "m-3", "m-live"]);
  });

  it("replaces a known message where it stands instead of moving it", () => {
    const updated = { ...message("m-2", 999), observation_position: 2, data: { kind: "text" as const, text: "edited" } };

    const merged = overlayChannelMessages(indexChannelMessages([messages]), [updated]);

    expect(merged.map((entry) => entry.message_id)).toEqual(["m-1", "m-2", "m-3"]);
    expect(merged[1]).toBe(updated);
  });

  it("folds a repeated identity inside one sequence onto its first position", () => {
    const later = { ...message("m-1", 5), observation_position: 2, data: { kind: "text" as const, text: "edited" } };

    const merged = indexChannelMessages([[messages[0]!, messages[1]!, later]]).messages;

    expect(merged.map((entry) => entry.message_id)).toEqual(["m-1", "m-2"]);
    expect(merged[0]).toBe(later);
  });

  // Live frames are laid over the served conversation incrementally: every
  // frame received in any order draws what indexing served-then-live as one
  // sequence would draw, frame by frame.
  it("draws, after every frame, what indexing the whole sequence would draw", () => {
    const served = indexChannelMessages([messages]);
    const frames = [
      message("m-live-1", 0),
      { ...message("m-2", 2), observation_position: 2, data: { kind: "text" as const, text: "edited once" } },
      message("m-live-2", 0),
      { ...message("m-live-1", 0), observation_position: 2, data: { kind: "text" as const, text: "edited live" } },
      { ...message("m-2", 2), observation_position: 2, data: { kind: "text" as const, text: "edited twice" } },
    ];
    let live: readonly ChannelMessageViewOutput[] = [];
    frames.forEach((frame, received) => {
      live = receiveLiveChannelMessage(live, frame);
      expect(overlayChannelMessages(served, live)).toEqual(
        indexChannelMessages([messages, frames.slice(0, received + 1)]).messages,
      );
    });
  });

  it("drops covered live frames while retaining newer observations and unseen Messages", () => {
    const editedLive = { ...message("m-2", 2), observation_position: 2, data: { kind: "text" as const, text: "edited" } };
    const unseen = message("m-live", 0);
    const live = [message("m-3", 3), editedLive, unseen];

    const remaining = liveChannelMessagesNotServed(live, indexChannelMessages([messages]));

    expect(remaining).toEqual([editedLive, unseen]);
    const served = indexChannelMessages([messages]);
    expect(overlayChannelMessages(served, remaining)).toEqual(
      overlayChannelMessages(served, live),
    );
  });

  it("indexes pages once however many are loaded", () => {
    const pages = Array.from({ length: 40 }, (_, page) => ({
      messages: Array.from({ length: 50 }, (_, index) =>
        message(`m-${page}-${49 - index}`, page * 50 + (49 - index)),
      ),
      has_more: page < 39,
      next_cursor: null,
      stream_cursor: "ml1.MA",
    }));
    const indexed = vi.spyOn(Map.prototype, "set");
    try {
      const flattened = flattenChannelMessagePages(pages);
      expect(flattened.messages).toHaveLength(2000);
      expect(indexed).toHaveBeenCalledTimes(2000);
    } finally {
      indexed.mockRestore();
    }
  });

  it("flattens newest-first activity pages oldest-first and updates settled CodeRuns in place without doubling", () => {
    const codeRunItem = (
      id: string,
      orderKey: number,
      recordedAt: number,
      status: "running" | "succeeded",
      executionMs: number | null,
    ): DashboardChannelActivityItemOutput => ({
      kind: "code_run",
      order_key: orderKey,
      recorded_at: recordedAt,
      group_duration_ms: null,
      code_run: {
        context_id: "ctx-1",
        code_run_id: id,
        inference_id: "inf-1",
        number: orderKey,
        origin: "inference",
        wake_kind: "code",
        status,
        title: `Run ${id}`,
        submitted_at: recordedAt,
        started_at: recordedAt,
        settled_at: status === "succeeded" ? recordedAt + 1 : null,
        execution_ms: executionMs,
        operations: [],
        work_item_transitions: [],
        namespace_change_counts:
          status === "succeeded" ? { variables: 1, functions: 0, handles: 0 } : null,
      },
    });
    const head = {
      items: [
        codeRunItem("cr-3", 30, 30, "succeeded", 120),
        codeRunItem("cr-2", 20, 20, "succeeded", 250),
      ],
      has_more: true,
      next_cursor: "c2",
      stream_cursor: "s3",
    };
    const history = [
      {
        items: [
          codeRunItem("cr-2", 20, 20, "running", null),
          { kind: "message" as const, order_key: 10, recorded_at: 10, message: message("m-1", 10) },
        ],
        has_more: false,
        next_cursor: null,
        stream_cursor: "s2",
      },
    ];
    const flattened = flattenChannelActivityPages([head, ...history]);
    expect(flattened.servedMessages.messages.map((m) => m.message_id)).toEqual(["m-1"]);
    expect(flattened.orderKeyByMessageId.get("m-1")).toBe(10);
    expect(flattened.codeRunItems.map((item) => item.code_run?.code_run_id)).toEqual(["cr-2", "cr-3"]);
    expect(flattened.codeRunItems[0]?.code_run?.status).toBe("succeeded");
    expect(flattened.codeRunItems[0]?.code_run?.execution_ms).toBe(250);
  });
});
