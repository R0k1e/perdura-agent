export type MutationIntent<Payload extends object> = Readonly<
  Payload & { idempotencyKey: string }
>;

export function createMutationIntent<Payload extends object>(
  payload: Payload,
): MutationIntent<Payload> {
  return Object.freeze({
    ...payload,
    idempotencyKey: crypto.randomUUID(),
  });
}

export function mutationRequestOptions(
  intent: Readonly<{ idempotencyKey: string }>,
): RequestInit {
  return {
    headers: { "Idempotency-Key": intent.idempotencyKey },
  };
}
