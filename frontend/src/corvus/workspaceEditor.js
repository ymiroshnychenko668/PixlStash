import { sessionContext } from "../utils/apiClient";
import { addCatalogScope, catalogSetId, catalogWorkspaces, workspaceFrame } from "./profile";

export const sourceFrameId = "worker:source-frame";
const sourceVideoId = "worker:source-video";

export function isSourceWorkflow(id) {
  return id === sourceFrameId || id === sourceVideoId;
}

export function inEditorFrame() {
  return catalogWorkspaces && workspaceFrame(sessionContext.value?.workspaceOrigin);
}

export async function readEditorPicture(pictureId, signal) {
  const url = new URL("/api/v1/corvus/pictures/" + encodeURIComponent(pictureId) + "/editor", location.origin);
  addCatalogScope(url.searchParams);
  if (catalogSetId) url.searchParams.set("set_id", catalogSetId);
  const response = await fetch(url, { credentials: "same-origin", cache: "no-store", signal });
  return response.ok ? response.json() : null;
}

function validDescription(value, source) {
  const format = source.format?.toUpperCase();
  // Older catalog responses only describe still images and omit the format.
  const expected = format === "MP4" ? sourceVideoId : sourceFrameId;
  return value?.workflowId === expected && typeof value.name === "string" && value.name.trim() &&
    /^[0-9a-f]{64}$/.test(value.graphRef) && value.graph && typeof value.graph === "object" &&
    !Array.isArray(value.graph) && Object.keys(value.graph).length > 0 &&
    Object.values(value.graph).every(node => typeof node?.class_type === "string");
}

function actorKey() {
  const session = sessionContext.value;
  return [session?.iss, session?.sub, session?.sid].join("/");
}

export function describeEditor(source, signal) {
  if (!source?.assetId || !source.libraryId || !inEditorFrame() || signal?.aborted) return Promise.resolve(null);
  const { libraryId, assetId } = source;
  const origin = sessionContext.value.workspaceOrigin;
  const parent = window.parent;
  const actor = actorKey();
  const requestId = crypto.randomUUID();
  return new Promise(resolve => {
    function finish(value) {
      clearTimeout(timer);
      window.removeEventListener("message", receive);
      window.removeEventListener("pagehide", cancel);
      signal?.removeEventListener("abort", cancel);
      resolve(value);
    }
    function cancel() { finish(null); }
    function receive(event) {
      const reply = event.data;
      if (event.source !== parent || event.origin !== origin || reply?.type !== "workspace.editor.description" ||
          reply.requestId !== requestId || reply.libraryId !== libraryId || reply.assetId !== assetId) return;
      finish(inEditorFrame() && sessionContext.value?.workspaceOrigin === origin && actorKey() === actor &&
        validDescription(reply.editorWorkflow, source) ? reply.editorWorkflow : null);
    }
    const timer = setTimeout(cancel, 5000);
    window.addEventListener("message", receive);
    window.addEventListener("pagehide", cancel, { once: true });
    signal?.addEventListener("abort", cancel, { once: true });
    try {
      parent.postMessage({ type: "pixlstash.editor.describe", requestId, libraryId, assetId }, origin);
    } catch {
      cancel();
    }
  });
}

export function describedWorkflow(source, workflow) {
  const { name, workflowId, graphRef, graph } = workflow;
  return {
    card: {
      id: workflowId, name, origin_category: "comfyui", picture_count: 0, covers: [],
      editorSource: { pictureId: source.pictureId, assetId: source.assetId, libraryId: source.libraryId, workflowId, graphRef },
    },
    variants: [], editorGraph: graph, editorNodeTypes: [...new Set(Object.values(graph).map(node => node.class_type))],
  };
}
