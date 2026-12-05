import { computed } from "vue";
import { sessionContext } from "../utils/apiClient";
import { isDeviceCatalog } from "./profile";

export const catalogCanEdit = computed(() => isDeviceCatalog && sessionContext.value?.scope === "CATALOG_WRITE");

export function canEditCatalogLibrary(id) {
  return catalogCanEdit.value && sessionContext.value.editableLibraryIds.includes(id);
}

export function canEditCatalogSelection(ids, rows) {
  if (!catalogCanEdit.value || !ids?.length) return false;
  if (sessionContext.value.allLibrariesEditable) return true;
  const allowed = new Set(rows
    .filter(row => row && canEditCatalogLibrary(row.libraryId))
    .map(row => String(row.id)));
  return ids.every(id => allowed.has(String(id)));
}
