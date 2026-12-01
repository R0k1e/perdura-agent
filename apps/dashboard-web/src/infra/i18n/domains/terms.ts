// UI copy for the terms domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
//
// The single authority for what each domain word means to a first-time
// reader. Exactly one authored sentence per term key. No surface may author a
// second sentence for the same word.
//
// The object's own keys are the term key set — `primitives/Term.tsx` derives
// `TermKey` from them directly, so this file is the only place a term can be
// added, removed or renamed.
//
// Registered as the `terms` namespace in `infra/i18n/catalog.ts` (and its
// zh-CN mirror in `infra/i18n/locales/zh-CN/terms.ts`), on the same terms as
// every other domain namespace.
export const terms = {
  job: "A long-running piece of work. It has its own workspace, channels and abilities, and many Tasks run inside it.",
  task: "One execution inside a Job. It behaves like a function call — it takes arguments, returns a value, and ends.",
  step: "One move a Task makes. Each move records what it changed, so you can read back one line at a time.",
  value: "A live Python object the agent is holding. It is released when the Task ends, though what it handed over stays.",
  handle: "An open resource — a file, a repository, a test runner. It has state, and it gets closed.",
  function: "A function the agent wrote for itself inside this Task. It stays live and later Steps can call it.",
  work_item:
    "One goal in the Task's own plan. It can wait on other goals, and it carries the condition that decides when it counts as done.",
  // The reader-facing word for TaskPhase (perdura-abi/execution/task_phase.py)
  // and for a Work item's own phase. The product renders "state"; the enums
  // keep their names. No surface renders the word "phase".
  state: "Where something is — not started, running, waiting on you, or done.",
  event: "A trigger you set once — a time, an incoming web call, a file changing. When it fires, work starts without you.",
  access:
    "Whether it may do something on its own. An ability must be installed and the operation must be granted; both, or it stops and asks.",
  // The three-level Plugin vocabulary: plugin is the thing itself, capability
  // is what it gives you, and surface is a kind of capability it declares.
  // No surface renders "capability" or "surface" to mean the plugin itself.
  plugin:
    "Something you install into the Backend to add capabilities — grouped into surfaces such as tools, skills, or messages — that a Job or Task can use.",
} as const;

/** Exactly the eleven term keys authored above — nothing else may extend this. */
export type TermKey = keyof typeof terms;
