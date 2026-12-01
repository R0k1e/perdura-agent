// @vitest-environment node

import { describe, expect, it } from "vitest";
import { createElement, Fragment } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { useStyledPage } from "@/styles/testUtils";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { t } from "@/infra/i18n/t";

// `.field--area` lives inside `.modal-surface--form`'s 480px height budget
// (primitives.css) in three dialogs — Create Job, Access, and Files Mount —
// so its drag handle must stay bounded to that budget rather than letting a
// reader's resize blow past it.
const FIXTURE = `<textarea class="field field--area"></textarea>`;

describe("form textarea resize cap", () => {
  const renderPage = useStyledPage();

  it("keeps every wrapped technical-identity line inside its read-only field in a compact review", async () => {
    const markup = renderToStaticMarkup(createElement(ConfirmDialog, {
      open: true, title: t("personal.deleteDamagedWorkspaceTitle", { title: t("personal.workspaceNameUnavailable") }),
      detail: t("personal.deleteDamagedWorkspaceDetail"), confirmLabel: t("personal.deleteDamagedWorkspaceConfirm"),
      heightTier: "document", onCancel: () => undefined, onConfirm: () => undefined,
      review: createElement(Fragment, null,
        createElement("p", null, t("personal.damagedWorkspaceTechnicalId")),
        createElement("code", { className: "field field--readonly" }, "fixtureidentifier".repeat(4)),
        createElement("button", null, t("personal.copyWorkspaceId")),
        createElement("p", null, "Connection: Local acceptance fixture"),
      ),
    }));
    const page = await renderPage({ markup, viewport: { width: 390, height: 844 } });
    const geometry = await page.locator(".field--readonly").evaluate(element => {
      const range = document.createRange(); range.selectNodeContents(element);
      return { fieldBottom: element.getBoundingClientRect().bottom, inkBottom: range.getBoundingClientRect().bottom, paddingBottom: Number.parseFloat(getComputedStyle(element).paddingBottom) };
    });
    expect(geometry.inkBottom + geometry.paddingBottom).toBeLessThanOrEqual(geometry.fieldBottom + 1);
  });

  it("caps .field--area's max-height so a resize drag cannot exceed the form dialog's height budget", async () => {
    const page = await renderPage({
      markup: FIXTURE,
      viewport: { height: 900, width: 1200 },
    });
    const maxHeight = await page.evaluate(() => {
      const area = document.querySelector<HTMLElement>(".field--area");
      if (area === null) {
        throw new Error("form field fixture is missing .field--area");
      }
      return getComputedStyle(area).maxHeight;
    });

    expect(maxHeight).not.toBe("none");
    expect(Number.parseFloat(maxHeight)).toBeLessThanOrEqual(220);
  });

  it("keeps the resize handle available, and the floor unchanged", async () => {
    const page = await renderPage({
      markup: FIXTURE,
      viewport: { height: 900, width: 1200 },
    });
    const { minHeight, resize } = await page.evaluate(() => {
      const area = document.querySelector<HTMLElement>(".field--area");
      if (area === null) {
        throw new Error("form field fixture is missing .field--area");
      }
      const computed = getComputedStyle(area);
      return { minHeight: computed.minHeight, resize: computed.resize };
    });

    expect(resize).toBe("vertical");
    expect(Number.parseFloat(minHeight)).toBe(96);
  });
});
