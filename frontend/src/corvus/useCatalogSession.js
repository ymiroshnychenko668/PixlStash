// The native app's owner-login and global event stream belong to the stock
// server. The device BFF has an OIDC session and a per-principal invalidation
// stream. Recreate the document on identity/ACL changes to drop all native
// Pinia state, decoded thumbnails and open Lightbox metadata together.
import { catalogImportOpen, catalogRefreshDeferred, currentCatalogDeletion } from "./catalogMedia";
import { onMounted, onUnmounted } from "vue";
import { catalogSetId, isDeviceCatalog, catalogQuery } from "./profile";
import { isAuthenticated, onSessionReset, sessionContext } from "../utils/apiClient";

export function useCatalogSession(checking) {
  if (!isDeviceCatalog) return;
  let socket;
  let timer;
  let actorKey;
  let suspended = false;
  let stopped = false;
  let checkGeneration = 0;

  function hide() {
    checking.value = true;
    // A page can enter the back/forward cache before Vue flushes its render.
    document.getElementById("app").hidden = true;
  }
  function reload() {
    hide();
    location.reload();
  }
  function suspend() {
    suspended = true;
    checkGeneration++;
    hide();
  }
  function resume() {
    if (document.hidden) return;
    if (suspended) reload();
    else void check();
  }
  function visibility() {
    if (document.hidden) suspend();
    else resume();
  }
  async function check() {
    if (document.hidden || stopped || suspended) return;
    const generation = ++checkGeneration;
    try {
      const session = await fetch("/api/v1/session" + catalogQuery(), { cache: "no-store" });
      if (!session.ok) throw Error();
      const actor = await session.json();
      if (catalogSetId) {
        const allowed = await fetch("/api/v1/picture_sets/" + catalogSetId + catalogQuery(), { cache: "no-store" });
        if (!allowed.ok) throw Error();
      }
      if (generation !== checkGeneration || stopped) return;
      const key = JSON.stringify([actor.iss, actor.sub, actor.sid, actor.editableLibraryIds, actor.allLibrariesEditable]);
      if (actorKey && actorKey !== key) return reload();
      actorKey = key;
      const scope = actor.editableLibraryIds?.length ? "CATALOG_WRITE" : "READ";
      sessionContext.value = { ...actor, scope, resource_type: catalogSetId ? "picture_set" : null, resource_id: catalogSetId };
      isAuthenticated.value = true;
      checking.value = false;
      document.getElementById("app").hidden = false;
      if (socket || !window.WebSocket) return;
      const url = new URL("/ws/updates" + catalogQuery(), location.href);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      const current = new WebSocket(url);
      socket = current;
      let received = false;
      current.onmessage = (event) => {
        const message = JSON.parse(event.data);
        if (current !== socket || message.type !== "catalog.invalidate") return;
        if (message.additionsOnly && catalogImportOpen.value) {
          catalogRefreshDeferred.value = true;
          return;
        }
        if (received) {
          const deleting = currentCatalogDeletion();
          if (deleting) {
            // Hide the revoked snapshot immediately. Let the confirmed
            // per-picture requests finish before reloading cancels them.
            suspend();
            void deleting.finally(reload);
          } else reload();
        }
        received = true;
      };
      current.onclose = () => {
        if (socket !== current) return;
        socket = null;
        if (received && !document.hidden) reload();
      };
    } catch {
      if (generation !== checkGeneration || stopped) return;
      const current = socket;
      socket = null;
      current?.close();
      if (actorKey) return reload();
      isAuthenticated.value = false;
      checking.value = false;
      document.getElementById("app").hidden = false;
    }
  }
  const unsubscribe = onSessionReset(reload);
  onMounted(() => {
    void check();
    timer = window.setInterval(check, 15000);
    window.addEventListener("pagehide", suspend);
    window.addEventListener("pageshow", resume);
    document.addEventListener("visibilitychange", visibility);
  });
  onUnmounted(() => {
    unsubscribe();
    stopped = true;
    window.clearInterval(timer);
    window.removeEventListener("pagehide", suspend);
    window.removeEventListener("pageshow", resume);
    document.removeEventListener("visibilitychange", visibility);
    const current = socket;
    socket = null;
    current?.close();
  });
}
