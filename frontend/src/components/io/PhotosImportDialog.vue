<script setup>
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import {
  extractSupportedImportFilesFromDataTransfer,
  isImportOrModelFile,
  isModelFile,
  isSupportedImportFile,
  IMPORT_FILE_ACCEPT,
  UNSUPPORTED_FILES_NOTICE,
} from "../../utils/media.js";
import { isOwnShareCopyDrop } from "../../utils/shareDrag.js";
import { listProjects } from "../../api/projects.js";
import ProjectEditor from "../editors/ProjectEditor.vue";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import { useNoticeStore } from "../../stores/useNoticeStore";

import { isDeviceCatalog, catalogSetId, workspaceLibraryId } from "../../corvus/profile";
import { canEditCatalogLibrary } from "../../corvus/catalogPermissions";
import { catalogImageType, catalogImportAccept, catalogImportOpen, catalogRefreshDeferred, importCatalogFile } from "../../corvus/catalogMedia";
import { listPictureSets, bulkAddPicturesToSet } from "../../api/pictureSets";
import { API_BASE_URL, newOperationBatchId, sessionContext } from "../../utils/apiClient";
const props = defineProps({
  open: { type: Boolean, default: false },
  initialFiles: { type: Array, default: () => [] },
  defaultProjectId: { type: [Number, null], default: null },
  backendUrl: { type: String, default: () => API_BASE_URL },
});

const emit = defineEmits(["update:open", "local-import", "project-created"]);
const noticeStore = useNoticeStore();

const dialogOpen = computed({
  get: () => props.open,
  set: (value) => emit("update:open", value),
});

const activeTab = ref("local");
const localInputRef = ref(null);
const localFiles = ref([]);
const dragActive = ref(false);

const projects = ref([]);
const selectedProjectId = ref(null);
const projectEditorOpen = ref(false);

const projectSelectItems = computed(() => [
  { title: "No project", value: null },
  ...[...projects.value]
    .sort((a, b) =>
      a.name.localeCompare(b.name, undefined, { sensitivity: "base" }),
    )
    .map((p) => ({ title: p.name, value: p.id })),
  { title: "+ New project\u2026", value: "__new__" },
]);

function handleProjectChange(newVal) {
  if (newVal === "__new__") {
    projectEditorOpen.value = true;
  } else {
    selectedProjectId.value = newVal;
  }
}

function onProjectSaved(newId) {
  projectEditorOpen.value = false;
  fetchProjects().then(() => {
    if (newId != null) selectedProjectId.value = newId;
  });
  if (newId != null) emit("project-created", newId);
}

watch(
  () => props.defaultProjectId,
  (val) => {
    selectedProjectId.value = val ?? null;
  },
  { immediate: true },
);

async function fetchProjects() {
  try {
    const rows = await listProjects();
    projects.value = Array.isArray(rows) ? rows : [];
  } catch (e) {
    // The picker degrades to "No project" + "New project…", which is the right
    // visible outcome: a session with no project scope is offered no projects
    // rather than an error. But the failure itself is never swallowed silently:
    // a 403 here and a backend outage look identical on screen, and the log
    // line is the only thing that tells them apart.
    console.warn("Couldn't list projects for the import dialog", e);
    projects.value = [];
  }
}

const catalogLibrary = ref(null);
const catalogLibraries = ref([]);
const catalogSet = ref(null);
const catalogFiles = ref([]);
const catalogBusy = ref(false);
const catalogError = ref("");
let controller;

async function loadCatalogLibraries() {
  catalogError.value = "";
  try {
    const sets = await listPictureSets();
    catalogSet.value = sets.find(row => row.id === catalogSetId);
    const scoped = workspaceLibraryId || catalogSet.value?.libraryId;
    catalogLibraries.value = (sessionContext.value?.editableLibraryIds || [])
      .filter(id => !scoped || scoped === id)
      .map(id => ({ value: id, title: sets.find(row => !row.personal && row.libraryId === id)?.name || id }));
    catalogLibrary.value = catalogLibraries.value.length === 1 ? catalogLibraries.value[0].value : null;
  } catch {
    catalogError.value = "Could not load the libraries available for import.";
  }
}

function selectCatalogFiles(files) {
  if (catalogBusy.value) return;
  const supported = files.filter(catalogImageType);
  catalogError.value = files.length !== supported.length ? "Select JPEG or PNG pictures." : "";
  catalogFiles.value.push(...supported.map(file => ({
    file, key: newOperationBatchId(), state: "Ready", assetId: null, receipt: null, done: false,
  })));
  if (localInputRef.value) localInputRef.value.value = "";
}

async function publishCatalogFiles() {
  const library = catalogLibrary.value;
  if (catalogBusy.value || !canEditCatalogLibrary(library) || !catalogFiles.value.length) return;
  catalogBusy.value = true;
  catalogError.value = "";
  controller = new AbortController();
  try {
    for (const row of catalogFiles.value) {
      if (row.done) continue;
      if (controller.signal.aborted) break;
      try {
        row.state = "Uploading";
        row.receipt ??= await importCatalogFile(row, library, controller.signal);
        if (catalogSet.value?.personal && row.receipt.pictureId) {
          await bulkAddPicturesToSet(catalogSet.value.id, [row.receipt.pictureId]);
        }
        row.state = row.receipt.visible === false ? "Published outside the current filter" : "Imported";
        row.done = true;
      } catch (error) {
        if (controller.signal.aborted) break;
        row.state = error.response?.data?.detail || error.message || "Import failed";
        catalogError.value = "Some files could not be imported.";
      }
    }
  } finally {
    catalogBusy.value = false;
  }
}

function closeDialog() {
  controller?.abort();
  if (isDeviceCatalog && (catalogRefreshDeferred.value || catalogFiles.value.some(row => row.assetId))) location.reload();
  else dialogOpen.value = false;
}

onUnmounted(() => {
  if (!isDeviceCatalog) return;
  controller?.abort();
  catalogImportOpen.value = false;
});

const dropMessage = computed(() => {
  const count = isDeviceCatalog ? catalogFiles.value.length : localFiles.value.length;
  if (!count) {
    return "Drop files here or select files with the Choose Files button.";
  }
  return `${count} file${count === 1 ? "" : "s"} ready to import.`;
});

function getSupportedFiles(fileList) {
  return Array.from(fileList || []).filter(isSupportedImportFile);
}

function openLocalPicker() {
  if (localInputRef.value) {
    localInputRef.value.click();
  }
}

function handleLocalChange(event) {
  if (isDeviceCatalog) return selectCatalogFiles(Array.from(event?.target?.files || []));
  const files = getSupportedFiles(event?.target?.files);
  localFiles.value = files;
  if (files.length) {
    triggerLocalImport(files);
  }
}

function clearLocalSelection() {
  localFiles.value = [];
  if (localInputRef.value) {
    localInputRef.value.value = "";
  }
}

async function triggerLocalImport(files) {
  if (!files.length) return;
  emit("update:open", false);
  await nextTick();
  emit("local-import", { files, projectId: selectedProjectId.value });
  clearLocalSelection();
}

function handleLocalDragEnter(event) {
  event?.preventDefault?.();
  event?.stopPropagation?.();
  dragActive.value = true;
}

function handleLocalDragOver(event) {
  event?.preventDefault?.();
  event?.stopPropagation?.();
  if (event?.dataTransfer) {
    event.dataTransfer.dropEffect = "copy";
  }
  dragActive.value = true;
}

function handleLocalDragLeave(event) {
  event?.preventDefault?.();
  event?.stopPropagation?.();
  if (!event?.currentTarget?.contains(event.relatedTarget)) {
    dragActive.value = false;
  }
}

async function handleLocalDrop(event) {
  event?.preventDefault?.();
  event?.stopPropagation?.();
  dragActive.value = false;
  // Our own drag-out dropped back: the window-level handler says so.
  if (isOwnShareCopyDrop(event?.dataTransfer)) return;
  const files = await extractSupportedImportFilesFromDataTransfer(
    event?.dataTransfer,
    { accept: isImportOrModelFile },
  );
  if (isDeviceCatalog) return selectCatalogFiles(files);
  if (!files.length) {
    // Said here: the window's importer leaves this drop to the dropzone.
    noticeStore.warning(UNSUPPORTED_FILES_NOTICE, {
      key: "import-unsupported-files",
    });
    return;
  }
  // The window's handler puts the model files on the shelf.
  const pictures = files.filter((file) => !isModelFile(file));
  if (pictures.length) triggerLocalImport(pictures);
}

watch(dialogOpen, (isOpen) => {
  if (isDeviceCatalog) {
    catalogImportOpen.value = isOpen;
    if (isOpen) {
      catalogFiles.value = [];
      selectCatalogFiles(props.initialFiles);
      void loadCatalogLibraries();
    }
  } else if (isOpen) fetchProjects();
});
</script>

<template>
  <AppDialog
    :open="dialogOpen"
    title="Import photos"
    fullscreen
    @close="closeDialog"
  >
    <div class="import-project-row">
      <span class="import-title-text">Import to</span>
      <v-select
        v-if="isDeviceCatalog" v-model="catalogLibrary" :items="catalogLibraries"
        label="Library" item-title="title" item-value="value" variant="outlined"
        density="compact" hide-details class="import-project-select"
        :disabled="catalogBusy || catalogFiles.some(row => row.state !== 'Ready')"
      />
      <v-select
        v-else :model-value="selectedProjectId"
        :items="projectSelectItems"
        item-title="title"
        item-value="value"
        variant="outlined"
        density="compact"
        hide-details
        single-line
        class="import-project-select"
        color="primary"
        @update:model-value="handleProjectChange"
      />
    </div>
    <ProjectEditor
      v-if="!isDeviceCatalog" :open="projectEditorOpen"
      :project="null"
      @close="projectEditorOpen = false"
      @saved="onProjectSaved"
    />
    <v-tabs v-if="!isDeviceCatalog" v-model="activeTab" class="photo-import-tabs">
      <v-tab value="local">Local import</v-tab>
      <v-tab value="google">Google Photos</v-tab>
      <v-tab value="icloud">iCloud Photos</v-tab>
      <v-tab value="flickr">Flickr</v-tab>
    </v-tabs>
    <v-window v-model="activeTab" class="photo-import-window">
      <v-window-item value="local">
        <div class="google-photos-instructions">
          <div class="google-photos-section-title">Local files</div>
          <p class="google-photos-note">
            {{ isDeviceCatalog ? "Select JPEG or PNG pictures." : "Select images, videos, or ZIP archives to import." }}
          </p>
          <div
            class="local-import-dropzone"
            data-owns-file-drop
            :class="{ 'is-dragging': dragActive }"
            @dragenter.stop.prevent="handleLocalDragEnter"
            @dragover.stop.prevent="handleLocalDragOver"
            @dragleave.stop.prevent="handleLocalDragLeave"
            @drop.stop.prevent="handleLocalDrop"
          >
            <div class="local-import-dropzone-text">
              {{ dropMessage }}
            </div>
          </div>
          <div class="local-import-controls">
            <input
              ref="localInputRef"
              class="local-import-input"
              type="file"
              multiple
              :accept="isDeviceCatalog ? catalogImportAccept : IMPORT_FILE_ACCEPT"
              @change="handleLocalChange"
            />
            <AppButton :disabled="catalogBusy" @click="openLocalPicker">
              Choose files
            </AppButton>
            <AppButton v-if="isDeviceCatalog && !catalogFiles.every(row => row.done)" variant="primary"
              :disabled="!catalogLibrary || !catalogFiles.length || catalogBusy" @click="publishCatalogFiles">
              {{ catalogFiles.some(row => row.state !== "Ready") ? "Retry" : "Import" }}
            </AppButton>
            <AppButton v-if="isDeviceCatalog && catalogFiles.length && catalogFiles.every(row => row.done)"
              variant="primary" @click="closeDialog">Done</AppButton>
          </div>
        </div>
        <ul v-if="isDeviceCatalog && catalogFiles.length" aria-live="polite">
          <li v-for="row in catalogFiles" :key="row.key">{{ row.file.name }} · {{ row.state }} <small v-if="row.assetId">{{ row.assetId }}</small></li>
        </ul>
        <p v-if="catalogError" role="alert">{{ catalogError }}</p>
      </v-window-item>
      <v-window-item v-if="!isDeviceCatalog" value="google">
        <div class="google-photos-instructions">
          <div class="google-photos-section-title">
            Google Takeout export
          </div>
          <ol>
            <li>
              Go to
              <a
                href="https://takeout.google.com/"
                target="_blank"
                rel="noopener noreferrer"
              >
                Google Takeout
              </a>
              and select Google Photos.
            </li>
            <li>Download the zip archive.</li>
            <li>Drag the zip file into PixlStash to import.</li>
          </ol>
          <div class="google-photos-note">
            Importable right now: Takeout zip files or extracted folders.
          </div>
        </div>
      </v-window-item>
      <v-window-item v-if="!isDeviceCatalog" value="icloud">
        <div class="google-photos-instructions">
          <div class="google-photos-section-title">
            iCloud Photos export
          </div>
          <ol>
            <li>
              Web: open
              <a
                href="https://www.icloud.com/photos/"
                target="_blank"
                rel="noopener noreferrer"
              >
                iCloud Photos
              </a>
              , select your library, and download.
            </li>
            <li>
              Mac: Photos → Settings → iCloud → enable "Download
              Originals" and export unmodified originals.
            </li>
            <li>
              Windows: install iCloud for Windows, enable Photos, and use
              the synced download folder.
            </li>
            <li>Download the zip files from iCloud.</li>
            <li>Drag the zip file into PixlStash to import.</li>
          </ol>
          <div class="google-photos-note">
            Importable right now: iCloud zip files or extracted folders.
          </div>
        </div>
      </v-window-item>
      <v-window-item v-if="!isDeviceCatalog" value="flickr">
        <div class="google-photos-instructions">
          <div class="google-photos-section-title">Flickr export</div>
          <ol>
            <li>
              Open
              <a
                href="https://www.flickr.com/account/data"
                target="_blank"
                rel="noopener noreferrer"
              >
                Flickr Data Download
              </a>
              and request your archive.
            </li>
            <li>When it arrives, download the zip archive.</li>
            <li>Drag the zip file into PixlStash to import.</li>
          </ol>
          <div class="google-photos-note">
            Importable right now: Flickr zip files or extracted folders.
          </div>
        </div>
      </v-window-item>
    </v-window>
  </AppDialog>
</template>

<style scoped>
.import-project-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
  font-weight: var(--weight-semibold);
}

.import-title-text {
  white-space: nowrap;
}

.import-project-select {
  min-width: 150px;
  max-width: 260px;
  font-weight: var(--weight-semibold);
}

.import-project-select :deep(.v-field__outline__start),
.import-project-select :deep(.v-field__outline__notch),
.import-project-select :deep(.v-field__outline__end) {
  border-color: rgba(var(--v-theme-primary), 0.5);
}

/* The project reads as chosen: olive in the wash and the edge, ink in the words
   and the chevron, never olive on olive. Focus is the global ring. */
.import-project-select :deep(.v-field__input) {
  color: var(--active-text);
  font-weight: var(--weight-semibold);
  font-size: var(--text-md);
  min-height: unset;
  padding-top: var(--space-2);
  padding-bottom: var(--space-2);
}

.import-project-select :deep(.v-field) {
  background: var(--active-wash);
  border-radius: var(--radius-md);
}

.import-project-select :deep(.v-field:hover .v-field__outline__start),
.import-project-select :deep(.v-field:hover .v-field__outline__notch),
.import-project-select :deep(.v-field:hover .v-field__outline__end) {
  border-color: rgb(var(--v-theme-primary));
}

.import-project-select :deep(.v-select__selection-text) {
  color: var(--active-text);
  font-weight: var(--weight-semibold);
}

.import-project-select :deep(.v-field__append-inner .v-icon) {
  color: var(--active-text);
  opacity: 0.8;
}

.photo-import-tabs {
  border-bottom: 1px solid rgba(var(--v-theme-border), 0.5);
  flex-shrink: 0;
}

.google-photos-section-title {
  font-weight: 600;
}

.google-photos-instructions {
  background: rgba(var(--v-theme-on-surface), 0.04);
  border-radius: var(--radius-lg);
  border: 1px solid rgba(var(--v-theme-border), 0.4);
  padding: var(--space-4) var(--space-4);
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.google-photos-instructions ol {
  margin: 0;
  padding-left: var(--space-5);
  display: grid;
  gap: var(--space-2);
}

.google-photos-note {
  margin: 0;
  font-size: var(--text-base);
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.local-import-controls {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  flex-wrap: wrap;
}

.local-import-input {
  display: none;
}

.local-import-dropzone {
  border: 2px dashed rgba(var(--v-theme-border), 0.6);
  border-radius: var(--radius-lg);
  padding: var(--space-7);
  min-height: 140px;
  text-align: center;
  background: rgba(var(--v-theme-on-surface), 0.03);
  transition:
    border-color 0.2s ease,
    background 0.2s ease;
}

.local-import-dropzone.is-dragging {
  border-color: var(--active-bar);
  background: var(--active-wash);
}

.local-import-dropzone-text {
  font-weight: 500;
  color: rgba(var(--v-theme-on-surface), 0.8);
}
</style>
