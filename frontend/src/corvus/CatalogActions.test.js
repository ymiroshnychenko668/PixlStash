import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, expect, it, vi } from "vitest";
import CatalogActions from "./CatalogActions.vue";
import { sessionContext } from "../utils/apiClient";
import { useSelectionStore } from "../stores/useSelectionStore";

const lib = "01234567-89ab-cdef-0123-456789abcdef";
const asset = "01234567-89ab-cdef-0123-456789abcdea";
const shell = "https://shell.test";
const host = "https://host.test";
const device = { id: 1, setId: "1", personal: 0, libraryId: lib, name: "Device" };
const personal = { id: 2, setId: "2", personal: 1, libraryId: lib, name: "Private" };
let wrapper;
vi.mock("vue-router", () => ({ useRoute: () => ({ query: {} }) }));
vi.mock("./profile", () => ({
  isDeviceCatalog: true,
  workspaceFrame: () => Boolean(document.querySelector('meta[name="pixlstash-workspace-frame"]')),
  get catalogSetId() { return location.pathname.split("/")[2]; },
  get workspaceLibraryId() { return new URLSearchParams(location.search).get("workspaceLibraryId"); },
  addCatalogScope(params) {
    const id = new URLSearchParams(location.search).get("workspaceLibraryId");
    if (id) params.set("workspaceLibraryId", id);
  },
}));

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  document.querySelectorAll('meta[name^="pixlstash-"]').forEach(meta => meta.remove());
  history.replaceState(null, "", "/");
  sessionContext.value = null;
  vi.unstubAllGlobals();
});

function open(path, { sets = [device, personal], deny = false, sdk = false, standalone = false, workspace = false, pinterest = false, members } = {}) {
  history.replaceState(null, "", path);
  const send = vi.fn();
  if (!standalone) vi.stubGlobal("parent", { postMessage: send });
  if (workspace) {
    const marker = document.createElement("meta");
    marker.name = "pixlstash-workspace-frame";
    marker.content = "1";
    document.head.appendChild(marker);
  }
  if (sdk || workspace) {
    const meta = document.createElement("meta");
    meta.name = "pixlstash-parent-origin";
    meta.content = workspace ? shell : host;
    document.head.appendChild(meta);
  }
  sessionContext.value = { workspaceOrigin: shell };
  const state = setActivePinia(createPinia());
  useSelectionStore().selectedImageIds = [17];
  vi.stubGlobal("fetch", vi.fn(async (input) => {
    const { pathname } = new URL(input, location.origin);
    if (pathname === "/api/v1/pictures" && members) return members;
    const ok = !(deny && pathname === "/api/v1/pictures");
    const result = pathname.endsWith("/picture_sets") ? sets :
      pathname.endsWith("/pinterest/status") ? { enabled: pinterest } : { id: 17, assetId: asset };
    return { ok, status: ok ? 200 : 404, json: async () => result };
  }));
  wrapper = mount(CatalogActions, { global: {
    plugins: [state],
    stubs: { VBtn: {template:"<button><slot /></button>"}, VDialog: true, PinterestBoards: true },
  }});
  return send;
}

it.each([["/set/2","2"],["/set/1",null],["/",null]])("reports confirmed scoped selection %s", async (path, setId) => {
  const send = open(path + "?workspaceLibraryId=" + lib);
  await flushPromises();
  expect(send.mock.calls).toEqual([[{type:"pixlstash.collection",libraryId:lib,setId},shell]]);
});

it.each([["/set/2",lib,"2"],["/set/1",null,null],["/",null,null]])("reports the global shell selection from %s", async (path,libraryId,setId) => {
  const send = open(path + "?returnTo=" + encodeURIComponent(shell + "/workspace/pixlstash"));
  await flushPromises();
  expect(send.mock.calls).toEqual([[{type:"pixlstash.collection",libraryId,setId},shell]]);
});

it("keeps a 64-bit collection ID exact", async () => {
  const exact = "9007199254740993";
  const send = open("/set/" + exact + "?workspaceLibraryId=" + lib, {sets:[{...personal,id:Number(exact),setId:exact}]});
  await flushPromises();
  expect(send).toHaveBeenCalledWith({type:"pixlstash.collection", libraryId:lib, setId:exact},shell);
});

it.each([
  ["standalone", "/set/2?workspaceLibraryId=" + lib, {standalone:true}],
  ["legacy", "/set/2", {}],
  ["denied membership", "/set/2?workspaceLibraryId=" + lib, {deny:true}],
  ["hidden collection", "/set/2?workspaceLibraryId=" + lib, {sets:[device]}],
])("does not report %s", async (_name,path,options) => {
  const send = open(path,options);
  await flushPromises();
  expect(send).not.toHaveBeenCalled();
});

it("drops a delayed membership response after the view closes", async () => {
  let finish;
  const members = new Promise(resolve => { finish = resolve; });
  const send = open("/set/2?workspaceLibraryId=" + lib, {members});
  await flushPromises();
  wrapper.unmount();
  wrapper = null;
  finish({ok:true,status:200,json:async()=>({total:0})});
  await flushPromises();
  expect(send).not.toHaveBeenCalled();
});

it("sends explicit selection and close only to the registered SDK parent", async () => {
  const send = open("/set/2?embed=1&readonly=1&workspaceLibraryId=" + lib,{sdk:true});
  await flushPromises();
  const [select,close] = wrapper.findAll("button");
  await select.trigger("click");
  await flushPromises();
  await close.trigger("click");
  expect(send.mock.calls).toEqual([[{type:"media.select",assetId:asset},host],[{type:"media.close"},host]]);
  expect(wrapper.findAll("button")).toHaveLength(2);
});

it.each([false,true])("renders only available Pinterest actions in a verified workspace, enabled=%s", async pinterest => {
  open("/set/1?embed=1&workspaceLibraryId=" + lib, {workspace:true,pinterest});
  await flushPromises();
  expect(wrapper.findAll("button").map(button => button.text())).toEqual(pinterest ? ["Мои доски Pinterest"] : []);
  expect(wrapper.find(".catalog-actions").exists()).toBe(pinterest);
});

it("offers sign out in standalone mode", async () => {
  open("/", {standalone:true});
  await flushPromises();
  expect(wrapper.findAll("button").map(button => button.text())).toEqual(["Sign out"]);
});
