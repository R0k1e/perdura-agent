// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { NoticeStoreProvider, useNoticeStore } from "@/app/noticeStore";
import { readWorkDirectoryPreferences } from "@/app/workDirectoryPreferences";
import { WorkPinControl } from "./WorkPinControl";

function Notices() { const { notices } = useNoticeStore(); return <aside>{notices.map((notice) => <div key={notice.id} role="status">{notice.message}</div>)}</aside>; }

describe("shared work pin controls", () => {
  it("shares a persisted Context pin between header and directory, and reports a failed save", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    window.localStorage.clear();
    const container = document.createElement("div");
    const root = createRoot(container);
    const onAction = vi.fn();
    await act(async () => root.render(<NoticeStoreProvider><header><WorkPinControl onAction={onAction} target={{ connectionId: "local", contextId: "research", inferenceId: "run" }} /></header><article><WorkPinControl onAction={onAction} target={{ connectionId: "local", contextId: "research", inferenceId: null }} /></article><Notices /></NoticeStoreProvider>));
    const controls = Array.from(container.querySelectorAll<HTMLButtonElement>("button"));
    await act(async () => controls[0]?.click());
    expect(controls.map((control) => control.getAttribute("aria-pressed"))).toEqual(["true", "true"]);
    expect(onAction).toHaveBeenCalledOnce();
    expect(readWorkDirectoryPreferences(window.localStorage).pins).toEqual([{ connectionId: "local", contextId: "research" }]);
    const failedSave = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("quota"); });
    await act(async () => controls[1]?.click());
    expect(controls.map((control) => control.getAttribute("aria-pressed"))).toEqual(["false", "false"]);
    expect(onAction).toHaveBeenCalledOnce();
    expect(container.querySelectorAll('[role="status"]')).toHaveLength(1);
    failedSave.mockRestore();
    await act(async () => root.unmount());
  });
});
