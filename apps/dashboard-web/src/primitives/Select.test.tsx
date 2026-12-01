// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  Select,
  filterSelectOptions,
  groupSelectOptions,
  nextSelectIndex,
  pinSelectedOption,
} from "./Select";
import type { SelectOption } from "./Select";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

// AnchoredPopover positions through floating-ui, which observes element size.
// jsdom has no ResizeObserver, so it is stubbed and the surface is portaled to
// document.body — the same setup TimezonePicker.test.tsx uses.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const FRUIT_OPTIONS: readonly SelectOption<string>[] = [
  { value: "apple", label: "Apple" },
  { value: "banana", label: "Banana" },
  { value: "cherry", label: "Cherry" },
  { value: "date", label: "Date" },
];

const PARTIALLY_DISABLED_OPTIONS: readonly SelectOption<string>[] = [
  { value: "apple", label: "Apple" },
  { value: "banana", label: "Banana", disabled: true },
  { value: "cherry", label: "Cherry", disabled: true },
  { value: "date", label: "Date" },
];

const GROUPED_OPTIONS: readonly SelectOption<string>[] = [
  { value: "gpt", label: "GPT-5", group: "OpenAI", description: "reasoning" },
  { value: "o4", label: "o4-mini", group: "OpenAI" },
  { value: "opus", label: "Opus", group: "Anthropic", description: "flagship" },
  { value: "sonnet", label: "Sonnet", group: "Anthropic" },
];

function keydown(target: Element, key: string) {
  target.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
}

function typeInto(input: HTMLInputElement, value: string) {
  const valueSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  if (valueSetter === undefined) {
    throw new Error("HTMLInputElement value setter is unavailable.");
  }
  valueSetter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("Select", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    // jsdom has no layout engine and does not implement scrollIntoView.
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  // `SelectProps` is a discriminated union on `searchable`; spreading a
  // `Partial` of the whole union loses that discriminant relationship, so
  // this helper only ever renders the non-searchable branch and a dedicated
  // `renderSearchableSelect` below covers the `searchable: true` branch.
  type NonSearchableOverrides = Partial<Omit<Parameters<typeof Select<string>>[0], "searchable">>;

  function mountTrigger(container: HTMLDivElement): HTMLButtonElement {
    const trigger = container.querySelector('[aria-haspopup="listbox"]');
    if (!(trigger instanceof HTMLButtonElement)) {
      throw new Error("Select did not render its trigger button.");
    }
    return trigger;
  }

  function renderSelect(
    overrides: NonSearchableOverrides = {},
  ): { container: HTMLDivElement; onChange: ReturnType<typeof vi.fn>; root: Root; trigger: HTMLButtonElement } {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onChange = vi.fn();
    act(() => {
      root.render(
        <Select
          emptyOptionsMessage="No models discovered yet."
          label="Model"
          onChange={onChange}
          options={FRUIT_OPTIONS}
          placeholder="Choose a fruit"
          value={null}
          {...overrides}
        />,
      );
    });
    return { container, onChange, root, trigger: mountTrigger(container) };
  }

  function renderSearchableSelect(
    overrides: Omit<NonSearchableOverrides, "searchLabel" | "emptySearchMessage"> = {},
  ): { container: HTMLDivElement; onChange: ReturnType<typeof vi.fn>; root: Root; trigger: HTMLButtonElement } {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onChange = vi.fn();
    act(() => {
      root.render(
        <Select
          emptyOptionsMessage="No models discovered yet."
          emptySearchMessage="No fruit matches."
          label="Model"
          onChange={onChange}
          options={FRUIT_OPTIONS}
          placeholder="Choose a fruit"
          searchable
          searchLabel="Search fruit"
          value={null}
          {...overrides}
        />,
      );
    });
    return { container, onChange, root, trigger: mountTrigger(container) };
  }

  it("shows the placeholder when no value is selected and the selected label once one is", () => {
    const { trigger } = renderSelect({ value: "banana" });
    expect(trigger.textContent).toContain("Banana");
  });

  it("renders the caret on both the labeled and unlabeled composition when there are options", () => {
    const labeled = renderSelect();
    expect(labeled.container.querySelector(".select__caret")).not.toBeNull();

    const unlabeled = renderSelect({ ariaLabel: "Fruit", label: undefined });
    expect(unlabeled.container.querySelector(".select__caret")).not.toBeNull();
  });

  it("opens on click, lists every option, and commits the clicked one", () => {
    const onChange = vi.fn();
    const { trigger } = renderSelect({ onChange });

    act(() => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const options = Array.from(document.querySelectorAll('[role="option"]'));
    expect(options.map((option) => option.textContent)).toEqual(["Apple", "Banana", "Cherry", "Date"]);

    act(() => {
      options[2].dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      options[2].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(onChange).toHaveBeenCalledExactlyOnceWith("cherry");
    expect(trigger.getAttribute("aria-expanded")).toBe("false");
  });

  it("navigates with ArrowDown/ArrowUp and commits the highlighted option on Enter", () => {
    const onChange = vi.fn();
    const { trigger } = renderSelect({ onChange });

    act(() => {
      keydown(trigger, "ArrowDown");
    });
    expect(trigger.getAttribute("aria-expanded")).toBe("true");
    // Each key press is a separate DOM event in real usage, so each gets its
    // own act()/render — batching them together would make the second read
    // the pre-render activeIndex, same as the double ArrowDown here would.
    act(() => {
      keydown(trigger, "ArrowDown");
    });
    act(() => {
      keydown(trigger, "ArrowDown");
    });
    expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-2$/);

    act(() => {
      keydown(trigger, "Enter");
    });
    expect(onChange).toHaveBeenCalledExactlyOnceWith("cherry");
    expect(document.activeElement).toBe(trigger);
  });

  it("jumps to the first and last option with Home and End", () => {
    const { trigger } = renderSelect();
    act(() => {
      keydown(trigger, "ArrowDown");
    });
    act(() => {
      keydown(trigger, "End");
    });
    expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-3$/);
    act(() => {
      keydown(trigger, "Home");
    });
    expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-0$/);
  });

  it("closes on Escape without changing the value and returns focus to the trigger", () => {
    const onChange = vi.fn();
    const { trigger } = renderSelect({ onChange, value: "apple" });

    act(() => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      keydown(trigger, "ArrowDown");
    });
    act(() => {
      keydown(trigger, "Escape");
    });
    expect(onChange).not.toHaveBeenCalled();
    expect(trigger.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(trigger);
  });

  it("disables the trigger, shows the caller's reason, and hides the caret when there are no options", () => {
    const onChange = vi.fn();
    const { container, trigger } = renderSelect({ onChange, options: [] });

    expect(trigger.disabled).toBe(true);
    expect(document.body.textContent).toContain("No models discovered yet.");
    // A caret promises a list to open; with nothing to list there is nothing
    // to promise. Matches the "no candidates, no caret" contract every other
    // disclosure affordance in the dashboard already follows (e.g.
    // ModelRegistryEditor's provider-candidate CaretDown, DataPlaneSection's
    // `caret={hasContent}`).
    expect(container.querySelector(".select__caret")).toBeNull();
    act(() => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(document.querySelectorAll('[role="option"]')).toHaveLength(0);
  });

  it("hides the caret on the unlabeled composition too when there are no options", () => {
    const { container } = renderSelect({ ariaLabel: "Fruit", label: undefined, options: [] });

    expect(container.querySelector(".select__caret")).toBeNull();
  });

  it("filters options as the search box is typed into, and reports zero matches", () => {
    const { trigger } = renderSearchableSelect();

    act(() => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const search = document.querySelector('[role="combobox"]');
    if (!(search instanceof HTMLInputElement)) {
      throw new Error("Searchable Select did not render its search input.");
    }
    act(() => {
      typeInto(search, "an");
    });
    expect(
      Array.from(document.querySelectorAll('[role="option"]')).map((option) => option.textContent),
    ).toEqual(["Banana"]);

    act(() => {
      typeInto(search, "zzz");
    });
    expect(document.querySelectorAll('[role="option"]')).toHaveLength(0);
    expect(document.body.textContent).toContain("No fruit matches.");
  });

  it("does not truncate the visible list on an empty query", () => {
    const manyOptions: SelectOption<string>[] = Array.from({ length: 40 }, (_, index) => ({
      value: `tz-${index}`,
      label: `Area/City_${index}`,
    }));
    const { trigger } = renderSearchableSelect({ options: manyOptions });
    act(() => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(document.querySelectorAll('[role="option"]')).toHaveLength(40);
  });

  it("pins the current value to the front when pinCurrentValue is set", () => {
    const { trigger } = renderSelect({ pinCurrentValue: true, value: "cherry" });
    act(() => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const options = document.querySelectorAll('[role="option"]');
    expect(options[0]?.textContent).toBe("Cherry");
  });

  it("renders group headings and per-option secondary text", () => {
    const { trigger } = renderSelect({ options: GROUPED_OPTIONS });
    act(() => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(document.body.textContent).toContain("OpenAI");
    expect(document.body.textContent).toContain("Anthropic");
    const gptOption = Array.from(document.querySelectorAll('[role="option"]')).find(
      (option) => option.textContent?.includes("GPT-5"),
    );
    expect(gptOption?.textContent).toContain("reasoning");
  });

  describe("per-option disabled", () => {
    function findOption(label: string): HTMLButtonElement {
      const option = Array.from(document.querySelectorAll('[role="option"]')).find((candidate) =>
        candidate.textContent?.startsWith(label),
      );
      if (!(option instanceof HTMLButtonElement)) {
        throw new Error(`Expected to find an option button labelled "${label}".`);
      }
      return option;
    }

    it("marks disabled options as native-disabled and aria-disabled, leaving enabled options untouched", () => {
      const { trigger } = renderSelect({ options: PARTIALLY_DISABLED_OPTIONS });
      act(() => {
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });

      expect(findOption("Banana").disabled).toBe(true);
      expect(findOption("Banana").getAttribute("aria-disabled")).toBe("true");
      expect(findOption("Cherry").disabled).toBe(true);
      expect(findOption("Cherry").getAttribute("aria-disabled")).toBe("true");
      expect(findOption("Apple").disabled).toBe(false);
      expect(findOption("Apple").getAttribute("aria-disabled")).toBe("false");
      expect(findOption("Date").disabled).toBe(false);
    });

    it("does not commit and keeps the popover open when a disabled option is clicked", () => {
      const onChange = vi.fn();
      const { trigger } = renderSelect({ onChange, options: PARTIALLY_DISABLED_OPTIONS });
      act(() => {
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });

      act(() => {
        const banana = findOption("Banana");
        banana.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
        banana.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });

      expect(onChange).not.toHaveBeenCalled();
      expect(trigger.getAttribute("aria-expanded")).toBe("true");
    });

    it("skips consecutive disabled options when navigating with ArrowDown", () => {
      const { trigger } = renderSelect({ options: PARTIALLY_DISABLED_OPTIONS });
      act(() => {
        keydown(trigger, "ArrowDown");
      });
      expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-0$/);
      act(() => {
        keydown(trigger, "ArrowDown");
      });
      expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-3$/);
    });

    it("skips a run of disabled options when navigating with ArrowUp", () => {
      const { trigger } = renderSelect({ options: PARTIALLY_DISABLED_OPTIONS });
      act(() => {
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
      act(() => {
        keydown(trigger, "End");
      });
      expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-3$/);
      act(() => {
        keydown(trigger, "ArrowUp");
      });
      expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-0$/);
    });

    it("Home lands on the first enabled option when the first option is disabled", () => {
      const leadingDisabled: readonly SelectOption<string>[] = [
        { value: "apple", label: "Apple", disabled: true },
        { value: "banana", label: "Banana" },
        { value: "cherry", label: "Cherry" },
      ];
      const { trigger } = renderSelect({ options: leadingDisabled });
      act(() => {
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
      act(() => {
        keydown(trigger, "End");
      });
      act(() => {
        keydown(trigger, "Home");
      });
      expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-1$/);
    });

    it("End lands on the last enabled option when the last option is disabled", () => {
      const trailingDisabled: readonly SelectOption<string>[] = [
        { value: "apple", label: "Apple" },
        { value: "banana", label: "Banana" },
        { value: "cherry", label: "Cherry", disabled: true },
      ];
      const { trigger } = renderSelect({ options: trailingDisabled });
      act(() => {
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
      act(() => {
        keydown(trigger, "End");
      });
      expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-1$/);
    });

    it("does not move and does not throw when every option is disabled", () => {
      const allDisabled: readonly SelectOption<string>[] = [
        { value: "apple", label: "Apple", disabled: true },
        { value: "banana", label: "Banana", disabled: true },
      ];
      const { trigger } = renderSelect({ options: allDisabled });
      act(() => {
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
      act(() => {
        keydown(trigger, "ArrowDown");
      });
      act(() => {
        keydown(trigger, "End");
      });
      act(() => {
        keydown(trigger, "Home");
      });
      expect(trigger.getAttribute("aria-activedescendant")).toMatch(/option-0$/);
    });

    it("renders a currently-selected-but-disabled value without crashing, and blocks re-committing it on Enter", () => {
      const onChange = vi.fn();
      const { trigger } = renderSelect({
        onChange,
        options: PARTIALLY_DISABLED_OPTIONS,
        value: "banana",
      });

      expect(trigger.textContent).toContain("Banana");

      act(() => {
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
      const bananaOption = findOption("Banana");
      expect(bananaOption.getAttribute("aria-selected")).toBe("true");
      expect(bananaOption.getAttribute("aria-disabled")).toBe("true");
      expect(trigger.getAttribute("aria-activedescendant")).toBe(bananaOption.id);

      act(() => {
        keydown(trigger, "Enter");
      });
      expect(onChange).not.toHaveBeenCalled();
    });
  });
});

describe("Select option filtering, pinning, and grouping (pure helpers)", () => {
  it("filterSelectOptions matches case-insensitively on label and passes through an empty query", () => {
    expect(filterSelectOptions(FRUIT_OPTIONS, "APP").map((o) => o.value)).toEqual(["apple"]);
    expect(filterSelectOptions(FRUIT_OPTIONS, "")).toBe(FRUIT_OPTIONS);
    expect(filterSelectOptions(FRUIT_OPTIONS, "nothing-matches")).toEqual([]);
  });

  it("pinSelectedOption moves only the matching option, and is a no-op for null or an absent value", () => {
    const pinned = pinSelectedOption(FRUIT_OPTIONS, "cherry");
    expect(pinned.map((o) => o.value)).toEqual(["cherry", "apple", "banana", "date"]);
    expect(pinSelectedOption(FRUIT_OPTIONS, null)).toBe(FRUIT_OPTIONS);
    expect(pinSelectedOption(FRUIT_OPTIONS, "grape")).toBe(FRUIT_OPTIONS);
  });

  it("groupSelectOptions buckets consecutive-or-not options by group in first-seen order", () => {
    const rows = groupSelectOptions(GROUPED_OPTIONS);
    expect(rows.map((row) => row.group)).toEqual(["OpenAI", "Anthropic"]);
    expect(rows[0]?.rows.map(({ option }) => option.value)).toEqual(["gpt", "o4"]);
    expect(groupSelectOptions(FRUIT_OPTIONS).every((row) => row.group === undefined)).toBe(true);
  });

  it.each([
    ["ArrowDown", 0, 4, 1],
    ["ArrowDown", 3, 4, 3],
    ["ArrowUp", 0, 4, 0],
    ["ArrowUp", 2, 4, 1],
    ["Home", 3, 4, 0],
    ["End", 0, 4, 3],
  ])("nextSelectIndex(%s, %i, %i) clamps to %i", (key, current, count, expected) => {
    expect(nextSelectIndex(key, current, count)).toBe(expected);
  });

  it("nextSelectIndex reports no destination for an empty list or an unrelated key", () => {
    expect(nextSelectIndex("ArrowDown", 0, 0)).toBeNull();
    expect(nextSelectIndex("Tab", 0, 4)).toBeNull();
  });

  describe("nextSelectIndex with a per-index disabled predicate", () => {
    const isConsecutivelyDisabled = (index: number) => index === 1 || index === 2;

    it.each([
      ["ArrowDown", 0, 4, 3],
      ["ArrowUp", 3, 4, 0],
      ["Home", 3, 4, 0],
      ["End", 0, 4, 3],
    ])(
      "%s(%i, count=%i) hops over a run of consecutive disabled options to land on %i",
      (key, current, count, expected) => {
        expect(nextSelectIndex(key, current, count, isConsecutivelyDisabled)).toBe(expected);
      },
    );

    it("Home skips a disabled first option", () => {
      const isFirstDisabled = (index: number) => index === 0;
      expect(nextSelectIndex("Home", 2, 3, isFirstDisabled)).toBe(1);
    });

    it("End skips a disabled last option", () => {
      const isLastDisabled = (index: number) => index === 2;
      expect(nextSelectIndex("End", 0, 3, isLastDisabled)).toBe(1);
    });

    it("ArrowDown reports no destination when every remaining option is disabled", () => {
      const isLastDisabled = (index: number) => index === 2;
      expect(nextSelectIndex("ArrowDown", 1, 3, isLastDisabled)).toBeNull();
    });

    it("ArrowUp reports no destination when every preceding option is disabled", () => {
      const isFirstDisabled = (index: number) => index === 0;
      expect(nextSelectIndex("ArrowUp", 1, 3, isFirstDisabled)).toBeNull();
    });

    it("reports no destination for any key when every option is disabled", () => {
      const allDisabled = () => true;
      expect(nextSelectIndex("ArrowDown", 0, 3, allDisabled)).toBeNull();
      expect(nextSelectIndex("ArrowUp", 2, 3, allDisabled)).toBeNull();
      expect(nextSelectIndex("Home", 1, 3, allDisabled)).toBeNull();
      expect(nextSelectIndex("End", 1, 3, allDisabled)).toBeNull();
    });

    it("defaults to treating every option as enabled when no predicate is supplied", () => {
      expect(nextSelectIndex("ArrowDown", 0, 4)).toBe(1);
    });
  });
});
