import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import Gallery from "./Gallery.vue";

const libraryId = "01234567-89ab-cdef-0123-456789abcdef";
const otherLibrary = "01234567-89ab-cdef-0123-456789abcde0";
const workspaceOrigin = "https://shell.test";
const scope = "?workspaceLibraryId=" + libraryId;
const device = { id: 1, libraryId, name: "Device", personal: 0 };
const personal = { id: 2, libraryId, name: "Personal", personal: 1 };
const alice = { iss: "issuer", sub: "alice", sid: "alice-session", workspaceOrigin };
const emptyPage = { items: [], total: 0, tagFacets: [], attributeFacets: [] };
let gallery;

afterEach(() => {
  gallery?.unmount();
  history.replaceState(null, "", "/");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function reply(body, status = 200) {
  return { ok: status === 200, status, json: async () => body };
}

function openGallery(path, {
  embedded = true,
  session = () => reply(alice),
  sets = () => reply([device, personal]),
  pictures = () => reply(emptyPage),
} = {}) {
  history.replaceState(null, "", path);
  const send = vi.fn();
  if (embedded) vi.stubGlobal("parent", { postMessage: send });
  else vi.spyOn(window, "postMessage").mockImplementation(send);
  vi.stubGlobal("WebSocket", undefined);
  vi.stubGlobal("fetch", vi.fn(input => {
    const url = new URL(input, location.origin);
    switch (url.pathname) {
      case "/api/v1/session": return session();
      case "/api/v1/picture_sets": return sets();
      case "/api/v1/pinterest/status": return reply({ enabled: false });
      case "/api/v1/pictures": return pictures(url);
      default: throw new Error("Unexpected request to " + url.pathname);
    }
  }));
  gallery = mount(Gallery);
  return send;
}

it.each([
  ["/set/2", "2"],
  ["/set/1", null],
  ["/", null],
])("reports the authorized selection at %s to the configured shell", async (path, setId) => {
  const send = openGallery(path + scope);
  await flushPromises();
  expect(send.mock.calls).toEqual([
    [{ type: "pixlstash.collection", libraryId, setId }, workspaceOrigin],
  ]);
  const reads = fetch.mock.calls.map(([input]) => new URL(input, location.origin));
  for (const api of ["/api/v1/picture_sets", "/api/v1/pictures"]) {
    expect(reads.find(url => url.pathname === api)?.searchParams.get("workspaceLibraryId")).toBe(libraryId);
  }
});

it.each([
  ["the legacy shell", "/set/2", true],
  ["a standalone gallery", "/set/2" + scope, false],
])("keeps %s independent of the selection protocol", async (_mode, path, embedded) => {
  const send = openGallery(path, { embedded });
  await flushPromises();
  expect(gallery.get("h1").text()).toBe(personal.name);
  expect(send).not.toHaveBeenCalled();
});

it("does not report a personal set outside the expected library", async () => {
  const send = openGallery("/set/2" + scope, {
    sets: () => reply([device, { ...personal, libraryId: otherLibrary }]),
  });
  await flushPromises();
  expect(send).not.toHaveBeenCalled();
});

it("keeps the exact decimal set ID above JavaScript's safe integer range", async () => {
  const exact = "9007199254740993";
  const send = openGallery("/set/" + exact + scope, {
    sets: () => reply([device, { ...personal, id: Number(exact), setId: exact }]),
  });
  await flushPromises();
  expect(gallery.get("select").element.value).toBe(exact);
  expect(send.mock.calls).toEqual([
    [{ type: "pixlstash.collection", libraryId, setId: exact }, workspaceOrigin],
  ]);
});

it("requires a workspace origin from the authenticated session", async () => {
  const returnTo = new URL("/workspace/pixlstash", workspaceOrigin).href;
  const send = openGallery("/set/2" + scope + "&" + new URLSearchParams({ returnTo }), {
    session: () => reply({ ...alice, workspaceOrigin: null }),
  });
  await flushPromises();
  expect(gallery.get("h1").text()).toBe(personal.name);
  expect(send).not.toHaveBeenCalled();
});

it("does not report a collection whose members are denied", async () => {
  const send = openGallery("/set/2" + scope, { pictures: () => reply(null, 404) });
  await flushPromises();
  expect(gallery.get('[role="alert"]').exists()).toBe(true);
  expect(send).not.toHaveBeenCalled();
});

it("drops a pending personal selection when the session changes", async () => {
  let switched = false;
  let finish;
  const send = openGallery("/set/2" + scope, {
    session: () => reply(switched ? { ...alice, sub: "bob", sid: "bob-session" } : alice),
    sets: () => reply(switched ? [device] : [device, personal]),
    pictures: () => switched ? reply(null, 404) : new Promise(resolve => { finish = resolve; }),
  });
  await flushPromises();
  expect(finish).toBeTypeOf("function");
  switched = true;
  window.dispatchEvent(new Event("pageshow"));
  await flushPromises();
  finish(reply(emptyPage));
  await flushPromises();
  expect(gallery.text()).not.toContain(personal.name);
  expect(send).not.toHaveBeenCalled();
});
