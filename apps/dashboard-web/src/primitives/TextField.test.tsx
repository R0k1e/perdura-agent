// @vitest-environment jsdom

import { act } from "react";
import type { ReactElement } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TextField } from "./TextField";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function typeInto(target: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype = target instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const valueSetter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
  if (valueSetter === undefined) {
    throw new Error("value setter is unavailable.");
  }
  valueSetter.call(target, value);
  target.dispatchEvent(new Event("input", { bubbles: true }));
}

function keydown(target: Element, key: string) {
  target.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
}

function focusOut(target: Element, relatedTarget: Element | null) {
  target.dispatchEvent(new FocusEvent("focusout", { bubbles: true, cancelable: true, relatedTarget }));
}

function renderInto(element: ReactElement): { container: HTMLDivElement; root: Root } {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  return { container, root };
}

describe("TextField (editing mode)", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("reports every keystroke through onChange", () => {
    const onChange = vi.fn();
    const { container } = renderInto(<TextField ariaLabel="Channel name" onChange={onChange} value="" />);
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("TextField did not render an input.");
    }
    act(() => typeInto(input, "growth-team"));
    expect(onChange).toHaveBeenCalledExactlyOnceWith("growth-team");
  });

  it("calls onSubmit with the current value on Enter", () => {
    const onSubmit = vi.fn();
    const { container } = renderInto(
      <TextField ariaLabel="Job goal" onChange={vi.fn()} onSubmit={onSubmit} value="ship it" />,
    );
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("TextField did not render an input.");
    }
    act(() => keydown(input, "Enter"));
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith("ship it");
  });

  it("shows a clear button only once there is content, clears it, and refocuses the input", () => {
    const onChange = vi.fn();
    const { container, root } = renderInto(
      <TextField ariaLabel="Search" clearLabel="Clear search" onChange={onChange} value="" />,
    );
    expect(container.querySelector(".text-field__clear")).toBeNull();

    act(() => {
      root.render(<TextField ariaLabel="Search" clearLabel="Clear search" onChange={onChange} value="query" />);
    });
    const clearButton = container.querySelector(".text-field__clear");
    if (!(clearButton instanceof HTMLButtonElement)) {
      throw new Error("TextField did not render its clear button once value was non-empty.");
    }
    act(() => clearButton.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(onChange).toHaveBeenCalledExactlyOnceWith("");
    const input = container.querySelector("input");
    expect(document.activeElement).toBe(input);
  });

  it("never shows a clear button unless the caller supplies clearLabel, even with content", () => {
    const { container } = renderInto(<TextField ariaLabel="Search" onChange={vi.fn()} value="query" />);
    expect(container.querySelector(".text-field__clear")).toBeNull();
  });

  it("renders the error message next to the field and marks it aria-invalid", () => {
    const { container } = renderInto(
      <TextField ariaLabel="API key" errorMessage="Key must start with sk-" onChange={vi.fn()} value="bad" />,
    );
    const input = container.querySelector("input");
    expect(input?.getAttribute("aria-invalid")).toBe("true");
    expect(container.querySelector(".text-field__error")?.textContent).toBe("Key must start with sk-");
  });

  it("renders a prefix icon and applies the monospace modifier", () => {
    const { container } = renderInto(
      <TextField
        ariaLabel="Path"
        icon={<span data-testid="prefix-icon" />}
        monospace
        onChange={vi.fn()}
        value="/var/log"
      />,
    );
    expect(container.querySelector('[data-testid="prefix-icon"]')).not.toBeNull();
    expect(container.querySelector(".text-field--monospace")).not.toBeNull();
  });

  it("supports multiline with a live character counter", () => {
    const onChange = vi.fn();
    const { container } = renderInto(
      <TextField ariaLabel="Description" maxLength={20} multiline onChange={onChange} value="hello" />,
    );
    const textarea = container.querySelector("textarea");
    if (!(textarea instanceof HTMLTextAreaElement)) {
      throw new Error("TextField did not render a textarea for multiline.");
    }
    expect(container.querySelector(".text-field__counter")?.textContent).toBe("5/20");
    act(() => keydown(textarea, "Enter"));
    // Enter must insert a newline in a textarea, never submit.
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe("TextField (click-to-edit mode)", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("switches to an editable input on click and saves the draft on Enter", () => {
    const onCommit = vi.fn();
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Channel name"
        mode="clickToEdit"
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Edit channel name"
        value="general"
      />,
    );
    const displayButton = container.querySelector(".text-field-inline");
    if (!(displayButton instanceof HTMLButtonElement)) {
      throw new Error("Click-to-edit TextField did not render its display trigger.");
    }
    expect(displayButton.textContent).toContain("general");

    act(() => displayButton.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Click-to-edit TextField did not switch to an input.");
    }
    expect(input.value).toBe("general");

    act(() => typeInto(input, "renamed-channel"));
    act(() => keydown(input, "Enter"));
    expect(onCommit).toHaveBeenCalledExactlyOnceWith("renamed-channel");
    expect(container.querySelector("input")).toBeNull();
  });

  it("discards the draft on Escape without calling onCommit", () => {
    const onCommit = vi.fn();
    const onCancel = vi.fn();
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Channel name"
        mode="clickToEdit"
        onCancel={onCancel}
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Edit channel name"
        value="general"
      />,
    );
    const displayButton = container.querySelector(".text-field-inline");
    act(() => displayButton?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Click-to-edit TextField did not switch to an input.");
    }
    act(() => typeInto(input, "discarded"));
    act(() => keydown(input, "Escape"));

    expect(onCommit).not.toHaveBeenCalled();
    expect(onCancel).toHaveBeenCalledOnce();
    expect(container.querySelector(".text-field-inline")?.textContent).toContain("general");
  });

  it("saves and cancels through the explicit buttons, matching the keyboard paths", () => {
    const onCommit = vi.fn();
    const { container, root } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Value"
        mode="clickToEdit"
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Edit"
        value="v1"
      />,
    );
    act(() => container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    {
      const input = container.querySelector("input");
      if (!(input instanceof HTMLInputElement)) {
        throw new Error("Missing input after entering edit mode.");
      }
      act(() => typeInto(input, "v2"));
    }
    const saveButton = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Save");
    act(() => saveButton?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(onCommit).toHaveBeenCalledExactlyOnceWith("v2");

    act(() => {
      root.render(
        <TextField
          cancelLabel="Cancel"
          editingLabel="Value"
          mode="clickToEdit"
          onCommit={onCommit}
          saveLabel="Save"
          triggerLabel="Edit"
          value="v2"
        />,
      );
    });
    act(() => container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    {
      const input = container.querySelector("input");
      if (!(input instanceof HTMLInputElement)) {
        throw new Error("Missing input after re-entering edit mode.");
      }
      act(() => typeInto(input, "v3-discarded"));
    }
    const cancelButton = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Cancel");
    act(() => cancelButton?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(onCommit).toHaveBeenCalledOnce();
    expect(container.querySelector(".text-field-inline")?.textContent).toContain("v2");
  });

  it("supports a multiline draft where Enter inserts a newline instead of saving", () => {
    const onCommit = vi.fn();
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Description"
        mode="clickToEdit"
        multiline
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Edit description"
        value="Task description"
      />,
    );
    act(() => container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    const textarea = container.querySelector("textarea");
    if (!(textarea instanceof HTMLTextAreaElement)) {
      throw new Error("Click-to-edit TextField did not render a textarea for multiline.");
    }
    act(() => keydown(textarea, "Enter"));
    expect(onCommit).not.toHaveBeenCalled();
    const saveButton = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Save");
    act(() => saveButton?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(onCommit).toHaveBeenCalledOnce();
  });

  it("renders a static, non-interactive display when disabled", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        disabled
        editingLabel="Value"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        triggerLabel="Edit"
        value="locked"
      />,
    );
    expect(container.querySelector(".text-field-inline.is-static")).not.toBeNull();
    expect(container.querySelector("button.text-field-inline")).toBeNull();
    expect(container.textContent).toContain("locked");
  });

  it("shows the caller's empty-state placeholder when there is no value yet", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Goal"
        emptyPlaceholder="No goal set"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        triggerLabel="Edit goal"
        value=""
      />,
    );
    expect(container.querySelector(".text-field-inline.is-empty")?.textContent).toContain("No goal set");
  });

  it("throws when neither `label` nor `editingLabel` is supplied, so the editor input is never left without an accessible name", () => {
    expect(() =>
      renderInto(
        <TextField
          cancelLabel="Cancel"
          mode="clickToEdit"
          onCommit={vi.fn()}
          saveLabel="Save"
          triggerLabel="Edit"
          value="v1"
        />,
      ),
    ).toThrow(/accessible name/);
  });

  it("gives the trigger a hover tooltip and accessible name distinct from the editor's field label", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Job name"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        triggerLabel="Rename job"
        value="alpha"
      />,
    );
    const displayButton = container.querySelector(".text-field-inline");
    if (!(displayButton instanceof HTMLButtonElement)) {
      throw new Error("Click-to-edit TextField did not render its display trigger.");
    }
    expect(displayButton.getAttribute("aria-label")).toBe("Rename job");
    expect(displayButton.getAttribute("data-tooltip")).toBe("Rename job");

    act(() => displayButton.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Click-to-edit TextField did not switch to an input.");
    }
    expect(input.getAttribute("aria-label")).toBe("Job name");
  });

  it("associates a visible `label` with the editor input via aria-labelledby instead of duplicating it as aria-label", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        label="Channel name"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        triggerLabel="Rename channel"
        value="general"
      />,
    );
    act(() =>
      container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    const input = container.querySelector("input");
    const labelSpan = container.querySelector(".text-field-inline-editor__label");
    if (!(input instanceof HTMLInputElement) || labelSpan === null || labelSpan.id === "") {
      throw new Error("Expected a labelled input paired with a visible label span.");
    }
    expect(input.getAttribute("aria-labelledby")).toBe(labelSpan.id);
    expect(input.hasAttribute("aria-label")).toBe(false);
  });

  it("never shows the pencil affordance unless the caller opts in with showEditIcon", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Value"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        triggerLabel="Edit"
        value="v1"
      />,
    );
    expect(container.querySelector(".text-field-inline__edit-icon")).toBeNull();
  });

  it("shows the pencil affordance once the caller passes showEditIcon", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Value"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        showEditIcon
        triggerLabel="Edit"
        value="v1"
      />,
    );
    expect(container.querySelector(".text-field-inline__edit-icon")).not.toBeNull();
  });

  it("renders the disabled static display as a plain div by default", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        disabled
        editingLabel="Job name"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        triggerLabel="Rename job"
        value="alpha"
      />,
    );
    const staticNode = container.querySelector(".text-field-inline.is-static");
    expect(staticNode?.tagName).toBe("DIV");
  });

  it("lets the caller pick a heading tag for the disabled static display, so a read-only job title stays an <h2>", () => {
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        disabled
        editingLabel="Job name"
        mode="clickToEdit"
        onCommit={vi.fn()}
        saveLabel="Save"
        staticTag="h2"
        triggerLabel="Rename job"
        value="alpha"
      />,
    );
    const staticNode = container.querySelector(".text-field-inline.is-static");
    expect(staticNode?.tagName).toBe("H2");
    expect(staticNode?.textContent).toContain("alpha");
  });

  it("never auto-commits on blur unless the caller opts in with commitOnBlur", () => {
    const onCommit = vi.fn();
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        editingLabel="Value"
        mode="clickToEdit"
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Edit"
        value="v1"
      />,
    );
    act(() =>
      container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Missing input after entering edit mode.");
    }
    act(() => typeInto(input, "v2"));
    act(() => focusOut(input, document.body));
    expect(onCommit).not.toHaveBeenCalled();
    expect(container.querySelector("input")).not.toBeNull();
  });

  it("commits the draft once focus truly leaves the editor when commitOnBlur is enabled", () => {
    const onCommit = vi.fn();
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        commitOnBlur
        editingLabel="Job name"
        mode="clickToEdit"
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Rename job"
        value="alpha"
      />,
    );
    act(() =>
      container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Missing input after entering edit mode.");
    }
    act(() => typeInto(input, "beta"));
    act(() => focusOut(input, document.body));
    expect(onCommit).toHaveBeenCalledExactlyOnceWith("beta");
    expect(container.querySelector("input")).toBeNull();
  });

  it("does not let a blur-driven auto-commit race ahead of the Cancel button when commitOnBlur is enabled", () => {
    const onCommit = vi.fn();
    const onCancel = vi.fn();
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        commitOnBlur
        editingLabel="Job name"
        mode="clickToEdit"
        onCancel={onCancel}
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Rename job"
        value="alpha"
      />,
    );
    act(() =>
      container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Missing input after entering edit mode.");
    }
    act(() => typeInto(input, "beta-discarded"));
    const cancelButton = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Cancel",
    );
    if (!(cancelButton instanceof HTMLButtonElement)) {
      throw new Error("Missing Cancel button after entering edit mode.");
    }
    // Clicking Cancel blurs the input first (relatedTarget = the button
    // receiving focus). That blur alone must not commit — only the Cancel
    // button's own click handler may decide the outcome.
    act(() => focusOut(input, cancelButton));
    expect(onCommit).not.toHaveBeenCalled();
    act(() => cancelButton.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(onCommit).not.toHaveBeenCalled();
    expect(onCancel).toHaveBeenCalledOnce();
    expect(container.querySelector(".text-field-inline")?.textContent).toContain("alpha");
  });

  it("does not let a blur-driven auto-commit race ahead of the Save button when commitOnBlur is enabled", () => {
    const onCommit = vi.fn();
    const { container } = renderInto(
      <TextField
        cancelLabel="Cancel"
        commitOnBlur
        editingLabel="Job name"
        mode="clickToEdit"
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Rename job"
        value="alpha"
      />,
    );
    act(() =>
      container.querySelector(".text-field-inline")?.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Missing input after entering edit mode.");
    }
    act(() => typeInto(input, "beta"));
    const saveButton = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Save",
    );
    if (!(saveButton instanceof HTMLButtonElement)) {
      throw new Error("Missing Save button after entering edit mode.");
    }
    act(() => focusOut(input, saveButton));
    expect(onCommit).not.toHaveBeenCalled();
    act(() => saveButton.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(onCommit).toHaveBeenCalledExactlyOnceWith("beta");
  });

  // AnchoredPopover observes element size to keep the surface placed; jsdom
  // lacks ResizeObserver, so it is stubbed for this one test.
  class TestResizeObserver implements ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }

  it("renders the editor as a portaled popover instead of inline when asPopover is set, so a height-bounded ancestor cannot clip Cancel/Save", () => {
    vi.stubGlobal("ResizeObserver", TestResizeObserver);
    const onCommit = vi.fn();
    const { container } = renderInto(
      <TextField
        asPopover
        cancelLabel="Cancel"
        editingLabel="Job name"
        mode="clickToEdit"
        onCommit={onCommit}
        saveLabel="Save"
        triggerLabel="Rename job"
        value="alpha"
      />,
    );

    // The trigger stays mounted (unlike the inline mode, which replaces it),
    // and no editor has opened yet.
    const trigger = container.querySelector(".text-field-inline");
    expect(trigger).not.toBeNull();
    expect(container.querySelector(".text-field-inline-editor")).toBeNull();

    act(() => trigger?.dispatchEvent(new MouseEvent("click", { bubbles: true })));

    // The editor never lands inside `container` (the bounded ancestor a
    // real caller would place the trigger in) — it is portaled to the
    // dedicated popover layer root, same as every other anchored popover.
    expect(container.querySelector(".text-field-inline-editor")).toBeNull();
    const popoverRoot = document.getElementById("popover-layer-root");
    const input = popoverRoot?.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("Popover editor did not portal an input to the popover layer root.");
    }
    expect(input.value).toBe("alpha");
    const saveButton = Array.from(popoverRoot?.querySelectorAll("button") ?? []).find(
      (button) => button.textContent === "Save",
    );
    expect(saveButton).not.toBeUndefined();

    act(() => typeInto(input, "beta"));
    act(() => keydown(input, "Enter"));
    expect(onCommit).toHaveBeenCalledExactlyOnceWith("beta");
    expect(document.getElementById("popover-layer-root")?.querySelector("input")).toBeNull();

    vi.unstubAllGlobals();
  });
});
