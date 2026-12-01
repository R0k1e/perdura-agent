type LoadingIndicatorProps = {
  className?: string;
  label?: string;
  showLabel?: boolean;
  layout?: "inline" | "block";
  size?: "sm" | "md" | "lg";
};

export function LoadingIndicator({
  className,
  label = "Loading",
  showLabel = false,
  layout = "inline",
  size = "md",
}: LoadingIndicatorProps) {
  const classes = [
    "loading-indicator",
    `loading-indicator--${layout}`,
    `loading-indicator--${size}`,
    showLabel ? "loading-indicator--labelled" : undefined,
    className,
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div aria-live="polite" className={classes} role="status">
      <span aria-hidden="true" className="loading-indicator__ring" />
      <span className={showLabel ? undefined : "sr-only"}>{label}</span>
    </div>
  );
}
