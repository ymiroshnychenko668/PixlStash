// Set by the device-catalog server in its copy of the stock index document.
export const isDeviceCatalog = typeof document !== "undefined" &&
  Boolean(document.querySelector('meta[name="pixlstash-profile"][content="corvus"]'));

const entryQuery = new URLSearchParams(isDeviceCatalog ? location.search : "");
export const workspaceLibraryId = entryQuery.get("workspaceLibraryId");
export const catalogPersonalEdits = isDeviceCatalog && entryQuery.get("readonly") !== "1";
const scopeFields = ["workspaceLibraryId", "attemptRef", "filters"];
export const catalogRouteFields = [...scopeFields, "libraryId", "returnTo", "embed", "parentOrigin", "readonly"];

export function addCatalogScope(params) {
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
  ? location.pathname.match(/^\/set\/([1-9]\d*)\/?$/)?.[1]
  : null;

// Set navigation crosses a document boundary so the BFF checks ownership
// before the next grid mounts. The selection stays in the catalog's URL.
export function catalogSetUrl(id) {
  const next = new URL(id ? "/set/" + id : "/", location.origin);
  const current = new URLSearchParams(location.search);
  for (const key of catalogRouteFields) {
    if (current.has(key)) next.searchParams.set(key, current.get(key));
  }
  return next.href;
}
