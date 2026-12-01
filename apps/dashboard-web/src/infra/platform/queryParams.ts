type QueryParameterScalar = boolean | Date | number | string;
type QueryParameterValue =
  | QueryParameterScalar
  | readonly (QueryParameterScalar | null | undefined)[]
  | null
  | undefined;

type QueryParameters = Readonly<Record<string, QueryParameterValue>>;

function isQueryParameterArray(
  value: QueryParameterValue,
): value is readonly (QueryParameterScalar | null | undefined)[] {
  return Array.isArray(value);
}

function appendQueryValue(
  search: URLSearchParams,
  key: string,
  value: QueryParameterScalar,
): void {
  search.append(key, value instanceof Date ? value.toISOString() : String(value));
}

export function serializeQueryParams(params?: QueryParameters): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value === null || value === undefined) {
      continue;
    }
    if (isQueryParameterArray(value)) {
      for (const item of value) {
        if (item !== null && item !== undefined) {
          appendQueryValue(search, key, item);
        }
      }
      continue;
    }
    appendQueryValue(search, key, value);
  }
  return search.toString();
}
