import { flushPromises } from "@vue/test-utils";
import { computed, effectScope, nextTick, ref } from "vue";
import { afterEach, expect, it, vi } from "vitest";

const shell = "https://workspace.example";
const lib = "01234567-89ab-cdef-0123-456789abcdef";
const asset = "01234567-89ab-cdef-0123-456789abcdea";
const response = (body) => ({ ok: true, json: async () => body });
const description = {
  name: "Source frame",
  workflowId: "worker:source-frame",
  graphRef: "c".repeat(64),
  graph: {"1": {class_type:"LoadImage", inputs:{image:"frame.png"}}},
};
let scope;
function answer(request, editorWorkflow, { origin=shell, source=window.parent, ...fields }={}) {
  const event = new MessageEvent("message", { origin, data:{
    ...request, type:"workspace.editor.description", editorWorkflow, ...fields,
  }});
  Object.defineProperty(event, "source", {value:source});
  window.dispatchEvent(event);
}

async function open({ readonly = false, marker = true, origin = shell, workspace = shell, workflow = null, autoReply = true } = {}) {
  vi.resetModules();
  const params = new URLSearchParams({ embed: "1", parentOrigin: origin, workspaceLibraryId: lib,
    attemptRef: "attempt-1", returnTo: shell + "/workspace/pixlstash?libraryId=" + lib });
  if (readonly) params.set("readonly", "1");
  history.replaceState(null, "", "/set/9007199254740993?" + params);
  for (const [name, content] of [
    ["pixlstash-profile","corvus"], ["pixlstash-parent-origin",origin],
    ...(marker ? [["pixlstash-workspace-frame","1"]] : []),
  ]) {
    const meta = document.createElement("meta");
    Object.assign(meta, { name, content });
    document.head.appendChild(meta);
  }
  const capability = { value:description };
  const parent = { postMessage:vi.fn((data) => {
    if (autoReply && data.type === "pixlstash.editor.describe") queueMicrotask(() => answer(data,capability.value));
  }) };
  const post = parent.postMessage;
  vi.stubGlobal("parent",parent);
  const request = vi.fn(async () => response({ libraryId: lib, assetId: asset, available: false }));
  vi.stubGlobal("fetch", request);
  const { sessionContext } = await import("../utils/apiClient");
  const { useCatalogEditor } = await import("./useCatalogEditor");
  sessionContext.value = { workspaceOrigin: workspace };
  const id = ref(1);
  scope = effectScope();
  const selectedCard = workflow ? ref(workflow) : null;
  const editor = scope.run(() => useCatalogEditor(computed(() => id.value), selectedCard));
  await flushPromises();
  return { request, post, editor, id, selectedCard, capability };
}

afterEach(() => {
  scope?.stop();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.querySelectorAll('meta[name^="pixlstash-"]').forEach(meta => meta.remove());
  history.replaceState(null, "", "/");
});

it("rechecks the scoped picture before opening the exact workspace origin", async () => {
  const {request,post,editor} = await open();
  expect(editor.available.value).toBe(true);
  await editor.launch();
  expect(request).toHaveBeenCalledTimes(2);
  for (const [url] of request.mock.calls) {
    expect(url.pathname).toBe("/api/v1/corvus/pictures/1/editor");
    expect(Object.fromEntries(url.searchParams)).toEqual({workspaceLibraryId:lib, attemptRef:"attempt-1", set_id:"9007199254740993"});
  }
  expect(post.mock.calls.filter(([msg]) => msg.type === "pixlstash.editor.describe")).toHaveLength(2);
  expect(post).toHaveBeenLastCalledWith({ type:"pixlstash.edit", libraryId:lib, assetId:asset }, shell);
});

it.each([{readonly:true},{marker:false},{origin:"https://sdk.example"},{workspace:"https://elsewhere.example"}])(
  "keeps the editor closed outside a writable workspace %#", async options => {
    const {request,post,editor} = await open(options);
    await editor.launch();
    expect(request).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
  },
);

it("drops a delayed launch after the selected picture changes", async () => {
  const {request,post,editor,id} = await open();
  let complete;
  request.mockImplementationOnce(() => new Promise(resolve => { complete = resolve; }));
  const launching = editor.launch();
  id.value = 2;
  await nextTick();
  complete(response({ available:true, assetId:asset, libraryId:lib }));
  await launching;
  expect(post.mock.calls.filter(([msg]) => msg.type === "pixlstash.edit")).toHaveLength(0);
});

it("honours permission revoked between the initial check and Run", async () => {
  const {capability,post,editor} = await open();
  capability.value = null;
  await editor.launch();
  expect(post.mock.calls.filter(([msg]) => msg.type === "pixlstash.edit")).toHaveLength(0);
  expect(editor.error.value).not.toBe("");
});

function card(graphRef) {
  const workflowId = "workflow-" + graphRef[0];
  return { id: workflowId, editorSource: { pictureId:1, assetId:asset, libraryId:lib, workflowId, graphRef } };
}

it("opens two distinct graph snapshots on the same input using their verified references", async () => {
  const first = card("a".repeat(64));
  const second = card("b".repeat(64));
  const {post,editor,selectedCard} = await open({workflow:first});
  const api = await import("../api/workflows");
  const detail = vi.spyOn(api,"getWorkflowCard");
  for (const current of [first,second]) {
    selectedCard.value = current;
    await flushPromises();
    detail.mockResolvedValueOnce({card:current});
    await editor.launch();
    expect(detail).toHaveBeenLastCalledWith(current.id, expect.objectContaining({assetId:asset,source:current.editorSource}));
    expect(post).toHaveBeenLastCalledWith({
      type:"pixlstash.edit", libraryId:lib, assetId:asset,
      workflowId:current.editorSource.workflowId, graphRef:current.editorSource.graphRef,
    },shell);
  }
  expect(post.mock.calls.filter(([msg]) => msg.type === "pixlstash.edit")).toHaveLength(2);
});

it("drops a workflow whose graph or source changed since its card was drawn", async () => {
  const original = card("a".repeat(64));
  const {post,editor} = await open({workflow:original});
  const api = await import("../api/workflows");
  vi.spyOn(api,"getWorkflowCard").mockResolvedValueOnce({
    card:{...original, editorSource:{...original.editorSource,graphRef:"b".repeat(64)}},
  });
  await editor.launch();
  expect(post.mock.calls.filter(([msg]) => msg.type === "pixlstash.edit")).toHaveLength(0);
});

it("accepts only a matching description from the verified parent", async () => {
  const {post,editor} = await open({autoReply:false});
  const [[request,target]] = post.mock.calls;
  expect(target).toBe(shell);
  expect(request).toEqual({type:"pixlstash.editor.describe", requestId:expect.stringMatching(/^[a-f0-9-]{36}$/),assetId:asset,libraryId:lib});
  for (const altered of [{origin:"https://elsewhere.example"}, {source:{}}, {requestId:"different"}, {assetId:lib}, {libraryId:asset}]) {
    answer(request,description,altered);
    await flushPromises();
    expect(editor.available.value).toBe(false);
  }
  answer(request,description);
  await flushPromises();
  expect(editor.available.value).toBe(true);
});

it("stops listening after timeout, unmount or replacement of the picture", async () => {
  vi.useFakeTimers({toFake:["setTimeout","clearTimeout"]});
  const {post,editor,id} = await open({autoReply:false});
  const first = post.mock.calls.at(-1)[0];
  id.value = 2;
  await flushPromises();
  const second = post.mock.calls.at(-1)[0];
  expect(second.requestId).not.toBe(first.requestId);
  answer(first,description);
  expect(editor.available.value).toBe(false);
  await vi.advanceTimersByTimeAsync(5001);
  answer(second,description);
  await flushPromises();
  expect(editor.available.value).toBe(false);
  id.value = 3;
  await flushPromises();
  const third = post.mock.calls.at(-1)[0];
  scope.stop();
  answer(third,description);
  await flushPromises();
  expect(editor.available.value).toBe(false);
});

it("presents the described workflow using the native card and detail DTOs", async () => {
  const {capability} = await open();
  const { apiClient } = await import("../utils/apiClient");
  const { listWorkflowCards, getWorkflowCard } = await import("../api/workflows");
  const source = {libraryId:lib,assetId:asset,pictureId:1};
  vi.spyOn(apiClient,"get").mockResolvedValue({data:{cards:[],editorSources:[source]}});
  const list = await listWorkflowCards();
  expect(list.cards).toHaveLength(1);
  expect(list.cards[0]).toMatchObject({id:description.workflowId,name:description.name,editorSource:{graphRef:description.graphRef,...source}});
  const detail = await getWorkflowCard(list.cards[0].id,{source});
  expect(detail.editorGraph).toEqual(description.graph);
  expect(detail.editorNodeTypes).toEqual(["LoadImage"]);
  capability.value = null;
  expect((await listWorkflowCards()).cards).toHaveLength(0);
  await expect(getWorkflowCard(description.workflowId,{source})).rejects.toThrow("unavailable");
});
