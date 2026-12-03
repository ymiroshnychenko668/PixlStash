<script setup>
import { onBeforeUnmount, onMounted, ref } from "vue";

const prefix = "/api/v1/pinterest";
const enabled = ref(false);
const connected = ref(false);
const busy = ref(false);
const error = ref("");
const notice = ref("");
const board = ref(null);
const items = ref([]);
const bookmark = ref(null);
const consentUrl = ref("");
let view = "";
let generation = 0;
let controller;
let channel;
let statusTimer;

function clear() {
  generation++;
  controller?.abort();
  controller = new AbortController();
  view = "";
  consentUrl.value = "";
  connected.value = false;
  busy.value = false;
  board.value = null;
  items.value = [];
  bookmark.value = null;
}

async function api(path, params = {}, method = "GET") {
  const response = await fetch(prefix + path + "?" + new URLSearchParams(params), {
    method,
    credentials: "same-origin",
    headers: method === "GET" ? {} : { "X-Corvus-CSRF": "1" },
    cache: "no-store",
    referrerPolicy: "no-referrer",
    signal: controller.signal,
  });
  if (!response.ok) {
    const ex = new Error("Не удалось получить данные Pinterest.");
    ex.status = response.status;
    if (ex.status === 429) {
      ex.message = `Pinterest ограничил частоту запросов. Повторите через ${response.headers.get("Retry-After") || 60} с.`;
    }
    throw ex;
  }
  return response.json();
}

async function checkStatus(reset = false) {
  if (reset) clear();
  const current = generation;
  try {
    const status = await api("/status");
    if (current !== generation) return;
    if (!reset && view === status.view && connected.value === status.connected) return;
    clear();
    error.value = "";
    enabled.value = status.enabled;
    connected.value = status.connected;
    view = status.view;
    if (status.connected) await page();
  } catch (ex) {
    if (current !== generation) return;
    clear();
    error.value = ex.message;
  }
}

async function page(next = false) {
  const current = generation;
  const selected = board.value;
  busy.value = true;
  error.value = "";
  try {
    const params = { view };
    if (next) params.bookmark = bookmark.value;
    if (selected) params.ticket = selected.ticket;
    const data = await api(selected ? `/boards/${selected.id}/pins` : "/boards", params);
    if (current !== generation) return;
    bookmark.value = data.bookmark;
    items.value = next ? [...items.value, ...data.items] : data.items;
  } catch (ex) {
    if (current !== generation) return;
    if (ex.status === 409) {
      await checkStatus(true);
      return;
    }
    if ([401, 403, 404].includes(ex.status)) {
      items.value = [];
      bookmark.value = null;
      if (selected && [403, 404].includes(ex.status)) {
        board.value = null;
        notice.value = "Доска больше недоступна.";
        await page();
        items.value = items.value.filter((item) => item.id !== selected.id);
        return;
      }
    }
    error.value = ex.status === 401 ? "Подключите Pinterest заново." : ex.message;
  } finally {
    if (current === generation) busy.value = false;
  }
}

function select(item) {
  generation++;
  controller.abort();
  controller = new AbortController();
  board.value = item;
  items.value = [];
  bookmark.value = null;
  notice.value = "";
  void page();
}

async function connect() {
  const current = ++generation;
  busy.value = true;
  error.value = "";
  try {
    const params = { view };
    const match = window.location.pathname.match(/^\/set\/(\d+)\/?$/);
    if (match) params.set_id = match[1];
    const returnTo = new URLSearchParams(location.search).get("returnTo");
    if (returnTo) params.returnTo = returnTo;
    const result = await api("/consent", params, "POST");
    if (current !== generation) return;
    view = result.view;
    consentUrl.value = result.authorizationUrl;
  } catch (ex) {
    if (current === generation) error.value = ex.message;
  } finally {
    if (current === generation) busy.value = false;
  }
}

async function disconnect() {
  const oldView = view;
  clear();
  const current = generation;
  busy.value = true;
  notice.value = "";
  error.value = "";
  try {
    const result = await api("/connection", {view: oldView}, "DELETE");
    channel?.postMessage("changed");
    if (current !== generation) return;
    notice.value = result.remoteRevocationAccepted
      ? "Pinterest отключён."
      : "Pinterest отключён локально. Проверьте разрешение в настройках Pinterest.";
    await checkStatus(true);
  } catch (ex) {
    if (current === generation) {
      await checkStatus(true);
      error.value = ex.message;
    }
  }
}

function visibility() {
  if (document.visibilityState === "hidden") clear();
  else void checkStatus(true);
}

function onShow() {
  void checkStatus(true);
}

function onFocus() {
  // Clear visible boards immediately on account switches. A disconnected
  // frame must retain its consent button when the user clicks into it.
  void checkStatus(connected.value);
}

onMounted(() => {
  if (new URLSearchParams(location.search).get("pinterest") === "denied") {
    notice.value = "Вы отказались подключать Pinterest.";
  }
  if (typeof BroadcastChannel === "function") {
    channel = new BroadcastChannel("corvus-pinterest-consent");
    channel.onmessage = onShow;
  }
  document.addEventListener("visibilitychange", visibility);
  window.addEventListener("pageshow", onShow);
  window.addEventListener("pagehide", clear);
  window.addEventListener("focus", onFocus);
  statusTimer = setInterval(() => {
    if (!document.hidden && !busy.value) void checkStatus();
  }, 15000);
  void checkStatus(true);
});
onBeforeUnmount(() => {
  clear();
  controller.abort();
  channel?.close();
  clearInterval(statusTimer);
  document.removeEventListener("visibilitychange", visibility);
  window.removeEventListener("pageshow", onShow);
  window.removeEventListener("pagehide", clear);
  window.removeEventListener("focus", onFocus);
});
</script>

<template>
  <section aria-label="Мои доски Pinterest" class="pinterest">
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <p v-if="!enabled && !error">Источник Pinterest недоступен.</p>
    <template v-if="enabled">
      <p v-if="!connected">Разрешите чтение ваших публичных досок, общих досок с вашим участием и их пинов.</p>
      <div class="actions">
        <a v-if="consentUrl" :href="consentUrl" target="_top" rel="noreferrer">Продолжить в Pinterest</a>
        <button v-else-if="!connected" :disabled="busy || !view" @click="connect">Подключить Pinterest</button>
        <button v-else @click="disconnect">Отключить Pinterest</button>
        <a href="https://www.pinterest.com/settings/security" target="_blank" rel="noopener noreferrer">Настройки доступа Pinterest</a>
      </div>
      <template v-if="connected">
        <button v-if="board" @click="select(null)">Все доски</button>
        <h2 v-if="board">{{ board.name }}</h2>
        <ul v-if="items.length" :class="board ? 'pins' : 'boards'">
          <li v-for="item in items" :key="item.id">
            <button v-if="!board" @click="select(item)">{{ item.name }}</button>
            <a v-else :href="item.url" target="_blank" rel="noopener noreferrer">
              <img v-if="item.thumbnail" :src="item.thumbnail" alt="" loading="lazy" referrerpolicy="no-referrer">
              <span>{{ item.title }}</span>
              <small>Pinterest<span v-if="item.boardOwner"> · Доска @{{ item.boardOwner }}</span></small>
            </a>
          </li>
        </ul>
        <p v-if="!items.length && !busy && !error && !bookmark">{{ board ? "На доске пока нет пинов." : "Доступных досок пока нет." }}</p>
        <button v-if="bookmark" :disabled="busy" @click="page(true)">Показать ещё</button>
        <button v-else-if="error" :disabled="busy" @click="page()">Повторить</button>
        <p v-if="busy" role="status">Загрузка…</p>
      </template>
    </template>
  </section>
</template>

<style scoped>
.pinterest { padding: 1rem 0; }
.actions, .boards { display: flex; flex-wrap: wrap; align-items: center; gap: 1rem; }
.actions { margin-bottom: 1.25rem; }
ul { list-style: none; padding: 0; }
.pins { display: grid; grid-template-columns: repeat(auto-fill, minmax(10rem, 1fr)); gap: 1rem; }
.pins a { display: grid; gap: .3rem; }
img { display: block; max-width: 100%; max-height: 16rem; }
</style>
