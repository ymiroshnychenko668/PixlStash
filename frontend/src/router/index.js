import { createRouter, createWebHistory } from "vue-router";
import { isDeviceCatalog, catalogWorkspaces, catalogWorkspaceUrl, catalogRouteFields } from "../corvus/profile";
import App from "../App.vue";

// All authenticated app views are served by the same App component.
// Using a static import (not a dynamic one) ensures vue-router reuses the
// same component instance across route changes, preventing App.vue from
// re-mounting (and re-connecting the WebSocket, re-fetching images, etc.)
// when the user navigates between views.
//
// Route schema:
//   /                                       → All Pictures
//   /character/:id                          → Character view (id = "UNASSIGNED" | numeric)
//   /character/:id?ids=1,2,3&mode=union     → Multi-character
//   /set/:id                                → Set view (primary set id = numeric)
//   /set/:id?ids=1,2,3&mode=intersection&base=1  → Multi-set
//   /project/:id                            → Project view (all pictures)
//   /project/:projectId/character/:id       → Character inside a project
//   /project/:projectId/set/:id             → Picture set inside a project
//   /scrapheap                              → Scrapheap
//   /duplicates                             → Duplicate triage queue
//   /duplicates?scope=set&scope_id=12       → …scoped to one collection object
//   /insights                               → About your library (read-only findings)
//   /moves                                  → Moves made outside PixlStash (reconciliation queue)
//   /inbox                                  → Added lately, no person and no set
//   /models                                 → Model shelf (adapters/checkpoints)
//   /models?model=<id>                      → …opened on that model (a Recipe chip's link)
//   /models/runs                            → ai-toolkit training runs, the shelf's second view
//   /workflows                              → the Workflows grid (one card per workflow)
//   /workflows?topology=<hash>              → …opened on the first workflow holding that
//                                            topology (the Recipe section's Open, for a
//                                            picture the hub has not keyed yet)
//   /workflows?workflow=<id>                → …selected by workflow ID, rail open on its
//                                            Workflow tab (the Recipe section's and the Run
//                                            popup's Open; the MCP recipe's workflow_link)
//   /workflows?workflow=<id>&tab=recipes    → …with the rail open on its Recipes tab
//                                            (the Recipe tab's "Matches your saved recipe X"
//                                            banner, #1480; honoured by WorkflowTab)
//   /workflows?workflow=<id>&edit=loras     → …with Edit LoRAs… open on it (#1478)
//   /workflows?workflow=<id>&edit=loras&drop_lora=<filename>
//                                          → …and that LoRA's loader already deleted
//                                            (Save as recipe's "The workflow" answer).
//                                            `edit` and `drop_lora` are one-shot: the
//                                            rail takes them off the URL once honoured.
//                                            Built by `utils/loraChain.editLorasRoute`,
//                                            honoured by WorkflowTab.
//   /ref-folder/:id                         → Reference folder view (id = numeric)
//
//   Any of the above routes may also carry:
//   ?path=<absolute folder>      → Narrow the grid to one folder by path. The
//                                  facet the sidebar's ref-folder route carries
//                                  as an id, for the folders that
//                                  have no id of their own (a subfolder, or a
//                                  folder an insight points at).
//   ?overlay=<pictureId>         → Open Lightbox for that picture
//   ?from=<path>                 → Where closing that lightbox goes, for the
//                                  destinations that replace the grid the
//                                  lightbox lives in. Its producer is the
//                                  Workflows grid's COVER TILES (#1455): a
//                                  cover opens the picture it draws on the
//                                  library route, and the close comes back to
//                                  /workflows. The shelf's picture tiles were
//                                  the first producer and went with the shelf
//                                  in F1b; anything else opening the lightbox
//                                  sends no `from`, and its close takes the
//                                  absent branch - stay put, drop ?overlay=.
//                                  **F7's "Show all N pictures" deliberately
//                                  does not set it.** A cover tile opens one
//                                  PICTURE from a screen with no grid, so the
//                                  close has nowhere to land; F7's chip
//                                  navigates to the grid itself and the grid
//                                  IS the destination. Setting `from` there
//                                  would send the first close back to
//                                  /workflows and out of the 184 pictures the
//                                  reader just asked to browse.
//                                  (see utils/lightboxRoute.js)
//   ?review=board                → Open the tag-review overlay on the health board
//   ?review=<reviewId>           → …on that review (open session or archived receipt)
//   ?review_project=<id>         → Board scope: project
//   ?review_set=<id>             → Board scope: set
//   ?review_character=<id|UNASSIGNED> → Board scope: character
//   (see composables/useReviewRoute.js)

const routes = [
  { path: "/", name: "all-pictures", component: App },
  { path: "/character/:id", name: "character", component: App },
  { path: "/set/:id", name: "set", component: App },
  { path: "/project/:id", name: "project", component: App },
  {
    path: "/project/:projectId/character/:id",
    name: "project-character",
    component: App,
  },
  { path: "/project/:projectId/set/:id", name: "project-set", component: App },
  { path: "/scrapheap", name: "scrapheap", component: App },
  { path: "/duplicates", name: "duplicates", component: App },
  { path: "/insights", name: "insights", component: App },
  { path: "/moves", name: "moves", component: App },
  { path: "/inbox", name: "inbox", component: App },
  { path: "/models", name: "models", component: App },
  { path: "/models/runs", name: "models-runs", component: App },
  { path: "/workflows", name: "workflows", component: App },
  // The runs were briefly a destination of their own. They are a view of the
  // shelf, so the old path redirects rather than 404s - it was published.
  { path: "/training-runs", redirect: "/models/runs" },
  { path: "/ref-folder/:id", name: "ref-folder", component: App },
  // Import folders lost their sidebar view to the Inbox. The path was
  // published, so it lands there rather than on the catch-all's home.
  { path: "/import-folder/:id", redirect: "/inbox" },
  // Catch-all: redirect unknown paths to home
  { path: "/:pathMatch(.*)*", redirect: "/" },
];

if (isDeviceCatalog) {
  const url = new URL(location.href);
  const resolvedPicture = document.querySelector('meta[name="pixlstash-picture-id"]')?.content;
  if (!["/workflows", "/models"].includes(url.pathname) && url.searchParams.has("assetId") && /^[1-9]\d*$/.test(resolvedPicture ?? "")) {
    url.searchParams.set("overlay", resolvedPicture);
    history.replaceState(history.state, "", url);
  }
}

const router = createRouter({
  history: createWebHistory(),
  routes,
});

if (isDeviceCatalog) {
  router.beforeEach((to, from) => {
    const inventory = catalogWorkspaces && ["workflows", "models"].includes(to.name);
    if (!inventory && to.name !== "set" && to.name !== "all-pictures") return false;
    if (!from.name) return;
    if (to.path !== from.path) {
      window.location.assign(catalogWorkspaceUrl(to.path, to.query));
      return false;
    }
    // Opening and closing the native Lightbox edits its own route query.
    const query = { ...to.query };
    for (const key of catalogRouteFields) {
      if (from.query[key] !== undefined) query[key] = from.query[key];
    }
    if (inventory && from.query.set_id !== undefined) query.set_id = from.query.set_id;
    if (from.query.assetId && query.overlay === from.query.overlay) {
      query.assetId = from.query.assetId;
    } else {
      delete query.assetId;
    }
    if (Object.keys({ ...to.query, ...query }).some(key => query[key] !== to.query[key])) {
      return { path: to.path, query, hash: to.hash, replace: true };
    }
  });
}

export default router;
