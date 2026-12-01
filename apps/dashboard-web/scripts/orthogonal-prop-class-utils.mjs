import fs from "node:fs";
import path from "node:path";
import ts from "typescript";
import { splitCombinatorChain, splitSelectorList, stripComments } from "./style-selector-utils.mjs";

// The corpus and the predicate for check-orthogonal-prop-classes.mjs, kept in
// its own module so it can be tested against literal fixtures rather than
// against whatever src/ currently contains (the arrangement
// style-selector-utils.mjs already uses).
//
// THE PREDICATE
//
//   Two class names that one component composes from two DIFFERENT public
//   props must not both declare the same CSS property.
//
// A component that takes `variant` and `size` as separate props has promised
// that they are separate axes. The stylesheet cannot keep that promise if
// `.btn--secondary` and `.btn--sm` each declare `min-height`: they have equal
// specificity, so which axis the reader actually gets is decided by which rule
// sits later in the file. That is not a cascade subtlety to be reasoned about
// case by case — for two independently-settable props it is always wrong, and
// it is decidable without reasoning about CSS at all. The props enumerate the
// class pairs; the stylesheet answers, per pair, whether one property has two
// owners.
//
// WHAT IS NOT A PAIR
//
// A base and its modifier. `.btn` and `.btn--sm` both declare `min-height`, and
// that is the whole point of a modifier. The base is identified mechanically
// rather than by naming convention: it is what the component emits when EVERY
// enumerable prop is absent. A class in that set was not chosen by any prop, so
// it is not one of the prop's values, and it never enters a pair. (Its cost is
// stated plainly: a prop's own DEFAULT value contributes to that no-choice
// render, so a collision between two props' default-value classes is not
// reported. Silent, rather than wrong.)
//
// A pair the stylesheet has already resolved. When a compound selector names
// both classes — `.tab.btn--sm` — and declares the shared property, the pair has
// one owner again, and that owner is the pair. A compound selector that names
// its own base declares an override OF a named owner, not a second
// independent owner.
//
// WHERE IT STOPS
//
// A class contribution this module cannot evaluate contributes nothing, and a
// prop whose values it cannot enumerate is not a prop it checks. Both directions
// lose findings; neither invents one. The pass line reports how many components,
// props, and pairs were actually resolved, so a corpus that has quietly gone
// empty is visible instead of reading as a clean bill of health.

const SOURCE_EXTENSIONS = new Set([".tsx"]);
const UNKNOWN = Symbol("unknown");

/** Object-literal values are carried as this shape so property access can read them. */
function record(entries) {
  return { kind: "record", entries };
}

function isRecord(value) {
  return typeof value === "object" && value !== null && value.kind === "record";
}

function isTestSource(relativePath) {
  return /\.(?:spec|test)\.tsx?$/u.test(relativePath) || /(?:^|\/)__tests__\//u.test(relativePath);
}

export function collectComponentSources(sourceRoot) {
  const collected = [];
  for (const entry of fs.readdirSync(sourceRoot, { withFileTypes: true })) {
    const entryPath = path.join(sourceRoot, entry.name);
    if (entry.isDirectory()) {
      collected.push(...collectComponentSources(entryPath));
      continue;
    }
    const relativePath = path.relative(sourceRoot, entryPath).split(path.sep).join("/");
    if (SOURCE_EXTENSIONS.has(path.extname(entryPath)) && !isTestSource(relativePath) && !relativePath.startsWith("generated/")) {
      collected.push(entryPath);
    }
  }
  return collected;
}

// ── Prop enumeration ────────────────────────────────────────────────────────
// Read straight off the type annotation. The checker is not used: every props
// type in this tree is a local alias, a type literal, an intersection of those,
// or a union of those, and reading the annotation keeps this module a parser
// like its siblings rather than a second tsc invocation.

function unwrapType(node) {
  let current = node;
  while (ts.isParenthesizedTypeNode(current)) {
    current = current.type;
  }
  return current;
}

function localTypeAlias(sourceFile, name) {
  for (const statement of sourceFile.statements) {
    if (ts.isTypeAliasDeclaration(statement) && statement.name.text === name) {
      return statement.type;
    }
  }
  return undefined;
}

/**
 * The set of values a prop's type node admits: a list of primitives, or UNKNOWN
 * when the type is not an enumeration this module can walk. `never` (the way a
 * union member says "this prop does not exist on this shape") is an empty list.
 */
function propValues(typeNode, sourceFile, seen) {
  const node = unwrapType(typeNode);
  if (node === undefined) {
    return UNKNOWN;
  }
  if (ts.isLiteralTypeNode(node)) {
    if (ts.isStringLiteral(node.literal)) {
      return [node.literal.text];
    }
    if (node.literal.kind === ts.SyntaxKind.TrueKeyword) {
      return [true];
    }
    if (node.literal.kind === ts.SyntaxKind.FalseKeyword) {
      return [false];
    }
    return UNKNOWN;
  }
  if (node.kind === ts.SyntaxKind.BooleanKeyword) {
    return [true, false];
  }
  if (node.kind === ts.SyntaxKind.NeverKeyword) {
    return [];
  }
  if (node.kind === ts.SyntaxKind.UndefinedKeyword) {
    return [];
  }
  if (ts.isUnionTypeNode(node)) {
    const values = [];
    for (const member of node.types) {
      const memberValues = propValues(member, sourceFile, seen);
      if (memberValues === UNKNOWN) {
        return UNKNOWN;
      }
      values.push(...memberValues);
    }
    return values;
  }
  if (ts.isTypeReferenceNode(node) && ts.isIdentifier(node.typeName)) {
    const name = node.typeName.text;
    if (seen.has(name)) {
      return UNKNOWN;
    }
    const alias = localTypeAlias(sourceFile, name);
    return alias === undefined ? UNKNOWN : propValues(alias, sourceFile, new Set([...seen, name]));
  }
  return UNKNOWN;
}

function mergeShapes(left, right) {
  const merged = new Map(left);
  for (const [name, values] of right) {
    const existing = merged.get(name);
    if (existing === undefined || existing === UNKNOWN) {
      merged.set(name, values);
      continue;
    }
    if (values === UNKNOWN) {
      continue;
    }
    // Intersection: a prop exists on the shape only where both halves admit it,
    // which is how `{ size?: never }` removes an axis a sibling member declares.
    merged.set(name, existing.filter((value) => values.includes(value)));
  }
  return merged;
}

/**
 * The distinct prop shapes a props type admits. An intersection distributes over
 * a union, so `Base & (A | B)` yields one shape per union member — which is how a
 * component states that two props are orthogonal on some of its values and not
 * on others.
 */
export function propShapes(typeNode, sourceFile, seen = new Set()) {
  const node = unwrapType(typeNode);
  if (node === undefined) {
    return [new Map()];
  }
  if (ts.isTypeLiteralNode(node)) {
    const shape = new Map();
    for (const member of node.members) {
      if (!ts.isPropertySignature(member) || member.name === undefined || !ts.isIdentifier(member.name)) {
        continue;
      }
      shape.set(member.name.text, propValues(member.type, sourceFile, seen));
    }
    return [shape];
  }
  if (ts.isUnionTypeNode(node)) {
    return node.types.flatMap((member) => propShapes(member, sourceFile, seen));
  }
  if (ts.isIntersectionTypeNode(node)) {
    let shapes = [new Map()];
    for (const member of node.types) {
      const memberShapes = propShapes(member, sourceFile, seen);
      shapes = shapes.flatMap((shape) => memberShapes.map((other) => mergeShapes(shape, other)));
    }
    return shapes;
  }
  if (ts.isTypeReferenceNode(node) && ts.isIdentifier(node.typeName)) {
    const name = node.typeName.text;
    // `PropsWithChildren<T>` adds `children` and nothing else, so the props this
    // module cares about are T's. Every other generic utility (`Omit`, `Pick`,
    // `Record`, the React attribute types) is treated as contributing no
    // enumerable prop rather than guessed at.
    if (name === "PropsWithChildren" && node.typeArguments?.length === 1) {
      return propShapes(node.typeArguments[0], sourceFile, seen);
    }
    if (seen.has(name)) {
      return [new Map()];
    }
    const alias = localTypeAlias(sourceFile, name);
    return alias === undefined ? [new Map()] : propShapes(alias, sourceFile, new Set([...seen, name]));
  }
  return [new Map()];
}

// ── Class composition ───────────────────────────────────────────────────────
// A small evaluator over the expression shapes this tree composes class strings
// from. It follows the approach fixture-dom-mirror-utils.mjs documents —
// resolve identifiers by walking enclosing scopes, follow calls to locally
// declared functions, never cross a file boundary — but binds the component's
// props to chosen values, which is what makes per-prop attribution possible.

function unwrapExpression(node) {
  let current = node;
  while (
    ts.isParenthesizedExpression(current) ||
    ts.isAsExpression(current) ||
    ts.isSatisfiesExpression(current) ||
    ts.isNonNullExpression(current)
  ) {
    current = current.expression;
  }
  return current;
}

function isFunctionLike(node) {
  return ts.isFunctionDeclaration(node) || ts.isFunctionExpression(node) || ts.isArrowFunction(node);
}

/** The value-position declaration named `name` visible from `fromNode`. */
function resolveDeclaration(name, fromNode) {
  let scope = fromNode;
  while (scope !== undefined) {
    const statements = ts.isSourceFile(scope) || ts.isBlock(scope) ? scope.statements : undefined;
    if (statements !== undefined) {
      for (const statement of statements) {
        if (ts.isFunctionDeclaration(statement) && statement.name?.text === name && statement.body !== undefined) {
          return statement;
        }
        if (ts.isVariableStatement(statement)) {
          for (const declaration of statement.declarationList.declarations) {
            if (ts.isIdentifier(declaration.name) && declaration.name.text === name && declaration.initializer !== undefined) {
              return declaration.initializer;
            }
          }
        }
      }
    }
    scope = scope.parent;
  }
  return undefined;
}

function truthiness(value) {
  if (value === UNKNOWN) {
    return UNKNOWN;
  }
  if (isRecord(value) || Array.isArray(value)) {
    return true;
  }
  return Boolean(value);
}

function evaluate(node, bindings) {
  const expression = unwrapExpression(node);

  if (ts.isStringLiteral(expression) || ts.isNoSubstitutionTemplateLiteral(expression)) {
    return expression.text;
  }
  if (expression.kind === ts.SyntaxKind.TrueKeyword) {
    return true;
  }
  if (expression.kind === ts.SyntaxKind.FalseKeyword) {
    return false;
  }
  if (expression.kind === ts.SyntaxKind.UndefinedKeyword || expression.kind === ts.SyntaxKind.NullKeyword) {
    return undefined;
  }

  if (ts.isTemplateExpression(expression)) {
    let text = expression.head.text;
    for (const span of expression.templateSpans) {
      const value = evaluate(span.expression, bindings);
      if (typeof value !== "string" && typeof value !== "number") {
        // An unresolvable interpolation makes the whole template unresolvable
        // rather than a partial token: `is-${expr}` must contribute nothing, not
        // the stem `is-`.
        return UNKNOWN;
      }
      text += `${value}${span.literal.text}`;
    }
    return text;
  }

  if (ts.isIdentifier(expression)) {
    // `undefined` reaches an expression position as an identifier, and comparing
    // an absent prop against it is how a component asks whether a prop was set.
    if (expression.text === "undefined") {
      return undefined;
    }
    if (bindings.has(expression.text)) {
      return bindings.get(expression.text);
    }
    const declaration = resolveDeclaration(expression.text, expression.parent);
    if (declaration === undefined) {
      return UNKNOWN;
    }
    return isFunctionLike(declaration) ? declaration : evaluate(declaration, bindings);
  }

  if (ts.isObjectLiteralExpression(expression)) {
    const entries = new Map();
    for (const property of expression.properties) {
      if (ts.isPropertyAssignment(property) && (ts.isIdentifier(property.name) || ts.isStringLiteral(property.name))) {
        entries.set(property.name.text, evaluate(property.initializer, bindings));
        continue;
      }
      if (ts.isShorthandPropertyAssignment(property)) {
        entries.set(property.name.text, evaluate(property.name, bindings));
        continue;
      }
      return UNKNOWN;
    }
    return record(entries);
  }

  if (ts.isArrayLiteralExpression(expression)) {
    return expression.elements.map((element) =>
      ts.isSpreadElement(element) ? UNKNOWN : evaluate(element, bindings),
    );
  }

  if (ts.isPropertyAccessExpression(expression)) {
    const target = evaluate(expression.expression, bindings);
    return isRecord(target) ? target.entries.get(expression.name.text) : UNKNOWN;
  }

  if (ts.isElementAccessExpression(expression)) {
    const target = evaluate(expression.expression, bindings);
    const key = evaluate(expression.argumentExpression, bindings);
    if (!isRecord(target) || typeof key !== "string") {
      return UNKNOWN;
    }
    return target.entries.has(key) ? target.entries.get(key) : UNKNOWN;
  }

  if (ts.isConditionalExpression(expression)) {
    const condition = truthiness(evaluateCondition(expression.condition, bindings));
    if (condition === UNKNOWN) {
      return UNKNOWN;
    }
    return evaluate(condition ? expression.whenTrue : expression.whenFalse, bindings);
  }

  if (ts.isBinaryExpression(expression)) {
    return evaluateBinary(expression, bindings);
  }

  if (ts.isPrefixUnaryExpression(expression) && expression.operator === ts.SyntaxKind.ExclamationToken) {
    const operand = truthiness(evaluate(expression.operand, bindings));
    return operand === UNKNOWN ? UNKNOWN : !operand;
  }

  if (ts.isCallExpression(expression)) {
    return evaluateCall(expression, bindings);
  }

  return UNKNOWN;
}

function evaluateCondition(node, bindings) {
  const expression = unwrapExpression(node);
  if (ts.isBinaryExpression(expression)) {
    const operator = expression.operatorToken.kind;
    if (
      operator === ts.SyntaxKind.EqualsEqualsEqualsToken ||
      operator === ts.SyntaxKind.ExclamationEqualsEqualsToken
    ) {
      const left = evaluate(expression.left, bindings);
      const right = evaluate(expression.right, bindings);
      if (left === UNKNOWN || right === UNKNOWN || isRecord(left) || isRecord(right)) {
        return UNKNOWN;
      }
      const equal = left === right;
      return operator === ts.SyntaxKind.EqualsEqualsEqualsToken ? equal : !equal;
    }
  }
  return evaluate(expression, bindings);
}

function evaluateBinary(expression, bindings) {
  const operator = expression.operatorToken.kind;
  if (operator === ts.SyntaxKind.PlusToken) {
    const left = evaluate(expression.left, bindings);
    const right = evaluate(expression.right, bindings);
    return typeof left === "string" && typeof right === "string" ? left + right : UNKNOWN;
  }
  if (operator === ts.SyntaxKind.QuestionQuestionToken) {
    const left = evaluate(expression.left, bindings);
    if (left === UNKNOWN) {
      return UNKNOWN;
    }
    return left === undefined || left === null ? evaluate(expression.right, bindings) : left;
  }
  if (operator === ts.SyntaxKind.AmpersandAmpersandToken || operator === ts.SyntaxKind.BarBarToken) {
    const left = evaluate(expression.left, bindings);
    const truthy = truthiness(left);
    if (truthy === UNKNOWN) {
      return UNKNOWN;
    }
    if (operator === ts.SyntaxKind.AmpersandAmpersandToken) {
      return truthy ? evaluate(expression.right, bindings) : left;
    }
    return truthy ? left : evaluate(expression.right, bindings);
  }
  if (
    operator === ts.SyntaxKind.EqualsEqualsEqualsToken ||
    operator === ts.SyntaxKind.ExclamationEqualsEqualsToken
  ) {
    return evaluateCondition(expression, bindings);
  }
  return UNKNOWN;
}

function classTokens(value) {
  if (typeof value !== "string") {
    return [];
  }
  return value.split(/\s+/u).filter((token) => token.length > 0);
}

function evaluateCall(expression, bindings) {
  const callee = unwrapExpression(expression.expression);

  if (ts.isPropertyAccessExpression(callee)) {
    const method = callee.name.text;
    const target = evaluate(callee.expression, bindings);
    if (method === "join" && Array.isArray(target)) {
      const separator = expression.arguments.length === 0 ? "," : evaluate(expression.arguments[0], bindings);
      if (typeof separator !== "string") {
        return UNKNOWN;
      }
      // Unresolvable and falsy members contribute nothing. A caller's
      // pass-through `className` is exactly such a member, and it is not a class
      // any prop of this component chose.
      return target
        .filter((item) => typeof item === "string" && item.length > 0)
        .join(separator);
    }
    if ((method === "filter" || method === "flat") && Array.isArray(target)) {
      return target;
    }
    if (method === "trim" && typeof target === "string") {
      return target.trim();
    }
    return UNKNOWN;
  }

  const declaration = ts.isIdentifier(callee)
    ? (bindings.get(callee.text) ?? resolveDeclaration(callee.text, callee.parent))
    : undefined;
  if (declaration === undefined || !isFunctionLike(declaration)) {
    return UNKNOWN;
  }

  const argumentValues = expression.arguments.map((argument) =>
    ts.isSpreadElement(argument) ? UNKNOWN : evaluate(argument, bindings),
  );
  const callBindings = new Map();
  declaration.parameters.forEach((parameter, index) => {
    if (parameter.dotDotDotToken !== undefined) {
      if (ts.isIdentifier(parameter.name)) {
        callBindings.set(parameter.name.text, argumentValues.slice(index));
      }
      return;
    }
    bindParameter(parameter, argumentValues[index], callBindings);
  });

  return evaluateFunctionResult(declaration, callBindings);
}

/** Bind one parameter, applying destructuring and any default the pattern declares. */
function bindParameter(parameter, value, bindings) {
  if (ts.isIdentifier(parameter.name)) {
    bindings.set(parameter.name.text, value === undefined && parameter.initializer !== undefined
      ? evaluate(parameter.initializer, bindings)
      : value);
    return;
  }
  if (!ts.isObjectBindingPattern(parameter.name)) {
    return;
  }
  for (const element of parameter.name.elements) {
    if (!ts.isIdentifier(element.name)) {
      continue;
    }
    const sourceName = element.propertyName !== undefined && ts.isIdentifier(element.propertyName)
      ? element.propertyName.text
      : element.name.text;
    const provided = isRecord(value) ? value.entries.get(sourceName) : UNKNOWN;
    bindings.set(
      element.name.text,
      provided === undefined && element.initializer !== undefined
        ? evaluate(element.initializer, bindings)
        : provided,
    );
  }
}

function evaluateFunctionResult(declaration, bindings) {
  if (declaration.body === undefined) {
    return UNKNOWN;
  }
  if (!ts.isBlock(declaration.body)) {
    return evaluate(declaration.body, bindings);
  }
  const returns = declaration.body.statements.filter(
    (statement) => ts.isReturnStatement(statement) && statement.expression !== undefined,
  );
  // One return, one value. A helper with several is not one this module reads.
  return returns.length === 1 ? evaluate(returns[0].expression, bindings) : UNKNOWN;
}

// ── The corpus ──────────────────────────────────────────────────────────────

function propsTypeNode(functionNode) {
  const parameter = functionNode.parameters[0];
  if (parameter === undefined) {
    return undefined;
  }
  if (parameter.type !== undefined) {
    return parameter.type;
  }
  // `forwardRef<Ref, Props>(function C(props, ref) {...})`: the props type is the
  // call's second type argument. This is the one contextual form in this tree;
  // any other unannotated parameter yields no props and no pairs.
  const call = functionNode.parent;
  if (call !== undefined && ts.isCallExpression(call) && call.typeArguments?.length === 2) {
    return call.typeArguments[1];
  }
  return undefined;
}

function classNameAttributes(functionNode) {
  const attributes = [];
  const visit = (node) => {
    if (node !== functionNode && isFunctionLike(node)) {
      return;
    }
    if (ts.isJsxAttribute(node) && ts.isIdentifier(node.name) && (node.name.text === "className" || node.name.text === "class")) {
      if (node.initializer !== undefined && ts.isJsxExpression(node.initializer) && node.initializer.expression !== undefined) {
        attributes.push(node.initializer.expression);
      }
    }
    ts.forEachChild(node, visit);
  };
  ts.forEachChild(functionNode, visit);
  return attributes;
}

function componentName(functionNode) {
  if (ts.isFunctionDeclaration(functionNode) && functionNode.name !== undefined) {
    return functionNode.name.text;
  }
  if (ts.isFunctionExpression(functionNode) && functionNode.name !== undefined) {
    return functionNode.name.text;
  }
  let node = functionNode.parent;
  while (node !== undefined) {
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name)) {
      return node.name.text;
    }
    node = node.parent;
  }
  return "(anonymous)";
}

/**
 * Bind every enumerable prop of one shape, with `chosen` overriding one of them.
 * A prop left unchosen is bound absent, so the component's own default applies —
 * which is what makes the no-choice render the base.
 */
function bindProps(functionNode, shape, chosen) {
  const bindings = new Map();
  const parameter = functionNode.parameters[0];
  if (parameter === undefined) {
    return bindings;
  }
  const values = record(new Map([...shape.keys()].map((name) => [name, chosen?.name === name ? chosen.value : undefined])));
  bindParameter(parameter, values, bindings);
  if (ts.isIdentifier(parameter.name)) {
    bindings.set(parameter.name.text, values);
  }
  return bindings;
}

function emittedClasses(attribute, bindings) {
  return new Set(classTokens(evaluate(attribute, bindings)));
}

/**
 * Every class pair one component composes from two different props, with the
 * base — the classes the no-choice render emits — removed from both sides.
 */
export function componentClassPairs(sourceFile, relativePath) {
  const results = [];
  const visit = (node) => {
    if (isFunctionLike(node)) {
      const typeNode = propsTypeNode(node);
      const attributes = typeNode === undefined ? [] : classNameAttributes(node);
      for (const shape of typeNode === undefined ? [] : propShapes(typeNode, sourceFile)) {
        const enumerable = [...shape.entries()].filter(
          ([, values]) => values !== UNKNOWN && values.length >= 2,
        );
        if (enumerable.length < 2) {
          continue;
        }
        const shapeProps = new Map(shape);
        for (const attribute of attributes) {
          const base = emittedClasses(attribute, bindProps(node, shapeProps, undefined));
          const modifiers = new Map();
          for (const [name, values] of enumerable) {
            const classes = new Set();
            for (const value of values) {
              for (const token of emittedClasses(attribute, bindProps(node, shapeProps, { name, value }))) {
                if (!base.has(token)) {
                  classes.add(token);
                }
              }
            }
            if (classes.size > 0) {
              modifiers.set(name, [...classes].sort());
            }
          }
          const names = [...modifiers.keys()].sort();
          for (let left = 0; left < names.length; left += 1) {
            for (let right = left + 1; right < names.length; right += 1) {
              for (const leftClass of modifiers.get(names[left])) {
                for (const rightClass of modifiers.get(names[right])) {
                  if (leftClass !== rightClass) {
                    results.push({
                      component: componentName(node),
                      file: relativePath,
                      leftClass,
                      leftProp: names[left],
                      rightClass,
                      rightProp: names[right],
                    });
                  }
                }
              }
            }
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sourceFile);
  return results;
}

export function readComponentClassPairs(sourceRoot) {
  const pairs = [];
  for (const filePath of collectComponentSources(sourceRoot)) {
    const sourceFile = ts.createSourceFile(
      filePath,
      fs.readFileSync(filePath, "utf8"),
      ts.ScriptTarget.Latest,
      true,
      ts.ScriptKind.TSX,
    );
    const relativePath = path.relative(sourceRoot, filePath).split(path.sep).join("/");
    pairs.push(...componentClassPairs(sourceFile, relativePath));
  }
  // One pair may be composed at more than one site; report it once.
  const unique = new Map();
  for (const pair of pairs) {
    unique.set(`${pair.file}|${pair.component}|${pair.leftClass}|${pair.rightClass}`, pair);
  }
  return [...unique.values()];
}

// ── The stylesheet ──────────────────────────────────────────────────────────

function lineOf(text, offset) {
  let line = 1;
  for (let index = 0; index < offset; index += 1) {
    if (text[index] === "\n") {
      line += 1;
    }
  }
  return line;
}

/** Every rule whose block holds declarations, at any nesting depth. */
export function parseRules(cssText, relativePath) {
  const text = stripComments(cssText);
  const rules = [];
  const stack = [];
  let segmentStart = 0;
  for (let index = 0; index < text.length; index += 1) {
    const character = text[index];
    if (character === "{") {
      const prelude = text.slice(segmentStart, index);
      const leading = prelude.length - prelude.trimStart().length;
      if (stack.length > 0) {
        stack[stack.length - 1].nested += 1;
      }
      stack.push({
        bodyStart: index + 1,
        nested: 0,
        prelude: prelude.trim(),
        preludeOffset: segmentStart + leading,
      });
      segmentStart = index + 1;
    } else if (character === "}") {
      const frame = stack.pop();
      if (frame !== undefined && frame.nested === 0 && !frame.prelude.startsWith("@")) {
        rules.push({
          declarations: parseDeclarations(text, frame.bodyStart, index, relativePath),
          file: relativePath,
          line: lineOf(text, frame.preludeOffset),
          selector: frame.prelude,
        });
      }
      segmentStart = index + 1;
    }
  }
  return rules;
}

function parseDeclarations(text, start, end, relativePath) {
  const declarations = [];
  let offset = start;
  let depth = 0;
  let cursor = start;
  while (cursor <= end) {
    const character = text[cursor];
    if (character === "(") {
      depth += 1;
    } else if (character === ")") {
      depth -= 1;
    }
    if ((character === ";" && depth === 0) || cursor === end) {
      const chunk = text.slice(offset, cursor);
      const colon = chunk.indexOf(":");
      if (colon > 0) {
        const property = chunk.slice(0, colon).trim();
        if (/^-{0,2}[a-zA-Z][a-zA-Z0-9-]*$/u.test(property)) {
          const leading = chunk.length - chunk.trimStart().length;
          declarations.push({
            file: relativePath,
            line: lineOf(text, offset + leading),
            property,
            value: chunk.slice(colon + 1).trim(),
          });
        }
      }
      offset = cursor + 1;
    }
    cursor += 1;
  }
  return declarations;
}

const CLASS_TOKEN_PATTERN = /\.(-?[_a-zA-Z][_a-zA-Z0-9-]*)/gu;

/** The class names of one compound selector — `.a.b:hover` yields a and b. */
function compoundClasses(compound) {
  return new Set([...compound.matchAll(CLASS_TOKEN_PATTERN)].map((match) => match[1]));
}

/**
 * A selector that is exactly one class and nothing else. This is what makes a
 * rule an INDEPENDENT owner of the properties it declares: it claims them for
 * every element carrying that class, whatever else the element carries.
 */
function soleClassOwned(selector) {
  const match = /^\.(-?[_a-zA-Z][_a-zA-Z0-9-]*)$/u.exec(selector.trim());
  return match === null ? undefined : match[1];
}

export function buildStyleIndex(rules) {
  /** class -> property -> declaration sites */
  const owners = new Map();
  /** "a|b" (sorted) -> set of properties a compound selector resolves for the pair */
  const resolved = new Map();

  for (const rule of rules) {
    for (const selector of splitSelectorList(rule.selector)) {
      const owned = soleClassOwned(selector);
      if (owned !== undefined) {
        const byProperty = owners.get(owned) ?? new Map();
        for (const declaration of rule.declarations) {
          byProperty.set(declaration.property, [...(byProperty.get(declaration.property) ?? []), declaration]);
        }
        owners.set(owned, byProperty);
        continue;
      }
      for (const compound of splitCombinatorChain(selector)) {
        const classes = [...compoundClasses(compound)];
        for (let left = 0; left < classes.length; left += 1) {
          for (let right = left + 1; right < classes.length; right += 1) {
            const key = [classes[left], classes[right]].sort().join("|");
            const properties = resolved.get(key) ?? new Set();
            for (const declaration of rule.declarations) {
              properties.add(declaration.property);
            }
            resolved.set(key, properties);
          }
        }
      }
    }
  }
  return { owners, resolved };
}

/**
 * The conflicts: one property, two independent owners, one element. Reported per
 * (pair, property) so a pair fighting over two properties says so twice.
 */
export function findConflicts(pairs, index) {
  const conflicts = [];
  for (const pair of pairs) {
    const left = index.owners.get(pair.leftClass);
    const right = index.owners.get(pair.rightClass);
    if (left === undefined || right === undefined) {
      continue;
    }
    const resolved = index.resolved.get([pair.leftClass, pair.rightClass].sort().join("|")) ?? new Set();
    for (const [property, leftSites] of left) {
      const rightSites = right.get(property);
      if (rightSites === undefined || resolved.has(property)) {
        continue;
      }
      conflicts.push({ ...pair, leftSites, property, rightSites });
    }
  }
  return conflicts.sort((a, b) =>
    `${a.file}${a.leftClass}${a.rightClass}${a.property}`.localeCompare(
      `${b.file}${b.leftClass}${b.rightClass}${b.property}`,
    ),
  );
}
