// Single authority gate for demo/real affordance parity.
//
// The rule the Dashboard demo fixture holds to: a demo Job renders every control
// a real Job renders, in the same place and the same enabled state. What demo
// mode may do is decline to send the request. What it may not do is withdraw the
// control that would have sent it, or render it permanently dead.
//
// That makes the forbidden construct syntactic and finite: a demo test appearing
// in a *rendering* decision. This rule rejects exactly those positions and
// permits the demo test everywhere else — inside a `mutationFn`, a `queryFn`,
// `demoJobFixtureQuery`, and the effects that decline to open a live stream are
// all request decisions, not rendering ones, and a whitelist would have rejected
// them too.
//
// It is a blacklist on purpose. A test that only checks the surfaces someone
// remembered to enumerate cannot reject a gate written in a file that does not
// exist yet; a syntactic rule can.

// The demo identity test. `demoJobFixtureQuery` is deliberately absent: routing a
// read to the fixture is the sanctioned decline, never an affordance decision.
const DEMO_TESTS = new Set(["isDemoJobId"]);
// A `demo:` id prefix tested by hand rather than through `isDemoJobId` — the same
// decision wearing a different spelling.
const DEMO_ID_PREFIX = "demo:";

// Props whose value *is* an affordance decision. Assigning a demo test into one
// of these withdraws or inerts the control the prop feeds, wherever it is read.
const AFFORDANCE_PROPS = new Set([
  "canAttach",
  "canAuthor",
  "canMutate",
  "canRevoke",
  "disabled",
  "readOnly",
]);

function isDemoTestCallee(node) {
  if (node.type === "Identifier") {
    return DEMO_TESTS.has(node.name);
  }
  if (node.type === "MemberExpression" && node.property.type === "Identifier") {
    return DEMO_TESTS.has(node.property.name);
  }
  return false;
}

/** A hand-rolled `"demo:"` prefix test: `id.startsWith("demo:")`, `/^demo:/.test(id)`. */
function isDemoPrefixLiteral(node) {
  if (node.type === "Literal" && typeof node.value === "string") {
    return node.value === DEMO_ID_PREFIX;
  }
  if (node.type === "Literal" && node.regex !== undefined) {
    return node.regex.pattern.includes(DEMO_ID_PREFIX);
  }
  return false;
}

function isDemoExpression(node) {
  if (node === null || node === undefined || typeof node.type !== "string") {
    return false;
  }
  if (node.type === "CallExpression") {
    if (isDemoTestCallee(node.callee)) {
      return true;
    }
    return node.arguments.some((argument) => isDemoPrefixLiteral(argument));
  }
  return false;
}

/**
 * Does this expression *contain* a demo test anywhere inside it? A gate is almost
 * never the bare call — it is `!readOnly && !isDemoJobId(jobId)`, or
 * `readOnly || isDemoJobId(jobId)`, or a ternary over one of those.
 *
 * `demoLocals` carries the names a demo test was stored under earlier in the
 * file (`const activeJobIsDemo = isDemoJobId(activeJobId)`), so naming the test
 * before using it is not a way around the rule.
 */
function containsDemoTest(node, demoLocals, seen = new Set()) {
  if (node === null || node === undefined || typeof node.type !== "string") {
    return false;
  }
  if (seen.has(node)) {
    return false;
  }
  seen.add(node);
  if (isDemoExpression(node)) {
    return true;
  }
  if (node.type === "Identifier" && demoLocals.has(node.name)) {
    return true;
  }
  // Never descend into a nested function: a callback written inside a JSX prop
  // is a handler body, which is a request decision, not a rendering one.
  if (
    node.type === "ArrowFunctionExpression" ||
    node.type === "FunctionExpression" ||
    node.type === "FunctionDeclaration"
  ) {
    return false;
  }
  for (const key of Object.keys(node)) {
    if (key === "parent") {
      continue;
    }
    const value = node[key];
    if (Array.isArray(value)) {
      if (value.some((entry) => containsDemoTest(entry, demoLocals, seen))) {
        return true;
      }
      continue;
    }
    if (containsDemoTest(value, demoLocals, seen)) {
      return true;
    }
  }
  return false;
}

/** `cond ? undefined : handler` / `cond ? handler : undefined` — a withdrawn handler. */
function yieldsUndefinedBranch(node) {
  if (node.type !== "ConditionalExpression") {
    return false;
  }
  return [node.consequent, node.alternate].some(
    (branch) =>
      (branch.type === "Identifier" && branch.name === "undefined") ||
      (branch.type === "UnaryExpression" && branch.operator === "void"),
  );
}

/** @type {import("eslint").Rule.RuleModule} */
const noDemoAffordanceGate = {
  meta: {
    type: "problem",
    docs: {
      description:
        "disallow a demo-Job test in any expression that decides whether a control renders or is enabled; a demo gate may only decline the request",
    },
    schema: [],
    messages: {
      jsxConditional:
        "A demo test decides whether this JSX renders. A demo Job must render every control a real Job renders — decline the request in the mutationFn/queryFn instead.",
      affordanceProp:
        'A demo test is assigned to "{{prop}}", which decides whether a control renders or is enabled. Decide that from lifecycle (`readOnly`) alone and decline the request in the mutationFn/queryFn instead.',
      handlerWithdrawn:
        "A demo test withdraws this handler by yielding `undefined`, which renders its control disabled. Keep the handler and decline the request in the mutationFn/queryFn instead.",
      earlyReturnInComponent:
        "A demo test decides whether this component renders anything. A demo Job must render the same surface a real Job renders.",
      thrownLiteral:
        'A translatable literal is thrown from a demo decline: "{{text}}". A decline is not a failure, so it must not throw an Error.',
    },
  },
  create(context) {
    /**
     * The name of the function this statement returns from — and only that one.
     * The walk stops at the first function boundary on purpose: a `return`
     * inside an effect callback or a `mutationFn` arrow belongs to that
     * callback, not to the component that happens to enclose it, and those two
     * are exactly the retained decline-the-request forms.
     */
    function ownerFunctionName(node) {
      let current = node.parent;
      while (current !== undefined && current !== null) {
        if (current.type === "FunctionDeclaration") {
          return current.id === null ? null : current.id.name;
        }
        if (
          current.type === "ArrowFunctionExpression" ||
          current.type === "FunctionExpression"
        ) {
          const owner = current.parent;
          if (
            owner !== undefined &&
            owner.type === "VariableDeclarator" &&
            owner.id.type === "Identifier"
          ) {
            return owner.id.name;
          }
          return null;
        }
        current = current.parent;
      }
      return null;
    }

    function isInsideMutationOrQueryFn(node) {
      let current = node.parent;
      while (current !== undefined && current !== null) {
        if (
          current.type === "Property" &&
          current.key.type === "Identifier" &&
          (current.key.name === "mutationFn" || current.key.name === "queryFn")
        ) {
          return true;
        }
        current = current.parent;
      }
      return false;
    }

    // Names a demo test was stored under, collected across the whole file before
    // any affordance is judged: `const activeJobIsDemo = isDemoJobId(id)` and its
    // uses can be written in either order, and both spellings are the same gate.
    const demoLocals = new Set();
    // Judged at `Program:exit`, once `demoLocals` is complete.
    const pending = [];
    const judgedGuards = new Set();

    function judge(node, evaluate) {
      pending.push(() => evaluate(node));
    }

    return {
      VariableDeclarator(node) {
        if (node.id.type !== "Identifier" || node.init === null) {
          return;
        }
        if (isDemoExpression(node.init)) {
          demoLocals.add(node.id.name);
        }
        // The same affordance decision written as a local, then spread into a
        // prop: `const canRevoke = !readOnly && !isDemoJobId(jobId);`
        if (!AFFORDANCE_PROPS.has(node.id.name)) {
          return;
        }
        judge(node, (declarator) => {
          if (containsDemoTest(declarator.init, demoLocals)) {
            context.report({
              node: declarator.init,
              messageId: "affordanceProp",
              data: { prop: declarator.id.name },
            });
          }
        });
      },

      // The same affordance decision carried in an object handed to a prop:
      // `composer={{ canAttach: !readOnly && !isDemoJobId(jobId), ... }}`. The
      // value reaches a control's `disabled` just as directly as an attribute
      // would, so the shape it is written in cannot change the verdict.
      Property(node) {
        if (node.computed || node.key.type !== "Identifier") {
          return;
        }
        if (!AFFORDANCE_PROPS.has(node.key.name)) {
          return;
        }
        judge(node, (property) => {
          if (containsDemoTest(property.value, demoLocals)) {
            context.report({
              node: property.value,
              messageId: "affordanceProp",
              data: { prop: property.key.name },
            });
          }
        });
      },

      // `{isDemoJobId(id) ? null : <Button/>}` and `{!isDemoJobId(id) && <Button/>}`
      JSXExpressionContainer(node) {
        // An attribute's own container is the attribute's business, judged below;
        // reporting here as well would state one gate twice.
        if (node.parent !== undefined && node.parent.type === "JSXAttribute") {
          return;
        }
        const { expression } = node;
        if (
          expression.type !== "ConditionalExpression" &&
          expression.type !== "LogicalExpression"
        ) {
          return;
        }
        judge(node, (container) => {
          const inner = container.expression;
          const test =
            inner.type === "ConditionalExpression" ? inner.test : inner.left;
          if (containsDemoTest(test, demoLocals)) {
            context.report({ node: inner, messageId: "jsxConditional" });
          }
        });
      },

      // `canMutate={!readOnly && !isDemoJobId(jobId)}`, `disabled={activeJobIsDemo || ...}`
      JSXAttribute(node) {
        if (node.name.type !== "JSXIdentifier") {
          return;
        }
        const { value } = node;
        if (value === null || value.type !== "JSXExpressionContainer") {
          return;
        }
        judge(node, (attribute) => {
          const expression = attribute.value.expression;
          if (!containsDemoTest(expression, demoLocals)) {
            return;
          }
          if (AFFORDANCE_PROPS.has(attribute.name.name)) {
            context.report({
              node: expression,
              messageId: "affordanceProp",
              data: { prop: attribute.name.name },
            });
            return;
          }
          if (yieldsUndefinedBranch(expression)) {
            context.report({ node: expression, messageId: "handlerWithdrawn" });
          }
        });
      },

      // `if (readOnly || isDemoJobId(jobId)) { return null; }` inside a component.
      ReturnStatement(node) {
        const componentName = ownerFunctionName(node);
        if (componentName === null || !/^[A-Z]/.test(componentName)) {
          return;
        }
        const parent = node.parent;
        const owner =
          parent !== undefined && parent.type === "BlockStatement"
            ? parent.parent
            : parent;
        if (owner === undefined || owner === null || owner.type !== "IfStatement") {
          return;
        }
        // One guard is one gate however many returns sit under it.
        if (judgedGuards.has(owner)) {
          return;
        }
        judgedGuards.add(owner);
        judge(owner, (ifStatement) => {
          if (containsDemoTest(ifStatement.test, demoLocals)) {
            context.report({
              node: ifStatement.test,
              messageId: "earlyReturnInComponent",
            });
          }
        });
      },

      "Program:exit"() {
        for (const evaluate of pending) {
          evaluate();
        }
      },

      // `throw new Error("Demo jobs are read-only.")` from a decline: a decline is
      // an `info` outcome, and a raw literal escapes the copy catalog entirely.
      ThrowStatement(node) {
        if (!isInsideMutationOrQueryFn(node)) {
          return;
        }
        const { argument } = node;
        if (
          argument.type !== "NewExpression" ||
          argument.callee.type !== "Identifier" ||
          argument.callee.name !== "Error"
        ) {
          return;
        }
        const [first] = argument.arguments;
        if (
          first === undefined ||
          first.type !== "Literal" ||
          typeof first.value !== "string"
        ) {
          return;
        }
        // A diagnostic naming its own call site is not UI copy; a sentence is.
        if (!/[a-z]\s+[a-z]/i.test(first.value) || first.value.includes("=")) {
          return;
        }
        if (!/demo/i.test(first.value)) {
          return;
        }
        context.report({
          node: first,
          messageId: "thrownLiteral",
          data: { text: first.value.slice(0, 60) },
        });
      },
    };
  },
};

/** @type {import("eslint").ESLint.Plugin} */
const plugin = {
  rules: {
    "no-demo-affordance-gate": noDemoAffordanceGate,
  },
};

export default plugin;
