import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { useState } from "react";
import type {
  JsonObjectOutput,
  MCPServerConfigOutput,
  PluginConfigEntryRemovalOutput,
  WebSearchProviderOutput,
} from "@/generated/ui/schemas";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { RadioControl } from "@/primitives/RadioControl";
import { Select } from "@/primitives/Select";
import type { SelectOption } from "@/primitives/Select";
import type { ApiClient } from "@/infra/platform/apiClient";
import { localizedText, t } from "@/infra/i18n";
import type { PluginConfigViewOutput } from "./pluginRouteQueries";
import { PluginConfigForm } from "./PluginConfigForm";
import { PluginIMConfigurationEditor } from "./PluginIMConfigurationEditor";
import {
  PluginConfigOriginNote,
  PluginInheritedConfigEntry,
  PluginRemovedConfigEntry,
} from "./PluginConfigEntry";
import {
  pluginConfigEntries,
  pluginConfigEntryGroups,
  pluginConfigValueOrigin,
  pluginConfigWithField,
  type PluginConfigOriginView,
} from "./pluginConfigOrigin";

/**
 * What one editor submits: the payload this scope sets itself, and the inherited
 * entries it states do not apply. Never the effective values — those belong to
 * the chain, and restating them here would pin what the scope only inherited.
 */
export type PluginConfigDraft = Readonly<{
  values: JsonObjectOutput;
  removals: readonly PluginConfigEntryRemovalOutput[];
}>;

export type PluginConfigSecretInput = Readonly<{ key: string; value: string }>;

export type PluginConfigSaveHandler = (
  draft: PluginConfigDraft,
  secretInputs?: readonly PluginConfigSecretInput[],
) => Promise<void>;

/** The view as the operator has it now, so origin follows an unsaved edit. */
export function pluginConfigDraftView(
  view: PluginConfigViewOutput,
  values: JsonObjectOutput,
  removals: readonly PluginConfigEntryRemovalOutput[],
): PluginConfigOriginView {
  return {
    inheritance_units: view.inheritance_units,
    inherited_sources: view.inherited_sources,
    local_values: values,
    removals,
  };
}

export function PluginConfigEditor({
  busy,
  onSave,
  routeApi,
  view,
}: {
  busy: boolean;
  onSave: PluginConfigSaveHandler;
  routeApi: ApiClient;
  view: PluginConfigViewOutput;
}) {
  const editorIdentity = `${view.name}:${view.editor_kind}`;
  if (view.editor_kind === "generic") {
    return <GenericEditor busy={busy} key={editorIdentity} onSave={onSave} view={view} />;
  }
  if (view.editor_kind === "browser") {
    return <BrowserEditor busy={busy} key={editorIdentity} onSave={onSave} view={view} />;
  }
  if (view.editor_kind === "im") {
    return (
      <PluginIMConfigurationEditor
        busy={busy}
        key={editorIdentity}
        onSave={onSave}
        routeApi={routeApi}
        view={view}
      />
    );
  }
  if (view.editor_kind === "mcp") {
    return <McpEditor busy={busy} key={editorIdentity} onSave={onSave} view={view} />;
  }
  return (
    <WebSearchEditor
      busy={busy}
      key={editorIdentity}
      onSave={onSave}
      view={view}
    />
  );
}

/**
 * A field the operator has not set here shows what applies anyway, as the box's
 * placeholder, so an empty box reads as "not set at this scope" rather than as
 * "empty". Clearing a field is therefore how a scope hands it back to the chain.
 */
function GenericEditor({
  busy,
  onSave,
  view,
}: {
  busy: boolean;
  onSave: PluginConfigSaveHandler;
  view: Extract<PluginConfigViewOutput, { editor_kind: "generic" }>;
}) {
  const fields = [...view.required, ...view.optional];
  const [draft, setDraft] = useState<Record<string, string>>(() =>
    Object.fromEntries(fields.map((field) => [
      field.name,
      displayValue(view.local_values?.[field.name]),
    ])),
  );
  // Which fields this scope now sets, without parsing any of them: a draft is
  // validated when it is submitted, never while it is being typed.
  const draftPresence = fields.reduce<JsonObjectOutput>(
    (payload, field) => pluginConfigWithField(
      payload,
      field.name,
      (draft[field.name] ?? "").trim() === "" ? undefined : draft[field.name],
    ),
    { ...view.local_values },
  );
  function submittedValues(): JsonObjectOutput {
    return fields.reduce<JsonObjectOutput>((payload, field) => {
      const draftValue = draft[field.name] ?? "";
      const required = view.required.some(
        (candidate) => candidate.name === field.name,
      );
      if (draftValue.trim() === "" && !mustBeSuppliedHere(view, field, required)) {
        return pluginConfigWithField(payload, field.name, undefined);
      }
      return pluginConfigWithField(
        payload,
        field.name,
        parseGenericValue(field.format, draftValue, required),
      );
    }, { ...view.local_values });
  }
  return (
    <PluginConfigForm
      busy={busy}
      editorKind="generic"
      hasFields={fields.length > 0}
      onSubmit={() => onSave({ removals: view.removals, values: submittedValues() })}
    >
      {fields.length === 0 ? <p className="status-note">{t("plugins.detail.noConfigurableFields")}</p> : null}
      {fields.map((field) => (
        <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field" key={field.name}>
          <span>{localizedText(field.label)}</span>
          {field.format === "boolean" ? (
            <CheckboxControl
              aria-required={view.required.some((candidate) => candidate.name === field.name)}
              checked={(draft[field.name] ?? field.default) === "true"}
              name={field.name}
              onChange={(event) => setDraft({
                ...draft,
                [field.name]: String(event.target.checked),
              })}
            />
          ) : (
            <input
              className="field"
              aria-required={view.required.some((candidate) => candidate.name === field.name)}
              name={field.name}
              onChange={(event) => setDraft({ ...draft, [field.name]: event.target.value })}
              placeholder={fieldPlaceholder(view, field)}
              type={field.format === "password" ? "password" : field.format === "integer" || field.format === "number" ? "number" : "text"}
              value={draft[field.name] ?? ""}
            />
          )}
          <small>{localizedText(field.description)}</small>
          <PluginConfigOriginNote
            origin={pluginConfigValueOrigin(
              pluginConfigDraftView(view, draftPresence, view.removals),
              field.name,
              null,
            )}
          />
        </Grid>
      ))}
    </PluginConfigForm>
  );
}

function BrowserEditor({
  busy,
  onSave,
  view,
}: {
  busy: boolean;
  onSave: PluginConfigSaveHandler;
  view: Extract<PluginConfigViewOutput, { editor_kind: "browser" }>;
}) {
  const [values, setValues] = useState<JsonObjectOutput>(() => ({ ...view.local_values }));
  const headless = typeof values.headless === "boolean"
    ? values.headless
    : view.values.headless;
  return (
    <PluginConfigForm
      busy={busy}
      editorKind="browser"
      hasFields
      onSubmit={() => onSave({ removals: view.removals, values })}
    >
      <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
        <span>{t("plugins.detail.browserBackend")}</span>
        <input className="field" readOnly value="Playwright Chromium" />
      </Grid>
      <Cluster as="label" wrap="nowrap" gap="tight" className="perdura-text-metadata plugin-config-check">
        <CheckboxControl
          checked={headless}
          name="headless"
          onChange={(event) => setValues(
            pluginConfigWithField(values, "headless", event.target.checked),
          )}
        />
        <span>{t("plugins.detail.browserHeadless")}</span>
        <PluginConfigOriginNote
          origin={pluginConfigValueOrigin(
            pluginConfigDraftView(view, values, view.removals),
            "headless",
            null,
          )}
        />
      </Cluster>
    </PluginConfigForm>
  );
}

/**
 * Whether leaving a field empty is a missing value rather than a statement that
 * this scope sets nothing. Below the root of the chain an empty field inherits,
 * so only the root can be short of a required value — and not even there when a
 * stored credential already backs it.
 */
function mustBeSuppliedHere(
  view: Extract<PluginConfigViewOutput, { editor_kind: "generic" }>,
  field: PluginConfigViewOutput["required"][number],
  required: boolean,
): boolean {
  return required && !field.configured && view.owner_kind === "instance";
}

/**
 * What applies here when this scope sets nothing. A credential-backed field
 * never shows its value: what a reader needs there is whether one is stored,
 * and the payload carries a reference to it rather than the credential itself.
 */
function fieldPlaceholder(
  view: Extract<PluginConfigViewOutput, { editor_kind: "generic" }>,
  field: PluginConfigViewOutput["required"][number],
): string {
  if (field.format === "password") {
    return field.configured ? t("plugins.detail.storedValuePresent") : field.default;
  }
  const effective = displayValue(view.values?.[field.name]);
  if (effective !== "") {
    return effective;
  }
  return field.configured ? t("plugins.detail.storedValuePresent") : field.default;
}

function McpEditor({
  busy,
  onSave,
  view,
}: {
  busy: boolean;
  onSave: PluginConfigSaveHandler;
  view: Extract<PluginConfigViewOutput, { editor_kind: "mcp" }>;
}) {
  const [servers, setServers] = useState<readonly MCPServerConfigOutput[]>(() =>
    pluginConfigEntries(view.local_values, MCP_SERVERS_FIELD, MCP_SERVER_IDENTITY)
      .map((entry) => entry as unknown as MCPServerConfigOutput),
  );
  const [removals, setRemovals] = useState<readonly PluginConfigEntryRemovalOutput[]>(
    view.removals,
  );
  const [collectionError, setCollectionError] = useState<string | null>(null);
  const localValues = pluginConfigWithField(
    { ...view.local_values },
    MCP_SERVERS_FIELD,
    servers,
  );
  const groups = pluginConfigEntryGroups(
    pluginConfigDraftView(view, localValues, removals),
    view.values.servers as unknown as readonly Record<string, unknown>[],
    MCP_SERVERS_FIELD,
  );
  function updateServer(
    index: number,
    update: (server: MCPServerConfigOutput) => MCPServerConfigOutput,
  ): void {
    setServers((current) => current.map((server, candidateIndex) =>
      candidateIndex === index ? update(server) : server,
    ));
  }
  return (
    <PluginConfigForm
      busy={busy}
      editorKind="mcp"
      hasFields
      onSubmit={() => {
        validateMcpServers(servers);
        return onSave({ removals, values: localValues });
      }}
    >
      {servers.length === 0 && groups.inherited.length === 0 && groups.removed.length === 0
        ? <p className="status-note">{t("plugins.detail.noMcpServers")}</p>
        : null}
      {servers.map((server, index) => (
        <Grid as="fieldset" columns="implicit" gap="normal"
          className="plugin-config-group"
          data-config-entry={server.name}
          data-config-entry-origin="local"
          key={`mcp-server-${index}`}
        >
          <legend>{server.name}</legend>
          <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
            <span>{t("plugins.detail.mcpName")}</span>
            <input
              className="field"
              name={`mcp-server-name-${index}`}
              onChange={(event) => updateServer(index, (candidate) => ({
                ...candidate,
                name: event.target.value,
              }))}
              value={server.name}
            />
          </Grid>
          <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
            <span>{t("plugins.detail.mcpTransport")}</span>
            <Select
              // MCP_TRANSPORTS is a fixed, always non-empty constant and
              // `server.transport` always resolves to one of its members, so
              // neither string below can ever reach the screen.
              ariaLabel={t("plugins.detail.mcpTransport")}
              emptyOptionsMessage={t("plugins.detail.mcpTransport")}
              onChange={(nextTransport) => updateServer(index, (candidate) => ({
                ...candidate,
                ...transportFields(candidate, nextTransport),
              }))}
              options={mcpTransportOptions}
              placeholder={t("plugins.detail.mcpTransport")}
              value={server.transport}
            />
          </Grid>
          {(server.transport === "stdio" ? ([
            ["command", t("plugins.detail.mcpCommand"), server.command],
            ["cwd", "Working directory", server.cwd],
          ] as const) : ([
            ["url", "URL", server.url],
          ] as const)).map(([key, label, value]) => (
            <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field" key={key}>
              <span>{label}</span>
              <input
                className="field"
                onChange={(event) => updateServer(index, (candidate) => ({
                  ...candidate,
                  [key]: event.target.value,
                }))}
                value={value ?? ""}
              />
            </Grid>
          ))}
          {server.transport !== "stdio" ? null : <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
            <span>{t("plugins.detail.arguments")}</span>
            <textarea
              className="field field--area"
              onChange={(event) => updateServer(index, (candidate) => ({
                ...candidate,
                args: event.target.value === "" ? [] : event.target.value.split("\n"),
              }))}
              value={server.args.join("\n")}
            />
          </Grid>}
          <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
            <span>{t("plugins.detail.connectTimeout")}</span>
            <input
              className="field"
              min="0"
              onChange={(event) => updateServer(index, (candidate) => ({
                ...candidate,
                connect_timeout_ms: event.target.valueAsNumber,
              }))}
              type="number"
              value={server.connect_timeout_ms}
            />
          </Grid>
          <McpKeyValueEditor
            fieldName="env"
            label="Environment"
            onChange={(env) => updateServer(index, (candidate) => ({ ...candidate, env }))}
            onValidationError={setCollectionError}
            serverIndex={index}
            values={server.env ?? {}}
          />
          <McpKeyValueEditor
            fieldName="headers"
            label="Headers"
            onChange={(headers) => updateServer(index, (candidate) => ({
              ...candidate,
              headers,
            }))}
            onValidationError={setCollectionError}
            serverIndex={index}
            values={server.headers ?? {}}
          />
          <Button
            aria-label={t("plugins.detail.mcpRemoveServer", { name: server.name })}
            onClick={() => setServers((current) => current.filter(
              (_, candidateIndex) => candidateIndex !== index,
            ))}
            size="sm"
            type="button"
            variant="ghost"
          >
            {t("plugins.detail.mcpRemoveServer", { name: server.name })}
          </Button>
        </Grid>
      ))}
      {groups.inherited.map(({ entry, scope, contextOrigin }) => (
        <PluginInheritedConfigEntry
          entry={entry}
          entryKey={String(entry[MCP_SERVER_IDENTITY])}
          fieldName={MCP_SERVERS_FIELD}
          key={`inherited-${String(entry[MCP_SERVER_IDENTITY])}`}
          onRemove={(removal) => setRemovals((current) => [...current, removal])}
          scope={scope}
          contextOrigin={contextOrigin}
          summary={(server) => (
            <Text as="p" role="supporting" className="plugin-capability-note">
              {t("plugins.detail.mcpInheritedSummary", {
                command: mcpServerCommand(server),
                transport: String(server.transport ?? ""),
              })}
            </Text>
          )}
        />
      ))}
      {groups.removed.map((entryKey) => (
        <PluginRemovedConfigEntry
          entryKey={entryKey}
          fieldName={MCP_SERVERS_FIELD}
          key={`removed-${entryKey}`}
          onRestore={(removal) => setRemovals((current) => current.filter(
            (candidate) => candidate.entry_key !== removal.entry_key
              || candidate.field_name !== removal.field_name,
          ))}
        />
      ))}
      <Button
        onClick={() => setServers((current) => [
          ...current,
          {
            args: [],
            command: "",
            connect_timeout_ms: 30000,
            cwd: null,
            description: "",
            env: {},
            headers: {},
            name: nextMcpServerName(current),
            transport: "stdio",
            url: null,
          },
        ])}
        size="sm"
        type="button"
        variant="ghost"
      >
        {t("plugins.detail.mcpAddServer")}
      </Button>
      {collectionError === null ? null : (
        <p className="status-note is-danger" role="alert">{collectionError}</p>
      )}
    </PluginConfigForm>
  );
}

const MCP_SERVERS_FIELD = "servers";
const MCP_SERVER_IDENTITY = "name";

function mcpServerCommand(server: Readonly<Record<string, unknown>>): string {
  const command = server.command;
  const args = server.args;
  if (typeof command === "string") {
    return [command, ...(Array.isArray(args) ? args.map(String) : [])].join(" ");
  }
  return String(server.url ?? "");
}

function WebSearchEditor({
  busy,
  onSave,
  view,
}: {
  busy: boolean;
  onSave: PluginConfigSaveHandler;
  view: Extract<PluginConfigViewOutput, { editor_kind: "web_search" }>;
}) {
  const [values, setValues] = useState<JsonObjectOutput>(() =>
    initialWebSearchValues({ ...view.local_values }, view.values.providers),
  );
  const providers = Array.isArray(values.providers)
    ? (values.providers as readonly WebSearchProviderOutput[])
    : view.values.providers;
  const apiSelected = providers.length === 0;
  const [secretInputs, setSecretInputs] = useState<
    Record<WebSearchSecretKey, string>
  >({
    brave_api_key: "",
    jina_api_key: "",
    serpapi_api_key: "",
    tavily_api_key: "",
  });
  return (
    <PluginConfigForm
      busy={busy}
      editorKind="web_search"
      hasFields
      onSubmit={async () => {
        const updates = WEB_SEARCH_SECRET_FIELDS.flatMap(({ key, envName }) =>
          secretInputs[key] === "" ? [] : [{ key: envName, value: secretInputs[key] }],
        );
        const draft = { removals: view.removals, values };
        if (updates.length === 0) await onSave(draft);
        else await onSave(draft, updates);
      }}
    >
      <Grid columns="implicit" gap="normal" className="plugin-config-provider-list">
        <Cluster as="label" wrap="nowrap" gap="tight" className="perdura-text-metadata plugin-config-check">
          <RadioControl
            checked={apiSelected}
            name="web-search-route"
            onChange={() => setValues(pluginConfigWithField(values, "providers", []))}
            value="api"
          />
          <span>{t("plugins.detail.searchRouteApi")}</span>
        </Cluster>
        {WEB_SEARCH_KEYED_PROVIDERS.map((provider) => (
          <Cluster as="label" wrap="nowrap" gap="tight" className="perdura-text-metadata plugin-config-check" key={provider}>
            <RadioControl
              checked={providers.length === 1 && providers[0] === provider}
              name="web-search-route"
              onChange={() => setValues(pluginConfigWithField(values, "providers", [provider]))}
              value={provider}
            />
            <span>{provider}</span>
          </Cluster>
        ))}
        <PluginConfigOriginNote
          origin={pluginConfigValueOrigin(
            pluginConfigDraftView(view, values, view.removals),
            "providers",
            null,
          )}
        />
      </Grid>
      <Grid columns="implicit" gap="normal" className="plugin-config-secret-list">
        {WEB_SEARCH_SECRET_FIELDS.map(({ key, label }) => (
          <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field" key={key}>
            <span>{label}</span>
            <input
              className="field"
              onChange={(event) => setSecretInputs({
                ...secretInputs,
                [key]: event.target.value,
              })}
              placeholder={view.values.configured_keys.includes(key)
                ? t("plugins.detail.storedValuePresent")
                : ""}
              type="password"
              value={secretInputs[key]}
            />
          </Grid>
        ))}
      </Grid>
      <p className="status-note">
        {t("plugins.detail.configuredKeys", {
          keys: view.values.configured_keys.join(", ") || t("plugins.detail.none"),
        })}
      </p>
    </PluginConfigForm>
  );
}

function McpKeyValueEditor({
  fieldName,
  label,
  onChange,
  onValidationError,
  serverIndex,
  values,
}: {
  fieldName: "env" | "headers";
  label: string;
  onChange: (values: McpValueMap) => void;
  onValidationError: (error: string | null) => void;
  serverIndex: number;
  values: McpValueMap;
}) {
  const entries = Object.entries(values);
  return (
    <Grid columns="implicit" gap="normal" className="plugin-config-key-values">
      <strong>{label}</strong>
      {entries.map(([key, value], entryIndex) => (
        <div className="plugin-config-key-value" key={`${fieldName}-${entryIndex}`}>
          <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
            <span>{t("plugins.detail.mcpKey")}</span>
            <input
              className="field"
              name={`mcp-${fieldName}-key-${serverIndex}-${entryIndex}`}
              onChange={(event) => {
                const nextKey = event.target.value.trim();
                if (nextKey === "") {
                  onValidationError(`${label} keys must be non-empty`);
                  return;
                }
                if (nextKey !== key && nextKey in values) {
                  onValidationError(`${label} key=${nextKey} already exists`);
                  return;
                }
                onValidationError(null);
                onChange(renameMcpValueKey(values, key, nextKey));
              }}
              value={key}
            />
          </Grid>
          <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
            <span>{t("plugins.detail.mcpValueType")}</span>
            <Select
              // The two kinds are a fixed, always non-empty set and
              // `value.kind` always resolves to one of them, so neither
              // string below can ever reach the screen.
              ariaLabel={t("plugins.detail.mcpValueType")}
              emptyOptionsMessage={t("plugins.detail.mcpValueType")}
              onChange={(nextKind) => onChange({
                ...values,
                [key]: nextKind === "opaque_secret_ref"
                  ? { kind: "opaque_secret_ref", name: "" }
                  : { kind: "text", value: "" },
              })}
              options={[
                { label: t("plugins.detail.mcpText"), value: "text" },
                { label: t("plugins.detail.mcpSecretReference"), value: "opaque_secret_ref" },
              ]}
              placeholder={t("plugins.detail.mcpValueType")}
              value={value.kind}
            />
          </Grid>
          <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field">
            <span>{t("plugins.detail.mcpValue")}</span>
            <input
              className="field"
              name={`mcp-${fieldName}-value-${serverIndex}-${entryIndex}`}
              onChange={(event) => onChange({
                ...values,
                [key]: value.kind === "opaque_secret_ref"
                  ? { kind: "opaque_secret_ref", name: event.target.value }
                  : { kind: "text", value: event.target.value },
              })}
              value={value.kind === "opaque_secret_ref" ? value.name : value.value}
            />
          </Grid>
          <Button
            aria-label={t("plugins.detail.mcpRemoveEntry", { key, label })}
            onClick={() => onChange(Object.fromEntries(
              entries.filter(([candidateKey]) => candidateKey !== key),
            ))}
            size="sm"
            type="button"
            variant="ghost"
          >
            {t("plugins.detail.mcpRemoveEntry", { key, label })}
          </Button>
        </div>
      ))}
      <Button
        onClick={() => onChange({
          ...values,
          [nextMcpValueKey(values)]: { kind: "text", value: "" },
        })}
        size="sm"
        type="button"
        variant="ghost"
      >
        {t("plugins.detail.mcpAddEntry", { label })}
      </Button>
    </Grid>
  );
}

type McpValueMap = NonNullable<MCPServerConfigOutput["env"]>;

function nextMcpValueKey(values: McpValueMap): string {
  let index = Object.keys(values).length + 1;
  while (`KEY_${index}` in values) {
    index += 1;
  }
  return `KEY_${index}`;
}

function nextMcpServerName(servers: readonly MCPServerConfigOutput[]): string {
  let index = servers.length + 1;
  const names = new Set(servers.map((server) => server.name));
  while (names.has(`server-${index}`)) {
    index += 1;
  }
  return `server-${index}`;
}

function validateMcpServers(servers: readonly MCPServerConfigOutput[]): void {
  const names = servers.map((server) => server.name.trim());
  if (names.some((name) => name === "")) {
    throw new Error("MCP server names must be non-empty");
  }
  if (new Set(names).size !== names.length) {
    throw new Error("MCP server names must be unique");
  }
  for (const server of servers) {
    if (!MCP_TRANSPORTS.includes(server.transport)) {
      throw new Error(
        `MCP server name=${server.name} transport=${server.transport} is unsupported`,
      );
    }
    if (server.transport === "stdio" && (server.command?.trim() ?? "") === "") {
      throw new Error(`MCP server name=${server.name} stdio command must be non-empty`);
    }
    if (
      (server.transport === "streamable-http" || server.transport === "sse")
      && (server.url?.trim() ?? "") === ""
    ) {
      throw new Error(`MCP server name=${server.name} transport=${server.transport} requires URL`);
    }
    validateMcpValues("Environment", server.name, server.env ?? {});
    validateMcpValues("Headers", server.name, server.headers ?? {});
  }
}

function validateMcpValues(
  label: string,
  serverName: string,
  values: McpValueMap,
): void {
  const keys = Object.keys(values);
  if (keys.some((key) => key.trim() === "")) {
    throw new Error(`MCP server name=${serverName} ${label} keys must be non-empty`);
  }
  for (const [key, value] of Object.entries(values)) {
    if (value.kind === "opaque_secret_ref" && value.name.trim() === "") {
      throw new Error(
        `MCP server name=${serverName} ${label} key=${key} secret reference must be non-empty`,
      );
    }
  }
}

function renameMcpValueKey(
  values: McpValueMap,
  currentKey: string,
  nextKey: string,
): McpValueMap {
  return Object.fromEntries(Object.entries(values).map(([key, value]) => [
    key === currentKey ? nextKey : key,
    value,
  ]));
}

function displayValue(value: unknown): string {
  if (value === undefined || value === null) {
    return "";
  }
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  return JSON.stringify(value);
}

function parseGenericValue(
  format: string,
  value: string,
  required: boolean,
): string | number | boolean | null {
  if (value.trim() === "") {
    if (required) {
      throw new Error(`Plugin generic configuration format=${format} requires a value`);
    }
    return null;
  }
  if (format === "boolean") {
    return value === "true";
  }
  if (format === "integer" || format === "number") {
    const parsedValue = Number(value);
    if (!Number.isFinite(parsedValue)) {
      throw new Error(
        `Plugin generic configuration format=${format} value=${value} must be finite`,
      );
    }
    if (format === "integer" && !Number.isInteger(parsedValue)) {
      throw new Error(
        `Plugin generic configuration format=integer value=${value} must be an integer`,
      );
    }
    return parsedValue;
  }
  return value;
}

const WEB_SEARCH_KEYED_PROVIDERS: readonly WebSearchProviderOutput[] = [
  "tavily",
  "brave",
  "serpapi",
  "jina",
];

function initialWebSearchValues(
  local: JsonObjectOutput,
  effectiveProviders: readonly WebSearchProviderOutput[],
): JsonObjectOutput {
  const withoutFailover = pluginConfigWithField(local, "failover", undefined);
  if (!Array.isArray(withoutFailover.providers)) {
    return withoutFailover;
  }
  if (withoutFailover.providers.length <= 1) {
    return withoutFailover;
  }
  return pluginConfigWithField(withoutFailover, "providers", [...effectiveProviders]);
}

/** A server speaks one way: a process it starts, or an address it reaches. The other way's fields go with the change. */
function transportFields(server: MCPServerConfigOutput, transport: MCPServerConfigOutput["transport"]) {
  return transport === "stdio"
    ? { transport, command: server.command ?? "", url: null }
    : { transport, command: null, args: [], cwd: null };
}

const MCP_TRANSPORTS: readonly MCPServerConfigOutput["transport"][] = [
  "stdio",
  "streamable-http",
  "sse",
];

// The transport identifier is its own label (a protocol name, not UI copy),
// matching the native `<option>{transport}</option>` this replaces.
const mcpTransportOptions: readonly SelectOption<MCPServerConfigOutput["transport"]>[] =
  MCP_TRANSPORTS.map((transport) => ({ label: transport, value: transport }));

const WEB_SEARCH_SECRET_FIELDS = [
  { key: "jina_api_key", envName: "JINA_API_KEY", label: "Jina API key" },
  { key: "tavily_api_key", envName: "TAVILY_API_KEY", label: "Tavily API key" },
  { key: "brave_api_key", envName: "BRAVE_API_KEY", label: "Brave API key" },
  { key: "serpapi_api_key", envName: "SERPAPI_API_KEY", label: "SerpAPI key" },
] as const;

type WebSearchSecretKey = (typeof WEB_SEARCH_SECRET_FIELDS)[number]["key"];
