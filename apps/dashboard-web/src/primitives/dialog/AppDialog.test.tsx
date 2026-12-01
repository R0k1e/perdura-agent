// @vitest-environment jsdom

import { act, useLayoutEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Button } from "@/primitives/Button";
import { Select } from "@/primitives/Select";
import { AppDialog } from "./AppDialog";
import { PreviewConversationContext } from "./PreviewConversationContext";
import { resetDocumentViewForTest } from "./documentView";

function TestPortalHost() {
  return <div id="dialog-layer-root" />;
}

function DialogHarness() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button onClick={() => setOpen(true)}>Open dialog</Button>
      <AppDialog
        actions={<Button onClick={() => setOpen(false)}>Save</Button>}
        onClose={() => setOpen(false)}
        open={open}
        title="Edit target"
      >
        <input aria-label="Target name" />
      </AppDialog>
    </>
  );
}

describe("AppDialog", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("carries head actions beside the close control and reserves no footer for them", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<><TestPortalHost /><AppDialog headerActions={<Button>Open workspace</Button>} onClose={() => undefined} open title="Preview"><p>Body</p></AppDialog></>));
    try {
      const head = document.querySelector(".dialog-head");
      expect(head?.textContent).toContain("Open workspace");
      expect(document.querySelector(".dialog-actions")).toBeNull();
      const focusOrder = [...(head?.querySelectorAll("button") ?? [])].map(button => button.getAttribute("aria-label") ?? button.textContent);
      expect(focusOrder[0]).not.toBe("Open workspace");
    } finally { await act(async () => root.unmount()); }
  });

  it("remembers the document view and returns to the conversation when the side preview closes", async () => {
    globalThis.localStorage.removeItem("perdura.documentPreviewView");
    resetDocumentViewForTest();
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const closePreview = vi.fn();
    const openConversation = vi.fn();
    const preview = <PreviewConversationContext.Provider value={openConversation}><TestPortalHost /><div id="workspace-preview-slot" /><main><button>Page control</button></main><AppDialog heightTier="document" headerActions={<Button>Act</Button>} onClose={closePreview} open peek title="Notes"><p>Body</p></AppDialog></PreviewConversationContext.Provider>;
    await act(async () => root.render(preview));
    try {
      const surface = () => document.querySelector<HTMLElement>('[role="dialog"]')!;
      const choose = async (index: number) => { await act(async () => surface().querySelector<HTMLButtonElement>(".dialog-view-switch button")?.click());
        await act(async () => document.querySelectorAll<HTMLButtonElement>('[role="option"]')[index]?.click()); };
      expect(surface().querySelector(".dialog-head .dialog-view-switch")).not.toBeNull();
      expect(surface().querySelector(".dialog-body .dialog-view-switch")).toBeNull();
      expect(surface().classList.contains("modal-surface--centred")).toBe(true);
      expect(document.querySelector("main")?.inert).toBe(true);
      await choose(0);
      expect(surface().classList.contains("modal-surface--side")).toBe(true);
      expect(surface().getAttribute("aria-modal")).toBe("false");
      expect(document.querySelector("main")?.inert).not.toBe(true);
      await choose(2);
      expect(surface().classList.contains("modal-surface--full")).toBe(true);
      expect(document.querySelector("main")?.inert).toBe(true);
      await act(async () => root.render(<TestPortalHost />));
      resetDocumentViewForTest();
      await act(async () => root.render(preview));
      expect(surface().classList.contains("modal-surface--full")).toBe(true);
      await act(async () => surface().querySelector<HTMLButtonElement>(".dialog-view-switch button")?.click());
      const selected = document.querySelector('[role="option"][aria-selected="true"]');
      expect(selected?.getAttribute("data-value")).toBe("full");
      await act(async () => document.querySelector<HTMLButtonElement>('[role="option"][data-value="side"]')?.click());
      const close = surface().querySelector<HTMLButtonElement>(".dialog-head-controls > button")!;
      await act(async () => close.click());
      expect(closePreview).toHaveBeenCalledOnce();
      expect(openConversation).toHaveBeenCalledOnce();
    } finally { await act(async () => root.unmount()); globalThis.localStorage.removeItem("perdura.documentPreviewView"); resetDocumentViewForTest(); }
  });

  it("falls back to the centred view when the stored choice is unusable", async () => {
    globalThis.localStorage.setItem("perdura.documentPreviewView", "sideways");
    resetDocumentViewForTest();
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<><TestPortalHost /><AppDialog onClose={() => undefined} open peek title="Notes"><p>Body</p></AppDialog></>));
    try { expect(document.querySelector('[role="dialog"]')?.classList.contains("modal-surface--centred")).toBe(true); }
    finally { await act(async () => root.unmount()); globalThis.localStorage.removeItem("perdura.documentPreviewView"); resetDocumentViewForTest(); }
  });

  it("focuses an initially open dialog after its portal root mounts in the same tree", async () => {
    function InitialDialog() {
      const inputRef = useRef<HTMLInputElement>(null);
      const [open, setOpen] = useState(true);
      return <><main>Background</main><AppDialog open={open} onClose={() => setOpen(false)} title="Search" initialFocusRef={inputRef}><input ref={inputRef} aria-label="Query" /></AppDialog><TestPortalHost /></>;
    }
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    await act(async () => root.render(<InitialDialog />));
    const layer = document.getElementById("dialog-layer-root");
    expect(layer?.contains(document.activeElement)).toBe(true);
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Query");
    await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    await act(async () => root.unmount()); container.remove();
  });
  it("uses a neutral portal root", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<TestPortalHost />);
    });

    const layer = document.getElementById("dialog-layer-root");
    expect(layer).not.toBeNull();
    expect(layer?.hasAttribute("aria-hidden")).toBe(false);

    await act(async () => {
      root.unmount();
    });
  });

  it("contains focus, isolates the background, and restores the opener", async () => {
    const appRoot = document.createElement("div");
    const background = document.createElement("div");
    const dialogLayer = document.createElement("div");
    appRoot.append(background, dialogLayer);
    document.body.appendChild(appRoot);
    dialogLayer.id = "dialog-layer-root";
    const root = createRoot(background);

    await act(async () => {
      root.render(<DialogHarness />);
    });

    const opener = background.querySelector<HTMLButtonElement>("button");
    opener?.focus();
    expect(document.activeElement).toBe(opener);

    await act(async () => {
      opener?.click();
    });

    const dialog = dialogLayer.querySelector<HTMLElement>('[role="dialog"]');
    const close = dialogLayer.querySelector<HTMLButtonElement>(".dialog-head button");
    const save = Array.from(dialogLayer.querySelectorAll<HTMLButtonElement>("button")).find(
      (button) => button.textContent === "Save",
    );
    expect(dialog).not.toBeNull();
    expect(dialog?.getAttribute("aria-labelledby")).not.toBeNull();
    expect(dialogLayer.querySelector("h2")?.textContent).toBe("Edit target");
    expect(background.inert).toBe(true);
    expect(document.activeElement).toBe(close);

    save?.focus();
    await act(async () => {
      save?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "Tab" }));
    });
    expect(document.activeElement).toBe(close);

    close?.focus();
    await act(async () => {
      close?.dispatchEvent(
        new KeyboardEvent("keydown", { bubbles: true, key: "Tab", shiftKey: true }),
      );
    });
    expect(document.activeElement).toBe(save);

    await act(async () => {
      close?.click();
    });

    expect(dialogLayer.querySelector('[role="dialog"]')).toBeNull();
    expect(background.inert).not.toBe(true);
    expect(document.activeElement).toBe(opener);

    await act(async () => {
      root.unmount();
    });
  });

  it("closes when the backdrop itself is clicked, but not when a click inside the surface bubbles to it", async () => {
    const appRoot = document.createElement("div");
    const background = document.createElement("div");
    const dialogLayer = document.createElement("div");
    appRoot.append(background, dialogLayer);
    document.body.appendChild(appRoot);
    dialogLayer.id = "dialog-layer-root";
    const root = createRoot(background);

    await act(async () => {
      root.render(<DialogHarness />);
    });

    const opener = background.querySelector<HTMLButtonElement>("button");
    await act(async () => {
      opener?.click();
    });

    const surface = dialogLayer.querySelector<HTMLElement>(".modal-surface");
    expect(surface).not.toBeNull();
    await act(async () => {
      surface?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(dialogLayer.querySelector('[role="dialog"]')).not.toBeNull();

    const backdrop = dialogLayer.querySelector<HTMLElement>(".modal-backdrop");
    expect(backdrop).not.toBeNull();
    await act(async () => {
      backdrop?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(dialogLayer.querySelector('[role="dialog"]')).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("hides the header close control when the footer already dismisses, and applies the requested height tier", async () => {
    const appRoot = document.createElement("div");
    const background = document.createElement("div");
    const dialogLayer = document.createElement("div");
    appRoot.append(background, dialogLayer);
    document.body.appendChild(appRoot);
    dialogLayer.id = "dialog-layer-root";
    const root = createRoot(background);

    await act(async () => {
      root.render(
        <AppDialog
          actions={<Button onClick={() => undefined}>Cancel</Button>}
          heightTier="confirm"
          onClose={() => undefined}
          open
          showHeaderClose={false}
          title="Delete this?"
        >
          <p>Body</p>
        </AppDialog>,
      );
    });

    expect(dialogLayer.querySelector(".dialog-head button")).toBeNull();
    const surface = dialogLayer.querySelector(".modal-surface");
    expect(surface?.classList.contains("modal-surface--confirm")).toBe(true);

    await act(async () => {
      root.unmount();
    });
  });

  it("keeps the header close control by default, with no height tier class", async () => {
    const appRoot = document.createElement("div");
    const background = document.createElement("div");
    const dialogLayer = document.createElement("div");
    appRoot.append(background, dialogLayer);
    document.body.appendChild(appRoot);
    dialogLayer.id = "dialog-layer-root";
    const root = createRoot(background);

    await act(async () => {
      root.render(
        <AppDialog onClose={() => undefined} open title="Info">
          <p>Body</p>
        </AppDialog>,
      );
    });

    expect(dialogLayer.querySelector(".dialog-head button")).not.toBeNull();
    const surface = dialogLayer.querySelector(".modal-surface");
    expect(surface?.className.includes("modal-surface--")).toBe(false);

    await act(async () => {
      root.unmount();
    });
  });
});

it("keeps portaled Select inside the active boundary and dismisses nested surfaces one at a time", async () => {
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  function Nested() {
    const [outer, setOuter] = useState(false), [inner, setInner] = useState(false);
    return <><button onClick={() => setOuter(true)}>Launch</button><AppDialog open={outer} onClose={() => setOuter(false)} title="Outer"><Select ariaLabel="Recipient" placeholder="Choose recipient" emptyOptionsMessage="No recipients" value="a" options={[{ value: "a", label: "Alpha" }, { value: "b", label: "Beta" }]} onChange={() => undefined} /><button onClick={() => setInner(true)}>Attachment</button><AppDialog open={inner} onClose={() => setInner(false)} title="Inner"><input aria-label="Attachment name" /></AppDialog></AppDialog><TestPortalHost /></>;
  }
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<Nested />));
    const opener = container.querySelector<HTMLButtonElement>("button")!; opener.focus();
    await act(async () => opener.click());
    await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="Recipient"]')?.click());
    const option = document.querySelector<HTMLButtonElement>('[role="option"]')!;
    await act(async () => option.focus());
    expect(document.activeElement).toBe(option);
    await act(async () => option.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(1);
    const attachment = [...document.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "Attachment")!;
    await act(async () => { attachment.focus(); attachment.click(); });
    expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(2);
    expect(document.querySelector<HTMLElement>('[aria-label="Attachment name"]')?.closest('[role="dialog"]')?.contains(document.activeElement)).toBe(true);
    await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(1);
    expect(document.activeElement).toBe(attachment);
    await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(0);
    expect(document.activeElement).toBe(opener);
  } finally { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); }
});

it("skips controls hidden by CSS when choosing initial focus and cycling Tab", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<><style>{".boundary-hidden-control { display: none; }"}</style><AppDialog open onClose={() => undefined} title="Visible controls" showHeaderClose={false} actions={<><button>Save visible</button><button className="boundary-hidden-control">Hidden last</button></>}><button className="boundary-hidden-control">Hidden first</button><input aria-label="Visible name" /></AppDialog><TestPortalHost /></>));
    const input = document.querySelector<HTMLInputElement>('[aria-label="Visible name"]')!;
    expect(document.activeElement).toBe(input);
    const save = [...document.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "Save visible")!;
    await act(async () => { save.focus(); save.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true })); });
    expect(document.activeElement).toBe(input);
  } finally { await act(async () => root.unmount()); container.remove(); }
});


it("preserves an explicitly focused destination when a dialog is removed", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  function Destination({ active }: { active: boolean }) {
    const ref = useRef<HTMLButtonElement>(null);
    useLayoutEffect(() => { if (active) ref.current?.focus(); }, [active]);
    return <button ref={ref}>Destination action</button>;
  }
  function Harness({ open }: { open: boolean }) {
    const launcher = useRef<HTMLButtonElement>(null);
    return <><button ref={launcher}>Launcher</button><Destination active={!open} /><AppDialog open={open} title="Review" returnFocusRef={launcher} onClose={() => undefined}><input aria-label="Draft" /></AppDialog><TestPortalHost /></>;
  }
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<Harness open />));
    await act(async () => root.render(<Harness open={false} />));
    expect(document.activeElement?.textContent).toBe("Destination action");
  } finally { await act(async () => root.unmount()); container.remove(); }
});
