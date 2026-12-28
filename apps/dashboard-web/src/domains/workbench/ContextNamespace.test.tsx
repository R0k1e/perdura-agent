// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import type { DashboardNamespaceViewOutput } from "@/generated/ui/schemas";
import { NamespaceContent } from "./ContextNamespace";

afterEach(() => {
  setLocale(Locale.EN);
  document.body.innerHTML = "";
});

const FIXTURE: DashboardNamespaceViewOutput = {
  context_id: "ctx-1",
  cursor: "10",
  observed_at: 1_700_000_500,
  left_by: { context_id: "ctx-1", inference_id: "inf-1", code_run_id: "r_abc" },
  total_bytes: 2_500_128,
  removed: [],
  oversized_resident_bytes: 1_000_000,
  variables: [
    {
      name: "summary",
      type_label: "str",
      excerpt: "'ready'",
      estimated_bytes: 64,
      oversized: false,
      saved: true,
      written_by: { context_id: "ctx-1", inference_id: "inf-1", code_run_id: "r_abc" },
      written_by_title: "Prepare report",
    },
    {
      name: "raw_blob",
      type_label: "bytes",
      excerpt: "b'...'",
      estimated_bytes: 2_500_000,
      oversized: true,
      saved: false,
      unsaved_kind: "buffer_over_object_limit",
      unsaved_buffer_bytes: 2_500_000,
      unsaved_limit_bytes: 1_000_000,
    },
    {
      name: "live_lock",
      type_label: "lock",
      excerpt: "<unlocked _thread.lock>",
      estimated_bytes: 64,
      oversized: false,
      saved: false,
      unsaved_kind: "unserializable",
      unsaved_detail: "TypeError: cannot pickle '_thread.lock'",
    },
    {
      name: "api_secret",
      type_label: "OpaqueSecretRef",
      excerpt: "secret_ref('api_token')",
      estimated_bytes: 48,
      oversized: false,
      saved: true,
    },
  ],
  functions: [],
  handles: [
    {
      name: "proc",
      type_label: "ShellHandle",
      lifecycle: "resource",
      states: "present session=open result=pending",
      reference: "present",
      session: "open",
      result: "pending",
      identity: { operation_id: "o_proc01" },
      details: { command: "python worker.py" },
      since: 1_700_000_000,
      open: true,
    },
    {
      name: "legacy_handle",
      type_label: "ChannelHandle",
      lifecycle: "durable_control",
      states: "present",
      reference: "present",
      identity: { channel_id: "c_old" },
      details: {},
      since: null,
      open: false,
    },
  ],
};

describe("NamespaceContent", () => {
  it("opens the exact binding and reports a missing one", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const open = vi.fn();
    await act(async () => root.render(<NamespaceContent namespace={FIXTURE} onOpen={open} binding={{ kind: "variable", publicPath: "summary" }} />));
    expect(container.querySelector("details")?.open).toBe(true);
    expect(container.textContent).toContain("'ready'");
    await act(async () => root.render(<NamespaceContent namespace={FIXTURE} onOpen={open} binding={{ kind: "handle", publicPath: "proc" }} />));
    expect(container.querySelector("details")?.open).toBe(true);
    expect(container.textContent).toContain("o_proc01");
    await act(async () => root.render(<NamespaceContent namespace={FIXTURE} onOpen={open} binding={{ kind: "variable", publicPath: "missing" }} />));
    expect(container.textContent).toContain(t("workbench.namespace.gone"));
    await act(async () => root.unmount());
  });

  it("shows variable size, share, oversized, saved/unsaved state, masked secret, and open Handles with state chips and since", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const onOpen = vi.fn();

    await act(async () => {
      root.render(<NamespaceContent namespace={FIXTURE} onOpen={onOpen} />);
    });

    const text = container.textContent ?? "";
    expect(text).toContain("summary");
    expect(text).toContain("'ready'");
    expect(text).toContain(t("workbench.namespace.variableSaved"));
    expect(text).toContain("raw_blob");
    expect(text).toContain(t("workbench.namespace.variableNotSaved"));
    expect(text).toContain(t("workbench.namespace.variableOversized"));
    expect(text).toContain("api_secret");
    expect(text).toContain("secret_ref('api_token')");

    // Open Handles show what each stands for, state chips, and since (or — when unknown).
    expect(text).toContain("proc");
    expect(text).toContain("ShellHandle");
    expect(text).toContain("command=python worker.py");
    expect(container.querySelector('[data-handle-capability="session"][data-handle-state="open"]')).not.toBeNull();
    expect(container.querySelector('[data-handle-capability="result"][data-handle-state="pending"]')).not.toBeNull();
    expect(text).toContain(t("workbench.namespace.handleSinceUnknown"));

    // Verify Chinese localization renders cleanly.
    setLocale(Locale.ZH_CN);
    await act(async () => {
      root.render(<NamespaceContent namespace={FIXTURE} onOpen={onOpen} />);
    });
    const zhText = container.textContent ?? "";
    expect(zhText).toContain("变量");
    expect(zhText).toContain("打开的 Handle");
    expect(zhText).toContain("未保存");
    expect(zhText).toContain("超过软上限");
    expect(zhText).toContain("始于 —");

    await act(async () => {
      root.unmount();
    });
  });
});
