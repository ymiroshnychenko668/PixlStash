import { ref } from "vue";
import { apiClient } from "../utils/apiClient";
import { useConfirm } from "../composables/useConfirm";
import { useNoticeStore } from "../stores/useNoticeStore";
import { canEditCatalogSelection } from "./catalogPermissions";

let deleting = null;
export const currentCatalogDeletion = () => deleting;
export const catalogImportOpen = ref(false);
export const catalogRefreshDeferred = ref(false);
export const catalogImportAccept = "image/jpeg,image/png,.jpg,.jpeg,.png";

export function catalogImageType(file) {
  if (["image/jpeg", "image/png"].includes(file.type)) return file.type;
  if (!file.type && /\.jpe?g$/i.test(file.name)) return "image/jpeg";
  if (!file.type && /\.png$/i.test(file.name)) return "image/png";
  return null;
}

export async function importCatalogFile(row, library, signal) {
  const params = { workspaceLibraryId: library };
  if (!row.assetId) {
    const { data } = await apiClient.post("/pictures/import", row.file, {
      params: { ...params, title: row.file.name },
      headers: { "Content-Type": catalogImageType(row.file), "Idempotency-Key": row.key },
      signal,
    });
    row.assetId = data.assetId;
    if (!row.assetId) throw Error("MediaWorker returned no import receipt.");
  }
  row.state = "Publishing";
  const deadline = Date.now() + 60000;
  // A repeated upload can already be published. Its receipt supplies the
  // picture ID only after applying the current workspace filters.
  while (!signal.aborted) {
    const { data } = await apiClient.get("/pictures/import/" + encodeURIComponent(row.assetId),
      { params, signal, timeout: 10000 });
    if (data.state === "published" && (data.pictureId || data.visible === false)) return data;
    if (!["queued", "publishing", "published"].includes(data.state)) {
      throw Error(data.reason || "MediaWorker could not publish this file.");
    }
    if (Date.now() >= deadline) throw Error("Publication is pending. Retry to check the receipt.");
    await new Promise(resolve => setTimeout(resolve, 700));
  }
  signal.throwIfAborted();
}

export async function deleteCatalogSelection(ids, rows) {
  const selected = [...new Set(ids.map(String))];
  if (!canEditCatalogSelection(selected, rows)) return [];
  const count = selected.length;
  const picture = count === 1 ? rows.find(row => row && String(row.id) === selected[0]) : null;
  const name = picture?.title || picture?.original_file_name;
  const subject = name ? "“" + name + "”" : count + " selected materials";
  const confirmed = await useConfirm().confirm({
    title: "Delete from catalog", message: "Permanently delete " + subject + " from the media library?",
    confirmLabel: "Delete", danger: true,
  });
  if (!confirmed) return [];
  if (deleting) return [];
  deleting = removeSelected(selected);
  try {
    return await deleting;
  } finally {
    deleting = null;
  }
}

async function removeSelected(selected) {
  const deleted = [];
  for (let offset = 0; offset < selected.length; offset += 4) {
    const batch = selected.slice(offset, offset + 4);
    const outcomes = await Promise.allSettled(batch.map(id =>
      apiClient.delete("/pictures/" + encodeURIComponent(id), { timeout: 15000 })));
    deleted.push(...batch.filter((id, i) =>
      outcomes[i].status === "fulfilled" && outcomes[i].value.data?.state === "deleted"));
  }
  if (deleted.length !== selected.length) {
    useNoticeStore().error("Deleted " + deleted.length + " of " + selected.length + " materials. Refresh the catalog before retrying.");
  }
  return deleted;
}
