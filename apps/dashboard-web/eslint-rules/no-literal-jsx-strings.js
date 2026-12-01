// Single authority gate for the UI-copy catalog: rejects hardcoded literal strings in JSX text and in the
// aria-label/aria-description/title/placeholder/alt/data-tooltip attribute positions.
// Copy must flow through `t()` (infra/i18n/t.ts) instead. Pure punctuation/whitespace/
// digit runs (":", "/", "•", "1", "…") are allowlisted — those aren't translatable copy.

const ALLOWED_NON_COPY = /^[\s\p{P}\p{S}\d]*$/u;
const COPY_ATTRIBUTES = new Set([
  "alt",
  "aria-description",
  "aria-label",
  "data-tooltip",
  "placeholder",
  "title",
]);

function isTranslatableText(raw) {
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return false;
  }
  return !ALLOWED_NON_COPY.test(trimmed);
}

/** @type {import("eslint").Rule.RuleModule} */
const noLiteralJsxStrings = {
  meta: {
    type: "problem",
    docs: {
      description:
        "disallow hardcoded literal strings in JSX text/aria/title/placeholder positions; use t() from infra/i18n",
    },
    schema: [],
    messages: {
      literalJsxText:
        'Hardcoded UI copy "{{text}}" in JSX text — move it into the i18n catalog (infra/i18n/domains/*.ts) and call t("...") instead.',
      literalJsxAttribute:
        'Hardcoded UI copy "{{text}}" in "{{attribute}}" — move it into the i18n catalog (infra/i18n/domains/*.ts) and call t("...") instead.',
    },
  },
  create(context) {
    return {
      JSXText(node) {
        if (isTranslatableText(node.value)) {
          context.report({
            node,
            messageId: "literalJsxText",
            data: { text: node.value.trim().slice(0, 60) },
          });
        }
      },
      JSXExpressionContainer(node) {
        const parentIsJsxChild = node.parent.type === "JSXElement" || node.parent.type === "JSXFragment";
        if (!parentIsJsxChild) {
          return;
        }
        const { expression } = node;
        if (expression.type === "Literal" && typeof expression.value === "string" && isTranslatableText(expression.value)) {
          context.report({
            node: expression,
            messageId: "literalJsxText",
            data: { text: expression.value.trim().slice(0, 60) },
          });
        }
        if (expression.type === "TemplateLiteral" && expression.expressions.length === 0) {
          const text = expression.quasis.map((quasi) => quasi.value.raw).join("");
          if (isTranslatableText(text)) {
            context.report({
              node: expression,
              messageId: "literalJsxText",
              data: { text: text.trim().slice(0, 60) },
            });
          }
        }
      },
      JSXAttribute(node) {
        if (node.name.type !== "JSXIdentifier" || !COPY_ATTRIBUTES.has(node.name.name)) {
          return;
        }
        const { value } = node;
        if (value === null) {
          return;
        }
        if (value.type === "Literal" && typeof value.value === "string" && isTranslatableText(value.value)) {
          context.report({
            node: value,
            messageId: "literalJsxAttribute",
            data: { text: value.value.trim().slice(0, 60), attribute: node.name.name },
          });
          return;
        }
        if (value.type === "JSXExpressionContainer") {
          const { expression } = value;
          if (expression.type === "Literal" && typeof expression.value === "string" && isTranslatableText(expression.value)) {
            context.report({
              node: expression,
              messageId: "literalJsxAttribute",
              data: { text: expression.value.trim().slice(0, 60), attribute: node.name.name },
            });
          }
          if (expression.type === "TemplateLiteral" && expression.expressions.length === 0) {
            const text = expression.quasis.map((quasi) => quasi.value.raw).join("");
            if (isTranslatableText(text)) {
              context.report({
                node: expression,
                messageId: "literalJsxAttribute",
                data: { text: text.trim().slice(0, 60), attribute: node.name.name },
              });
            }
          }
        }
      },
    };
  },
};

/** @type {import("eslint").ESLint.Plugin} */
const plugin = {
  rules: {
    "no-literal-jsx-strings": noLiteralJsxStrings,
  },
};

export default plugin;
