// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { ContextPluginSettingsRoute } from "./ContextPluginSettingsRoute";
import { InstancePluginSettingsSurface } from "./InstancePluginSettingsSurface";
import type { DashboardPluginCatalogView } from "@/generated/ui/schemas";

const writes = vi.hoisted(() => ({ binding: vi.fn(), config: vi.fn(), remove: vi.fn(), instance: vi.fn() }));
const state = vi.hoisted(() => ({ frozen: false }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({api: scopedApi}) }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({api: scopedApi}) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({activeConnection: {id:"backend-a"}}) }));
vi.mock("@/app/workspaceStore", () => ({useWorkspaceStore: (selector: (value: unknown) => unknown) => selector({selectedPluginTarget: null})}));
vi.mock("@/app/useWorkspaceNavigation", () => ({useWorkspaceNavigation: () => ({openContext: vi.fn(),commitWorkspaceSnapshot: vi.fn(),snapshotFromWorkspace: () => ({pluginTarget: null})})}));
vi.mock("@tanstack/react-query", () => ({
 useQueryClient: () => ({invalidateQueries: vi.fn(), setQueryData: vi.fn()}),
 useMutation: () => ({mutate: writes.binding, isPending: false, isError: false, error: null}),
 useQuery: ({queryKey}: {queryKey: readonly unknown[]}) => ({data: queryKey.includes("plugin-configuration") ? {context_id:"child-context",inference_id: state.frozen ? "frozen-run" : null,revision:7,lineage:LINEAGE,config:CONFIG} : {context_id:"child-context",inference_id:state.frozen ? "frozen-run" : null,revision:7,lineage:LINEAGE,read_only:state.frozen,bindings:[{name:"shared-provider",binding:{name:"shared-provider",version:"1.0.0",content_digest:"b".repeat(64),binding_message_id:"bound"},local_binding:null,origin:LINEAGE[0],disabled:false}]},isPending:false,isError:false,error:null,refetch:vi.fn()}),
}));
vi.mock("./pluginRouteQueries", () => ({
  usePluginDependencyQuery: () => ({ data: undefined }),
 pluginCatalogQueryKey: (...parts:unknown[]) => parts,
 usePluginConfigurationQuery: () => ({data:CONFIG,isPending:false,error:null,refetch:vi.fn()}),
 pluginConfigurationQueryKey: (...parts:unknown[]) => parts,
 parsePluginConfigView: (value:unknown) => value,
 usePluginCatalogQuery: () => ({data:CATALOG,isPending:false,isError:false,error:null}),
 usePluginDetailQuery: () => ({data:undefined,error:null,isError:true,isLoading:false,refetch:vi.fn()}),
 usePluginAssetQuery: () => ({data:undefined,isError:false,isLoading:false}),
 usePluginPortsQuery: () => ({data:undefined,isError:false,isLoading:false}),
}));
vi.mock("@/generated/ui/client", () => ({
 dashboardContextPlugins: vi.fn(),dashboardContextPluginConfig:vi.fn(),
 dashboardPatchContextPluginBinding: (...args:unknown[]) => writes.binding(...args),
 dashboardPatchContextPluginConfig: (...args:unknown[]) => writes.config(...args),
 activatePluginUiApiV1PluginsNameVersionActivatePost: vi.fn(),
 deactivatePluginUiApiV1PluginsNameDeactivatePost:vi.fn(),
 removePluginUiApiV1PluginsNameVersionDelete:(...args:unknown[]) => writes.remove(...args),
 getExportPluginPackageUiApiV1PluginsNameVersionPackageGetUrl: () => "package",
 writePluginConfigUiApiV1PluginsNameVersionConfigPost:(...args:unknown[]) => writes.instance(...args),
}));
const LINEAGE = [{context_id:"parent-context",revision:3},{context_id:"child-context",revision:7}];
const scopedApi = { rootUrl: () => "", url:(path:string)=>path,fetch:globalThis.fetch };
const CONFIG = {
      config_state: "ready",
      editor_kind: "generic",
      inheritance_units: [],
      inherited_sources: [
        { entry_key: null, field_name: "endpoint", owner_kind: "context", context_origin: {context_id: "parent-context", revision: 3} },
      ],
      local_values: {},
      name: "shared-provider",
      optional: [
        { configured: false, default: "template", description: "", examples: [], format: "string", label: "Suffix", name: "suffix", url: "" },
        { configured: false, default: "30", description: "", examples: [], format: "string", label: "Timeout", name: "timeout", url: "" },
        {
          configured: false,
          default: "",
          description: "Where the provider talks to.",
          examples: [],
          format: "string",
          label: "Endpoint",
          name: "endpoint",
          url: "",
        },
      ],
      owner_id: "child-context",
      owner_kind: "context",
      read_only: false,
      removals: [],
      required: [],
      runtime_view: null,
      values: { endpoint: "https://provider.example/v1", suffix: "" },
      version: "1.0.0",
    };
const CATALOG: DashboardPluginCatalogView = {
  packages: [
    {
      name: "shared-provider",
      latest_version: "2.0.0",
      versions: [
        {
          version: "1.0.0",
          description: "Shared provider",
          display_description: "Shared provider",
          artifact_location: "catalog",
          components: [],
          removable: true,
          content_digest: "b".repeat(64),
          surfaces: ["provider"],
        },
        {
          version: "2.0.0",
          description: "Shared provider",
          display_description: "Shared provider",
          artifact_location: "catalog",
          components: [],
          removable: true,
          content_digest: "c".repeat(64),
          surfaces: ["provider"],
        },
      ],
    },
  ],
  bindings: {
    instance: [
      {
        name: "shared-provider",
        version: "1.0.0",
        content_digest: "b".repeat(64),
        load_state: "loaded",
        config_state: "ready",
        enabled_surfaces: ["provider"],
      },
    ],
  },
};

async function mount(frozen:boolean, catalog=false) {
 state.frozen=frozen;
 const container=document.createElement("div");document.body.appendChild(container);const root=createRoot(container);
 await act(async()=>root.render(catalog ? <InstancePluginSettingsSurface /> : <ContextPluginSettingsRoute target={{connectionId:"backend-a",contextId:"child-context",inferenceId:frozen ? "frozen-run" : null}} />));
 return {container,root};
}
async function unmount(mounted:Awaited<ReturnType<typeof mount>>) {await act(async()=>mounted.root.unmount());mounted.container.remove();}
function controls(container:HTMLElement) {return [...container.querySelectorAll("input, select, textarea")];}
describe("Context Plugin documents and frozen Run configuration",()=>{
 beforeEach(()=>{globalThis.IS_REACT_ACT_ENVIRONMENT=true;vi.clearAllMocks();writes.remove.mockResolvedValue({name:"shared-provider",version:"1.0.0",refusal:null});});
 afterEach(()=>{document.body.innerHTML="";});
 it("offers binding choices and the package editor on a live Context",async()=>{const m=await mount(false);expect(controls(m.container).length).toBeGreaterThan(0);expect(m.container.textContent).toContain("parent-context @ 3");expect(m.container.textContent).toContain("Inherit");await unmount(m);});
 it("keeps exact lineage and selected version visible for a frozen Run",async()=>{const m=await mount(true);expect(m.container.textContent).toContain("parent-context @ 3");expect(m.container.textContent).toContain("1.0.0");await unmount(m);});
 it("renders frozen values as static text rather than a disabled form",async()=>{const m=await mount(true);expect(m.container.textContent).toContain("https://provider.example/v1");expect([...m.container.querySelectorAll(".field--readonly")].map(node => node.textContent)).toContain("30");expect([...m.container.querySelectorAll(".field--readonly")].map(node => node.textContent)).not.toContain("template");expect(controls(m.container)).toHaveLength(0);expect(m.container.querySelector("[disabled]")).toBeNull();await unmount(m);});
 it("offers no binding or version mutation on a frozen Run",async()=>{const m=await mount(true);expect(m.container.querySelector("select")).toBeNull();expect(m.container.textContent).not.toContain("Disable plugin");expect(m.container.querySelector('[role="dialog"]')).toBeNull();await unmount(m);});
 it("cannot submit frozen configuration or bindings by clicking its rendered content",async()=>{const m=await mount(true);for(const element of m.container.querySelectorAll<HTMLElement>("section *")) await act(async()=>element.dispatchEvent(new MouseEvent("click",{bubbles:true})));for(const form of m.container.querySelectorAll("form")) await act(async()=>form.dispatchEvent(new Event("submit",{bubbles:true,cancelable:true})));expect(writes.binding).not.toHaveBeenCalled();expect(writes.config).not.toHaveBeenCalled();expect(writes.instance).not.toHaveBeenCalled();await unmount(m);});
 it("leaves package deletion in the Instance Catalog",async()=>{const m=await mount(true,true);const row=m.container.querySelector<HTMLButtonElement>(".plugin-catalog-row");await act(async()=>row?.click());const button=m.container.querySelector<HTMLButtonElement>('[aria-label="Delete shared-provider version 1.0.0"]');expect(button).not.toBeNull();await act(async()=>button?.click());const confirm=[...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')].find(b=>b.textContent==="Delete version");await act(async()=>confirm?.click());expect(writes.remove).toHaveBeenCalled();await unmount(m);});
});
