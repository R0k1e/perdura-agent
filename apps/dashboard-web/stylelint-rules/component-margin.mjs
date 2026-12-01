import { relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import stylelint from "stylelint";

const src = fileURLToPath(new URL("../src/", import.meta.url));
const ruleName = "perdura/component-margin";
const messages = stylelint.utils.ruleMessages(ruleName, {
  rejected: "Use the parent layout’s gap for spacing between components.",
});
const resetOrAlignment = /^(?:0|auto)(?:\s+(?:0|auto))*$/;
const markdownContent = /^\.markdown-(?:block|table)(?=$|[ .:#>])/;

export default stylelint.createPlugin(ruleName, enabled => (root, result) => {
  if (!stylelint.utils.validateOptions(result, ruleName, { actual: enabled, possible: [true] })) return;
  const file = relative(src, root.source.input.file ?? "").split(sep).join("/");
  root.walkDecls(/^margin(?:-|$)/, decl => {
    if (resetOrAlignment.test(decl.value)) return;
    if (file === "styles/components/markdown.css" && decl.parent.type === "rule" &&
        decl.parent.selectors.every(selector => markdownContent.test(selector))) return;
    stylelint.utils.report({ message: messages.rejected, node: decl, result, ruleName });
  });
});
