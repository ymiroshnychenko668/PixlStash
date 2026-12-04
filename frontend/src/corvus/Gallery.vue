<script setup>
import { computed, onMounted, onUnmounted, ref } from "vue";
import PinterestBoards from "./PinterestBoards.vue";

const setId = window.location.pathname.match(/^\/set\/(\d+)\/?$/)?.[1];
const workspaceLibraryId = new URLSearchParams(location.search).get("workspaceLibraryId");
const session = ref(null);
const sets = ref([]);
const page = ref(null);
const enabledPinterest = ref(false);
const tab = ref("gallery");
const query = ref("");
const tag = ref("");
const attribute = ref(null);
const offset = ref(0);
const error = ref("");
const editing = ref(null);
const draft = ref("");
const saving = ref(false);
const busy = ref(false);
const name = ref("");
const pageSize = 24;
const collectionId = (s) => s.setId ?? String(s.id);
const collection = computed(() => sets.value.find((s) => collectionId(s) === setId));
const allPictures = workspaceLibraryId ? "Вся библиотека" : "Все устройства";
const collectionName = computed(() => collection.value?.name ?? allPictures);
let generation = 0;
let request = 0;
let timer;
let updates;
let workspaceOrigin;
let reportedSet;

function catalogPath(path) {
  if (!workspaceLibraryId) return path;
  const url = new URL(path, location.origin);
  url.searchParams.set("workspaceLibraryId", workspaceLibraryId);
  return url.pathname + url.search;
}

function reportCollection() {
  if (!workspaceOrigin || !workspaceLibraryId || window.parent === window) return;
  const current = setId ? collection.value : sets.value.find((s) => !s.personal && s.libraryId === workspaceLibraryId);
  if (!current || current.libraryId !== workspaceLibraryId) return;
  const selected = current.personal ? setId : null;
  if (selected === reportedSet) return;
  window.parent.postMessage({ type: "pixlstash.collection", libraryId: current.libraryId, setId: selected }, workspaceOrigin);
  reportedSet = selected;
}

async function json(path, options) {
  const response = await fetch(path, { credentials: "same-origin", cache: "no-store", ...options });
  if (!response.ok) {
    const failure = new Error(response.status === 401 ? "Сеанс завершён." :
      response.status === 404 ? "Подборка или материал недоступны." : "Не удалось выполнить запрос.");
    failure.status = response.status;
    throw failure;
  }
  return response.status === 204 ? null : response.json();
}

function clear() {
  generation++;
  request++;
  if (updates) {
    const socket = updates;
    updates = undefined;
    socket.close();
  }
  session.value = null;
  workspaceOrigin = undefined;
  reportedSet = undefined;
  sets.value = [];
  page.value = null;
  enabledPinterest.value = false;
  error.value = "";
  query.value = "";
  tag.value = "";
  attribute.value = null;
  offset.value = 0;
  editing.value = null;
  draft.value = "";
  name.value = "";
  busy.value = false;
  saving.value = false;
  tab.value = "gallery";
}

function failed(exception) {
  if (exception.status === 401 || exception.status === 403) clear();
  error.value = exception.message;
}

async function loadPage(reset = false) {
  if (reset) offset.value = 0;
  const current = ++request;
  editing.value = null;
  draft.value = "";
  saving.value = false;
  page.value = null;
  error.value = "";
  busy.value = true;
  try {
    const params = new URLSearchParams({ offset: offset.value, limit: pageSize });
    if (setId) params.set("set_id", setId);
    if (query.value) params.set("q", query.value);
    if (tag.value) params.set("tag", tag.value);
    if (attribute.value) {
      for (const key of ["source", "key", "value"]) params.set(key, attribute.value[key]);
    }
    const result = await json(catalogPath(`/api/v1/pictures?${params}`));
    if (current === request) {
      page.value = result;
      reportCollection();
    }
  } catch (exception) {
    if (current === request) failed(exception);
  } finally {
    if (current === request) busy.value = false;
  }
}

function keyOf(actor) {
  return JSON.stringify([actor.iss, actor.sub, actor.sid]);
}

async function refreshCatalog() {
  const snapshot = ++generation;
  request++;
  sets.value = [];
  page.value = null;
  editing.value = null;
  draft.value = "";
  try {
    const [collections, pinterest] = await Promise.all([
      json(catalogPath("/api/v1/picture_sets")),
      json("/api/v1/pinterest/status").catch(() => ({ enabled: false })),
    ]);
    if (generation !== snapshot) return;
    sets.value = collections;
    enabledPinterest.value = pinterest.enabled;
    if (!pinterest.enabled) tab.value = "gallery";
    else if (new URLSearchParams(location.search).has("pinterest")) tab.value = "pinterest";
    await loadPage();
  } catch (exception) {
    if (generation === snapshot) {
      clear();
      failed(exception);
    }
  }
}

function subscribe() {
  if (!window.WebSocket) return;
  const url = new URL(catalogPath("/ws/updates"), location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(url);
  updates = socket;
  let received = false;
  socket.onmessage = event => {
    if (updates !== socket || JSON.parse(event.data).type !== "catalog.invalidate") return;
    received = true;
    refreshCatalog();
  };
  socket.onclose = () => {
    if (updates !== socket) return;
    updates = undefined;
    if (received) {
      clear();
      error.value = "Связь с каталогом прервана.";
    }
  };
}

async function refreshSession() {
  if (document.hidden) return;
  const current = generation;
  try {
    const actor = await json("/api/v1/session");
    if (current !== generation) return;
    const key = keyOf(actor);
    if (key !== session.value) {
      clear();
      session.value = key;
      workspaceOrigin = actor.workspaceOrigin;
    } else if (updates) return;
    subscribe();
    await refreshCatalog();
  } catch (exception) {
    if (document.hidden || generation !== current) return;
    clear();
    failed(exception);
  }
}

function galleryUrl(id) {
  const url = new URL(catalogPath(id ? "/set/" + id : "/"), location.origin);
  const returnTo = new URLSearchParams(location.search).get("returnTo");
  if (returnTo) url.searchParams.set("returnTo", returnTo);
  return url.href;
}

function chooseSet(event) {
  window.location.assign(galleryUrl(event.target.value));
}

function visibility() {
  if (document.hidden) clear();
  else refreshSession();
}

async function logout() {
  clear();
  const current = generation;
  try {
    const { logoutUrl } = await json("/auth/logout", { method: "POST", headers: { "X-Corvus-CSRF": "1" } });
    if (current === generation) window.location.assign(logoutUrl || "/");
  } catch (exception) {
    if (current === generation) failed(exception);
  }
}

function movePage(delta) {
  offset.value = Math.max(0, offset.value + delta * pageSize);
  loadPage();
}

function filterTag(value) {
  tag.value = tag.value === value ? "" : value;
  loadPage(true);
}

function filterAttribute(facet) {
  attribute.value = facet;
  loadPage(true);
}

async function createCollection() {
  const current = generation;
  try {
    const result = await json(catalogPath("/api/v1/corvus/collections"), {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Corvus-CSRF": "1" },
      body: JSON.stringify({ name: name.value, libraryId: collection.value.libraryId }),
    });
    if (current === generation) window.location.assign(galleryUrl(collectionId(result)));
  } catch (exception) {
    if (current === generation) failed(exception);
  }
}

async function changeMember(item, targetId, method) {
  if (!targetId) return;
  const current = request;
  try {
    await json(catalogPath(`/api/v1/corvus/collections/${targetId}/members/${item.id}`), {
      method, headers: { "X-Corvus-CSRF": "1" },
    });
    if (current === request) await loadPage();
  } catch (exception) {
    if (current === request) failed(exception);
  }
}

function editTags(item) {
  editing.value = item.id;
  draft.value = item.userTags.join("\n");
}

async function saveTags() {
  const current = request;
  saving.value = true;
  try {
    await json(catalogPath(`/api/v1/pictures/${editing.value}/tags`), {
      method: "PUT",
      headers: { "Content-Type": "application/json", "X-Corvus-CSRF": "1" },
      body: JSON.stringify({ tags: draft.value.split("\n").map((t) => t.trim()).filter(Boolean) }),
    });
    if (current === request) await loadPage();
  } catch (exception) {
    if (current === request) failed(exception);
  } finally {
    if (current === request) saving.value = false;
  }
}

onMounted(() => {
  refreshSession();
  timer = window.setInterval(refreshSession, 15000);
  document.addEventListener("visibilitychange", visibility);
  window.addEventListener("pageshow", refreshSession);
  window.addEventListener("pagehide", clear);
});
onUnmounted(() => {
  window.clearInterval(timer);
  document.removeEventListener("visibilitychange", visibility);
  window.removeEventListener("pageshow", refreshSession);
  window.removeEventListener("pagehide", clear);
  clear();
});
</script>

<template>
  <header>
    <strong>PixlStash</strong>
    <nav v-if="session">
      <button type="button" :aria-current="tab === 'gallery' ? 'page' : undefined" @click="tab = 'gallery'">Подборки</button>
      <button v-if="enabledPinterest" type="button" :aria-current="tab === 'pinterest' ? 'page' : undefined" @click="tab = 'pinterest'">Мои доски Pinterest</button>
      <button type="button" @click="logout">Выйти</button>
    </nav>
  </header>
  <main>
    <p v-if="error" role="alert">{{ error }} <a v-if="!session" :href="galleryUrl(setId)">Войти</a></p>
    <PinterestBoards v-if="session && tab === 'pinterest'" :key="session" />
    <section v-if="session && tab === 'gallery'">
      <h1>{{ collectionName }}</h1>
      <label>Подборка
        <select :value="setId ?? ''" @change="chooseSet">
          <option value="">{{ allPictures }}</option>
          <option v-for="s in sets" :key="collectionId(s)" :value="collectionId(s)">{{ s.name }} · {{ s.personal ? 'моя подборка' : collectionId(s) }}</option>
        </select>
      </label>
      <details v-if="collection">
        <summary>Создать мою подборку</summary>
        <form @submit.prevent="createCollection">
          <label>Название подборки <input v-model="name" required maxlength="256" /></label>
          <button>Создать</button>
        </form>
      </details>
      <form class="search" @submit.prevent="loadPage(true)">
        <label>Название, тег или атрибут <input v-model="query" type="search" /></label>
        <button>Найти</button>
      </form>
      <div v-if="tag || attribute" class="filters">
        <button v-if="tag" @click="filterTag(tag)">Убрать тег «{{ tag }}»</button>
        <button v-if="attribute" @click="filterAttribute(null)">Убрать фильтр «{{ attribute.key }} · {{ attribute.value }}»</button>
      </div>
      <p v-if="busy" role="status">Загрузка…</p>
      <template v-if="page">
        <p role="status">Материалов: {{ page.total }}</p>
        <div v-if="page.tagFacets.length || page.attributeFacets.length" class="filters" aria-label="Фильтры">
          <button v-for="f in page.tagFacets" :key="f.tag" @click="filterTag(f.tag)">{{ f.tag }} ({{ f.count }})</button>
          <button v-for="f in page.attributeFacets" :key="JSON.stringify([f.source, f.key, f.value])" @click="filterAttribute(f)">{{ f.source }} · {{ f.key }} · {{ f.value }} ({{ f.count }})</button>
        </div>
        <div class="grid">
          <article v-for="item in page.items" :key="item.id">
            <a :href="catalogPath('/api/v1/pictures/' + item.id + '/original')">
              <img :src="catalogPath('/api/v1/pictures/' + item.id + '/thumbnail')" loading="lazy" :alt="item.title" />
              {{ item.title }}
            </a>
            <p v-if="item.serviceTags.length">{{ item.serviceTags.join(' · ') }}</p>
            <p v-if="item.userTags.length">Мои теги: {{ item.userTags.join(' · ') }}</p>
            <form v-if="editing === item.id" @submit.prevent="saveTags">
              <label>Мои теги, по одному на строку<textarea v-model="draft" rows="3" /></label>
              <button :disabled="saving">Сохранить</button>
              <button type="button" @click="editing = null">Отмена</button>
            </form>
            <button v-else @click="editTags(item)">Изменить мои теги</button>
            <label v-if="sets.some((s) => s.personal && s.libraryId === item.libraryId && collectionId(s) !== setId)">
              Добавить в мою подборку
              <select @change="changeMember(item, $event.target.value, 'PUT')">
                <option value="">Выберите подборку</option>
                <option v-for="s in sets.filter((s) => s.personal && s.libraryId === item.libraryId && collectionId(s) !== setId)" :key="collectionId(s)" :value="collectionId(s)">{{ s.name }}</option>
              </select>
            </label>
            <button v-if="collection?.personal" @click="changeMember(item, setId, 'DELETE')">Убрать из подборки</button>
          </article>
        </div>
        <nav v-if="offset || page.total > pageSize" aria-label="Страницы">
          <button :disabled="!offset" @click="movePage(-1)">Назад</button>
          <button :disabled="offset + page.items.length >= page.total" @click="movePage(1)">Дальше</button>
        </nav>
      </template>
    </section>
  </main>
</template>

<style scoped>
:global(body) { margin: 0; color: #1b2634; background: #f6f7f9; font: 1rem/1.5 system-ui, sans-serif; }
header, main { padding: 1rem clamp(1rem, 4vw, 3rem); }
header { background: #202e40; color: white; display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; }
nav, .filters, .search { display: flex; flex-wrap: wrap; align-items: flex-end; gap: .6rem; }
button, input, select, textarea { font: inherit; padding: .4rem .7rem; border: 1px solid #8994a3; border-radius: .35rem; }
button { cursor: pointer; background: white; color: #1b2634; }
button:disabled { cursor: default; opacity: .55; }
button[aria-current] { color: white; background: #365978; }
input, select, textarea { max-width: 100%; box-sizing: border-box; }
label { display: block; }
label > input, label > select, label > textarea { display: block; }
.search, .filters, .grid { margin: 1rem 0; }
.grid { display: grid; gap: 1rem; grid-template-columns: repeat(auto-fill, minmax(min(100%, 15rem), 1fr)); }
article { padding: .8rem; background: white; border: 1px solid #d1d7e0; border-radius: .4rem; overflow-wrap: anywhere; }
article a { display: block; margin-bottom: .6rem; color: #244d78; }
article img { display: block; width: 100%; height: 11rem; object-fit: contain; background: #f2f3f5; }
</style>
