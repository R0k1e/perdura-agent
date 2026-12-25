import { Grid } from "@/primitives/StyleUtilities";
import {
  createContext,
  useContext,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import type { PluginConfigViewOutput } from "./pluginRouteQueries";

/** Every editor is one the backend declared; the surface invents none. */
export type PluginConfigEditorKind = PluginConfigViewOutput["editor_kind"];

/**
 * One id for the single configuration form on the surface. The heading-hosted save
 * control targets it by `form=` so the button can live in the section heading while
 * the form keeps its own submit semantics. Only one editor form renders at a time.
 */
const PLUGIN_CONFIG_FORM_ID = "plugin-config-editor-form";

/**
 * The element the section heading offers as the save control's home. The form
 * portals its submit button here so the action sits on the heading row rather than
 * trailing the fields; a null slot renders the button in place as a fallback.
 */
export const PluginConfigSaveSlotContext = createContext<HTMLElement | null>(null);

/** One labelled control of an editor. */
export function PluginConfigField({ children, label }: { children: ReactNode; label: string }) {
  return (
    <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
      <span>{label}</span>
      {children}
    </Grid>
  );
}

/**
 * The single save-bearing form for every plugin configuration editor. It owns the
 * submit control so that no editor can grow its own variant, and it renders that
 * control only when the editor declares something to submit — a form with nothing
 * in it offers no action at all, not a disabled one.
 */
export function PluginConfigForm({
  busy,
  children,
  editorKind,
  hasFields,
  onSubmit,
}: {
  busy: boolean;
  children: ReactNode;
  editorKind: PluginConfigEditorKind;
  hasFields: boolean;
  onSubmit: () => Promise<void>;
}) {
  const [validationError, setValidationError] = useState<unknown>(null);
  const saveSlot = useContext(PluginConfigSaveSlotContext);
  async function submit(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    setValidationError(null);
    try {
      await onSubmit();
    } catch (error) {
      setValidationError(error);
    }
  }
  const save = hasFields ? (
    <Button
      disabled={busy}
      form={PLUGIN_CONFIG_FORM_ID}
      size="sm"
      type="submit"
      variant="primary"
    >
      {busy ? t("plugins.detail.saving") : t("plugins.detail.save")}
    </Button>
  ) : null;
  return (
    <>
      <Grid as="form" columns="implicit" gap="normal"
        className="plugin-config-editor"
        data-plugin-config-editor={editorKind}
        id={PLUGIN_CONFIG_FORM_ID}
        onSubmit={(event) => void submit(event)}
      >
        {children}
        <FailureNote failure={validationError} />
      </Grid>
      {save === null ? null : saveSlot === null ? save : createPortal(save, saveSlot)}
    </>
  );
}
