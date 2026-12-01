const keyword = "0|auto|inherit|initial|unset|revert(?:-layer)?|normal|none|transparent|current[Cc]olor";
const token = "(?:var|calc|min|max|clamp|color-mix|env)\\([\\s\\S]+\\)";
const value = `/^(?:${keyword}|${token})(?:\\s+(?:${keyword}|${token}))*$/`;
const spacing = "/^(?:(?:row-|column-)?gap|padding(?:-[\\w-]+)?)$/";
const dimensions = "/(?<![-\\w.])(?:\\d*\\.)?\\d+(?:[a-z]+|%)(?![\\w-])/";

const textColour = "text-(?:primary|secondary|tertiary|inverse)|status-(?:ok|wait|attention|warn|error|done|off)|accent|on-accent|unread-mark|delta-changed";
const textColourValue = `/^(?:inherit|transparent|current[Cc]olor|var\\(--(?:${textColour})\\)|color-mix\\(in srgb, var\\(--on-accent\\) (?:88|92)%, transparent\\))$/`;
const weightValue = "/^(?:inherit|var\\(--weight-(?:regular|medium|semibold)\\))$/";

// These dimensions also drive a neighbouring track, control, reading indent or viewport inset.
const spacingGeometry = [
  "toolbar-gap", "briefing-row-inset", "capsule-padding-(?:block|inline)", "reading-list-indent",
  "space-inline-code-(?:block|inline)", "dialog-top-offset", "peek-inset", "edge-rail-(?:selection|content)-width",
  "leaf-padding", "space-hairline", "rail-gut", "tree-(?:root-inset|depth|indent)", "rail-row-pl", "sidebar-marker-cell",
  "personal-sidebar-(?:row-padding|inset|footer-inset)", "ring-spread-max", "compact-control-padding-inline",
  "space-fold-indent", "page-content-(?:padding-start|padding-end|gutter)", "space-files-trailing", "section-gap",
  "space-first-use-bottom", "agent-panel-head-inline", "chrome-button-width", "page-surface-inset",
  "agent-panel-gutter", "leaf-gap",
];
const spacingToken = `spacing-(?:tight|normal|loose|page)|${spacingGeometry.join("|")}`;
const otherSpacingToken = `/var\\(\\s*--(?!(?:${spacingToken})\\s*[,\\)])/`;

export default {
  plugins: ["./stylelint-rules/component-margin.mjs"],
  // App UIs (src/plugin-ui) are authored for Plugin pages, which may use their own CSS; Dashboard rules do not apply there.
  ignoreFiles: ["src/vendor/**/*.css", "src/plugin-ui/**/*.css"],
  rules: {
    "color-no-hex": true,
    "color-named": "never",
    "function-disallowed-list": ["rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch", "color"],
    "declaration-property-value-allowed-list": {
      color: [textColourValue],
      "font-weight": [weightValue],
      "/^(?!--)(?:[\\w-]+-color|font-size)$/": [value],
      [spacing]: [value],
    },
    "declaration-property-value-disallowed-list": {
      [spacing]: [dimensions, otherSpacingToken],
    },
    "perdura/component-margin": true,
  },
  overrides: [
    {
      files: ["src/styles/tokens.css"],
      rules: { "color-no-hex": null, "color-named": null, "function-disallowed-list": null },
    },
    {
      files: ["src/styles/{reset,plugin-layout}.css"],
      rules: { "perdura/component-margin": null },
    },
  ],
};
