import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
} from "react";
import {
  defaultRangeExtractor,
  useVirtualizer,
  type Range,
  type Rect,
  type Virtualizer,
} from "@tanstack/react-virtual";
import { buildFlowModel, toggledGroupIds, type FlowItem, type FlowWindow } from "./ChannelFlow";
import { pendingInteractionMessageIds, type ChannelChatEventViewModel } from "./channelChatViewModel";
import {
  readingPositionOf,
  recordReadingPosition,
  type ReadingAnchor,
  type ReadingPosition,
} from "./readingPosition";
import {
  flowRowOrderKey,
  flowRowSentAt,
  toChannelFlowMessageShapedRow,
  type ChannelFlowRow,
  type FlowDensity,
} from "./flowRow";
import { useAutoLoadOlder } from "@/infra/useAutoLoadOlder";
import { observeViewportOffset } from "@/infra/observeViewportOffset";
import { useSeenMessages } from "./useSeenMessages";

// How near the foot of the flow still counts as reading its newest row.
const PINNED_TO_BOTTOM_SLACK_PX = 24;

// Whether the reader is at the foot of the flow as it stands right now. Every
// term is read in the same breath: a distance assembled from a height measured
// in one layout and a viewport measured in another is not a distance at all,
// and reading it as one is how a viewport still settling into its own height
// reports a reader sitting at the foot as having scrolled away.
function isPinnedToViewportBottom(viewportNode: HTMLElement): boolean {
  return (
    viewportNode.scrollHeight - viewportNode.scrollTop - viewportNode.clientHeight <=
    PINNED_TO_BOTTOM_SLACK_PX
  );
}

// The flow mounts only the rows its window holds: those that intersect the
// viewport, this many more on each side, and the rows the reader is using.
const FLOW_WINDOW_OVERSCAN = 6;

// The window's size while the viewport has none yet (not laid out, or hidden):
// a typical viewport's worth of rows, so the count stays bounded either way.
const UNMEASURED_VIEWPORT_HEIGHT_PX = 900;

// A row's height before it is first measured. Only the sum of the rows above
// the reader depends on it, and those are corrected as they mount.
const ESTIMATED_ITEM_HEIGHT_PX = 96;
const ESTIMATED_GROUP_HEAD_HEIGHT_PX = 40;
const ESTIMATED_CODE_RUN_HEIGHT_PX = 64;

function estimatedItemHeight(item: FlowItem | undefined): number {
  if (item === undefined) return ESTIMATED_ITEM_HEIGHT_PX;
  if (item.kind === "group_head") return ESTIMATED_GROUP_HEAD_HEIGHT_PX;
  if (item.kind === "group_code_run") return ESTIMATED_CODE_RUN_HEIGHT_PX;
  if (item.row.kind === "code_run") return ESTIMATED_CODE_RUN_HEIGHT_PX;
  return ESTIMATED_ITEM_HEIGHT_PX;
}

const NO_ITEM_KEYS: ReadonlySet<string> = new Set();

// The viewport's inner box, which is what rows are laid into.
function observeViewportRect(
  instance: Virtualizer<HTMLDivElement, Element>,
  report: (rect: Rect) => void,
): (() => void) | undefined {
  const element = instance.scrollElement;
  if (element === null) {
    return undefined;
  }
  const reportNow = () =>
    report({
      height: element.clientHeight > 0 ? element.clientHeight : UNMEASURED_VIEWPORT_HEIGHT_PX,
      width: element.clientWidth,
    });
  reportNow();
  const Observer = instance.targetWindow?.ResizeObserver;
  if (Observer === undefined) {
    return undefined;
  }
  const observer = new Observer(reportNow);
  observer.observe(element);
  return () => observer.disconnect();
}

// How far the window's own box starts below the top of what the viewport
// scrolls over: the older-page sentinel and the flow's sticky bar sit above it.
function windowOffsetWithin(windowNode: HTMLElement, contentNode: HTMLElement): number {
  return windowNode.getBoundingClientRect().top - contentNode.getBoundingClientRect().top;
}

export function useChannelFlowViewport({
  conversationOwner,
  density,
  events,
  extraFlowRows,
  orderKeyByMessageId,
  hasOlder,
  historyExhausted,
  loading,
  loadingOlder,
  onLoadOlder,
  onMessageLocated,
  onMessageNotFound,
  onMessageSeen,
  resetKey,
  scrollToMessageId,
  onScrollToLatest,
}: {
  conversationOwner: string | null;
  density: FlowDensity;
  events: ChannelChatEventViewModel[];
  extraFlowRows: readonly ChannelFlowRow[];
  orderKeyByMessageId?: ReadonlyMap<string, number>;
  hasOlder: boolean;
  historyExhausted: boolean;
  loading: boolean;
  loadingOlder: boolean;
  onLoadOlder?: () => Promise<void> | void;
  onMessageLocated?: (messageId: string) => void;
  onMessageNotFound?: (messageId: string) => void;
  onMessageSeen?: (messageId: string) => void;
  resetKey: string;
  scrollToMessageId?: string | null;
  onScrollToLatest?: () => void;
}) {
  const pendingMessageIds = useMemo(() => pendingInteractionMessageIds(events), [events]);
  const viewportRef = useRef<HTMLDivElement | null>(null);
  useSeenMessages(viewportRef, onMessageSeen, resetKey);
  // The one box that holds everything the viewport scrolls over. Its height is
  // the flow's height, so observing it answers "did what is drawn just get
  // taller" for every source at once — a merged `extraFlowRows` row, a
  // `events` row, a local send row, an image that finished loading, a row a
  // reader expanded.
  const flowContentRef = useRef<HTMLDivElement | null>(null);
  // The box the flow's window lays its rows into (`ChannelFlow`).
  const flowWindowRef = useRef<HTMLDivElement | null>(null);
  // The gate below, held a second time as a ref. The growth observer runs
  // outside React's render and has to read the answer the last scroll produced,
  // not the one captured when its callback was created; `recordPinnedToBottom`
  // is the only writer of either copy, so the two cannot disagree.
  const pinnedToBottomRef = useRef(true);
  // The row the reader was reading when an older page was asked for, kept in
  // place until the page has landed.
  const olderScrollAnchorRef = useRef<ReadingAnchor | null>(null);
  const previousLoadingOlderRef = useRef(false);
  // Where the reader is in this conversation: the row at the viewport's top
  // and its offset, or `null` at the foot. Restated on every scroll, so it is
  // still the reader's place when they leave for another conversation.
  const readingAnchorRef = useRef<ReadingAnchor | null>(null);
  // A reading position waiting for its conversation's rows to be drawn.
  const pendingRestoreRef = useRef<{ anchor: ReadingAnchor; openGroupIds: ReadonlySet<string> } | null>(null);
  // A restored reading position, kept in place while rows that were only
  // estimated when it was restored are measured. Like a located row, it is
  // released by the reader's own scroll, and by any other move of the reader:
  // the foot, a locate, an older page or another conversation.
  const heldRestoreRef = useRef<ReadingAnchor | null>(null);
  // The scroll position this surface itself last wrote, so the scroll event
  // that write emits is not mistaken for the reader scrolling.
  const programmaticScrollTopRef = useRef<number | null>(null);
  // A row found in the conversation and scrolled to, waiting to be mounted so
  // it can be marked and acknowledged. While it waits, it alone owns the scroll
  // position; any input of the reader ends it. `target` is the offset it was
  // last scrolled to.
  const revealRef = useRef<{
    itemKey: string;
    locatedMessageId: string | null;
    mark: "is-jump-target" | "is-flash";
    target: number | null;
  } | null>(null);
  const locateHandledRef = useRef<string | null>(null);
  // The row last revealed and the element that carries its mark, until the
  // reader scrolls.
  const revealedRef = useRef<{
    itemKey: string;
    mark: "is-jump-target" | "is-flash";
    element: Element | null;
  } | null>(null);
  const scrollToMessageIdRef = useRef(scrollToMessageId);
  scrollToMessageIdRef.current = scrollToMessageId;
  const [isPinnedToBottom, setIsPinnedToBottom] = useState(true);
  const [openGroupIds, setOpenGroupIds] = useState<ReadonlySet<string>>(NO_ITEM_KEYS);
  const openGroupIdsRef = useRef<ReadonlySet<string>>(NO_ITEM_KEYS);
  openGroupIdsRef.current = openGroupIds;
  // The rows the reader is using, which stay mounted while out of view: the one
  // holding keyboard focus, and every interaction card holding unsent input.
  const [focusedItemKey, setFocusedItemKey] = useState<string | null>(null);
  const [unsentItemKeys, setUnsentItemKeys] = useState<ReadonlySet<string>>(NO_ITEM_KEYS);
  const [, setRevealTick] = useState(0);
  // The window's own box starts this far below the top of the scrolled content.
  const [scrollMargin, setScrollMargin] = useState(0);
  const nextPendingIndexRef = useRef(0);
  // The flow's row-prop contract wants every message already classified into
  // message/interaction/interaction_reply — `toChannelFlowMessageShapedRow` is
  // the one place that classification happens (flowRow.ts). `extraFlowRows`
  // carries whatever event-firing and spawn rows the caller could build
  // from recorded sources. The two lists are
  // concatenated and sorted once, by recorded time, so `ChannelFlow`'s own
  // density filter and fold never have to re-sort what they render or fold.
  // `Array.prototype.sort` is stable, so rows with an identical instant keep
  // their relative arrival order.
  const flowRows = useMemo(
    () =>
      [
        ...events.map((event) =>
          toChannelFlowMessageShapedRow(event, orderKeyByMessageId?.get(event.messageId)),
        ),
        ...extraFlowRows,
      ].sort((left, right) => {
        const timeDiff = flowRowSentAt(left) - flowRowSentAt(right);
        if (timeDiff !== 0) return timeDiff;
        const leftOrder = flowRowOrderKey(left);
        const rightOrder = flowRowOrderKey(right);
        if (leftOrder !== undefined && rightOrder !== undefined) return leftOrder - rightOrder;
        return 0;
      }),
    [events, extraFlowRows, orderKeyByMessageId],
  );
  const flowModel = useMemo(
    () => buildFlowModel(flowRows, density, openGroupIds),
    [density, flowRows, openGroupIds],
  );
  const flowItems = flowModel.items;

  const getItemKey = useCallback(
    (index: number) => flowItems[index]?.key ?? index,
    [flowItems],
  );
  const estimateSize = useCallback(
    (index: number) => estimatedItemHeight(flowItems[index]),
    [flowItems],
  );
  const rangeExtractor = useCallback(
    (range: Range) => {
      const retainedIndexes = [focusedItemKey, ...unsentItemKeys].flatMap((itemKey) => {
        const index = itemKey === null ? undefined : flowModel.indexByKey.get(itemKey);
        return index === undefined ? [] : [index];
      });
      const windowIndexes = defaultRangeExtractor(range);
      return retainedIndexes.length === 0
        ? windowIndexes
        : [...new Set([...windowIndexes, ...retainedIndexes])].sort((left, right) => left - right);
    },
    [flowModel, focusedItemKey, unsentItemKeys],
  );
  const virtualizer = useVirtualizer<HTMLDivElement, Element>({
    count: flowItems.length,
    estimateSize,
    getItemKey,
    getScrollElement: () => viewportRef.current,
    observeElementRect: observeViewportRect,
    observeElementOffset: observeViewportOffset,
    overscan: FLOW_WINDOW_OVERSCAN,
    rangeExtractor,
    scrollMargin,
    scrollToFn: (offset, { adjustments }) => writeScrollTop(offset + (adjustments ?? 0)),
    useFlushSync: false,
  });
  // When a row above the reader changes height, the scroll position absorbs
  // the change, so the first row the reader sees whole stays where it is on
  // screen. "Above" is a row wholly above the viewport's top edge, or, the
  // first time a row is measured, any row whose top is above that edge: its
  // estimated height was never something the reader saw. A row already
  // measured that reaches into the viewport grows at its foot, where the reader
  // may be reading it, so it moves only what is below it.
  virtualizer.shouldAdjustScrollPositionOnItemSizeChange = (item, _delta, instance) => {
    const viewportTop = (instance.scrollOffset ?? 0) + instance.scrollAdjustments;
    return instance.itemSizeCache.has(item.key)
      ? item.end <= viewportTop
      : item.start < viewportTop;
  };
  const virtualItems = virtualizer.getVirtualItems();
  const totalSize = virtualizer.getTotalSize();

  const loadOlderMessages = useCallback(async () => {
    heldRestoreRef.current = null;
    olderScrollAnchorRef.current = currentReadingAnchor();
    await onLoadOlder?.();
    // `currentReadingAnchor` reads the virtualizer, which is stable for the
    // surface's lifetime, so it is not a dependency of this callback.
  }, [onLoadOlder]);
  const olderSentinelRef = useAutoLoadOlder({
    contentSize: totalSize,
    hasMore: hasOlder && onLoadOlder !== undefined,
    loading: loadingOlder,
    onLoad: loadOlderMessages,
    resetKey,
    rootRef: viewportRef,
  });

  // Locate an exact message. It is found among the conversation's rows, not
  // among mounted elements, so a row outside the window is found too. A
  // missing target remains pending while canonical older pages exist;
  // acknowledgement is emitted only once the row is mounted and in view (the
  // reveal below).
  useLayoutEffect(() => {
    if (scrollToMessageId === null || scrollToMessageId === undefined || scrollToMessageId === "") {
      locateHandledRef.current = null;
      return;
    }
    if (locateHandledRef.current === scrollToMessageId) {
      return;
    }
    const index = flowModel.indexByMessageId.get(scrollToMessageId);
    if (index !== undefined) {
      if (revealRef.current?.locatedMessageId === scrollToMessageId) {
        return;
      }
      pendingRestoreRef.current = null;
      revealItem(index, { locatedMessageId: scrollToMessageId, mark: "is-jump-target" });
    }
    // `revealItem` reads refs and the stable virtualizer only.
  });

  useEffect(() => {
    if (loading || !scrollToMessageId || locateHandledRef.current === scrollToMessageId || flowModel.indexByMessageId.has(scrollToMessageId)) {
      return;
    }
    if (hasOlder) {
      if (!loadingOlder) {
        void onLoadOlder?.();
      }
      return;
    }
    if (historyExhausted) {
      locateHandledRef.current = scrollToMessageId;
      onMessageNotFound?.(scrollToMessageId);
    }
  }, [flowModel, hasOlder, historyExhausted, loading, loadingOlder, onLoadOlder, onMessageNotFound, scrollToMessageId]);

  function recordPinnedToBottom(pinned: boolean) {
    pinnedToBottomRef.current = pinned;
    setIsPinnedToBottom(pinned);
    if (pinned) {
      readingAnchorRef.current = null;
    }
  }

  // Every scroll position this surface sets goes through here, so the scroll
  // event it causes is recognised as this surface's own.
  function writeScrollTop(top: number) {
    const viewportNode = viewportRef.current;
    if (viewportNode === null) {
      return;
    }
    const before = viewportNode.scrollTop;
    viewportNode.scrollTop = top;
    const after = viewportNode.scrollTop;
    // A write that leaves the position where it was emits no scroll event.
    if (after !== before) {
      programmaticScrollTopRef.current = after;
    }
  }

  // The row at the viewport's top edge and how far its top sits from that
  // edge (zero or above it), read from the window's own measurements.
  function currentReadingAnchor(): ReadingAnchor | null {
    const viewportNode = viewportRef.current;
    if (viewportNode === null || virtualizer.options.count === 0) {
      return null;
    }
    const item = virtualizer.getVirtualItemForOffset(viewportNode.scrollTop);
    return item === undefined
      ? null
      : { itemKey: String(item.key), offset: item.start - viewportNode.scrollTop };
  }

  // Puts the anchor's row back at the same offset from the viewport's top. A
  // row that is not among the conversation's rows any more cannot be.
  function restoreReadingAnchor(anchor: ReadingAnchor): boolean {
    const index = flowModel.indexByKey.get(anchor.itemKey);
    const item = index === undefined ? undefined : virtualizer.measurementsCache[index];
    if (item === undefined) {
      return false;
    }
    writeScrollTop(item.start - anchor.offset);
    return true;
  }

  // `scrollTop = scrollHeight` always lands on the maximum scroll position.
  // The window then mounts and measures the rows there, and the growth
  // observer below carries a pinned reader on to the measured foot.
  function scrollToBottom() {
    const viewportNode = viewportRef.current;
    if (viewportNode === null) {
      return;
    }
    heldRestoreRef.current = null;
    revealRef.current = null;
    revealedRef.current = null;
    virtualizer.cancelScroll();
    writeScrollTop(viewportNode.scrollHeight);
    recordPinnedToBottom(true);
  }

  // Scrolls the row at `index` to the middle of the viewport, then marks it
  // once the window has mounted it.
  function revealItem(
    index: number,
    request: { locatedMessageId: string | null; mark: "is-jump-target" | "is-flash" },
  ) {
    const viewportNode = viewportRef.current;
    const item = virtualizer.measurementsCache[index];
    if (viewportNode === null || viewportNode.clientHeight === 0 || item === undefined) {
      return;
    }
    heldRestoreRef.current = null;
    olderScrollAnchorRef.current = null;
    recordPinnedToBottom(false);
    virtualizer.scrollToIndex(index, { align: item.size >= viewportNode.clientHeight ? "start" : "center" });
    revealRef.current = { itemKey: String(item.key), target: null, ...request };
    setRevealTick((tick) => tick + 1);
  }

  // Ends a reveal that has not reached its row, and leaves the position where
  // it is. A located Message counts as handled, so nothing scrolls to it later.
  function endPendingReveal() {
    const reveal = revealRef.current;
    if (reveal === null) return;
    revealRef.current = null;
    virtualizer.cancelScroll();
    if (viewportRef.current !== null) {
      recordPinnedToBottom(isPinnedToViewportBottom(viewportRef.current));
      readingAnchorRef.current = pinnedToBottomRef.current ? null : currentReadingAnchor();
    }
    if (reveal.locatedMessageId !== null) {
      locateHandledRef.current = reveal.locatedMessageId;
      onMessageLocated?.(reveal.locatedMessageId);
    }
  }

  // A reader who scrolls, touches or types on this surface wins over a reveal
  // still on its way, and over a request whose row is still being loaded. Their
  // input says so, not a scroll event: rows measured on the way cause those too.
  function handleReaderInput() {
    if (revealRef.current !== null) {
      endPendingReveal();
    } else if (scrollToMessageId && locateHandledRef.current !== scrollToMessageId) {
      locateHandledRef.current = scrollToMessageId;
      onMessageLocated?.(scrollToMessageId);
    }
  }

  function jumpToNextPending() {
    const indexes = pendingMessageIds.flatMap((messageId) => {
      const index = flowModel.indexByMessageId.get(messageId);
      return index === undefined ? [] : [index];
    });
    if (indexes.length === 0) {
      return;
    }
    const position = nextPendingIndexRef.current % indexes.length;
    nextPendingIndexRef.current = position + 1;
    revealItem(indexes[position] ?? 0, { locatedMessageId: null, mark: "is-flash" });
  }

  function handleViewportScroll() {
    const viewportNode = viewportRef.current;
    if (viewportNode === null) {
      return;
    }
    const ownWrite = programmaticScrollTopRef.current;
    programmaticScrollTopRef.current = null;
    if (ownWrite === null || Math.abs(viewportNode.scrollTop - ownWrite) >= 1) {
      revealedRef.current = null;
      heldRestoreRef.current = null;
      recordPinnedToBottom(isPinnedToViewportBottom(viewportNode));
      if (olderScrollAnchorRef.current !== null) {
        olderScrollAnchorRef.current = currentReadingAnchor();
      }
    }
    readingAnchorRef.current = pinnedToBottomRef.current ? null : currentReadingAnchor();
  }

  // A focused control inside a row keeps that row mounted until focus leaves it.
  function handleViewportFocus(event: FocusEvent<HTMLDivElement>) {
    const row = event.target.closest("[data-flow-item-key]");
    setFocusedItemKey(row === null ? null : row.getAttribute("data-flow-item-key"));
  }

  function handleViewportBlur(event: FocusEvent<HTMLDivElement>) {
    if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) {
      return;
    }
    setFocusedItemKey(null);
  }

  const retainRow = useCallback((itemKey: string, retained: boolean) => {
    setUnsentItemKeys((current) => {
      if (current.has(itemKey) === retained) {
        return current;
      }
      const next = new Set(current);
      if (retained) {
        next.add(itemKey);
      } else {
        next.delete(itemKey);
      }
      return next;
    });
  }, []);

  const toggleGroup = useCallback((groupId: string) => {
    heldRestoreRef.current = null;
    setOpenGroupIds((current) => toggledGroupIds(current, groupId));
  }, []);

  const setFlowWindowNode = useCallback((node: HTMLDivElement | null) => {
    flowWindowRef.current = node;
  }, []);

  const flowWindow = useMemo<FlowWindow>(
    () => ({
      measureElement: virtualizer.measureElement,
      model: flowModel,
      onRetainRow: retainRow,
      scrollMargin,
      totalSize,
      virtualItems,
      windowRef: setFlowWindowNode,
    }),
    [flowModel, retainRow, scrollMargin, setFlowWindowNode, totalSize, virtualItems, virtualizer],
  );

  // Arriving at a conversation: back where the reader left it while that row
  // is still loaded, otherwise at its foot; a located Message wins over both
  // (the locate effect above takes the reader there). Leaving one records
  // where the reader is, under its owner, for the page's lifetime.
  useLayoutEffect(() => {
    const position: ReadingPosition | undefined =
      conversationOwner === null ? undefined : readingPositionOf(conversationOwner);
    const restoredGroupIds = position?.openGroupIds ?? NO_ITEM_KEYS;
    const locating =
      scrollToMessageIdRef.current !== null &&
      scrollToMessageIdRef.current !== undefined &&
      scrollToMessageIdRef.current !== "";
    setOpenGroupIds(restoredGroupIds);
    // A reveal or an older-page anchor belongs to the conversation it was
    // asked in; a locate request for this one is started after this runs.
    revealRef.current = null;
    revealedRef.current = null;
    locateHandledRef.current = null;
    olderScrollAnchorRef.current = null;
    heldRestoreRef.current = null;
    if (locating) {
      pendingRestoreRef.current = null;
      recordPinnedToBottom(false);
    } else if (position !== undefined && position.anchor !== null) {
      pendingRestoreRef.current = { anchor: position.anchor, openGroupIds: restoredGroupIds };
      recordPinnedToBottom(false);
      readingAnchorRef.current = position.anchor;
    } else {
      pendingRestoreRef.current = null;
      scrollToBottom();
    }
    return () => {
      if (conversationOwner !== null) {
        recordReadingPosition(conversationOwner, {
          anchor: pinnedToBottomRef.current
            ? null
            : (pendingRestoreRef.current?.anchor ?? readingAnchorRef.current),
          openGroupIds: openGroupIdsRef.current,
        });
      }
    };
    // Only arriving at another conversation re-runs this; the rest is read
    // through refs as it stands at that moment.
  }, [conversationOwner, resetKey]);

  // An explicit request for the foot takes precedence over a saved reading position.
  useLayoutEffect(() => {
    if (onScrollToLatest === undefined || loading || (viewportRef.current?.clientHeight ?? 0) === 0) return;
    pendingRestoreRef.current = null;
    revealRef.current = null;
    revealedRef.current = null;
    olderScrollAnchorRef.current = null;
    scrollToBottom();
    onScrollToLatest();
  });

  // A restored position is applied once the conversation's rows are
  // drawn. A row that is no longer loaded leaves the
  // reader at the foot.
  useLayoutEffect(() => {
    const pending = pendingRestoreRef.current;
    if (
      pending === null ||
      pending.openGroupIds !== openGroupIds ||
      loading ||
      flowItems.length === 0
    ) {
      return;
    }
    pendingRestoreRef.current = null;
    if (restoreReadingAnchor(pending.anchor)) {
      readingAnchorRef.current = pending.anchor;
      heldRestoreRef.current = pending.anchor;
      return;
    }
    scrollToBottom();
  });

  useEffect(() => {
    nextPendingIndexRef.current = 0;
    setFocusedItemKey(null);
    setUnsentItemKeys(NO_ITEM_KEYS);
  }, [resetKey]);

  // Following the newest row is driven by the height of what is drawn, never by
  // the length of one of the lists that feed it. `flowRows` merges `events`
  // with `extraFlowRows` — the event-firing and spawn rows the caller
  // builds from their own sources — and a row from either list moves the foot
  // of the flow identically, as does a row that merely grew, an image that
  // finished loading, a row the window measured for the first time, or a local
  // send row opening. `events.length` names one of those sources and misses
  // the rest, which is how a reader sitting at the foot watched spawn rows push
  // the conversation out of view without the page moving.
  //
  // Growth cannot itself move a reader away from the foot — it never touches
  // `scrollTop` — so the gate is read as the last scroll left it, then restated
  // once the flow has settled. That restatement is the one place a reader who
  // stayed put can become pinned again: a row that collapsed, or a local send
  // row that closed, shortens the flow underneath them.
  useEffect(() => {
    const contentNode = flowContentRef.current;
    if (contentNode === null || typeof ResizeObserver === "undefined") {
      return undefined;
    }
    const observer = new ResizeObserver(() => {
      const viewportNode = viewportRef.current;
      if (
        viewportNode === null ||
        revealRef.current !== null ||
        olderScrollAnchorRef.current !== null ||
        pendingRestoreRef.current !== null
      ) {
        // A reveal on its way, an older page in flight, or a reading position
        // still waiting for its rows, owns the scroll position until its own restore puts the reader
        // back.
        return;
      }
      if (alignRevealedElement()) {
        return;
      }
      const held = heldRestoreRef.current;
      if (held !== null) {
        restoreReadingAnchor(held);
        return;
      }
      if (pinnedToBottomRef.current) {
        scrollToBottom();
        return;
      }
      recordPinnedToBottom(isPinnedToViewportBottom(viewportNode));
    });
    observer.observe(contentNode);
    if (viewportRef.current !== null) observer.observe(viewportRef.current);
    return () => observer.disconnect();
  }, []);

  // An older page lands above the row being read and moves it down by however
  // tall the page turns out to be. While the page is in flight, every change of
  // the rows puts that row back at its offset, and the end of the load does so
  // once more and hands the scroll position back to the reader.
  useLayoutEffect(() => {
    const anchor = olderScrollAnchorRef.current;
    if (anchor !== null) {
      restoreReadingAnchor(anchor);
    }
    // `restoreReadingAnchor` reads the model this render drew.
  }, [flowModel]);

  useLayoutEffect(() => {
    const wasLoadingOlder = previousLoadingOlderRef.current;
    previousLoadingOlderRef.current = loadingOlder;
    if (loadingOlder || !wasLoadingOlder || olderScrollAnchorRef.current === null) {
      return;
    }
    const viewport = viewportRef.current;
    const anchor = olderScrollAnchorRef.current;
    olderScrollAnchorRef.current = null;
    if (viewport === null) {
      return;
    }
    restoreReadingAnchor(anchor);
    // Where the restore left the reader, stated here rather than left to the
    // scroll event a programmatic `scrollTop` write emits later: until it is
    // stated, the gate still holds whatever it held before the older page
    // arrived, and the next growth would read that.
    recordPinnedToBottom(isPinnedToViewportBottom(viewport));
  }, [loadingOlder]);

  // The window's box sits below whatever the viewport scrolls over first (the
  // older-page sentinel, the flow's sticky bar). When that changes height while
  // the reader is in history, the scroll position absorbs it, so what they are
  // reading does not move.
  useLayoutEffect(() => {
    const windowNode = flowWindowRef.current;
    const contentNode = flowContentRef.current;
    if (windowNode === null || contentNode === null) {
      return;
    }
    const margin = windowOffsetWithin(windowNode, contentNode);
    if (margin === scrollMargin) {
      return;
    }
    const viewportNode = viewportRef.current;
    // A reveal on its way scrolls to the row's new place itself.
    if (viewportNode !== null && !pinnedToBottomRef.current && revealRef.current === null) {
      writeScrollTop(viewportNode.scrollTop + margin - scrollMargin);
    }
    setScrollMargin(margin);
  });

  // A row scrolled to by locate or next-pending is marked, and a located
  // Message acknowledged, once the window has mounted it.
  useLayoutEffect(() => {
    const reveal = revealRef.current;
    if (reveal === null) {
      alignRevealedElement();
      return;
    }
    const element = virtualizer.elementsCache.get(reveal.itemKey);
    const viewport = viewportRef.current;
    const index = flowModel.indexByKey.get(reveal.itemKey);
    if (index === undefined || viewport === null) {
      // The row left the conversation.
      endPendingReveal();
      return;
    }
    if (element === undefined || !element.isConnected) {
      if (viewport.clientHeight === 0) return;
      // Rows above it measured taller than estimated, or the bar over them got
      // its height, so the last scroll ended short: go on to where it is now.
      // A place that no longer changes is scrolled to once; the window drawn
      // there without the row ends the attempt.
      const target = virtualizer.getOffsetForIndex(index, "center")?.[0] ?? null;
      if (target !== reveal.target) {
        reveal.target = target;
        virtualizer.scrollToIndex(index, { align: "center" });
      } else if (Math.abs((virtualizer.scrollOffset ?? 0) - viewport.scrollTop) < 1) {
        endPendingReveal();
      }
      return;
    }
    const item = index === undefined ? undefined : virtualizer.measurementsCache[index];
    if (viewport.clientHeight === 0 || item === undefined || !virtualizer.itemSizeCache.has(item.key)) {
      return;
    }
    const measuredSize = virtualizer.itemSizeCache.get(item.key) ?? item.size;
    virtualizer.scrollToIndex(index, { align: measuredSize >= viewport.clientHeight ? "start" : "center" });
    revealedRef.current = { itemKey: reveal.itemKey, mark: reveal.mark, element: null };
    alignRevealedElement();
    recordPinnedToBottom(isPinnedToViewportBottom(viewport));
    revealRef.current = null;
    markRevealedElement(element);
    if (reveal.locatedMessageId !== null) {
      locateHandledRef.current = reveal.locatedMessageId;
      onMessageLocated?.(reveal.locatedMessageId);
    }
  });

  // Marks the revealed row once per element: while the rows above it are
  // measured it can leave the window and be mounted again without its mark.
  function markRevealedElement(element: Element) {
    const revealed = revealedRef.current;
    if (revealed === null || revealed.element === element) return;
    revealed.element = element;
    const target =
      element.querySelector<HTMLElement>(
        revealed.mark === "is-jump-target"
          ? "[data-chat-message-id]"
          : '[data-chat-bubble-pending="true"]',
      ) ?? element;
    target.classList.remove(revealed.mark);
    // Reflow so re-triggering on the same node restarts the animation.
    void (target as HTMLElement).offsetWidth;
    target.classList.add(revealed.mark);
  }

  // Keep the requested row reachable while its neighbours and the viewport
  // acquire their final geometry. A reader's own scroll releases this anchor.
  function alignRevealedElement(): boolean {
    const revealed = revealedRef.current;
    const element = revealed === null ? undefined : virtualizer.elementsCache.get(revealed.itemKey);
    const viewport = viewportRef.current;
    if (element === undefined || !element.isConnected || viewport === null || viewport.clientHeight === 0) return false;
    const row = element.getBoundingClientRect();
    const box = viewport.getBoundingClientRect();
    if (row.height === 0) return false;
    markRevealedElement(element);
    writeScrollTop(viewport.scrollTop + row.top - box.top - Math.max(0, (viewport.clientHeight - row.height) / 2));
    recordPinnedToBottom(false);
    return true;
  }

  return {
    flowContentRef,
    flowRows,
    flowWindow,
    handleReaderInput,
    handleViewportBlur,
    handleViewportFocus,
    handleViewportScroll,
    isPinnedToBottom,
    jumpToNextPending,
    olderSentinelRef,
    openGroupIds,
    pendingCount: pendingMessageIds.length,
    scrollToBottom,
    toggleGroup,
    viewportRef,
  };
}
