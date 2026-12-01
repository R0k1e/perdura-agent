// @vitest-environment node

import { describe, expect, it } from "vitest";
import { useStyledPage, type StyledPageViewport } from "@/styles/testUtils";

// Reach is asserted as behaviour — where a tap lands — rather than by reading
// the pseudo-element that supplies it. A test that measured `::after` would
// pass on a rule that positions the layer somewhere unreachable, and would have
// to be rewritten if reach were ever supplied another way. What a user has is
// that a finger aimed near a small control hits that control, and that the
// control still looks the size it was designed.
//
// Every case holds the window wide, because the claim is that reach does not
// follow the window. The narrow-mouse case is the control: the same page with a
// fine pointer must not gain a layer that only a finger needs.

const WIDE = { height: 900, width: 1440 } as const;
const NARROW = { height: 844, width: 390 } as const;

// A control designed well under the minimum, rendered exactly as the Button
// primitive emits it at the `row` variant (VARIANT_CLASS.row === "btn btn--row")
// with the chat footer's own class. Its 18px box is what must survive.
const DESIGNED_BOX_PX = 18;

const FIXTURE = `
  <div class="reach-harness">
    <button class="btn btn--row chat-bubble-nav" type="button">a</button>
    <button class="btn btn--row chat-bubble-nav" type="button">b</button>
  </div>
`;

// The two controls sit far enough apart that a point outside the first one's
// visible box is still unambiguously nearer to it than to its neighbour, so a
// hit there attributes to reach rather than to overlap. `flex: none` is
// scaffolding, not a stand-in for a product rule: the narrow viewport is
// smaller than this row wants to be, and a shrunk control would measure its
// flex remainder instead of its designed width.
const HARNESS = `
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  .reach-harness {
    display: flex;
    gap: 120px;
    padding: 40px;
  }
  .reach-harness .btn { flex: none; }
`;

type ReachProbe = Readonly<{
  designedHeight: number;
  designedWidth: number;
  hitsAtCentre: boolean;
  hitsOutsideVisibleBox: boolean;
  outsideOffsetPx: number;
}>;

describe("touch reach", () => {
  const renderPage = useStyledPage();

  const probe = async (options: { hasTouch: boolean; viewport: StyledPageViewport }) => {
    const page = await renderPage({
      harnessStyles: HARNESS,
      hasTouch: options.hasTouch,
      markup: FIXTURE,
      viewport: options.viewport,
    });
    return page.evaluate((minimum): ReachProbe => {
      const control = document.querySelector<HTMLElement>(".chat-bubble-nav");
      if (control === null) {
        throw new Error("touch-reach fixture is incomplete: no .chat-bubble-nav");
      }
      const box = control.getBoundingClientRect();
      const centreX = box.left + box.width / 2;
      const centreY = box.top + box.height / 2;
      // Just past the visible edge, still well inside a centred 44px reach box.
      const offset = minimum / 2 - 2;
      const owns = (x: number, y: number) => {
        const hit = document.elementFromPoint(x, y);
        return hit === control || control.contains(hit);
      };
      return {
        designedHeight: box.height,
        designedWidth: box.width,
        hitsAtCentre: owns(centreX, centreY),
        hitsOutsideVisibleBox: owns(centreX + offset, centreY),
        outsideOffsetPx: offset,
      };
    }, 44);
  };

  it("reaches a finger on a wide touch screen, without resizing the control", async () => {
    const wideTouch = await probe({ hasTouch: true, viewport: WIDE });

    // The defect this pins: a landscape tablet is wide and touched, and the
    // control either had no reach at all or had it by growing to 44px.
    expect(wideTouch.hitsOutsideVisibleBox).toBe(true);
    expect(wideTouch.hitsAtCentre).toBe(true);
    expect([wideTouch.designedWidth, wideTouch.designedHeight]).toEqual([
      DESIGNED_BOX_PX,
      DESIGNED_BOX_PX,
    ]);
  });

  it("reaches a finger on a narrow touch screen too", async () => {
    const narrowTouch = await probe({ hasTouch: true, viewport: NARROW });

    expect(narrowTouch.hitsOutsideVisibleBox).toBe(true);
    expect([narrowTouch.designedWidth, narrowTouch.designedHeight]).toEqual([
      DESIGNED_BOX_PX,
      DESIGNED_BOX_PX,
    ]);
  });

  it("gives a mouse no reach it does not need, at either size", async () => {
    const wideMouse = await probe({ hasTouch: false, viewport: WIDE });
    const narrowMouse = await probe({ hasTouch: false, viewport: NARROW });

    expect(wideMouse.hitsOutsideVisibleBox).toBe(false);
    expect(narrowMouse.hitsOutsideVisibleBox).toBe(false);
    // A mouse still hits what it is pointed at, and the control is unchanged.
    expect(wideMouse.hitsAtCentre).toBe(true);
    expect(narrowMouse.hitsAtCentre).toBe(true);
    expect([narrowMouse.designedWidth, narrowMouse.designedHeight]).toEqual([
      DESIGNED_BOX_PX,
      DESIGNED_BOX_PX,
    ]);
  });
});
