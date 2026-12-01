import { readFileSync } from "node:fs";

export const LICENSE_POLICY = JSON.parse(readFileSync(new URL("../../../release/license-policy.json", import.meta.url), "utf8"));

// Parse before choosing: OR offers alternatives; every AND member is an
// obligation; WITH qualifies exactly one identifier. Cargo's slash means OR.
function alternatives(expression) {
  const tokens = expression.match(/[A-Za-z0-9][A-Za-z0-9.+-]*|[()/]|\S/gu) ?? [];
  let position = 0;
  const atom = () => {
    if (tokens[position] === "(") {
      position += 1;
      const value = disjunction();
      if (tokens[position++] !== ")") throw new Error("unclosed license group");
      return value;
    }
    const identifier = tokens[position++];
    if (identifier === undefined || !/^[A-Za-z0-9][A-Za-z0-9.+-]*$/u.test(identifier) || ["OR", "AND", "WITH"].includes(identifier)) {
      throw new Error("expected a license identifier");
    }
    let qualified = identifier;
    if (tokens[position] === "WITH") {
      position += 1;
      const exception = tokens[position++];
      if (exception === undefined || !/^[A-Za-z0-9][A-Za-z0-9.+-]*$/u.test(exception) || ["OR", "AND", "WITH"].includes(exception)) {
        throw new Error("expected a license exception");
      }
      qualified += ` WITH ${exception}`;
    }
    return [[qualified]];
  };
  const conjunction = () => {
    let left = atom();
    while (tokens[position] === "AND") {
      position += 1;
      const right = atom();
      if (left.length * right.length > 1024) throw new Error("license expression exceeds alternative limit");
      left = left.flatMap((a) => right.map((b) => [...new Set([...a, ...b])]));
    }
    return left;
  };
  const disjunction = () => {
    let left = conjunction();
    while (["OR", "/"].includes(tokens[position])) {
      position += 1;
      left = [...left, ...conjunction()];
      if (left.length > 1024) throw new Error("license expression exceeds alternative limit");
    }
    return left;
  };
  const result = disjunction();
  if (position !== tokens.length) throw new Error(`unexpected token ${tokens[position]}`);
  return result;
}

export function selectLicense(item) {
  const origin = `${item.name} ${item.version}`;
  try {
    const name = item.name.toLowerCase().replace(/[-_.]+/gu, "-");
    const declared = item.license;
    const reviewed = LICENSE_POLICY.components.find((row) => row.ecosystem === item.ecosystem && row.name === name && row.version === item.version && row.declared === declared);
    const expression = reviewed?.expression ?? LICENSE_POLICY.aliases[declared] ?? declared;
    if (typeof expression !== "string" || expression.trim() === "") throw new Error("unknown license; review metadata and choice table");
    const declaredOptions = alternatives(expression);
    const options = declaredOptions.filter((option) => option.every((id) => Object.hasOwn(LICENSE_POLICY.licenses, id)));
    if (options.length === 0) throw new Error(`prohibited or unknown license ${expression}`);
    // Minimize the strictest obligation, then total obligations, then the
    // stable expression spelling. Ordering is data in the reviewed table.
    const score = (option) => [Math.max(...option.map((id) => LICENSE_POLICY.licenses[id].rank)), option.length, option.reduce((sum, id) => sum + LICENSE_POLICY.licenses[id].rank, 0)];
    options.sort((a, b) => {
      const left = score(a), right = score(b);
      for (let index = 0; index < left.length; index += 1) if (left[index] !== right[index]) return left[index] - right[index];
      return a.join(" AND ").localeCompare(b.join(" AND "));
    });
    const selected = options[0];
    return { ...item, selectedLicense: selected.join(" AND "), hasAlternatives: declaredOptions.length > 1, sourceAvailability: selected.some((id) => LICENSE_POLICY.licenses[id].sourceAvailability) };
  } catch (error) {
    throw new Error(`license-policy: ${origin}: ${error.message}`, { cause: error });
  }
}
