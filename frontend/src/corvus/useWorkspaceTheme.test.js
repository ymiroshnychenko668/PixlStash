import { mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { afterEach, expect, it, vi } from "vitest";

const shell = "https://shell.example";
let app;

async function open({ embedded = true, marked = true, returnTo = shell + "/workspace/pixlstash" } = {}) {
  vi.resetModules();
  const parent = { postMessage: vi.fn() };
  if (embedded) vi.stubGlobal("parent", parent);
  const query = new URLSearchParams({ parentOrigin: shell, embed: "1", returnTo });
  history.replaceState(null, "", "/models?" + query);
  const meta = { "pixlstash-profile": "corvus", "pixlstash-parent-origin": shell };
  if (marked) meta["pixlstash-workspace-frame"] = "1";
  for (const [name, content] of Object.entries(meta)) {
    document.head.appendChild(Object.assign(document.createElement("meta"), { name, content }));
  }
  localStorage.setItem("pixlstash.themeMode", "light");
  const { useWorkspaceTheme } = await import("./useWorkspaceTheme");
  const { useUserPrefsStore } = await import("../stores/useUserPrefsStore");
  const pinia = createPinia();
  app = mount({ setup: useWorkspaceTheme, template: "<div />" }, { global: { plugins: [pinia] } });
  return { parent, prefs: useUserPrefsStore(pinia) };
}

function message(source, origin, mode, type = "workspace.theme") {
  const event = new MessageEvent("message", { origin, data: { type, mode } });
  Object.defineProperty(event, "source", { value: source });
  window.dispatchEvent(event);
}

afterEach(() => {
  app?.unmount();
  app = null;
  document.querySelectorAll('meta[name^="pixlstash-"]').forEach(m => m.remove());
  history.replaceState(null, "", "/");
  localStorage.removeItem("pixlstash.themeMode");
  vi.unstubAllGlobals();
});

it("requests the parent palette and changes only the displayed theme", async () => {
  const { parent, prefs } = await open();
  expect(parent.postMessage).toHaveBeenCalledExactlyOnceWith({ type: "pixlstash.theme.request" }, shell);
  for (const mode of ["dark", "light", "dark"]) {
    message(parent, shell, mode);
    expect(prefs.displayThemeMode).toBe(mode);
    expect(prefs.themeMode).toBe("light");
    expect(localStorage.getItem("pixlstash.themeMode")).toBe("light");
  }
  app.unmount();
  app = null;
  message(parent, shell, "dark");
  expect(prefs.displayThemeMode).toBe("light");
});

it("requires the registered origin, parent window, message type and mode", async () => {
  const { parent, prefs } = await open();
  message(window, shell, "dark");
  message(parent, "https://other.example", "dark");
  message(parent, shell, "dark", "other.theme");
  message(parent, shell, "system");
  expect(prefs.workspaceThemeMode).toBeNull();
});

it.each([{ marked: false }, { embedded: false }, { returnTo: "https://other.example/workspace/pixlstash" }])(
  "retains the catalog preference outside its full workspace frame %#", async options => {
    const { parent, prefs } = await open(options);
    message(parent, shell, "dark");
    expect(parent.postMessage).not.toHaveBeenCalled();
    expect(prefs.displayThemeMode).toBe("light");
  },
);
