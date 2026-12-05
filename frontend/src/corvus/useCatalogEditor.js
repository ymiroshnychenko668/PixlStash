import { computed, ref, watch } from "vue";
import { getWorkflowCard } from "../api/workflows";
import { sessionContext } from "../utils/apiClient";
import { catalogWorkspaces, workspaceFrame } from "./profile";
import { describeEditor, isSourceWorkflow, readEditorPicture, sourceFrameId } from "./workspaceEditor";

const sourceFields = ["pictureId", "libraryId", "assetId", "workflowId", "graphRef"];
function hasWorkflowSource(source) {
  return Boolean(source && sourceFields.every(key => source[key] != null && source[key] !== ""));
}

function matchesWorkflow(description, source) {
  if (!description || !source) return Boolean(description);
  if (!isSourceWorkflow(source.workflowId)) return description.workflowId === sourceFrameId;
  return source.workflowId === description.workflowId && source.graphRef === description.graphRef;
}

export function useCatalogEditor(pictureId, workflow = null) {
  const available = ref(false);
  const opening = ref(false);
  const error = ref("");
  const workspace = computed(() => sessionContext.value?.workspaceOrigin);
  let epoch = 0;
  let controller;

  if (catalogWorkspaces) {
    watch([pictureId, workspace, () => workflow?.value?.editorSource, () => sessionContext.value?.sid], async ([id, origin, source], _, invalidate) => {
      const current = ++epoch;
      available.value = false;
      opening.value = false;
      error.value = "";
      controller = new AbortController();
      invalidate(() => { controller.abort(); epoch++; });
      if (!id || !origin || (window.parent !== window && !workspaceFrame(origin))) return;
      if (workflow && !hasWorkflowSource(source)) return;
      try {
        const item = await readEditorPicture(id, controller.signal);
        if (current !== epoch || !item || (source && (item.libraryId !== source.libraryId || item.assetId !== source.assetId))) return;
        if (window.parent === window) available.value = item.available === true;
        else {
          const described = await describeEditor(item, controller.signal);
          if (current === epoch) available.value = matchesWorkflow(described, source);
        }
      } catch {
        // Unavailable pictures and superseded reads leave the editor closed.
      }
    }, { immediate: true });
  }

  async function launch({ frameTimeMs } = {}) {
    if (!available.value || opening.value) return;
    if (frameTimeMs !== undefined && (workflow || !Number.isSafeInteger(frameTimeMs) || frameTimeMs < 0)) return;
    const current = epoch;
    opening.value = true;
    try {
      const card = workflow?.value;
      const source = card?.editorSource;
      if (workflow) {
        const fresh = (await getWorkflowCard(card.id, { assetId: source.assetId, source, signal:controller.signal })).card;
        if (fresh?.id !== card.id || !sourceFields.every(key => source[key] === fresh.editorSource?.[key])) throw Error();
      }
      if (current !== epoch) return;
      const item = await readEditorPicture(pictureId.value, controller.signal);
      if (current !== epoch) return;
      if (!item?.libraryId || !item.assetId ||
          (source && (source.libraryId !== item.libraryId || source.assetId !== item.assetId))) throw Error();
      if (frameTimeMs !== undefined && item.format?.toUpperCase() !== "MP4") throw Error();
      if (window.parent === window) {
        if (item.available !== true) throw Error();
      } else {
        const described = await describeEditor(item, controller.signal);
        if (current !== epoch) return;
        if (!matchesWorkflow(described, source)) throw Error();
      }
      const target = { libraryId: item.libraryId, assetId: item.assetId };
      if (source) Object.assign(target, { workflowId: source.workflowId, graphRef: source.graphRef });
      if (frameTimeMs !== undefined) target.frameTimeMs = frameTimeMs;
      if (window.parent === window) {
        const url = new URL("/workspace/comfyui", workspace.value);
        url.search = new URLSearchParams(target);
        const attempt = new URLSearchParams(location.search).get("attemptRef");
        if (attempt) url.searchParams.set("attemptRef", attempt);
        location.assign(url.href);
      } else if (workspaceFrame(workspace.value)) {
        window.parent.postMessage({ type: "pixlstash.edit", ...target }, workspace.value);
      }
    } catch {
      if (current === epoch) error.value = "Could not open the editor for this media.";
    } finally {
      if (current === epoch) opening.value = false;
    }
  }
  return { available, opening, error, launch };
}
