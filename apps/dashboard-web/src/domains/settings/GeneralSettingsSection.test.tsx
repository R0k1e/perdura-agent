// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  LocalizedSettingsDocument,
  LocalizedSettingsField,
  LocalizedSettingsSurface,
} from "./settingsPresentation";
import { GeneralSettingsSection } from "./GeneralSettingsSection";
import type { BackendSectionQuery } from "./BackendSection";
import { LocaleProvider } from "@/infra/i18n/LocaleProvider";

vi.mock("@/app/noticeStore", () => ({
  useNoticeStore: () => ({ pushFailureNotice: vi.fn() }),
}));

// The display-language and agent-language rows both render through the shared
// `Select` primitive, which positions its popover through floating-ui
// (observes element size) and scrolls the active option into view on open —
// jsdom implements neither, so both are stubbed the same way
// primitives/Select.test.tsx stubs them.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

// The Dashboard's display language is a preference of this browser and the two
// profile fields are settings of a scope. They answer the same question, so
// they read as one section — the display language used to sit in a group of its
// own, which the left rail could not reach because the rail lists catalog
// groups and that group was not one.
function profileField(
  overrides: Partial<LocalizedSettingsField> & Pick<LocalizedSettingsField, "key">,
): LocalizedSettingsField {
  return {
    control_kind: "timezone",
    description: `${overrides.key} description`,
    editable: true,
    effective_value: null,
    inherited_from: "builtin",
    local_value: null,
    metadata: null,
    secret: false,
    section: "profile",
    supported_scopes: ["instance", "context"],
    title: overrides.key,
    ...overrides,
  } as LocalizedSettingsField;
}

const PROFILE_SURFACE: LocalizedSettingsSurface = {
  id: "general",
  title: "General",
  groups: [
    {
      field_keys: ["profile.user_timezone"],
      id: "profile",
      kind: "scoped-fields",
      title: "Profile",
    },
  ],
};

const DOCUMENT: LocalizedSettingsDocument = {
  fields: [
    profileField({
      control_kind: "timezone",
      effective_value: "UTC",
      key: "profile.user_timezone",
      title: "User timezone",
    }),
  ],
  context_id: null,
  scope: "instance",
  surfaces: [PROFILE_SURFACE],
  inference_id: null,
  revision: 7,
  lineage: [],
  read_only: false,
};

const IDLE_BACKEND_QUERY = {
  data: undefined,
  error: null,
  isLoading: false,
} as unknown as BackendSectionQuery;

async function renderGeneral() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <LocaleProvider>
        <GeneralSettingsSection
          backendSectionQuery={IDLE_BACKEND_QUERY}
          document={DOCUMENT}
          onSave={async () => undefined}
          scopedSettingsFailed={false}
          scopedSettingsLoading={false}
          surface={PROFILE_SURFACE}
          target={{ scope: "instance" }}
        />
      </LocaleProvider>,
    );
  });
  return { container, root };
}

describe("General settings section", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("carries the display language as the first row of the profile group", async () => {
    const { container, root } = await renderGeneral();

    const rowLabels = [
      ...container.querySelectorAll(".setting-row-label strong"),
    ].map((label) => label.textContent ?? "");
    expect(rowLabels).toEqual([
      "Display language",
      "User timezone",
    ]);

    await act(async () => root.unmount());
  });
});
