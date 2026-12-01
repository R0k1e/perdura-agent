import path from "node:path";
import ts from "typescript";

// The predicate, in one sentence: an OPTIONAL MEMBER declared on a type this
// codebase CONSTRUCTS must be filled by at least one production construction.
//
// It is a type-checker question, not an import-graph question, which is why it
// is its own script rather than a clause in check-source-reachability.mjs. That
// script's verdict is per module: a declared optional property, a declared
// render slot, or a declared record field lives inside a module some path
// reaches, so it passes there no matter how dead it is. This one resolves every
// object-literal key, every JSX attribute, every JSX child list, every spread,
// and every `x.p = v` back to the property symbol it fills, and then asks which
// declared optional members were never on the receiving end of one.
//
// It reads types. It renders nothing. A host no fixture suite renders is
// invisible to check-style-reachability.mjs's rendered corpus by construction;
// it is fully visible here, because a JSX attribute in production source is a
// producer whether or not any test mounts the component.
//
// ── What "judged" means ────────────────────────────────────────────────────
//
// A member is judged only when the check can see the whole set of producers
// that could fill it. Two conditions withhold judgement, and both are
// soundness conditions rather than exclusions:
//
//   1. NEVER CONSTRUCTED IN PRODUCTION. If no production expression ever fills
//      ANY member of the declaring type, the type is not something this
//      codebase builds — it describes data that arrives already built, from
//      the network or from a parse boundary. "No producer" is then the normal
//      state of every one of its members and says nothing about any one of
//      them.
//
//   2. CONSTRUCTED OPAQUELY. If a value of the declaring type ever reaches a
//      typed position as something other than an object literal — a variable
//      passed as an argument, a returned identifier, an array element, a JSX
//      spread — the check cannot see which members that value carries. It
//      withholds judgement on the whole type rather than report members the
//      opaque value may well be filling.
//
// ── What it cannot see ─────────────────────────────────────────────────────
//
// A member filled through a computed key (`target[name] = v`), through
// `Object.assign`, or through a cast that erases the declaring type is
// invisible to it. Each of those is an opaque construction the check does not
// detect, so each is a false positive rather than a missed defect. None occur
// in this tree today; if one is introduced, the finding it produces is wrong
// and the fix is to teach this file about that construction, not to exclude
// the member.
//
// It cannot distinguish a dead feature member from a deliberate injection
// seam. A `now?: number` a component exposes so a test can name the instant it
// stands at is, to this check, a member only a test fills — the same shape as
// a prop only its own test ever passes. The two are told apart by reading, not
// by the checker, and the check reports both.
//
// ── The sibling predicate: a member whose value is settled ─────────────────
//
// The rule above asks whether a member has a producer at all. Its sibling asks
// what the producers put there: an OPTIONAL `boolean` MEMBER that every
// production construction of its declaring type fills, always with the same
// boolean literal, has a branch no production render can reach. `framed`
// defaulting `true` while both hosts pass `false` is a producer to the rule
// above and a dead `SettingsSectionFrame` wrap to this one.
//
// The second clause — EVERY production construction fills it — is what makes
// the rule worth running. Without it the same walk reports 22 members on this
// tree of which 9 are real, because a member other call sites simply omit is
// a member whose other branch is alive through absence: `MarkdownBlock`'s
// `sourceToggle` is passed `true` where it is passed at all, and left off
// everywhere else, and there is nothing there to repair. With the clause the
// walk reports the members whose declared choice no production caller ever
// makes.
//
// A test is neither a producer nor an omitter here. The defect is that no
// production render reaches the other branch; a fixture that renders the
// component without the flag does not put that branch on anyone's screen.
//
// Two further conditions withhold this judgement, and both are the same
// soundness argument as `CONSTRUCTED OPAQUELY` above, reached from the other
// side — the walk cannot see the construction, so it cannot count the
// omission:
//
//   3. AN ESCAPING FUNCTION IS CALLED BY CODE THE WALK CANNOT SEE. A function
//      referenced as a value rather than called or written as a JSX tag —
//      `component: PluginsRouteView` in a route record, a handler stored in a
//      table — is invoked somewhere this walk does not resolve, with arguments
//      it cannot enumerate. `centerPages.tsx` renders that component with no
//      props at all, which is precisely an omission, so the parameter types of
//      an escaping function are constructed opaquely.
//
//   4. AN OPTIONAL PARAMETER LEFT OFF IS AN OMISSION WITH NO CONSTRUCTION.
//      `formatClockInstant(tick)` omits the whole options bag, so its
//      `withSeconds` keeps the no-seconds branch live without any object
//      literal for the walk to inspect. Every call is therefore read for the
//      optional parameters it does not supply, and each one omits every
//      declared member of that parameter's type.

const PRODUCTION_EXTENSIONS = new Set([".ts", ".tsx"]);
const BOOLEAN_LITERAL_FILLS = new Set(["true", "false"]);

export function relativeSourcePath(sourceRoot, filePath) {
  return path.relative(sourceRoot, filePath).split(path.sep).join("/");
}

export function isTestSource(relativePath) {
  return (
    /(?:^|\/)__tests__\//u.test(relativePath) ||
    /\.(?:spec|test)\.tsx?$/u.test(relativePath) ||
    /(?:^|\/)test(?:Setup|Utils?)\.tsx?$/u.test(relativePath)
  );
}

export function isGeneratedSource(relativePath) {
  return relativePath.startsWith("generated/");
}

export function isDeclarableSource(relativePath) {
  return (
    PRODUCTION_EXTENSIONS.has(path.extname(relativePath)) &&
    !relativePath.endsWith(".d.ts") &&
    !isGeneratedSource(relativePath) &&
    !isTestSource(relativePath)
  );
}

function containerLabel(container) {
  if (ts.isInterfaceDeclaration(container)) {
    return container.name.text;
  }
  let node = container.parent;
  while (node !== undefined) {
    if (ts.isTypeAliasDeclaration(node) || ts.isInterfaceDeclaration(node)) {
      return node.name.text;
    }
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name)) {
      return node.name.text;
    }
    if (
      (ts.isFunctionDeclaration(node) || ts.isMethodDeclaration(node)) &&
      node.name !== undefined &&
      ts.isIdentifier(node.name)
    ) {
      return `${node.name.text}(…)`;
    }
    node = node.parent;
  }
  return "<anonymous type>";
}

function typeConstituents(type) {
  if (type === undefined) {
    return [];
  }
  return type.isUnion?.() === true ? [type, ...type.types] : [type];
}

/**
 * What a filling expression puts in the member: one of the two boolean
 * literals, or `other` for anything the walk cannot read as a literal. `other`
 * is never a settled value, so any one of them keeps the member alive.
 */
function fillValue(expression) {
  if (expression === undefined) {
    return "other";
  }
  if (
    ts.isParenthesizedExpression(expression) ||
    ts.isAsExpression(expression) ||
    ts.isJsxExpression(expression)
  ) {
    return fillValue(expression.expression);
  }
  if (expression.kind === ts.SyntaxKind.TrueKeyword) {
    return "true";
  }
  if (expression.kind === ts.SyntaxKind.FalseKeyword) {
    return "false";
  }
  return "other";
}

/** `boolean`, spelled as the keyword. A wider type has more than two branches. */
function isDeclaredBoolean(propertySignature) {
  return propertySignature.type?.kind === ts.SyntaxKind.BooleanKeyword;
}

/**
 * The function-like declarations a reference resolves to, following import and
 * export aliases so `module.PluginsRouteView` reaches the component itself.
 */
function functionDeclarationsOf(checker, reference) {
  const symbol = checker.getSymbolAtLocation(reference);
  if (symbol === undefined) {
    return [];
  }
  const resolved =
    (symbol.flags & ts.SymbolFlags.Alias) !== 0 ? checker.getAliasedSymbol(symbol) : symbol;
  const functions = [];
  for (const declaration of resolved.declarations ?? []) {
    if (ts.isFunctionDeclaration(declaration) || ts.isFunctionExpression(declaration)) {
      functions.push(declaration);
      continue;
    }
    if (
      ts.isVariableDeclaration(declaration) &&
      declaration.initializer !== undefined &&
      (ts.isArrowFunction(declaration.initializer) ||
        ts.isFunctionExpression(declaration.initializer))
    ) {
      functions.push(declaration.initializer);
    }
  }
  return functions;
}

/**
 * A reference that names a function without calling it or writing it as a JSX
 * tag. Declaration names, import and export clauses, property keys and member
 * accesses being called are references to the same symbol that do not let the
 * function escape.
 */
function isEscapingFunctionReference(reference) {
  const parent = reference.parent;
  if (parent === undefined) {
    return false;
  }
  if (ts.isPropertyAccessExpression(parent) && parent.name === reference) {
    return isEscapingFunctionReference(parent);
  }
  if (ts.isCallExpression(parent) || ts.isNewExpression(parent)) {
    return parent.expression !== reference;
  }
  if (ts.isJsxOpeningElement(parent) || ts.isJsxSelfClosingElement(parent)) {
    return parent.tagName !== reference;
  }
  if (
    ts.isImportSpecifier(parent) ||
    ts.isImportClause(parent) ||
    ts.isNamespaceImport(parent) ||
    ts.isExportSpecifier(parent) ||
    ts.isTypeQueryNode(parent)
  ) {
    return false;
  }
  // A name being declared, or the key of a property, names the function rather
  // than handing it out.
  return parent.name !== reference && parent.propertyName !== reference;
}

/**
 * Resolve every declared optional member in the judged sources, and every
 * expression that fills one, then report the members no production expression
 * fills.
 *
 * `sources` is the whole program — production and test — because "filled only
 * by a test" is one of the two verdicts.
 */
export function analyzeDeclaredMembers({ program, sourceRoot, judgeSource, isTest }) {
  const checker = program.getTypeChecker();
  const inScope = (fileName) =>
    fileName.startsWith(`${sourceRoot}${path.sep}`) || fileName.startsWith(`${sourceRoot}/`);

  const declarations = new Map();
  const containers = new Set();
  const containerProducers = new Map();
  const memberProducers = new Map();
  const memberFillValues = new Map();
  const memberOmitters = new Map();
  const opaqueContainers = new Set();

  const addTo = (index, key, value) => {
    let entries = index.get(key);
    if (entries === undefined) {
      entries = new Set();
      index.set(key, entries);
    }
    entries.add(value);
  };

  for (const sourceFile of program.getSourceFiles()) {
    if (sourceFile.isDeclarationFile || !inScope(sourceFile.fileName)) {
      continue;
    }
    const relativePath = relativeSourcePath(sourceRoot, sourceFile.fileName);
    if (!judgeSource(relativePath)) {
      continue;
    }
    const visit = (node) => {
      if (
        ts.isPropertySignature(node) &&
        node.questionToken !== undefined &&
        ts.isIdentifier(node.name) &&
        (ts.isInterfaceDeclaration(node.parent) || ts.isTypeLiteralNode(node.parent))
      ) {
        const { line } = sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile));
        declarations.set(node, {
          container: node.parent,
          containerLabel: containerLabel(node.parent),
          file: relativePath,
          line: line + 1,
          name: node.name.text,
        });
        containers.add(node.parent);
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  const recordFill = (symbol, filePath, value) => {
    if (symbol === undefined) {
      return;
    }
    for (const declaration of symbol.declarations ?? []) {
      if (containers.has(declaration.parent)) {
        addTo(containerProducers, declaration.parent, filePath);
      }
      if (!declarations.has(declaration)) {
        continue;
      }
      addTo(memberProducers, declaration, filePath);
      if (!isTest(filePath)) {
        addTo(memberFillValues, declaration, value);
      }
    }
  };

  // What a production construction left off. Only production omits: a fixture
  // that renders a component without a flag puts nothing on a screen.
  const recordOmissions = (contextualType, filledNames, filePath) => {
    if (isTest(filePath)) {
      return;
    }
    for (const constituent of typeConstituents(contextualType)) {
      for (const property of checker.getPropertiesOfType(constituent)) {
        if (filledNames.has(property.name)) {
          continue;
        }
        for (const declaration of property.declarations ?? []) {
          if (declarations.has(declaration)) {
            addTo(memberOmitters, declaration, filePath);
          }
        }
      }
    }
  };

  // A literal in a typed position constructs that type whether or not it fills
  // any optional member: `<Outer />` and `render({ id: "a" })` are both
  // constructions, and both are what makes the type's members judgeable.
  const recordConstruction = (contextualType, filePath) => {
    for (const constituent of typeConstituents(contextualType)) {
      for (const declaration of constituent.symbol?.declarations ?? []) {
        if (containers.has(declaration)) {
          addTo(containerProducers, declaration, filePath);
        }
      }
    }
  };

  const fillByName = (contextualType, name, filePath, value) => {
    for (const constituent of typeConstituents(contextualType)) {
      recordFill(checker.getPropertyOfType(constituent, name), filePath, value);
    }
  };

  const fillBySpread = (contextualType, spreadExpression, filePath) => {
    const spreadType = checker.getTypeAtLocation(spreadExpression);
    const spreadNames = new Set();
    for (const constituent of typeConstituents(contextualType)) {
      for (const property of checker.getPropertiesOfType(constituent)) {
        if (checker.getPropertyOfType(spreadType, property.name) !== undefined) {
          spreadNames.add(property.name);
          recordFill(property, filePath, "other");
        }
      }
    }
    return spreadNames;
  };

  const markContainersOpaque = (type) => {
    for (const constituent of typeConstituents(type)) {
      for (const declaration of constituent.symbol?.declarations ?? []) {
        if (containers.has(declaration)) {
          opaqueContainers.add(declaration);
        }
      }
    }
  };

  // Rule 3. A function handed out rather than called is called somewhere this
  // walk does not resolve, with arguments it cannot enumerate — so its
  // parameter types are constructed opaquely, exactly as an opaque value of
  // those types would be.
  const markEscapingFunction = (expression, filePath) => {
    // Only production hands a function to production. A fixture that stores a
    // component in a local is not a render, so it withholds nothing.
    if (expression === undefined || isTest(filePath)) {
      return;
    }
    const reference = ts.isJsxExpression(expression) ? expression.expression : expression;
    if (
      reference === undefined ||
      !(ts.isIdentifier(reference) || ts.isPropertyAccessExpression(reference))
    ) {
      return;
    }
    const name = ts.isIdentifier(reference) ? reference : reference.name;
    if (!isEscapingFunctionReference(name)) {
      return;
    }
    for (const declaration of functionDeclarationsOf(checker, name)) {
      for (const parameter of declaration.parameters) {
        markContainersOpaque(checker.getTypeAtLocation(parameter));
      }
    }
  };

  const markOpaque = (expression, filePath) => {
    if (expression === undefined || ts.isObjectLiteralExpression(expression)) {
      return;
    }
    markEscapingFunction(expression, filePath);
    markContainersOpaque(checker.getContextualType(expression));
  };

  // Rule 4. An optional parameter a call leaves off omits every member of that
  // parameter's type, and leaves no object literal behind to say so.
  const recordParameterOmissions = (node, filePath) => {
    if (isTest(filePath)) {
      return;
    }
    const signature = checker.getResolvedSignature(node);
    if (signature === undefined) {
      return;
    }
    const argumentCount = node.arguments?.length ?? 0;
    signature.parameters.slice(argumentCount).forEach((parameter) => {
      recordOmissions(checker.getTypeOfSymbolAtLocation(parameter, node), new Set(), filePath);
    });
  };

  for (const sourceFile of program.getSourceFiles()) {
    if (sourceFile.isDeclarationFile || !inScope(sourceFile.fileName)) {
      continue;
    }
    const filePath = relativeSourcePath(sourceRoot, sourceFile.fileName);
    const visit = (node) => {
      if (ts.isObjectLiteralExpression(node)) {
        const contextualType = checker.getContextualType(node);
        recordConstruction(contextualType, filePath);
        const filledNames = new Set();
        for (const property of node.properties) {
          if (
            (ts.isPropertyAssignment(property) || ts.isShorthandPropertyAssignment(property)) &&
            (ts.isIdentifier(property.name) || ts.isStringLiteral(property.name))
          ) {
            filledNames.add(property.name.text);
            fillByName(
              contextualType,
              property.name.text,
              filePath,
              ts.isPropertyAssignment(property) ? fillValue(property.initializer) : "other",
            );
          } else if (ts.isSpreadAssignment(property)) {
            for (const name of fillBySpread(contextualType, property.expression, filePath)) {
              filledNames.add(name);
            }
          }
        }
        recordOmissions(contextualType, filledNames, filePath);
      }
      if (ts.isJsxAttributes(node)) {
        const contextualType = checker.getContextualType(node);
        recordConstruction(contextualType, filePath);
        const filledNames = new Set();
        // `<C>body</C>` fills `children` without writing an attribute.
        const element = node.parent.parent;
        if (
          ts.isJsxElement(element) &&
          element.children.some((child) => !ts.isJsxText(child) || child.text.trim() !== "")
        ) {
          filledNames.add("children");
          fillByName(contextualType, "children", filePath, "other");
        }
        for (const attribute of node.properties) {
          if (ts.isJsxAttribute(attribute) && ts.isIdentifier(attribute.name)) {
            filledNames.add(attribute.name.text);
            // `<C flag />` is `flag={true}` written short.
            fillByName(
              contextualType,
              attribute.name.text,
              filePath,
              attribute.initializer === undefined ? "true" : fillValue(attribute.initializer),
            );
            markEscapingFunction(attribute.initializer, filePath);
          } else if (ts.isJsxSpreadAttribute(attribute)) {
            for (const name of fillBySpread(contextualType, attribute.expression, filePath)) {
              filledNames.add(name);
            }
            markOpaque(attribute.expression, filePath);
          }
        }
        recordOmissions(contextualType, filledNames, filePath);
      }
      if (
        ts.isBinaryExpression(node) &&
        node.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
        ts.isPropertyAccessExpression(node.left)
      ) {
        recordFill(checker.getSymbolAtLocation(node.left.name), filePath, fillValue(node.right));
      }
      if (ts.isCallExpression(node) || ts.isNewExpression(node)) {
        for (const argument of node.arguments ?? []) {
          markOpaque(argument, filePath);
        }
        recordParameterOmissions(node, filePath);
      }
      if (ts.isArrayLiteralExpression(node)) {
        for (const element of node.elements) {
          markOpaque(element, filePath);
        }
      }
      if (ts.isReturnStatement(node)) {
        markOpaque(node.expression, filePath);
      }
      if (ts.isArrowFunction(node) && !ts.isBlock(node.body)) {
        markOpaque(node.body, filePath);
      }
      if (ts.isVariableDeclaration(node) && node.type !== undefined) {
        markOpaque(node.initializer, filePath);
      }
      if (ts.isPropertyAssignment(node)) {
        markOpaque(node.initializer, filePath);
      }
      ts.forEachChild(node, visit);
    };
    visit(sourceFile);
  }

  const findings = [];
  const constantFindings = [];
  let judgedCount = 0;
  let booleanJudgedCount = 0;
  let neverConstructed = 0;
  let opaquelyConstructed = 0;
  for (const [declaration, { container, ...reportable }] of declarations) {
    const containerFiles = [...(containerProducers.get(container) ?? [])];
    if (!containerFiles.some((filePath) => !isTest(filePath))) {
      neverConstructed += 1;
      continue;
    }
    if (opaqueContainers.has(container)) {
      opaquelyConstructed += 1;
      continue;
    }
    judgedCount += 1;
    const producers = [...(memberProducers.get(declaration) ?? [])].sort((left, right) =>
      left.localeCompare(right),
    );
    if (producers.length === 0) {
      findings.push({ ...reportable, kind: "no-producer", producers });
    } else if (producers.every((filePath) => isTest(filePath))) {
      findings.push({ ...reportable, kind: "test-only-producer", producers });
    }

    if (!isDeclaredBoolean(declaration)) {
      continue;
    }
    booleanJudgedCount += 1;
    const values = [...(memberFillValues.get(declaration) ?? [])];
    const omitters = [...(memberOmitters.get(declaration) ?? [])];
    if (values.length !== 1 || !BOOLEAN_LITERAL_FILLS.has(values[0]) || omitters.length > 0) {
      continue;
    }
    constantFindings.push({
      ...reportable,
      fills: [...(memberProducers.get(declaration) ?? [])]
        .filter((filePath) => !isTest(filePath))
        .sort((left, right) => left.localeCompare(right)),
      value: values[0],
    });
  }
  const byPosition = (left, right) =>
    `${left.file}:${String(left.line).padStart(6, "0")}`.localeCompare(
      `${right.file}:${String(right.line).padStart(6, "0")}`,
    );
  findings.sort(byPosition);
  constantFindings.sort(byPosition);
  return {
    booleanJudgedCount,
    constantFindings,
    declaredCount: declarations.size,
    findings,
    judgedCount,
    withheld: { neverConstructed, opaquelyConstructed },
  };
}

export function createProjectProgram(projectRoot) {
  const configPath = ts.findConfigFile(projectRoot, ts.sys.fileExists, "tsconfig.json");
  if (configPath === undefined) {
    throw new Error(`declared-member-producers: tsconfig.json not found below ${projectRoot}`);
  }
  const configResult = ts.readConfigFile(configPath, ts.sys.readFile);
  if (configResult.error !== undefined) {
    throw new Error(ts.flattenDiagnosticMessageText(configResult.error.messageText, "\n"));
  }
  const parsed = ts.parseJsonConfigFileContent(configResult.config, ts.sys, path.dirname(configPath));
  return ts.createProgram(parsed.fileNames, parsed.options);
}
