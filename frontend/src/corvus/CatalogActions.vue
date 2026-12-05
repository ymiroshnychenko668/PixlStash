<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import { useSelectionStore } from "../stores/useSelectionStore";
import { sessionContext } from "../utils/apiClient";
import { addCatalogScope, catalogSetId, workspaceFrame, workspaceLibraryId } from "./profile";
import PinterestBoards from "./PinterestBoards.vue";

const route = useRoute();
const selection = useSelectionStore();
const params = new URLSearchParams(location.search);
const parentOrigin = document.querySelector('meta[name="pixlstash-parent-origin"]')?.content;
const embedded = window.parent !== window;
const fullWorkspace = workspaceFrame(sessionContext.value?.workspaceOrigin);
const picker = embedded && !fullWorkspace && params.get("embed") === "1" && Boolean(parentOrigin);
const readonly = params.get("readonly") === "1";
const id = computed(() => route.query.overlay || (selection.selectedImageIds.length === 1 ? selection.selectedImageIds[0] : null));
const boardsOpen = ref(false);
const error = ref("");
const pinterest = ref(false);
const busy = ref(false);
const controller = new AbortController();

async function api(path) {
  const url = new URL("/api/v1/" + path, location.origin);
  addCatalogScope(url.searchParams);
  const response = await fetch(url, {
    credentials: "same-origin", cache: "no-store", signal: controller.signal,
  });
  if (!response.ok) throw Error(response.status === 404 ? "Collection or picture unavailable." : "Catalog request failed.");
  return response.status === 204 ? null : response.json();
}

async function run(action) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try { await action(); }
  catch (e) { if (!controller.signal.aborted) error.value = e.message; }
  finally { busy.value = false; }
}

function logout() {
  return run(async () => {
    const response = await fetch("/auth/logout", {
      method: "POST", credentials: "same-origin", headers: { "X-Corvus-CSRF": "1" }, signal: controller.signal,
    });
    if (!response.ok) throw Error("Sign out failed.");
    const { logoutUrl } = await response.json();
    location.assign(logoutUrl);
  });
}

function closePicker() {
  window.parent.postMessage({ type: "media.close" }, parentOrigin);
}

function selectPicture() {
  return run(async () => {
    const selected = String(id.value);
    const item = await api("pictures/" + encodeURIComponent(selected));
    const asset = await api("corvus/assets/" + encodeURIComponent(item.assetId) +
      (catalogSetId ? "?set_id=" + catalogSetId : ""));
    if (!controller.signal.aborted && String(id.value) === selected && String(asset.id) === selected &&
        /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i.test(asset.assetId)) {
      window.parent.postMessage({ type: "media.select", assetId: asset.assetId }, parentOrigin);
    }
  });
}

onMounted(() => run(async () => {
  const origin = sessionContext.value?.workspaceOrigin;
  if (embedded && origin && (!picker || parentOrigin === origin) && (workspaceLibraryId || params.has("returnTo"))) {
    const sets = await api("native/picture_sets");
    const collection = sets.find(set => set.setId === catalogSetId);
    if (catalogSetId && (!collection || (workspaceLibraryId && collection.libraryId !== workspaceLibraryId))) return;
    // Confirm membership access before publishing a selection, including an empty collection.
    if (catalogSetId) await api("pictures?limit=1&set_id=" + catalogSetId);
    if (!controller.signal.aborted) window.parent.postMessage({
      type: "pixlstash.collection", libraryId: collection?.personal ? collection.libraryId : workspaceLibraryId,
      setId: collection?.personal ? catalogSetId : null,
    }, origin);
  }
  if (!readonly) {
    pinterest.value = (await api("pinterest/status")).enabled;
    if (pinterest.value && params.has("pinterest")) boardsOpen.value = true;
  }
}));
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <div class="catalog-actions" v-if="picker || !embedded || pinterest || error" aria-label="Catalog actions">
    <v-btn v-if="picker" size="small" variant="text" :disabled="!id || busy" @click="selectPicture">Select photo</v-btn>
    <v-btn v-if="picker" size="small" variant="text" @click="closePicker">Close picker</v-btn>
    <v-btn v-if="pinterest" size="small" variant="text" @click="boardsOpen = true">Мои доски Pinterest</v-btn>
    <v-btn v-if="!embedded" size="small" variant="text" @click="logout">Sign out</v-btn>
    <span v-if="error" role="alert">{{ error }}</span>
    <v-dialog v-model="boardsOpen" max-width="540">
      <v-card>
        <v-card-title>Мои доски Pinterest</v-card-title>
        <v-card-text><PinterestBoards /></v-card-text>
        <v-card-actions><v-btn @click="boardsOpen = false">Close</v-btn></v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<style scoped>
.catalog-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  padding-inline: var(--space-3);
}
</style>
