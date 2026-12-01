import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { useId, useRef, useState } from "react";
import type { FocusEvent, KeyboardEvent, ReactNode } from "react";
import { PencilSimple, X } from "@phosphor-icons/react";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";

type TextFieldSharedProps = {
  readonly className?: string;
  readonly disabled?: boolean;
  readonly hint?: string;
  readonly icon?: ReactNode;
  readonly id?: string;
  readonly label?: string;
  readonly maxLength?: number;
  readonly monospace?: boolean;
  readonly multiline?: boolean;
  readonly rows?: number;
  readonly value: string;
};

export type TextFieldEditingProps = TextFieldSharedProps & {
  readonly ariaLabel?: string;
  readonly clearLabel?: string;
  readonly errorMessage?: string;
  readonly mode?: "editing";
  readonly onChange: (value: string) => void;
  readonly onSubmit?: (value: string) => void;
  readonly placeholder?: string;
};

export type TextFieldStaticTag = "div" | "h2" | "h3";

export type TextFieldClickToEditProps = TextFieldSharedProps & {
  readonly cancelLabel: string;
  /**
   * Render the editing form as a floating popover anchored below the trigger
   * instead of replacing the trigger in place. For a trigger that lives
   * inside a height-bounded container (a `.page-head`, fixed at 44px with
   * `overflow: hidden`),
   * the multi-row editing form (label, input, Cancel/Save) cannot fit inline
   * without being clipped. Off by default: the ordinary in-place editor
   * (e.g. the Job-goal editor in the unbounded scope body) keeps rendering
   * inline exactly as before.
   */
  readonly asPopover?: boolean;
  /**
   * Commit the draft the moment focus leaves the editor, in addition to the
   * explicit Save action. Off by default: a caller that already renders an
   * explicit Save/Cancel affordance as its only commit path (channel rename)
   * must not opt in, or Cancel would never be reachable — see the blur
   * handler below for how a click on Cancel is kept from racing a blur-driven
   * commit.
   */
  readonly commitOnBlur?: boolean;
  /**
   * Accessible name for the editor's input/textarea while editing. Required
   * unless `label` is supplied (in which case the visible label element is
   * the input's accessible name instead). Distinct from `triggerLabel`: the
   * trigger names an action ("Rename job"), this names the field itself
   * ("Job name").
   */
  readonly editingLabel?: string;
  readonly emptyPlaceholder?: string;
  readonly mode: "clickToEdit";
  readonly onCancel?: () => void;
  readonly onCommit: (value: string) => void;
  readonly saveLabel: string;
  readonly saving?: boolean;
  /** Pencil affordance on the display trigger. Off by default — a caller opts in. */
  readonly showEditIcon?: boolean;
  /** Element the disabled/read-only static render uses. Never affects the editing input, which is always an input/textarea. Defaults to "div". */
  readonly staticTag?: TextFieldStaticTag;
  /** Accessible name and hover tooltip for the display trigger button. */
  readonly triggerLabel: string;
};

// Copy is always caller-supplied (never `t()` inside a primitive, mirroring
// Select.tsx): every label/message is a prop, which is also why the eslint
// copy-authority gate has nothing literal to flag here.
export type TextFieldProps = TextFieldEditingProps | TextFieldClickToEditProps;

function controlClassName(parts: ReadonlyArray<string | false | undefined>): string {
  return parts.filter((part): part is string => Boolean(part)).join(" ");
}

/**
 * Single authority for single-line and multi-line text entry. `multiline` is
 * a property of one component, not a second component, and `mode` switches
 * between a classic controlled field and a click-to-edit inline editor —
 * the interaction contracts differ enough (live `onChange` vs. an internal
 * draft that only reaches the caller on commit) to be modeled as a
 * discriminated union rather than optional props layered onto one shape.
 */
export function TextField(props: TextFieldProps) {
  if (props.mode === "clickToEdit") {
    return <ClickToEditTextField {...props} />;
  }
  return <EditingTextField {...props} />;
}

function EditingTextField({
  ariaLabel,
  className,
  clearLabel,
  disabled = false,
  errorMessage,
  hint,
  icon,
  id,
  label,
  maxLength,
  monospace = false,
  multiline = false,
  onChange,
  onSubmit,
  placeholder,
  rows,
  value,
}: TextFieldEditingProps) {
  if (label === undefined && ariaLabel === undefined) {
    throw new Error(
      "TextField: either `label` or `ariaLabel` is required so the field has an accessible name (primitives/TextField.tsx EditingTextField — got neither).",
    );
  }

  const generatedId = useId();
  const errorId = useId();
  const controlId = id ?? generatedId;
  // A single ref must serve either element depending on `multiline`; a
  // callback ref (contravariant in its parameter) accepts both element
  // types where a `RefObject<HTMLInputElement>` — invariant in `current` —
  // would reject the wider union.
  const controlRef = useRef<HTMLInputElement | HTMLTextAreaElement | null>(null);
  function attachControlRef(node: HTMLInputElement | HTMLTextAreaElement | null) {
    controlRef.current = node;
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>) {
    if (event.key !== "Enter" || multiline || onSubmit === undefined) {
      return;
    }
    event.preventDefault();
    onSubmit(value);
  }

  function clear() {
    onChange("");
    controlRef.current?.focus();
  }

  const showClear = clearLabel !== undefined && !multiline && value.length > 0;
  const showCounter = maxLength !== undefined;
  const rowClassName = controlClassName([
    "text-field__control-row",
    icon !== undefined && "has-icon",
    showClear && "has-clear",
  ]);
  const inputClassName = controlClassName([
    "field",
    "text-field__control",
    multiline && "field--area",
    errorMessage !== undefined && "is-error",
  ]);

  const control = (
    <div className={rowClassName}>
      {icon === undefined ? null : (
        <span aria-hidden="true" className="text-field__icon">
          {icon}
        </span>
      )}
      {multiline ? (
        <textarea
          aria-describedby={errorMessage === undefined ? undefined : errorId}
          aria-invalid={errorMessage === undefined ? undefined : true}
          aria-label={label === undefined ? ariaLabel : undefined}
          className={inputClassName}
          disabled={disabled}
          id={controlId}
          maxLength={maxLength}
          onChange={(event) => onChange(event.currentTarget.value)}
          onKeyDown={handleKeyDown}
          placeholder={placeholder}
          ref={attachControlRef}
          rows={rows ?? 4}
          value={value}
        />
      ) : (
        <input
          aria-describedby={errorMessage === undefined ? undefined : errorId}
          aria-invalid={errorMessage === undefined ? undefined : true}
          aria-label={label === undefined ? ariaLabel : undefined}
          className={inputClassName}
          disabled={disabled}
          id={controlId}
          maxLength={maxLength}
          onChange={(event) => onChange(event.currentTarget.value)}
          onKeyDown={handleKeyDown}
          placeholder={placeholder}
          ref={attachControlRef}
          type="text"
          value={value}
        />
      )}
      {showClear ? (
        <Button
          aria-label={clearLabel}
          className="text-field__clear"
          disabled={disabled}
          onClick={clear}
          type="button"
          variant="icon"
        >
          <X aria-hidden="true" size={12} />
        </Button>
      ) : null}
      {showCounter ? (
        <span className="text-field__counter">
          {value.length}/{maxLength}
        </span>
      ) : null}
    </div>
  );

  const wrapperClassName = controlClassName([
    "text-field",
    monospace && "text-field--monospace",
    className,
  ]);

  return (
    <div className={wrapperClassName}>
      {label === undefined ? (
        control
      ) : (
        <Grid as="label" columns="implicit" gap="tight" className="field-block" htmlFor={controlId}>
          <span>{label}</span>
          {control}
        </Grid>
      )}
      {errorMessage === undefined ? (
        hint === undefined ? null : <small className="text-field__hint">{hint}</small>
      ) : (
        <small className="text-field__error" id={errorId} role="alert">
          {errorMessage}
        </small>
      )}
    </div>
  );
}

function ClickToEditTextField({
  asPopover = false,
  cancelLabel,
  className,
  commitOnBlur = false,
  disabled = false,
  editingLabel,
  emptyPlaceholder,
  hint,
  icon,
  id,
  label,
  maxLength,
  monospace = false,
  multiline = false,
  onCancel,
  onCommit,
  rows,
  saveLabel,
  saving = false,
  showEditIcon = false,
  staticTag,
  triggerLabel,
  value,
}: TextFieldClickToEditProps) {
  if (label === undefined && editingLabel === undefined) {
    throw new Error(
      "TextField: clickToEdit mode requires either `label` or `editingLabel` so the editor input has an accessible name (primitives/TextField.tsx ClickToEditTextField — got neither).",
    );
  }

  const generatedId = useId();
  const controlId = id ?? generatedId;
  const editorLabelId = useId();
  const controlRef = useRef<HTMLInputElement | HTMLTextAreaElement | null>(null);
  function attachControlRef(node: HTMLInputElement | HTMLTextAreaElement | null) {
    controlRef.current = node;
  }
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const [isEditing, setIsEditing] = useState(false);
  const [draft, setDraft] = useState(value);

  function beginEdit() {
    setDraft(value);
    setIsEditing(true);
  }

  function commit() {
    if (saving) {
      return;
    }
    onCommit(draft);
    setIsEditing(false);
  }

  function cancel() {
    if (saving) {
      return;
    }
    setIsEditing(false);
    onCancel?.();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>) {
    if (event.key === "Escape") {
      event.preventDefault();
      cancel();
      return;
    }
    if (event.key === "Enter" && !multiline) {
      event.preventDefault();
      commit();
    }
  }

  // Blur commits only once focus has actually left the editor. Moving focus to
  // the Cancel/Save buttons (or the character counter) blurs the input first —
  // without this containment check, that blur would commit and race ahead of
  // whichever button the user was actually clicking, most damagingly Cancel,
  // which would then never be reachable.
  function handleEditorBlur(event: FocusEvent<HTMLDivElement>) {
    if (!commitOnBlur) {
      return;
    }
    const nextFocusTarget = event.relatedTarget;
    if (nextFocusTarget instanceof Node && event.currentTarget.contains(nextFocusTarget)) {
      return;
    }
    commit();
  }

  const hasValue = value.trim().length > 0;
  const inputClassName = controlClassName([
    "field",
    "text-field__control",
    multiline && "field--area",
  ]);
  const wrapperClassName = controlClassName([
    "text-field",
    monospace && "text-field--monospace",
    className,
  ]);

  const editorForm = (
    <Grid columns="implicit" gap="tight" className="text-field-inline-editor" onBlur={handleEditorBlur}>
      {icon === undefined ? null : (
        <span aria-hidden="true" className="text-field__icon">
          {icon}
        </span>
      )}
      {multiline ? (
        <textarea
          aria-label={label === undefined ? editingLabel : undefined}
          aria-labelledby={label === undefined ? undefined : editorLabelId}
          autoFocus
          className={inputClassName}
          disabled={saving}
          id={controlId}
          maxLength={maxLength}
          onChange={(event) => setDraft(event.currentTarget.value)}
          onKeyDown={handleKeyDown}
          ref={attachControlRef}
          rows={rows ?? 4}
          value={draft}
        />
      ) : (
        <input
          aria-label={label === undefined ? editingLabel : undefined}
          aria-labelledby={label === undefined ? undefined : editorLabelId}
          autoFocus
          className={inputClassName}
          disabled={saving}
          id={controlId}
          maxLength={maxLength}
          onChange={(event) => setDraft(event.currentTarget.value)}
          onKeyDown={handleKeyDown}
          ref={attachControlRef}
          type="text"
          value={draft}
        />
      )}
      {maxLength === undefined ? null : (
        <span className="text-field__counter">
          {draft.length}/{maxLength}
        </span>
      )}
      <Row gap="tight" justify="end" className="text-field-inline-editor__actions">
        <Button disabled={saving} onClick={cancel} size="sm" variant="ghost">
          {cancelLabel}
        </Button>
        <Button disabled={saving} onClick={commit} size="sm" variant="primary">
          {saveLabel}
        </Button>
      </Row>
    </Grid>
  );

  if (asPopover && !disabled) {
    return (
      <div className={wrapperClassName}>
        <Button
          className={`text-field-inline${hasValue ? "" : " is-empty"}`}
          onClick={beginEdit}
          ref={triggerRef}
          variant="row"
          {...tooltip(triggerLabel)}
        >
          <span className="text-field-inline__text">{hasValue ? value : emptyPlaceholder}</span>
          {showEditIcon ? (
            <PencilSimple aria-hidden="true" className="text-field-inline__edit-icon" size={13} />
          ) : null}
        </Button>
        <AnchoredPopover
          anchorRef={triggerRef}
          aria-label={label ?? editingLabel}
          className="text-field-inline-editor-popover"
          matchAnchorWidth={false}
          onDismiss={cancel}
          open={isEditing}
          placement="bottom-start"
          role="dialog"
        >
          {label === undefined ? null : (
            <Text role="metadata" weight="regular" className="text-field-inline-editor__label" id={editorLabelId}>
              {label}
            </Text>
          )}
          {editorForm}
        </AnchoredPopover>
        {hint === undefined ? null : <small className="text-field__hint">{hint}</small>}
      </div>
    );
  }

  if (isEditing) {
    return (
      <div className={wrapperClassName}>
        {label === undefined ? null : (
          <Text role="metadata" weight="regular" className="text-field-inline-editor__label" id={editorLabelId}>
            {label}
          </Text>
        )}
        {editorForm}
        {hint === undefined ? null : <small className="text-field__hint">{hint}</small>}
      </div>
    );
  }

  if (disabled) {
    const StaticTag = staticTag ?? "div";
    return (
      <div className={wrapperClassName}>
        <StaticTag className={`text-field-inline is-static${hasValue ? "" : " is-empty"}`}>
          <span className="text-field-inline__text">{hasValue ? value : emptyPlaceholder}</span>
        </StaticTag>
        {hint === undefined ? null : <small className="text-field__hint">{hint}</small>}
      </div>
    );
  }

  return (
    <div className={wrapperClassName}>
      <Button
        className={`text-field-inline${hasValue ? "" : " is-empty"}`}
        onClick={beginEdit}
        variant="row"
        {...tooltip(triggerLabel)}
      >
        <span className="text-field-inline__text">{hasValue ? value : emptyPlaceholder}</span>
        {showEditIcon ? (
          <PencilSimple aria-hidden="true" className="text-field-inline__edit-icon" size={13} />
        ) : null}
      </Button>
      {hint === undefined ? null : <small className="text-field__hint">{hint}</small>}
    </div>
  );
}
