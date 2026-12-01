import tseslint from "typescript-eslint";
import copyAuthority from "./eslint-rules/no-literal-jsx-strings.js";
import demoParity from "./eslint-rules/no-demo-affordance-gate.js";

// Scope note: this config carries the project-owned UI invariants that no type or
// test can state — the UI-copy authority gate and demo/real affordance parity. It
// intentionally does not enable
// `eslint:recommended`/`typescript-eslint:recommended`/react-hooks rule sets,
// which would surface a large pre-existing lint backlog outside these gates'
// declared scope. Broadening this to general code quality is a separate task.
export default tseslint.config(
  { ignores: ["dist/**", "node_modules/**", "vendor/**"] },
  {
    files: ["**/*.{ts,tsx}"],
    languageOptions: {
      parser: tseslint.parser,
      parserOptions: { ecmaFeatures: { jsx: true } },
    },
    plugins: {
      "copy-authority": copyAuthority,
      "demo-parity": demoParity,
    },
    rules: {
      "copy-authority/no-literal-jsx-strings": "error",
      "demo-parity/no-demo-affordance-gate": "error",
    },
  },
  {
    files: ["**/*.test.{ts,tsx}", "**/testUtils/**", "**/testUtils.ts", "**/fixtures/**"],
    rules: {
      // Test fixtures/assertions are not UI copy — see W4 step 6 scope note.
      "copy-authority/no-literal-jsx-strings": "off",
      // A parity test renders the forbidden construct on purpose, to prove the
      // rule that rejects it. `eslint-rules/no-demo-affordance-gate.test.ts` is
      // where that construct is allowed to exist.
      "demo-parity/no-demo-affordance-gate": "off",
    },
  },
);
