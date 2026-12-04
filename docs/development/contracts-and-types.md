# Contracts and types

- Use immutable Pydantic V2 models (`frozen=True`) for cross-boundary data.
  Validate every external field before it crosses a layer.
- Validate where data enters: decoding from disk, the network, a provider or a
  caller. Inside the runtime, pass validated frozen values on and derive new
  ones with `model_copy(update=...)`; do not dump a model and validate it again
  between internal layers. Revalidation costs time in proportion to the state,
  so a Host slows as a workspace ages; measure such paths with large, long-lived
  state, not only a fresh instance.
- Keep one name and one authoritative representation for each knowledge point.
  Do not introduce aliases, duplicate envelopes, fallback schemas, or a second
  durable model for an existing contract.
- Use strict types and explicit enums. Do not use `Any`, `cast`, `noqa`, or
  type-ignore to bypass checks. Retain `Any` only at an unavoidable external
  schema boundary and document the English `Type-boundary rationale:`.
- Use `NewType` or opaque types to prevent illegal coupling. `Literal` is
  restricted to enum-member discriminators in Pydantic unions.
- Express preconditions, postconditions, and invariants with `icontract` or a
  boundary `ValueError`; never use `assert` for production invariants.
- Use `returns` at system boundaries to normalize failures. Internal code does
  not swallow exceptions or turn `None` into a hidden alternate state.
- Keep dependency injection in the Lagom composition root. Domain code must
  not receive a container.
- Give each variable one responsibility and preserve data-flow history by
  assigning transformed values to a new name.
- Keep repository and transport concerns behind protocols. Domain code never
  operates a raw SQL connection or session.
