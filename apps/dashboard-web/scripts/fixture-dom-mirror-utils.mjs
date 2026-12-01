import fs from "node:fs";
import path from "node:path";
import ts from "typescript";
import {
  DYNAMIC_CLASS_PREFIXES,
  PUBLISHED_CLASS_PREFIXES,
} from "./style-selector-utils.mjs";

// A hand-authored fixture must answer to the DOM it claims to mirror.
//
// The shipped-stylesheet harness (`src/styles/testUtils.ts`'s `useStyledPage()`)
// measures a real box in a real browser against the real stylesheet, but the
// markup it measures is typed by hand in the test file. Nothing made that
// markup fail when production's DOM moved away from it, and four separate
// defects were found in one round of work because of it:
//
//   1. `.workbench-scope-head-term` existed only in a fixture — no production
//      element rendered it and no rule styled it. The fixture measured an
//      element the product does not have. Rule `absent-from-production`.
//   2. A Job head fixture typed `<h2 class="workbench-scope-head-name">` while
//      production composes that class onto `TextField` (clickToEdit),
//      whose wrapper is 40px tall against the `<h2>`'s 20px — 4px
//      of slack in a 44px head that no test had ever seen. Rule
//      `component-produced`.
//   3. The same fixture faked the Task head's actions track with two icon
//      buttons, while production mounts `FlowDensitySwitch` there and the
//      track is 393px wide at every viewport. No rule here catches that; see
//      "What this module cannot decide" below.
//   4. `src/styles/glanceSurfaceHeight.layout.test.ts` hung `.glance-surface`
//      directly under `.workbench-center-panel`, while production wraps it in
//      `.workbench-instance-flow`. The fixture measured a page the product
//      never renders, and neither the doubled border nor the doubled padding
//      was visible to it. Rule `mount-context`.
//
// Rule `primitive-composition` predates the other three and is stated below.
// It used to live in `check-style-reachability.mjs` with a markup extractor
// that only recognised a string literal written directly at a `markup:` field.
// 39 of this repository's 45 harness fixtures assemble their markup through a
// helper or a module constant instead, so that extractor never saw them: the
// rule reported a clean tree because it was reading six files. There is now
// one markup extractor, `fixtureElements` below, and all four rules read it.
//
// ## Rule `primitive-composition`
//
// Forbids a fixture from hand-typing a component's own class list, per the
// defect it was introduced for: a fixture wrote
// `<button class="perdura-leaf-card task-canvas-recent-row">`, silently omitting
// `btn btn--row` — the classes `LeafCard as="button"` actually gets from
// `Button`'s VARIANT_CLASS map — so the assertion under test never saw the
// shape it claimed to cover. The fix in this codebase's own precedent
// (styles/visualAuthorityConvergence.test.ts, primitives/LeafCardBand.test.ts)
// is to source that markup from `renderToStaticMarkup` instead. This module
// makes that mechanical: it identifies which classes are a specific
// primitive's OWN internal composition (never a value a caller merely passes
// through), then flags any test fixture that types one of those classes as
// literal text rather than receiving it from that primitive's own render.
//
// A class counts as primitive-owned only when BOTH hold:
//   (a) the primitive actually COMPOSES it into a className/class value — the
//       string reaches a JSX `className`/`class` attribute (directly, through
//       a local helper function it calls, through a local lookup object it
//       indexes, or through array/template/conditional composition), not
//       merely appears somewhere in the file's text; and
//   (b) no file outside `src/primitives/**` applies that same class directly
//       as a literal className.
// (a) is what tells a TypeScript union member (`type ButtonVariant = "chip"
// | ...`) apart from an actually-emitted class: the evaluator below only ever
// walks value-position expressions reachable from a `className`/`class`
// attribute, so a type annotation's string literal is never visited — it
// requires no special-casing, it simply isn't part of the graph this walk
// traverses. (b) is what tells a primitive's own composition apart from a
// shared utility class that a primitive AND domain code both apply literally
// (`surface-card` et al.): if domain code hand-types the class too, there is
// no primitive render that reproduces the fixture, so treating it as
// primitive-owned would flag an unfixable "violation."
//
// This is deliberately an approximation, not a full type-aware evaluator: it
// resolves identifiers by walking up enclosing block/module scopes (shadowing
// aware, no cross-file resolution), follows calls to locally-defined
// functions (both by evaluating their return expressions AND their own call
// arguments, since a helper may either compose the class itself — a
// `VARIANT_CLASS` lookup map — or merely join whatever the caller passed it
// — a `classes(...)` spread joiner), and only crosses a template literal's
// `${...}` boundary into the interpolated expression when that boundary is
// not glued to adjacent non-whitespace static text (so a resolvable
// `${LOOKUP[key]}` contributes its own complete tokens, while an unbounded
// `is-${expr}` state suffix — which this checker cannot enumerate and does
// not try to — contributes nothing rather than a wrong partial token).
// Anything the evaluator cannot resolve (a prop passed straight through, an
// imported helper's own internals, a runtime string) contributes no tokens,
// which only means under-detection of further primitive-owned classes this
// checker does not yet report — never a false attribution.
//
// ## Rule `absent-from-production`
//
// A class typed in a fixture must exist in the product: composed into a
// `className`/`class` value by production source, declared by a shipped
// stylesheet (a stylesheet class is already held to production reachability by
// `check-style-reachability.mjs`'s own dead-class rule, so admitting it here
// introduces no second judgement), or reachable through the same published and
// runtime-composition prefixes that check holds classes to, which is what
// covers a name assembled as `... is-${state}` and appearing literally nowhere.
//
// A fixture's own harness class is the remaining case, and it is admitted by
// what the fixture does with it rather than by how it is named: the file's own
// literals declare a CSS rule for it, which is what `useStyledPage`'s
// `harnessStyles` is. `.fixture-centre { display: flex; height: 900px }` is a
// box the fixture built to hold the surface under test, and it is styled by the
// test that invented it. `.workbench-scope-head-term` was styled by nothing at
// all, in the fixture or out of it, which is the whole of what made it a
// fiction. Rule text in a literal is recognised by its braces, so a
// `querySelector(".foo")` string declares nothing.
//
// ## Rule `component-produced`
//
// A class that production applies to a component element — a capitalised JSX
// tag, not an intrinsic one — is markup a component produces, and a fixture
// that types it by hand is guessing at that component's output. The test is
// "ANY production site applies it to a component", never "the tag set matches":
// `workbench-scope-head-name` is applied to `<h2>` at one site and to
// `TextField` at another, so a hand-typed `<h2>` is a coin flip that the tag
// set would have called a match. This rule subsumes `primitive-composition`
// wherever both could fire; the more specific one is reported and this one
// stays silent, so one hand-typed class is never two findings.
//
// ## Rule `mount-context`
//
// A class that is the root class of exactly one production component, whose
// component is mounted at exactly one place in production JSX, has a parent
// class there that is a fact rather than an inference. A fixture that renders
// that class under a different parent renders a page production does not.
//
// Everything wider than that was measured and rejected. Taking the
// intersection of a class's observed parents across all its production sites
// reports 141 findings, most of them wrong, and is unsound besides: JSX
// ancestry is not DOM ancestry, so a component receiving children through a
// prop (`identity={<TextField className="workbench-scope-head-name" />}`)
// reports the receiving component as the parent of markup that renders one
// level further down. Requiring two or more observations cuts that to 29
// findings and loses defect 4, whose class production renders exactly once.
// Reading the requirement out of the stylesheet instead ("some rule
// `.P > .C` exists and none of them matches this fixture element") finds
// defect 4 but drowns it in 176 findings, because a class carries unrelated
// specialised contexts (`.model-registry-action-cluster .btn`) that say
// nothing about where it normally lives. This rule speaks only where the
// parent is a fact and is silent everywhere else, which is the same bargain
// the class evaluator above already makes.
//
// ## What this module cannot decide
//
// Defect 3 — the Task head's actions track being 393px wide because
// production mounts `FlowDensitySwitch` in it — is not reachable from here and
// no heuristic is offered for it. Every rule above speaks about what a fixture
// CONTAINS; this defect is about what it OMITS, and the omission is not
// mechanically wrong: the Job head's actions track legitimately holds retention
// buttons instead, so `.page-head-actions` has no invariant child to require,
// and nothing tells a checker that `taskHeadMarkup()` claims to be the Task
// scope. Rendering the real component is the only thing that produces it, and
// that fixture's own header states the price: the two scope branches read a Job
// ledger, a Task process detail, a prompt-shape page and four mutations, none
// of which its three assertions are about. `component-produced` does flag that
// file, for hand-typing `PageHeader`'s own `page-head*` tracks, which is the
// root cause the two defects share — but a gate that reports the root cause
// still cannot report the missing 393px switch.

const CLASS_TOKEN_PATTERN = /^-?[_a-zA-Z][_a-zA-Z0-9-]*$/;
const QUOTED_TOKEN_PATTERN = /-?[_a-zA-Z][_a-zA-Z0-9-]*/g;

function isTestSource(relativePath) {
  return /\.(?:spec|test)\.tsx?$/u.test(relativePath) || /(?:^|\/)__tests__\//u.test(relativePath);
}

function tokensOf(text) {
  const tokens = new Set();
  for (const match of text.matchAll(QUOTED_TOKEN_PATTERN)) {
    if (CLASS_TOKEN_PATTERN.test(match[0])) {
      tokens.add(match[0]);
    }
  }
  return tokens;
}

function union(left, right) {
  const result = new Set(left);
  for (const item of right) {
    result.add(item);
  }
  return result;
}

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

function isFunctionLikeNode(node) {
  return (
    ts.isFunctionDeclaration(node) ||
    ts.isFunctionExpression(node) ||
    ts.isArrowFunction(node) ||
    ts.isMethodDeclaration(node) ||
    ts.isGetAccessor(node) ||
    ts.isSetAccessor(node)
  );
}

function isScopeContainer(node) {
  return ts.isSourceFile(node) || ts.isBlock(node);
}

/** The value-position declaration named `name` directly inside one scope's own statement list. */
function scopeDeclarationValue(scopeNode, name) {
  for (const statement of scopeNode.statements) {
    if (
      ts.isFunctionDeclaration(statement) &&
      statement.name?.text === name &&
      statement.body !== undefined
    ) {
      return statement;
    }
    if (ts.isVariableStatement(statement)) {
      for (const declaration of statement.declarationList.declarations) {
        if (
          ts.isIdentifier(declaration.name) &&
          declaration.name.text === name &&
          declaration.initializer !== undefined
        ) {
          return declaration.initializer;
        }
      }
    }
  }
  return undefined;
}

/**
 * Resolves an identifier to its declaration's value by walking up enclosing
 * block/module scopes from the identifier's own position — nearest-scope-wins,
 * so a local `const sizeClass = ...` inside a function shadows any same-named
 * module-level binding. A function PARAMETER (a caller-supplied prop) is never
 * found by this walk, since parameters live outside a scope's `.statements`;
 * that absence is what makes a pass-through prop resolve to nothing rather
 * than a caller's value being guessed at.
 */
function resolveIdentifier(identifierNode) {
  let current = identifierNode.parent;
  while (current !== undefined) {
    if (isScopeContainer(current)) {
      const found = scopeDeclarationValue(current, identifierNode.text);
      if (found !== undefined) {
        return found;
      }
    }
    current = current.parent;
  }
  return undefined;
}

/** Unwraps a value through wrapper calls (`forwardRef(fn)`, `memo(fn)`, ...) to the function it wraps. */
function asFunctionNode(node) {
  const unwrapped = unwrapExpression(node);
  if (isFunctionLikeNode(unwrapped)) {
    return unwrapped;
  }
  if (ts.isCallExpression(unwrapped)) {
    for (const argument of unwrapped.arguments) {
      const inner = asFunctionNode(argument);
      if (inner !== undefined) {
        return inner;
      }
    }
  }
  return undefined;
}

function resolveCalleeFunction(calleeExpr) {
  const unwrapped = unwrapExpression(calleeExpr);
  if (!ts.isIdentifier(unwrapped)) {
    return undefined;
  }
  const declared = resolveIdentifier(unwrapped);
  return declared === undefined ? undefined : asFunctionNode(declared);
}

function resolveObjectLiteral(expr) {
  const unwrapped = unwrapExpression(expr);
  if (ts.isObjectLiteralExpression(unwrapped)) {
    return unwrapped;
  }
  if (ts.isIdentifier(unwrapped)) {
    const declared = resolveIdentifier(unwrapped);
    return declared === undefined ? undefined : resolveObjectLiteral(declared);
  }
  return undefined;
}

function propertyKeyText(nameNode) {
  if (ts.isIdentifier(nameNode) || ts.isStringLiteral(nameNode) || ts.isNumericLiteral(nameNode)) {
    return nameNode.text;
  }
  return undefined;
}

function unionAllPropertyValues(objectLiteral, visited) {
  const tokens = new Set();
  for (const property of objectLiteral.properties) {
    if (ts.isPropertyAssignment(property)) {
      for (const token of evaluateClassExpression(property.initializer, visited)) {
        tokens.add(token);
      }
    }
  }
  return tokens;
}

/** Every return-value expression of a function declaration/arrow function's own body (not crossing into a nested function's returns). */
function functionReturnExpressions(fnNode) {
  if (ts.isArrowFunction(fnNode) && !ts.isBlock(fnNode.body)) {
    return [fnNode.body];
  }
  const body = "body" in fnNode ? fnNode.body : undefined;
  if (body === undefined || !ts.isBlock(body)) {
    return [];
  }
  const returns = [];
  const visit = (node) => {
    if (isFunctionLikeNode(node)) {
      return;
    }
    if (ts.isReturnStatement(node) && node.expression !== undefined) {
      returns.push(node.expression);
      return;
    }
    ts.forEachChild(node, visit);
  };
  ts.forEachChild(body, visit);
  return returns;
}

const UNION_WORTHY_BINARY_OPERATORS = new Set([
  ts.SyntaxKind.PlusToken,
  ts.SyntaxKind.QuestionQuestionToken,
  ts.SyntaxKind.BarBarToken,
  ts.SyntaxKind.AmpersandAmpersandToken,
]);

function isTokenBoundaryChar(ch) {
  return ch === undefined || /[\s"'`<>]/u.test(ch);
}

/**
 * A template literal's static quasis always contribute their tokens. A
 * `${...}` span's expression is only evaluated when neither adjacent static
 * character would glue onto its result — otherwise a genuinely dynamic,
 * unenumerable suffix (`is-${expr}`) would contribute a wrong, partial token
 * rather than correctly contributing nothing.
 */
function evaluateTemplateExpression(expr, visited) {
  const tokens = new Set(tokensOf(expr.head.text));
  let precedingText = expr.head.text;
  for (const span of expr.templateSpans) {
    const before = precedingText.length > 0 ? precedingText[precedingText.length - 1] : undefined;
    const after = span.literal.text.length > 0 ? span.literal.text[0] : undefined;
    if (isTokenBoundaryChar(before) && isTokenBoundaryChar(after)) {
      for (const token of evaluateClassExpression(span.expression, visited)) {
        tokens.add(token);
      }
    }
    for (const token of tokensOf(span.literal.text)) {
      tokens.add(token);
    }
    precedingText = span.literal.text;
  }
  return tokens;
}

function evaluateCallExpression(expr, visited) {
  const tokens = new Set();
  const calleeExpr = unwrapExpression(expr.expression);
  const callee = resolveCalleeFunction(calleeExpr);
  if (callee !== undefined && !visited.has(callee)) {
    visited.add(callee);
    for (const returnExpr of functionReturnExpressions(callee)) {
      for (const token of evaluateClassExpression(returnExpr, visited)) {
        tokens.add(token);
      }
    }
  }
  // Also evaluated regardless of whether the callee resolved: a joiner like
  // `classes(...)` composes nothing itself — the actual classes live in what
  // its caller passed it, not in `classes`'s own (parameter-only) body.
  for (const argument of expr.arguments) {
    for (const token of evaluateClassExpression(argument, visited)) {
      tokens.add(token);
    }
  }
  // A method call (`[...].filter(Boolean).join(" ")`, `arr.map(...).join(...)`)
  // has its real literal content in the receiver being called on, not in the
  // call's own arguments — recurse into it the same way.
  if (ts.isPropertyAccessExpression(calleeExpr)) {
    for (const token of evaluateClassExpression(calleeExpr.expression, visited)) {
      tokens.add(token);
    }
  }
  return tokens;
}

/** Evaluates an expression to the set of class tokens it can literally contribute to a className. */
function evaluateClassExpression(exprIn, visited) {
  const expr = unwrapExpression(exprIn);

  if (ts.isStringLiteral(expr) || ts.isNoSubstitutionTemplateLiteral(expr)) {
    return tokensOf(expr.text);
  }
  if (ts.isTemplateExpression(expr)) {
    return evaluateTemplateExpression(expr, visited);
  }
  if (ts.isConditionalExpression(expr)) {
    return union(evaluateClassExpression(expr.whenTrue, visited), evaluateClassExpression(expr.whenFalse, visited));
  }
  if (ts.isBinaryExpression(expr) && UNION_WORTHY_BINARY_OPERATORS.has(expr.operatorToken.kind)) {
    return union(evaluateClassExpression(expr.left, visited), evaluateClassExpression(expr.right, visited));
  }
  if (ts.isArrayLiteralExpression(expr)) {
    const tokens = new Set();
    for (const element of expr.elements) {
      const target = ts.isSpreadElement(element) ? element.expression : element;
      for (const token of evaluateClassExpression(target, visited)) {
        tokens.add(token);
      }
    }
    return tokens;
  }
  if (ts.isElementAccessExpression(expr)) {
    const objectLiteral = resolveObjectLiteral(expr.expression);
    return objectLiteral === undefined ? new Set() : unionAllPropertyValues(objectLiteral, visited);
  }
  if (ts.isPropertyAccessExpression(expr)) {
    const objectLiteral = resolveObjectLiteral(expr.expression);
    if (objectLiteral === undefined) {
      return new Set();
    }
    for (const property of objectLiteral.properties) {
      if (ts.isPropertyAssignment(property) && propertyKeyText(property.name) === expr.name.text) {
        return evaluateClassExpression(property.initializer, visited);
      }
    }
    return new Set();
  }
  if (ts.isCallExpression(expr)) {
    return evaluateCallExpression(expr, visited);
  }
  if (ts.isIdentifier(expr)) {
    const declared = resolveIdentifier(expr);
    if (declared === undefined || visited.has(declared)) {
      return new Set();
    }
    visited.add(declared);
    return evaluateClassExpression(declared, visited);
  }
  return new Set();
}

function isClassAttributeName(attribute) {
  return ts.isIdentifier(attribute.name) && (attribute.name.text === "className" || attribute.name.text === "class");
}

function classNameAttributeInitializer(attribute) {
  const initializer = attribute.initializer;
  if (initializer === undefined) {
    return undefined;
  }
  if (ts.isStringLiteral(initializer)) {
    return initializer;
  }
  if (ts.isJsxExpression(initializer) && initializer.expression !== undefined) {
    return initializer.expression;
  }
  return undefined;
}

/**
 * Every class-composition token reachable from `root`: every className/class
 * JSX attribute physically inside `root`, evaluated via `evaluateClassExpression`,
 * PLUS every className/class attribute inside a locally-defined function this
 * subtree calls — directly or transitively, guarded against cycles — which
 * covers both "this subtree computes its own className" (Button's
 * `buildClassName`) and "this subtree delegates to a helper that itself
 * renders JSX with its own className" (a child-rendering helper called as a
 * JSX child rather than as a className value).
 */
function collectComposedTokensFrom(root, callVisited) {
  const tokens = new Set();
  const visit = (node) => {
    if (ts.isJsxAttribute(node) && isClassAttributeName(node)) {
      const valueExpr = classNameAttributeInitializer(node);
      if (valueExpr !== undefined) {
        for (const token of evaluateClassExpression(valueExpr, new Set())) {
          tokens.add(token);
        }
      }
    }
    if (ts.isCallExpression(node)) {
      const callee = resolveCalleeFunction(node.expression);
      if (callee !== undefined && !callVisited.has(callee)) {
        callVisited.add(callee);
        for (const token of collectComposedTokensFrom(callee, callVisited)) {
          tokens.add(token);
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(root);
  return tokens;
}

function collectComposedTokens(root) {
  return collectComposedTokensFrom(root, new Set());
}

function hasExportModifier(statement) {
  const modifiers = ts.canHaveModifiers(statement) ? ts.getModifiers(statement) : undefined;
  return (modifiers ?? []).some((modifier) => modifier.kind === ts.SyntaxKind.ExportKeyword);
}

/**
 * Every top-level exported component in a file: `export function X(...)`,
 * `export const X = (...) => ...`, and wrapper forms (`export const X =
 * forwardRef(function X(...) {...})`) unwrapped to the function that actually
 * renders. Multiple components may share a file (settingsDisplay.tsx exports
 * `SettingsSectionFrame`, `SettingsGroup`, `SettingsRow` side by side) — each
 * is attributed only the classes ITS OWN subtree composes, which is what lets
 * `settings-group` resolve to `SettingsGroup` rather than to the file's first
 * export.
 */
function exportedComponents(sourceFile) {
  const components = [];
  for (const statement of sourceFile.statements) {
    if (
      ts.isFunctionDeclaration(statement) &&
      statement.name !== undefined &&
      statement.body !== undefined &&
      hasExportModifier(statement)
    ) {
      components.push({ name: statement.name.text, fnNode: statement });
      continue;
    }
    if (ts.isVariableStatement(statement) && hasExportModifier(statement)) {
      for (const declaration of statement.declarationList.declarations) {
        if (!ts.isIdentifier(declaration.name) || declaration.initializer === undefined) {
          continue;
        }
        const fnNode = asFunctionNode(declaration.initializer);
        if (fnNode !== undefined) {
          components.push({ name: declaration.name.text, fnNode });
        }
      }
    }
  }
  return components;
}

function parseSourceFile(filePath) {
  const sourceText = fs.readFileSync(filePath, "utf8");
  return ts.createSourceFile(filePath, sourceText, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
}

function relativeOf(projectRoot, filePath) {
  return path.relative(projectRoot, filePath).split(path.sep).join("/");
}

function firstComponentComposing(components, token) {
  for (const component of components ?? []) {
    if (component.tokens.has(token)) {
      return component.name;
    }
  }
  return undefined;
}

/** The union of every class token any file in `files` composes into a className/class attribute, ignoring which component owns it. */
function collectAppliedTokens(files, projectRoot) {
  const tokens = new Set();
  for (const filePath of files) {
    const relativeFile = relativeOf(projectRoot, filePath);
    if (isTestSource(relativeFile)) {
      continue;
    }
    for (const token of collectComposedTokens(parseSourceFile(filePath))) {
      tokens.add(token);
    }
  }
  return tokens;
}

/**
 * The registry of classes a primitive OWNS: composed (§(a), see module doc
 * comment) by exactly one file among `primitiveFiles`, by exactly one of that
 * file's exported components, and never applied literally (§(b)) by any file
 * in `nonPrimitiveFiles`. `nonPrimitiveFiles` should cover every production
 * source file outside `src/primitives/**` — domain views, shell, app-shell
 * gates — since a shared utility class can be hand-typed by any of them, not
 * only by `src/domains/**`.
 */
export function buildComponentOwnedClassRegistry(primitiveFiles, nonPrimitiveFiles, projectRoot) {
  const owningFiles = new Map(); // token -> Set<relativeFile>
  const componentsByFile = new Map(); // relativeFile -> [{ name, tokens }]

  for (const filePath of primitiveFiles) {
    const relativeFile = relativeOf(projectRoot, filePath);
    if (isTestSource(relativeFile)) {
      continue;
    }
    const sourceFile = parseSourceFile(filePath);

    for (const token of collectComposedTokens(sourceFile)) {
      if (!owningFiles.has(token)) {
        owningFiles.set(token, new Set());
      }
      owningFiles.get(token).add(relativeFile);
    }

    componentsByFile.set(
      relativeFile,
      exportedComponents(sourceFile).map((component) => ({
        name: component.name,
        tokens: collectComposedTokens(component.fnNode),
      })),
    );
  }

  const externallyAppliedTokens = collectAppliedTokens(nonPrimitiveFiles, projectRoot);

  const registry = new Map();
  for (const [token, files] of owningFiles) {
    if (files.size !== 1) {
      continue; // shared by 2+ primitive files: not one component's identity
    }
    if (externallyAppliedTokens.has(token)) {
      continue; // also applied literally outside primitives: a shared utility, not a primitive composition
    }
    const [ownerFile] = files;
    const ownerComponent = firstComponentComposing(componentsByFile.get(ownerFile), token);
    if (ownerComponent === undefined) {
      continue; // composed only via a path this checker could not attribute to an exported component
    }
    registry.set(token, { ownerComponent, ownerFile });
  }
  return registry;
}

function lineAt(text, offset) {
  let line = 1;
  for (let index = 0; index < offset && index < text.length; index += 1) {
    if (text[index] === "\n") {
      line += 1;
    }
  }
  return line;
}

const CLASS_ATTRIBUTE_PATTERN = /\bclass(?:Name)?\s*=\s*"([^"]*)"/;
const HTML_TAG_PATTERN = /<(\/?)([a-zA-Z][a-zA-Z0-9-]*)((?:"[^"]*"|'[^']*'|[^>"'])*?)(\/?)>/g;
const VOID_ELEMENTS = new Set([
  "area",
  "base",
  "br",
  "col",
  "embed",
  "hr",
  "img",
  "input",
  "link",
  "meta",
  "source",
  "track",
  "wbr",
]);
// Stands in for a `${...}` span while a literal's tag nesting is read. Whatever
// the span evaluates to is balanced markup or no markup at all, so one balanced
// placeholder element preserves the nesting of the static text around it
// without inventing any class of its own. The sentinel around it is what makes
// a span landing INSIDE an attribute value visible: `class="agent-chat-body
// ${modifier}"` is a partly computed class list, and the token glued to the
// sentinel is not a class this fixture typed.
const INTERPOLATION_SENTINEL = "\u0000";
const INTERPOLATION_PLACEHOLDER = `${INTERPOLATION_SENTINEL}<x-hole></x-hole>${INTERPOLATION_SENTINEL}`;
// State and relation modifiers are worn by many unrelated elements, so a class
// like `is-active` names no element's identity and carries no mount context.
const MODIFIER_CLASS_PREFIXES = ["is-", "has-"];

function isModifierClass(className) {
  return MODIFIER_CLASS_PREFIXES.some((prefix) => className.startsWith(prefix));
}

/**
 * Every hand-typed element in one test file, with the nesting it was typed in.
 *
 * This is the single markup-extraction authority every rule reads. It scans
 * each string and template literal in the file independently, because a
 * fixture's markup reaches `useStyledPage()` through a helper call, a module
 * constant or an inline literal indifferently and all three are hand-typed
 * text. Its predecessor recognised only a literal written directly at a
 * `markup:` field, which is why 39 of this repository's 45 harness fixtures
 * were invisible to the rule that read it.
 *
 * A `${...}` span contributes nothing: whatever it holds came from evaluating
 * code (typically `renderToStaticMarkup(...)`), which is exactly the authorship
 * these rules ask for. It is replaced by one balanced placeholder element so
 * that the static text's own nesting survives around it, and the placeholder
 * carries no class, so it is never an ancestor any rule reads.
 *
 * Nesting is therefore read WITHIN one literal only. Markup assembled from two
 * literals (a `fixture()` wrapper interpolating a `headMarkup()` result) yields
 * two independent trees, and a relation spanning them is not observed at all —
 * under-detection, never a wrong parent.
 */
export function fixtureElements(sourceText) {
  const sourceFile = ts.createSourceFile(
    "fixture.tsx",
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TSX,
  );
  const literals = [];
  const visit = (node) => {
    if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
      literals.push([{ text: node.text, offset: node.getStart(sourceFile) }]);
    } else if (ts.isTemplateExpression(node)) {
      const chunks = [{ text: node.head.text, offset: node.head.getStart(sourceFile) }];
      for (const span of node.templateSpans) {
        chunks.push({ text: INTERPOLATION_PLACEHOLDER, offset: undefined });
        chunks.push({ text: span.literal.text, offset: span.literal.getStart(sourceFile) });
      }
      literals.push(chunks);
    }
    ts.forEachChild(node, visit);
  };
  visit(sourceFile);

  const elements = [];
  for (const chunks of literals) {
    const joined = chunks.map((chunk) => chunk.text).join("");
    const chunkStarts = [];
    let runningLength = 0;
    for (const chunk of chunks) {
      chunkStarts.push(runningLength);
      runningLength += chunk.text.length;
    }
    const sourceOffsetAt = (joinedIndex) => {
      for (let index = chunks.length - 1; index >= 0; index -= 1) {
        if (joinedIndex >= chunkStarts[index] && chunks[index].offset !== undefined) {
          return chunks[index].offset + (joinedIndex - chunkStarts[index]);
        }
      }
      return chunks[0].offset ?? 0;
    };

    const openStack = [];
    for (const tagMatch of joined.matchAll(HTML_TAG_PATTERN)) {
      const [, closing, tagName, attributeText, selfClosing] = tagMatch;
      if (closing === "/") {
        while (openStack.length > 0 && openStack.pop().tagName !== tagName) {
          // An unbalanced literal (markup split across two of them) closes as
          // far as it can and stops; nothing below this point is claimed.
        }
        continue;
      }
      const attributeMatch = CLASS_ATTRIBUTE_PATTERN.exec(attributeText ?? "");
      const classNames =
        attributeMatch === null
          ? []
          : attributeMatch[1]
              .split(/\s+/u)
              .filter((token) => token.length > 0 && !token.includes(INTERPOLATION_SENTINEL));
      if (classNames.length > 0) {
        const ancestor = [...openStack].reverse().find((entry) => entry.classNames.length > 0);
        elements.push({
          ancestorClassNames: ancestor === undefined ? null : ancestor.classNames,
          classNames,
          line: lineAt(sourceText, sourceOffsetAt(tagMatch.index)),
          tagName,
        });
      }
      if (selfClosing !== "/" && !VOID_ELEMENTS.has(tagName)) {
        openStack.push({ classNames, tagName });
      }
    }
  }
  return elements;
}

const CSS_CLASS_SELECTOR_PATTERN = /\.(-?[_a-zA-Z][_a-zA-Z0-9-]*)/g;

/**
 * Every class one test file's own literals declare a CSS rule for — its
 * harness styles. A literal is read as CSS only when it carries a rule body,
 * so a selector string passed to `querySelector` declares nothing.
 */
export function fixtureDeclaredClassNames(sourceText) {
  const declared = new Set();
  const sourceFile = ts.createSourceFile(
    "fixture.tsx",
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TSX,
  );
  const readRulePreludes = (text) => {
    if (!text.includes("{") || !text.includes("}")) {
      return;
    }
    const segments = text.split("{");
    for (let index = 0; index < segments.length - 1; index += 1) {
      const segment = segments[index];
      const prelude = segment.slice(segment.lastIndexOf("}") + 1);
      for (const match of prelude.matchAll(CSS_CLASS_SELECTOR_PATTERN)) {
        declared.add(match[1]);
      }
    }
  };
  const visit = (node) => {
    if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
      readRulePreludes(node.text);
    } else if (ts.isTemplateExpression(node)) {
      readRulePreludes(
        [node.head.text, ...node.templateSpans.map((span) => span.literal.text)].join(" "),
      );
    }
    ts.forEachChild(node, visit);
  };
  visit(sourceFile);
  return declared;
}

function jsxOpeningElement(node) {
  if (ts.isJsxElement(node)) {
    return node.openingElement;
  }
  if (ts.isJsxSelfClosingElement(node)) {
    return node;
  }
  return undefined;
}

function attributeClassTokens(openingElement) {
  const tokens = new Set();
  for (const attribute of openingElement.attributes.properties) {
    if (!ts.isJsxAttribute(attribute) || !isClassAttributeName(attribute)) {
      continue;
    }
    const valueExpr = classNameAttributeInitializer(attribute);
    if (valueExpr === undefined) {
      continue;
    }
    for (const token of evaluateClassExpression(valueExpr, new Set())) {
      tokens.add(token);
    }
  }
  return tokens;
}

/**
 * Every class production applies to a COMPONENT element, mapped to the
 * components that apply it. A capitalised JSX tag is a component; an intrinsic
 * tag is not. One production site is enough: a class applied to `TextField`
 * anywhere cannot be reproduced by hand-typing whatever tag it happens to
 * carry elsewhere.
 */
export function collectComponentAppliedClasses(productionFiles, projectRoot) {
  const componentsByClass = new Map();
  for (const filePath of productionFiles) {
    if (isTestSource(relativeOf(projectRoot, filePath)) || path.extname(filePath) !== ".tsx") {
      continue;
    }
    const sourceFile = parseSourceFile(filePath);
    const visit = (node) => {
      const openingElement = jsxOpeningElement(node);
      if (openingElement !== undefined) {
        const tagName = openingElement.tagName.getText(sourceFile);
        if (/^[A-Z]/u.test(tagName)) {
          for (const token of attributeClassTokens(openingElement)) {
            if (!componentsByClass.has(token)) {
              componentsByClass.set(token, new Set());
            }
            componentsByClass.get(token).add(tagName);
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }
  return new Map(
    [...componentsByClass].map(([token, components]) => [
      token,
      [...components].sort((left, right) => left.localeCompare(right)),
    ]),
  );
}

/** The class token of every exported component's own root element, by component name. */
function componentRootClassTokens(sourceFile) {
  const rootsByComponent = new Map();
  for (const component of exportedComponents(sourceFile)) {
    let root;
    const findRoot = (node) => {
      if (root !== undefined) {
        return;
      }
      if (ts.isJsxElement(node) || ts.isJsxSelfClosingElement(node)) {
        root = node;
        return;
      }
      ts.forEachChild(node, findRoot);
    };
    ts.forEachChild(component.fnNode, findRoot);
    if (root === undefined) {
      continue;
    }
    rootsByComponent.set(component.name, attributeClassTokens(jsxOpeningElement(root)));
  }
  return rootsByComponent;
}

/**
 * The production mount context of a class whose parent is a fact.
 *
 * A class qualifies when it is the root class of exactly one exported
 * component and that component is mounted at exactly one place in production
 * JSX with a classed ancestor. Everything else is silent — see the module doc
 * comment for the three wider formulations this replaced and why each was
 * rejected.
 *
 * A subtree reached through a JSX attribute initializer (`identity={<X />}`)
 * has its outermost element recorded with no parent at all: that markup renders
 * wherever the receiving component places it, so JSX ancestry would name the
 * wrong parent. Elements nested inside such a subtree keep their own ancestry,
 * which is real.
 */
export function collectMountContexts(productionFiles, projectRoot) {
  const tsxFiles = productionFiles.filter(
    (filePath) =>
      path.extname(filePath) === ".tsx" && !isTestSource(relativeOf(projectRoot, filePath)),
  );
  const parsedFiles = tsxFiles.map((filePath) => parseSourceFile(filePath));

  const rootTokensByComponent = new Map();
  const rootClassOwners = new Map();
  for (const sourceFile of parsedFiles) {
    for (const [componentName, tokens] of componentRootClassTokens(sourceFile)) {
      rootTokensByComponent.set(componentName, tokens);
      for (const token of tokens) {
        if (isModifierClass(token)) {
          continue;
        }
        if (!rootClassOwners.has(token)) {
          rootClassOwners.set(token, new Set());
        }
        rootClassOwners.get(token).add(componentName);
      }
    }
  }
  const singleOwnerRootClasses = new Map(
    [...rootClassOwners]
      .filter(([, components]) => components.size === 1)
      .map(([token, components]) => [token, [...components][0]]),
  );

  // How often the class is carried by ANY production element, and how often the
  // component owning it is mounted anywhere. Both are counted independently of
  // the ancestry walk below, because that walk cannot see every occurrence: JSX
  // written in a file-local helper has no AST ancestor, and a mount passed
  // through an attribute is deliberately recorded with no parent. Without these
  // two counts, "one observation" silently also means "one observed and an
  // unknown number unobservable", and the parent this rule reports as a fact
  // would be one of several. `.task-canvas-overview-attention` is carried by
  // `WorkbenchJobAttention`'s root AND by a plain div inside `GlanceSurface`;
  // `FlowDensitySwitch` is mounted in two heads, one of them through an
  // `actions` slot. Neither class has a parent this rule may state.
  const occurrencesByClass = new Map();
  const mountsByComponent = new Map();
  for (const sourceFile of parsedFiles) {
    const countVisit = (node) => {
      const openingElement = jsxOpeningElement(node);
      if (openingElement !== undefined) {
        const tagName = openingElement.tagName.getText(sourceFile);
        mountsByComponent.set(tagName, (mountsByComponent.get(tagName) ?? 0) + 1);
        for (const token of attributeClassTokens(openingElement)) {
          occurrencesByClass.set(token, (occurrencesByClass.get(token) ?? 0) + 1);
        }
      }
      ts.forEachChild(node, countVisit);
    };
    countVisit(sourceFile);
  }

  const observations = new Map(); // token -> [parentClassNames]
  for (const sourceFile of parsedFiles) {
    const walk = (node, ancestorClassNames) => {
      // Crossing into an attribute value leaves the DOM tree: what the
      // attribute holds renders wherever its receiver decides to place it.
      let childAncestor = ts.isJsxAttribute(node) ? null : ancestorClassNames;
      const openingElement = jsxOpeningElement(node);
      if (openingElement !== undefined) {
        const tagName = openingElement.tagName.getText(sourceFile);
        const ownTokens = attributeClassTokens(openingElement);
        const effective =
          ownTokens.size > 0 ? ownTokens : (rootTokensByComponent.get(tagName) ?? new Set());
        if (effective.size > 0) {
          if (ancestorClassNames !== null) {
            for (const token of effective) {
              if (!observations.has(token)) {
                observations.set(token, []);
              }
              observations.get(token).push(ancestorClassNames);
            }
          }
          childAncestor = [...effective];
        }
      }
      ts.forEachChild(node, (child) => walk(child, childAncestor));
    };
    walk(sourceFile, null);
  }

  const contexts = new Map();
  for (const [token, componentName] of singleOwnerRootClasses) {
    if (occurrencesByClass.get(token) !== 1 || mountsByComponent.get(componentName) !== 1) {
      continue;
    }
    const observed = observations.get(token) ?? [];
    if (observed.length !== 1 || observed[0].length === 0) {
      continue;
    }
    contexts.set(token, { component: componentName, parentClassNames: observed[0] });
  }
  return contexts;
}

/**
 * Every class the product can put on an element: composed into a
 * `className`/`class` value by production source, or declared by a shipped
 * stylesheet. A stylesheet class is admitted because
 * `check-style-reachability.mjs` already holds every one of them to production
 * reachability, so reading them here adds no second judgement — and it is what
 * covers a name assembled at runtime (`... is-${state}`) that appears literally
 * in no source file.
 */
export function collectProductionClassUniverse(productionFiles, stylesheetClassNames, projectRoot) {
  const universe = new Set(stylesheetClassNames);
  for (const token of collectAppliedTokens(productionFiles, projectRoot)) {
    universe.add(token);
  }
  return universe;
}

/**
 * The production model every rule is judged against, built once per run.
 * `primitiveFiles` are the files under `src/primitives/**`; `productionFiles`
 * is every non-test source file in the tree, primitives included.
 */
export function buildProductionModel({
  primitiveFiles,
  productionFiles,
  projectRoot,
  stylesheetClassNames,
}) {
  const primitivePaths = new Set(primitiveFiles.map((filePath) => path.resolve(filePath)));
  const nonPrimitiveFiles = productionFiles.filter(
    (filePath) => !primitivePaths.has(path.resolve(filePath)),
  );
  return {
    componentApplied: collectComponentAppliedClasses(productionFiles, projectRoot),
    isPrefixReachable: (className) =>
      [...PUBLISHED_CLASS_PREFIXES, ...DYNAMIC_CLASS_PREFIXES].some((prefix) =>
        className.startsWith(prefix),
      ),
    mountContexts: collectMountContexts(productionFiles, projectRoot),
    primitiveOwned: buildComponentOwnedClassRegistry(primitiveFiles, nonPrimitiveFiles, projectRoot),
    productionClasses: collectProductionClassUniverse(
      productionFiles,
      stylesheetClassNames,
      projectRoot,
    ),
  };
}

/**
 * Every rule's findings for one fixture file, as
 * `{ className, detail, line, rule }`.
 *
 * `primitive-composition` and `component-produced` are mutually exclusive: the
 * first is the more specific statement about the same hand-typed class, so one
 * class is never reported twice for one authorship problem.
 */
export function findFixtureViolations(testFilePath, model) {
  const sourceText = fs.readFileSync(testFilePath, "utf8");
  const harnessClassNames = fixtureDeclaredClassNames(sourceText);
  const violations = [];
  for (const element of fixtureElements(sourceText)) {
    for (const className of element.classNames) {
      const owner = model.primitiveOwned.get(className);
      if (owner !== undefined) {
        violations.push({
          className,
          detail:
            `owned by ${owner.ownerComponent} (${owner.ownerFile}) — render ` +
            `${owner.ownerComponent} through renderToStaticMarkup instead of typing its class list`,
          line: element.line,
          rule: "primitive-composition",
        });
      } else {
        const components = model.componentApplied.get(className);
        if (components !== undefined) {
          violations.push({
            className,
            detail:
              `production applies it to ${components.join(", ")} — a component produces this ` +
              `markup, so <${element.tagName}> hand-typed here is a guess at that component's output`,
            line: element.line,
            rule: "component-produced",
          });
        }
      }

      if (
        !model.productionClasses.has(className) &&
        !model.isPrefixReachable(className) &&
        !harnessClassNames.has(className)
      ) {
        violations.push({
          className,
          detail:
            "no production source composes it, no shipped stylesheet declares it and this " +
            "fixture styles nothing by it — the element it names is one the product does not render",
          line: element.line,
          rule: "absent-from-production",
        });
      }

      const context = model.mountContexts.get(className);
      if (context !== undefined && element.ancestorClassNames !== null) {
        const ancestorSet = new Set(element.ancestorClassNames);
        // A harness ancestor is the fixture declaring its own root; it makes no
        // claim about production nesting, so this rule has nothing to say.
        const harnessAncestor = element.ancestorClassNames.some(
          (ancestorClass) => !model.productionClasses.has(ancestorClass),
        );
        const satisfied = context.parentClassNames.some((parentClass) =>
          ancestorSet.has(parentClass),
        );
        if (!harnessAncestor && !satisfied) {
          violations.push({
            className,
            detail:
              `production mounts ${context.component} under ` +
              `.${context.parentClassNames.join(".")}, but this fixture nests it under ` +
              `.${element.ancestorClassNames.join(".")}`,
            line: element.line,
            rule: "mount-context",
          });
        }
      }
    }
  }
  return violations;
}
