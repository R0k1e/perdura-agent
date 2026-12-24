import { defineConfig } from "orval";

const paramsSerializer = {
  name: "serializeQueryParams",
  path: "./src/infra/platform/queryParams.ts",
} as const;

export default defineConfig({
  dashboard: {
    input: {
      target: "../../schemas/openapi/ui-v1.json",
    },
    output: {
      target: "./src/generated/ui/client.ts",
      schemas: {
        path: "./src/generated/ui/schemas",
        type: "zod",
      },
      client: "fetch",
      clean: ["./src/generated/ui"],
      override: {
        header: true,
        paramsSerializer,
        fetch: {
          includeHttpResponseReturnType: false,
          runtimeValidation: true,
          useRuntimeFetcher: true,
        },
        zod: {
          generateReusableSchemas: true,
          variant: "classic",
          version: 4,
        },
      },
    },
  },
  bridge: {
    input: {
      target: "../../schemas/openapi/bridge-v1.json",
    },
    output: {
      target: "./src/generated/bridge/client.ts",
      schemas: {
        path: "./src/generated/bridge/schemas",
        type: "zod",
      },
      client: "fetch",
      clean: ["./src/generated/bridge"],
      override: {
        header: true,
        paramsSerializer,
        fetch: {
          includeHttpResponseReturnType: false,
          runtimeValidation: true,
          useRuntimeFetcher: true,
        },
        zod: {
          generateReusableSchemas: true,
          variant: "classic",
          version: 4,
        },
      },
    },
  },
});
