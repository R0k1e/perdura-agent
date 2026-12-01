// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { DataPlaneSection } from "./DataPlaneSection";

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("DataPlaneSection", () => {
  it("renders a caret and a native toggle where children hold rows", () => {
    act(() => {
      root.render(
        <DataPlaneSection count={2} sectionIndex={0} selected={false} title="Functions">
          <div className="data-plane-region">
            <span>fn_one</span>
          </div>
        </DataPlaneSection>,
      );
    });

    expect(container.querySelector("details")).not.toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).not.toBeNull();
    expect(container.textContent).toContain("fn_one");
  });

  it("renders no caret and an inline explanation where children rendered nothing", () => {
    act(() => {
      root.render(
        <DataPlaneSection count={0} sectionIndex={0} selected={false} title="Functions">
          <div className="data-plane-region">
            <div className="data-plane-entry-list" />
          </div>
        </DataPlaneSection>,
      );
    });

    expect(container.querySelector("details")).toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).toBeNull();
    expect(container.querySelector(".status-note")).not.toBeNull();
    expect(container.querySelector(".status-note")?.textContent).not.toBe("");
  });
});
