import { Grid, Row } from "@/primitives/StyleUtilities";
import { useState } from "react";

import type { TranslationKey } from "@/infra/i18n";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";
import { stepNumber } from "@/infra/stepNumber";

/**
 * One measured piece of an assembled prompt.
 *
 * `characters` is the unit throughout, and deliberately so: a Provider reports
 * one `input_tokens` for the whole prompt, so a per-piece token figure could
 * only be estimated. A whole-prompt token total may stand beside this component;
 * it is never folded into it.
 *
 * `characterDelta` is how this piece moved since the previous recorded
 * assembly. `null` where nothing recorded a movement — which is not the same as
 * a movement of zero, and the two never render alike.
 */
export type PromptCompositionSegment = {
  key: string;
  label: string;
  characters: number;
  characterDelta: number | null;
};

/**
 * Which cache boundary a position drawn on the bar is: `Stable` is the
 * routing prefix, the one the cache key is derived from; `Extended` is the
 * later boundary ending immediately after Code
 * History; `RetainedTail` is the boundary ending at the last retained turn,
 * immediately before the current user message (PROMPT-TAIL-003). None of
 * the three ever contributes to the key.
 */
export enum PromptCompositionBoundaryKind {
  Stable = "stable",
  Extended = "extended",
  RetainedTail = "retained_tail",
}

/**
 * One character-exact cut across the assembled blocks — a position, not a
 * slice with its own share of the bar. `characters` is measured from the very
 * first character, the same origin and the same unit `segments` are.
 *
 * This states a boundary Perdura's request asked the Provider to key its cache
 * on. It is never a reported cache hit: token usage is a separate Prompt Shape
 * payload, not part of this character-composition primitive.
 */
export type PromptCompositionBoundary = {
  kind: PromptCompositionBoundaryKind;
  characters: number;
};

/** One boundary resolved to the segment it falls inside and its own share of
 * that segment's own box — never the bar's, so its position survives the
 * `gap` between segments exactly as each segment's own fill does. */
type ResolvedCompositionBoundary = {
  characters: number;
  kind: PromptCompositionBoundaryKind;
  localPercent: number;
  segmentIndex: number;
};

/**
 * Resolve each boundary to the segment its offset falls inside, and its own
 * share of that segment's box.
 *
 * Walks forward and takes the first segment whose end the offset does not
 * exceed, so a boundary landing exactly on a joint is drawn at the end of the
 * earlier segment rather than the start of the later one. `stable_prefix` and
 * `extended_prefix` are both bounded by the end of the Data Plane block
 * (never `control_plane`'s), so that is also where a boundary at the Data
 * Plane block's own end is drawn — never bleeding into a block it does not
 * reach into. `retained_tail` is different: it ends at the last retained
 * turn, inside `control_plane` itself, so it resolves into that later
 * segment instead.
 */
function resolveCompositionBoundaries(
  segments: readonly PromptCompositionSegment[],
  boundaries: readonly PromptCompositionBoundary[],
): readonly ResolvedCompositionBoundary[] {
  const resolved: ResolvedCompositionBoundary[] = [];
  for (const boundary of boundaries) {
    let start = 0;
    for (const [index, segment] of segments.entries()) {
      const end = start + segment.characters;
      if (segment.characters > 0 && boundary.characters <= end) {
        resolved.push({
          characters: boundary.characters,
          kind: boundary.kind,
          localPercent: ((boundary.characters - start) / segment.characters) * 100,
          segmentIndex: index,
        });
        break;
      }
      start = end;
    }
  }
  return resolved;
}

/** One i18n key pair per boundary kind, so a kind added to the enum without
 * an entry here fails at the call site rather than silently falling back to
 * another boundary's copy. */
const BOUNDARY_LABEL_KEYS: Readonly<Record<PromptCompositionBoundaryKind, TranslationKey>> = {
  [PromptCompositionBoundaryKind.Stable]: "primitives.promptComposition.boundaryRoutingLabel",
  [PromptCompositionBoundaryKind.Extended]: "primitives.promptComposition.boundaryExtendedLabel",
  [PromptCompositionBoundaryKind.RetainedTail]:
    "primitives.promptComposition.boundaryRetainedTailLabel",
};

const BOUNDARY_TOOLTIP_KEYS: Readonly<Record<PromptCompositionBoundaryKind, TranslationKey>> = {
  [PromptCompositionBoundaryKind.Stable]:
    "primitives.promptComposition.boundaryRoutingTooltipTemplate",
  [PromptCompositionBoundaryKind.Extended]:
    "primitives.promptComposition.boundaryExtendedTooltipTemplate",
  [PromptCompositionBoundaryKind.RetainedTail]:
    "primitives.promptComposition.boundaryRetainedTailTooltipTemplate",
};

function boundaryTooltip(boundary: ResolvedCompositionBoundary): string {
  return t(BOUNDARY_TOOLTIP_KEYS[boundary.kind], { count: boundary.characters });
}

function boundaryLabel(kind: PromptCompositionBoundaryKind): string {
  return t(BOUNDARY_LABEL_KEYS[kind]);
}

function CompositionBoundaryMark({ boundary }: { boundary: ResolvedCompositionBoundary }) {
  return (
    <span
      className="prompt-composition-boundary"
      data-composition-boundary={boundary.kind}
      style={{ insetInlineStart: `${boundary.localPercent}%` }}
      {...tooltip(boundaryTooltip(boundary), "top")}
    />
  );
}

function CompositionBoundaryKey({ boundary }: { boundary: ResolvedCompositionBoundary }) {
  return (
    <Row as="span" align="baseline" gap="tight" className="prompt-composition-key">
      <i aria-hidden="true" data-composition-boundary={boundary.kind} />
      <span className="prompt-composition-label">{boundaryLabel(boundary.kind)}</span>
      <span className="prompt-composition-size">{characterCount(boundary.characters)}</span>
    </Row>
  );
}

/**
 * One block's own breakdown, opened from the block it belongs to.
 *
 * `key` names which segment carries it; a key matching no segment opens
 * nothing, because the control is the segment itself.
 */
export type PromptCompositionDrill = {
  key: string;
  segments: readonly PromptCompositionSegment[];
};

/**
 * One retained turn inside a block that is a conversation.
 *
 * Both figures are the characters of a field the turn recorded on its own.
 * `completionCharacters` is `null` where the turn recorded no completion, which
 * is not a completion of zero length.
 */
export type PromptCompositionTurn = {
  stepIndex: number;
  mailboxCharacters: number;
  completionCharacters: number | null;
};

/**
 * One segment drawn as the pieces it was joined from, in place.
 *
 * `key` names which segment is cut; a key matching no segment cuts nothing. The
 * current mailbox is a peer of the turns rather than a turn with no completion:
 * it is the piece with no answer in it yet, and "this Step's inbox" and "a past
 * Step that produced nothing" are different facts. `separatorCharacters` is what
 * the joins between the pieces spend, so the pieces divide the segment exactly
 * instead of each claiming a little more of the bar than it is.
 */
export type PromptCompositionSplit = {
  key: string;
  turns: readonly PromptCompositionTurn[];
  currentMailboxCharacters: number;
  separatorCharacters: number;
};

/** Which piece of a split segment one slice is, for what it is drawn as. */
enum SplitPart {
  Turn = "turn",
  CurrentMailbox = "current_mailbox",
  Separator = "separator",
}

type SplitSlice = {
  key: string;
  characters: number;
  part: SplitPart;
  tooltip: string;
};

/**
 * Which depth of the same split is being read: the prompt's own blocks, or one
 * block broken into the sections it is made of. Both are characters and both
 * answer "what fills the prompt"; only the form differs, because a handful of
 * blocks read as one bar and a dozen sections read as rows.
 */
export enum PromptCompositionDepth {
  Band = "band",
  Blocks = "blocks",
  Sections = "sections",
}

function sharePercent(characters: number, total: number): number {
  return (characters / total) * 100;
}

/**
 * What the whole prompt measures, for a host stating the figure this component
 * splits. Exported so the total beside a bar is the same addition the bar
 * divides by, rather than a second sum that can disagree with it.
 */
export function promptCompositionTotal(
  segments: readonly PromptCompositionSegment[],
): number {
  return segments.reduce((sum, segment) => sum + segment.characters, 0);
}

function characterCount(count: number): string {
  return t("primitives.promptComposition.charactersTemplate", { count });
}

function segmentTooltip(
  segment: PromptCompositionSegment,
  total: number,
  drillable: boolean,
): string {
  return t(
    drillable
      ? "primitives.promptComposition.segmentDrillTooltipTemplate"
      : "primitives.promptComposition.segmentTooltipTemplate",
    {
      label: segment.label,
      count: segment.characters,
      percent: Math.round(sharePercent(segment.characters, total)),
    },
  );
}

function turnTooltip(turn: PromptCompositionTurn): string {
  if (turn.completionCharacters === null) {
    return t("primitives.promptComposition.turnUnansweredTooltipTemplate", {
      read: turn.mailboxCharacters,
      step: stepNumber(turn.stepIndex),
    });
  }
  return t("primitives.promptComposition.turnTooltipTemplate", {
    read: turn.mailboxCharacters,
    step: stepNumber(turn.stepIndex),
    wrote: turn.completionCharacters,
  });
}

/**
 * A split segment as the slices it is drawn in: one per retained turn, then
 * this Step's own mailbox, then what the joins spent.
 *
 * A join that spent nothing is drawn as nothing rather than as a slice of zero:
 * a block that passed through no join was charged for no separator.
 */
function splitSlices(split: PromptCompositionSplit): readonly SplitSlice[] {
  const turns = split.turns.map((turn) => ({
    key: `${SplitPart.Turn}:${turn.stepIndex}`,
    characters:
      turn.mailboxCharacters
      + (turn.completionCharacters === null ? 0 : turn.completionCharacters),
    part: SplitPart.Turn,
    tooltip: turnTooltip(turn),
  }));
  const currentMailbox = {
    key: SplitPart.CurrentMailbox,
    characters: split.currentMailboxCharacters,
    part: SplitPart.CurrentMailbox,
    tooltip: t("primitives.promptComposition.currentMailboxTooltipTemplate", {
      count: split.currentMailboxCharacters,
    }),
  };
  if (split.separatorCharacters === 0) {
    return [...turns, currentMailbox];
  }
  return [
    ...turns,
    currentMailbox,
    {
      key: SplitPart.Separator,
      characters: split.separatorCharacters,
      part: SplitPart.Separator,
      tooltip: t("primitives.promptComposition.separatorTooltipTemplate", {
        count: split.separatorCharacters,
      }),
    },
  ];
}

/**
 * Which way a piece moved, where a movement was recorded at all. Growing is not
 * a fault and shrinking is not a success, so the two read as one trend rather
 * than as a status pair.
 */
function SegmentDelta({ characterDelta }: { characterDelta: number | null }) {
  if (characterDelta === null || characterDelta === 0) {
    return null;
  }
  return (
    <span
      className={`prompt-composition-delta is-${characterDelta > 0 ? "grew" : "shrank"}`}
    >
      {t(
        characterDelta > 0
          ? "primitives.promptComposition.grewTemplate"
          : "primitives.promptComposition.shrankTemplate",
        { count: Math.abs(characterDelta) },
      )}
    </span>
  );
}

/**
 * What an assembled prompt is made of, wherever that question is asked.
 *
 * Every surface that states the split renders this one component, so the unit,
 * the vocabulary and the way a movement reads cannot drift between them.
 */
export function PromptCompositionBar({
  boundaries = null,
  depth,
  drill = null,
  segments,
  split = null,
}: {
  /**
   * Request boundaries this assembly asked the Provider to key its cache on.
   * Drawn
   * only at the Blocks depth, beside the drill, the split and the cache
   * usage track that already live there; Band draws none, the same
   * way it draws neither of those. `null` or `[]` draws no boundary at all,
   * which is what a composition recorded before the policy existed, a Step
   * with no Code History section for the extended boundary, or a Step that
   * retained no turn for the retained-tail boundary, must draw.
   */
  boundaries?: readonly PromptCompositionBoundary[] | null;
  depth: PromptCompositionDepth;
  /**
   * The breakdown one segment opens into, where a deeper recording exists.
   * `null` leaves every segment a plain slice, which is what a surface without
   * that recording must draw.
   */
  drill?: PromptCompositionDrill | null;
  segments: readonly PromptCompositionSegment[];
  /**
   * The pieces one segment is drawn as, where the projection broke it down.
   * `null` leaves that segment one slice, which is what a surface reading a
   * composition recorded before the breakdown existed must draw.
   */
  split?: PromptCompositionSplit | null;
}) {
  const [drillOpen, setDrillOpen] = useState(false);
  const total = promptCompositionTotal(segments);
  // Nothing can be split proportionally out of nothing. A prompt with no
  // recorded characters says so by carrying no bar rather than by drawing
  // equal shares of zero.
  if (total === 0) {
    return null;
  }
  if (depth === PromptCompositionDepth.Sections) {
    return (
      <Grid columns="implicit" gap="tight" className="prompt-composition is-sections">
        {segments.map((segment) => (
          <Grid align="center" columns="implicit" gap="tight-normal" className="prompt-composition-row" key={segment.key}>
            <span className="prompt-composition-row-name">{segment.label}</span>
            <span
              className="prompt-composition-row-bar"
              {...tooltip(segmentTooltip(segment, total, false), "top")}
            >
              <span
                className="prompt-composition-row-fill"
                data-composition-key={segment.key}
                style={{ inlineSize: `${sharePercent(segment.characters, total)}%` }}
              />
            </span>
            <span className="prompt-composition-size">
              {characterCount(segment.characters)}
            </span>
            <SegmentDelta characterDelta={segment.characterDelta} />
          </Grid>
        ))}
      </Grid>
    );
  }
  // The control is the segment itself, so the block that opens is found by the
  // key the caller named. A key naming no segment leaves the bar plain rather
  // than drawing a control for a block that is not there.
  const drillSegment =
    drill === null ? null : (segments.find((segment) => segment.key === drill.key) ?? null);
  // The same rule one step further: a segment the projection broke down is
  // drawn as its pieces in place, and a key naming no segment cuts nothing.
  const splitSegment =
    split === null ? null : (segments.find((segment) => segment.key === split.key) ?? null);
  const bandDrill: BandDrill | null =
    drillSegment === null
      ? null
      : {
          onToggle: () => setDrillOpen((open) => !open),
          open: drillOpen,
          segment: drillSegment,
        };
  const bandSplit: BandSplit | null =
    split === null || splitSegment === null
      ? null
      : { segment: splitSegment, slices: splitSlices(split) };
  if (depth === PromptCompositionDepth.Band) {
    return (
      <Grid columns="implicit" gap="tight" className="prompt-composition is-band">
        <CompositionBand
          boundaries={[]}
          drill={null}
          segments={segments}
          split={null}
          total={total}
        />
      </Grid>
    );
  }
  const resolvedBoundaries = resolveCompositionBoundaries(segments, boundaries ?? []);
  return (
    <Grid columns="implicit" gap="tight" className="prompt-composition is-blocks">
      <CompositionBand
        boundaries={resolvedBoundaries}
        drill={bandDrill}
        segments={segments}
        split={bandSplit}
        total={total}
      />
      {drill === null || drillSegment === null || !drillOpen ? null : (
        <Grid columns="implicit" gap="tight" className="prompt-composition-drill">
          <div className="prompt-composition-drill-head">
            {t("primitives.promptComposition.drillHeadingTemplate", {
              label: drillSegment.label,
            })}
          </div>
          {/* The same split one level down, drawn by the same component: a
              block's parts are characters exactly as its blocks are. */}
          <PromptCompositionBar
            depth={PromptCompositionDepth.Sections}
            segments={drill.segments}
          />
        </Grid>
      )}
      <Row gap="tight-loose" wrap="wrap" className="prompt-composition-keys">
        {segments.map((segment) => (
          <Row as="span" align="baseline" gap="tight" className="prompt-composition-key" key={segment.key}>
            <i aria-hidden="true" data-composition-key={segment.key} />
            <span className="prompt-composition-label">{segment.label}</span>
            <span className="prompt-composition-size">
              {characterCount(segment.characters)}
            </span>
            <SegmentDelta characterDelta={segment.characterDelta} />
          </Row>
        ))}
        {resolvedBoundaries.map((boundary) => (
          <CompositionBoundaryKey boundary={boundary} key={boundary.kind} />
        ))}
      </Row>
    </Grid>
  );
}

/** The block one band opens from, resolved to the segment that carries it. */
type BandDrill = {
  onToggle: () => void;
  open: boolean;
  segment: PromptCompositionSegment;
};

/** The block one band cuts, and the pieces it is drawn in. */
type BandSplit = {
  segment: PromptCompositionSegment;
  slices: readonly SplitSlice[];
};

/**
 * The one band, shared by the two depths that draw the blocks as one bar.
 *
 * The cache mark, the block that opens and the block that is cut are what one
 * recorded assembly adds to it. An index row draws the same shares with none of
 * them and says so by passing `null`, rather than by drawing a second band.
 */
function CompositionBand({
  boundaries,
  drill,
  segments,
  split,
  total,
}: {
  boundaries: readonly ResolvedCompositionBoundary[];
  drill: BandDrill | null;
  segments: readonly PromptCompositionSegment[];
  split: BandSplit | null;
  total: number;
}) {
  return (
    <Row gap="tight" className="prompt-composition-bar">
      {segments.map((segment, index) => {
        // `split` only ever cuts `control_plane`. `stable_prefix` and
        // `extended_prefix` are both bounded by the end of `data_plane`
        // (never reaching into the block after it), so neither ever lands
        // here; see `resolveCompositionBoundaries`. `retained_tail` is the
        // one boundary that does land inside a split segment, and it is
        // drawn separately below, at the one slice edge it can ever be.
        const marks = boundaries
          .filter(
            (boundary) =>
              boundary.segmentIndex === index
              && boundary.kind !== PromptCompositionBoundaryKind.RetainedTail,
          )
          .map((boundary) => (
            <CompositionBoundaryMark boundary={boundary} key={boundary.kind} />
          ));
        const retainedTailBoundary = boundaries.find(
          (boundary) =>
            boundary.segmentIndex === index
            && boundary.kind === PromptCompositionBoundaryKind.RetainedTail,
        );
        // The split branch below draws `retainedTailBoundary` precisely, at
        // the one slice edge it can ever be. Anywhere else this segment is
        // drawn -- drilled, or plain -- it falls back to the ordinary
        // segment-relative mark rather than being silently dropped.
        const fallbackRetainedTailMark =
          retainedTailBoundary === undefined ? null : (
            <CompositionBoundaryMark boundary={retainedTailBoundary} />
          );
        if (drill !== null && segment === drill.segment) {
          return (
            <Button
              aria-expanded={drill.open}
              className="prompt-composition-seg is-drillable"
              data-composition-key={segment.key}
              key={segment.key}
              onClick={drill.onToggle}
              style={{ flexGrow: sharePercent(segment.characters, total) }}
              variant="row"
              {...tooltip(segmentTooltip(segment, total, true), "top")}
            >
              {marks}
              {fallbackRetainedTailMark}
            </Button>
          );
        }
        if (split !== null && segment === split.segment) {
          // retained_tail always ends at the last retained turn's own slice,
          // immediately before the current-mailbox slice that follows it --
          // the same edge `splitSlices` already draws between them -- so it
          // is drawn as a mark at that one slice's trailing edge (100% of
          // its own box) rather than resolved to a percentage of the whole
          // segment.
          const lastTurnSlice = split.slices
            .filter((slice) => slice.part === SplitPart.Turn)
            .at(-1);
          return split.slices.map((slice) => (
            <span
              className="prompt-composition-seg"
              data-composition-key={segment.key}
              data-composition-part={slice.part}
              key={`${segment.key}:${slice.key}`}
              style={{ flexGrow: sharePercent(slice.characters, total) }}
              {...tooltip(slice.tooltip, "top")}
            >
              {retainedTailBoundary === undefined || slice !== lastTurnSlice ? null : (
                <CompositionBoundaryMark
                  boundary={{ ...retainedTailBoundary, localPercent: 100 }}
                />
              )}
            </span>
          ));
        }
        return (
          <span
            className="prompt-composition-seg"
            data-composition-key={segment.key}
            key={segment.key}
            style={{ flexGrow: sharePercent(segment.characters, total) }}
            tabIndex={0}
            {...tooltip(segmentTooltip(segment, total, false), "top")}
          >
            {marks}
            {fallbackRetainedTailMark}
          </span>
        );
      })}
    </Row>
  );
}
