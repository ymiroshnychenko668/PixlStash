// Set by the device-catalog server in its copy of the stock index document.
export const isDeviceCatalog = typeof document !== "undefined" &&
  Boolean(document.querySelector('meta[name="pixlstash-profile"][content="corvus"]'));

const entryQuery = new URLSearchParams(isDeviceCatalog ? location.search : "");
export const workspaceLibraryId = entryQuery.get("workspaceLibraryId");
const readOnlyLink = entryQuery.has("readonly");
const parentOrigin = isDeviceCatalog && document.querySelector('meta[name="pixlstash-parent-origin"]')?.content;
export function workspaceFrame(origin) {
  if (!isDeviceCatalog || !document.querySelector('meta[name="pixlstash-workspace-frame"][content="1"]') ||
      !origin || window.parent === window || parentOrigin !== origin) return false;
  try {
    const target = new URL(entryQuery.get("returnTo"));
    return target.origin === origin && target.pathname === "/workspace/pixlstash";
  } catch {
    return false;
  }
}
export const workspaceParentOrigin = workspaceFrame(parentOrigin) ? parentOrigin : null;
export const catalogWorkspaces = isDeviceCatalog && !readOnlyLink &&
  (entryQuery.get("embed") !== "1" && window.parent === window || workspaceFrame(parentOrigin));
const inventoryPage = isDeviceCatalog && ["/workflows", "/models"].includes(location.pathname);
const scopeFields = ["workspaceLibraryId", "attemptRef", "filters"];
export const catalogRouteFields = [...scopeFields, "libraryId", "returnTo", "embed", "parentOrigin", "readonly"];

export function addCatalogScope(params) {
  if (readOnlyLink) params.set("readonly", "1");
  if (inventoryPage && entryQuery.has("assetId")) params.set("assetId", entryQuery.get("assetId"));
  if (inventoryPage && catalogSetId) params.set("set_id", catalogSetId);
  for (const key of scopeFields) {
    if (entryQuery.has(key)) params.set(key, entryQuery.get(key));
  }
}

export function catalogQuery() {
  const params = new URLSearchParams();
  addCatalogScope(params);
  return params.size ? "?" + params : "";
}

export const catalogSetId = isDeviceCatalog
  ? (location.pathname.match(/^\/set\/([1-9]\d*)\/?$/)?.[1] ?? (inventoryPage ? entryQuery.get("set_id") : null))
  : null;

// Set navigation crosses a document boundary so the BFF checks ownership
// before the next grid mounts. The selection stays in the catalog's URL.
export function catalogSetUrl(id) {
  return catalogWorkspaceUrl(id ? "/set/" + id : "/");
}

export function catalogWorkspaceUrl(path, query = {}) {
  const next = new URL(path, location.origin);
  if (next.origin !== location.origin) throw new Error("Invalid catalog route");
  if (["/models", "/workflows"].includes(next.pathname) && catalogSetId) {
    next.searchParams.set("set_id", catalogSetId);
  }
  const current = new URLSearchParams(location.search);
  if (["/models", "/workflows"].includes(next.pathname) && current.has("assetId")) {
    next.searchParams.set("assetId", current.get("assetId"));
  }
  for (const key of ["workflow", "model", "overlay", "assetId"]) {
    if (typeof query[key] === "string") next.searchParams.set(key, query[key]);
  }
  for (const key of catalogRouteFields) {
    if (current.has(key)) next.searchParams.set(key, current.get(key));
  }
  return next.href;
}
