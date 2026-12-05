import { afterEach, expect, it, vi } from "vitest";
import { createPinia } from "pinia";
import { useSidebarStore } from "./useSidebarStore";

const preference = "pixlstash:workflowInspectorOpen";

function fresh(width) {
  vi.stubGlobal("innerWidth", width);
  return useSidebarStore(createPinia());
}

afterEach(() => {
  localStorage.removeItem(preference);
  vi.unstubAllGlobals();
});

it("gives the cards the full viewport on the first narrow visit", () => {
  const sidebar = fresh(390);
  expect(sidebar.workflowInspectorOpen).toBe(false);
  expect(sidebar.modelsRailOpen).toBe(false);
  expect(localStorage.getItem(preference)).toBeNull();
  sidebar.sidebarForcedHidden = false;
  expect(sidebar.workflowInspectorOpen).toBe(true);
  expect(fresh(1440).workflowInspectorOpen).toBe(true);
});

it.each([true, false])("applies a saved Workflows preference of %s across widths and workspaces", open => {
  localStorage.setItem(preference, String(open));
  const sidebar = fresh(390);
  expect(sidebar.workflowInspectorOpen).toBe(open);
  sidebar.toggleModelsRail();
  expect(sidebar.workflowInspectorOpen).toBe(open);
  sidebar.toggleModelsRail();
  expect(fresh(1440).workflowInspectorOpen).toBe(open);
});

it("remembers opening a card on mobile and closing the inspector before a return visit", () => {
  const sidebar = fresh(390);
  sidebar.showCardInInspector("workflows");
  expect(fresh(390).workflowInspectorOpen).toBe(true);
  sidebar.toggleWorkflowInspector();
  expect(sidebar.workflowInspectorOpen).toBe(false);
  expect(fresh(1440).workflowInspectorOpen).toBe(false);
});
