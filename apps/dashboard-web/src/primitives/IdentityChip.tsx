import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { t } from "@/infra/i18n/t";
import { shortId } from "@/infra/shortId";

// An opaque identifier demoted to secondary meta: shown abbreviated as a mono chip
// so it reads as a compact token, click-to-copy so the whole identifier is always
// recoverable. The full value is surfaced on hover through the shared tooltip() so it
// reads as one system and is never clipped by the rail/center overflow; "Copied" stays
// a transient chip-text swap.
export function IdentityChip({
  copyable = true,
  value,
}: {
  copyable?: boolean;
  value: string;
}) {
  const { copied, copy } = useCopyToClipboard();
  const classes = "chip chip--soft chip--mono identity-chip";
  if (!copyable) {
    return (
      <span className={classes} {...tooltip(value)}>
        {shortId(value)}
      </span>
    );
  }

  return (
    <Button
      variant="row"
      className={classes}
      onClick={() => copy(value)}
      {...tooltip(value)}
    >
      {copied ? t("workbench.identityChip.copied") : shortId(value)}
    </Button>
  );
}
