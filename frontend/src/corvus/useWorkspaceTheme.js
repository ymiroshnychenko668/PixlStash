import { onBeforeUnmount, onMounted } from "vue";
import { useUserPrefsStore } from "../stores/useUserPrefsStore";
import { workspaceParentOrigin } from "./profile";

export function useWorkspaceTheme() {
  if (!workspaceParentOrigin) return;

  const prefs = useUserPrefsStore();
  const parent = window.parent;
  function receive(event) {
    if (event.source !== parent || event.origin !== workspaceParentOrigin) return;
    const message = event.data;
    if (message?.type === "workspace.theme" && (message.mode === "light" || message.mode === "dark")) {
      prefs.workspaceThemeMode = message.mode;
    }
  }
  onMounted(() => {
    window.addEventListener("message", receive);
    parent.postMessage({ type: "pixlstash.theme.request" }, workspaceParentOrigin);
  });
  onBeforeUnmount(() => {
    window.removeEventListener("message", receive);
    prefs.workspaceThemeMode = null;
  });
}
