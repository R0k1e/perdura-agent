// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { SettingField, SettingsRow, SettingsGroup, SettingsSectionFrame } from "./settingsDisplay";

describe("SettingsRow", () => {
  let container: HTMLDivElement | null = null;

  afterEach(() => {
    if (container !== null) {
      act(() => {
        createRoot(container as HTMLDivElement).unmount();
      });
      container.remove();
      container = null;
    }
  });

  it("places a group directly below the category heading and retains its focus anchor", () => {
    container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    act(() => root.render(<><h1>General</h1><SettingsSectionFrame><SettingsGroup anchorId="settings-group-profile" title="Profile"><SettingsRow label="User timezone">Asia/Singapore</SettingsRow></SettingsGroup></SettingsSectionFrame></>));
    expect([...container.querySelectorAll("h1,h2,h3")].map(heading => [heading.tagName, heading.textContent])).toEqual([["H1", "General"], ["H2", "Profile"]]);
    const anchor = container.querySelector<HTMLElement>("#settings-group-profile");
    expect(anchor?.tabIndex).toBe(-1);
    anchor?.focus();
    expect(document.activeElement).toBe(anchor);
    act(() => root.unmount());
  });

  // A native browser tooltip must never expose the raw internal config key
  // (e.g. "profile.user_timezone") — that leaks an implementation identifier to
  // the reader for no benefit, and it is unrelated to what the row's label
  // already states in plain language. `SettingField` no longer accepts a
  // `configKey` prop at all, so there is nothing left that could route into one.
  it("renders no native title tooltip", () => {
    container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    act(() => {
      root.render(
        <SettingField label="用户时区">
          <span>Asia/Shanghai</span>
        </SettingField>,
      );
    });
    const row = container.querySelector(".setting-row");
    expect(row).not.toBeNull();
    expect(row?.hasAttribute("title")).toBe(false);
  });

  it("SettingsRow itself renders no title attribute regardless of caller", () => {
    container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    act(() => {
      root.render(
        <SettingsRow label="常规">
          <span>content</span>
        </SettingsRow>,
      );
    });
    const row = container.querySelector(".setting-row");
    expect(row?.hasAttribute("title")).toBe(false);
  });
});
