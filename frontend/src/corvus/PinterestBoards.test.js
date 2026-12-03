import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import PinterestBoards from "./PinterestBoards.vue";

let wrapper;
afterEach(() => {
  wrapper?.unmount();
  history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
});

function response(value, status = 200) {
  return {ok: status === 200, status, json: async () => value, headers: new Headers()};
}

const boards = {items: [{id: "1", name: "Моя доска", ticket: "proof"}], bookmark: null};
const pins = {items: [{id: "2", title: "Первый пин", boardOwner: "test", url: "https://www.pinterest.com/pin/2/",
  thumbnail: "https://i.pinimg.com/150x150/thumb.jpg"}], bookmark: "signed-bookmark"};

function setup(handler) {
  vi.stubGlobal("fetch", vi.fn((input, options) => handler(new URL(input, location.origin), options)));
  wrapper = mount(PinterestBoards);
}

async function button(label) {
  const target = wrapper.findAll("button").find((candidate) => candidate.text() === label);
  expect(target, label).toBeTruthy();
  await target.trigger("click");
  await flushPromises();
}

it("asks for personal consent only after an explicit action", async () => {
  const returnTo = "https://shell.test/workspace/pixlstash?libraryId=01234567-89ab-cdef-0123-456789abcdef&attemptRef=mill-8";
  history.replaceState(null, "", "/set/42?" + new URLSearchParams({ returnTo }));
  setup((url, options) => {
    if (url.pathname.endsWith("/status")) return response({enabled: true, connected: false, view: "a"});
    expect(url.pathname).toBe("/api/v1/pinterest/consent");
    expect(options.method).toBe("POST");
    expect(options.headers["X-Corvus-CSRF"]).toBe("1");
    expect(url.searchParams.get("view")).toBe("a");
    expect(url.searchParams.get("returnTo")).toBe(returnTo);
    expect(url.searchParams.get("set_id")).toBe("42");
    return response({authorizationUrl: "https://www.pinterest.com/oauth/?state=once", view: "b"});
  });
  await flushPromises();
  expect(fetch).toHaveBeenCalledTimes(1);
  await button("Подключить Pinterest");
  expect(wrapper.get('a[href^="https://www.pinterest.com/oauth/"]').text()).toBe("Продолжить в Pinterest");
  expect(wrapper.get('a[href^="https://www.pinterest.com/oauth/"]').attributes("target")).toBe("_top");
});

it("keeps the consent link when clicking into a previously unfocused frame", async () => {
  let finishFocus;
  let statusReads = 0;
  const disconnected = {enabled: true, connected: false, view: "old"};
  setup((url) => {
    if (url.pathname.endsWith("/status")) {
      if (++statusReads === 1) return response(disconnected);
      return new Promise(resolve => { finishFocus = () => resolve(response(disconnected)); });
    }
    return response({authorizationUrl: "https://www.pinterest.com/oauth/?state=new", view: "new"});
  });
  await flushPromises();
  window.dispatchEvent(new Event("focus"));
  await button("Подключить Pinterest");
  finishFocus();
  await flushPromises();
  expect(wrapper.get('a[href^="https://www.pinterest.com/oauth/"]').attributes("target")).toBe("_top");
});

it("opens only board tickets, follows the bound bookmark and attributes the pin", async () => {
  setup((url) => {
    if (url.pathname.endsWith("/status")) return response({enabled: true, connected: true, view: "a"});
    if (url.pathname.endsWith("/boards")) return response(boards);
    expect(url.pathname).toBe("/api/v1/pinterest/boards/1/pins");
    expect(url.searchParams.get("ticket")).toBe("proof");
    expect(url.searchParams.get("view")).toBe("a");
    if (url.searchParams.has("bookmark")) {
      expect(url.searchParams.get("bookmark")).toBe("signed-bookmark");
      return response({items: [{id: "3", title: "Другой пин", url: "https://www.pinterest.com/pin/3/"}], bookmark: null});
    }
    return response(pins);
  });
  await flushPromises();
  await button("Моя доска");
  expect(wrapper.get('a[href$="/pin/2/"]').text()).toContain("@test");
  expect(wrapper.get("img").attributes("referrerpolicy")).toBe("no-referrer");
  await button("Показать ещё");
  expect(wrapper.text()).toContain("Другой пин");
  expect(wrapper.text()).toContain("Первый пин");
});

it("drops a late page when another user takes over the browser", async () => {
  let alice = true;
  let complete;
  setup((url) => {
    if (url.pathname.endsWith("/status")) return response({enabled: true, connected: alice, view: alice ? "a" : "b"});
    if (url.pathname.endsWith("/boards")) return response(boards);
    return new Promise(resolve => { complete = resolve; });
  });
  await flushPromises();
  await button("Моя доска");
  alice = false;
  window.dispatchEvent(new Event("focus"));
  await flushPromises();
  complete(response(pins));
  await flushPromises();
  expect(wrapper.text()).not.toContain("Первый пин");
  expect(wrapper.text()).not.toContain("Моя доска");
  expect(wrapper.text()).toContain("Подключить Pinterest");
});

it("drops visible cards on disconnect and links to connected app settings", async () => {
  let connected = true;
  setup((url, options) => {
    if (url.pathname.endsWith("/status")) return response({enabled: true, connected, view: connected ? "a" : "b"});
    if (url.pathname.endsWith("/boards")) return response(boards);
    expect(options.method).toBe("DELETE");
    expect(url.searchParams.get("view")).toBe("a");
    connected = false;
    return response({connected, remoteRevocationAccepted: false});
  });
  await flushPromises();
  await button("Отключить Pinterest");
  expect(wrapper.text()).not.toContain("Моя доска");
  expect(wrapper.get('a[href$="/settings/security"]').exists()).toBe(true);
  expect(wrapper.text()).toContain("отключён локально");
});
