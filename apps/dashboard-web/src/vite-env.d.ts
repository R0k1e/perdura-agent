/// <reference types="vite/client" />

declare module "*.css";

// Injected by vite.config.ts `define` — a build-time literal, not a runtime env
// lookup, so Rollup can dead-code-eliminate branches gated on it (see
