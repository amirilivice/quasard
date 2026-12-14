/* Панель помощника — Vue 3 приложение. Экраны: чат, записи, таймеры, ещё
   (планы, память, история, настройки, диагностика, о приложении). */
const { createApp, reactive, ref, computed } = Vue;

const PANEL_VERSION = "3.2.0";

const store = reactive({
  paired: false,
  loading: true,
  snapshot: null,
  screen: "chat",
  message: "",
  isError: false,
  messages: [],
  askBusy: false,
  sayOut: localStorage.getItem("say_out") === "1",
  role: null,
  itemKind: "shopping",
  diag: null,
  diagBusy: false,
  memEditing: 0,
  memTitle: "",
  memBody: "",
  memResults: null,
  update: null,
  error: "",
  theme: "dark",
});

const MAIN_SCREENS = ["chat", "items", "timers", "more"];

const THEME_KEY = "panel_theme";
const LIGHT_MQ = window.matchMedia("(prefers-color-scheme: light)");
function applyTheme(t) {
  const mode = t === "light" || t === "dark" ? t : "system";
  const th = mode === "system" ? (LIGHT_MQ.matches ? "light" : "dark") : mode;
  document.documentElement.dataset.theme = th;
  try { localStorage.setItem(THEME_KEY, mode); } catch (e) { /* приватный режим */ }
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = th === "light" ? "#efece6" : "#161412";
  store.theme = mode;
}
LIGHT_MQ.addEventListener("change", () => { if (store.theme === "system") applyTheme("system"); });
applyTheme(localStorage.getItem(THEME_KEY) || "dark");

async function api(path, body) {
  let r;
  try {
    r = await fetch("/assistant/" + path, {
      method: body ? "POST" : "GET",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
      credentials: "same-origin",
    });
  } catch (e) {
    throw new Error("Нет связи с сервером. Проверь сеть и попробуй снова.");
  }
  let d = {};
  try { d = await r.json(); } catch (e) { /* пустое тело */ }
  if (!r.ok) {
    // Протухшая сессия должна возвращать на экран сопряжения, а не крутить тосты.
    if (r.status === 401) store.paired = false;
    const err = new Error(d.detail || "Ошибка запроса (" + r.status + ")");
    err.status = r.status;
    throw err;
  }
  return d;
}

let toastTimer = 0;
function toast(text, isError) {
  store.message = text;
  store.isError = !!isError;
  clearTimeout(toastTimer);
  if (text) toastTimer = setTimeout(() => { store.message = ""; }, 5000);
}

async function reload() {
  const hadSession = store.paired;
  try {
    store.snapshot = await api("data");
    store.paired = true;
    store.role = store.snapshot.role || null;
    store.error = "";
  } catch (e) {
    store.paired = false;
    store.role = null;
    // На первом входе 401 — это не ошибка, а состояние «нужен логин»: тост тут лишний.
    // Остальные сбои (сеть, 5xx) показываем всегда.
    const silent = !hadSession && e.status === 401;
    store.error = silent ? "" : e.message;
    if (!silent) toast(e.message, true);
  } finally {
    store.loading = false;
  }
}

function speak(text) {
  if (!text || !window.speechSynthesis) return;
  const u = new SpeechSynthesisUtterance(text);
  u.lang = "ru-RU";
  window.speechSynthesis.speak(u);
}

const JOB_STATUS = {
  active: "ожидает", paused: "на паузе", ringing: "сработало",
  notifying: "ожидает озвучивания", executing: "выполняется", failed: "не выполнено",
};
const PLAN_STATUS = { planned: "запланировано", running: "выполняется", failed: "требует внимания" };
const STEP_STATUS = { pending: "ожидает", running: "выполняется", waiting: "ждёт устройство", done: "выполнено", cancelled: "отменено", failed: "ошибка", unknown: "результат неизвестен" };
const MEM_KINDS = { fact: "факт", decision: "решение", preference: "предпочтение", movie: "кино", place: "место", idea: "идея", rejected: "не показывать", other: "запись" };
const ITEM_KINDS = { shopping: "Покупки", todo: "Дела", note: "Заметки", fact: "Память" };

const loginView = {
  setup() {
    const data = reactive({ username: "", password: "" });
    const recover = ref(false);
    const recoverEmail = ref("");
    async function submit() {
      try {
        await api("login", { username: data.username, password: data.password });
        data.password = "";
        await reload();
      } catch (e) { toast(e.message, true); }
    }
    async function sendRecover() {
      try {
        await api("recover/send", { email: recoverEmail.value });
        toast("Если адрес зарегистрирован, письмо отправлено");
      } catch (e) { toast(e.message, true); }
    }
    return { store, data, submit, recover, recoverEmail, sendRecover };
  },
  template: `
    <div class="pair card">
      <h1>Мой помощник</h1>
      <p class="muted">Вход по логину и паролю. Новую учётку заводит админ в настройках.</p>
      <form @submit.prevent="submit">
        <input v-model="data.username" autocomplete="username" autocapitalize="none"
               placeholder="Логин" required aria-label="Логин">
        <input v-model="data.password" type="password" autocomplete="current-password"
               placeholder="Пароль" required aria-label="Пароль">
        <button class="btn primary" type="submit">Войти</button>
      </form>
      <p v-if="!recover" class="center"><button class="btn tiny" type="button" @click="recover = true">Забыли пароль?</button></p>
      <div v-else class="stack">
        <input v-model="recoverEmail" type="email" placeholder="Почта из профиля" aria-label="Почта">
        <button class="btn" type="button" @click="sendRecover">Отправить ссылку</button>
      </div>
      <p class="err center" v-if="store.error">{{ store.error }}</p>
    </div>`,
};

const chatView = {
  setup() {
    const draft = ref("");
    async function send() {
      const text = draft.value.trim();
      if (!text || store.askBusy) return;
      draft.value = "";
      store.messages.push({ role: "user", text });
      store.askBusy = true;
      try {
        const r = await api("ask", { text, say_out: store.sayOut });
        store.messages.push({ role: "assistant", text: r.answer || "—" });
        if (store.sayOut && !r.spoken) speak(r.answer);
      } catch (e) {
        toast(e.message, true);
      } finally {
        store.askBusy = false;
      }
    }
    function saveSayOut() {
      try { localStorage.setItem("say_out", store.sayOut ? "1" : "0"); } catch (e) { /* приватный режим */ }
    }
    return { store, draft, send, saveSayOut };
  },
  template: `
    <div class="chat">
      <div class="chat-log">
        <div v-for="(m, i) in store.messages" :key="i" class="bubble" :class="m.role">
          <div class="bubble-text">{{ m.text }}</div>
        </div>
        <div v-if="store.askBusy" class="bubble assistant muted">Думаю…</div>
        <p v-if="!store.messages.length && !store.askBusy" class="hint">
          Спроси что угодно или скажи, что сделать: напоминание, поиск в интернете,
          гороскоп, список дел. Тот же мозг, что у колонки.
        </p>
      </div>
      <form class="chat-input" @submit.prevent="send">
        <input v-model="draft" maxlength="1000" placeholder="Вопрос или команда" aria-label="Вопрос или команда">
        <button class="btn primary" type="submit" :disabled="store.askBusy">Спросить</button>
      </form>
      <label class="check"><input type="checkbox" v-model="store.sayOut" @change="saveSayOut"> озвучивать ответы</label>
    </div>`,
};

const itemsView = {
  setup() {
    const title = ref("");
    function items() {
      return ((store.snapshot && store.snapshot.items) || []).filter((i) => i.kind === store.itemKind);
    }
    async function add() {
      if (!title.value.trim()) return;
      try {
        await api("item", { kind: store.itemKind, title: title.value });
        title.value = "";
        await reload();
      } catch (e) { toast(e.message, true); }
    }
    async function act(id, action) {
      try { await api("item", { action, id }); await reload(); }
      catch (e) { toast(e.message, true); }
    }
    return { store, ITEM_KINDS, title, items, add, act };
  },
  template: `
    <section class="card">
      <h2>Записи</h2>
      <div class="chips">
        <button v-for="(label, kind) in ITEM_KINDS" :key="kind"
                class="chip" :class="{ on: store.itemKind === kind }"
                @click="store.itemKind = kind">{{ label }}</button>
      </div>
      <form class="row" @submit.prevent="add">
        <input v-model="title" maxlength="1000" placeholder="Новая запись" aria-label="Новая запись">
        <button class="btn primary" type="submit">Добавить</button>
      </form>
      <ul class="list">
        <li v-for="it in items()" :key="it.id">
          <span class="list-text" :class="{ done: it.done }">{{ it.title }}</span>
          <span class="list-actions">
            <button v-if="store.itemKind === 'shopping' || store.itemKind === 'todo'"
                    class="btn tiny" @click="act(it.id, 'done')">Готово</button>
            <button class="btn tiny danger" @click="act(it.id, 'delete')">Удалить</button>
          </span>
        </li>
        <li v-if="!items().length" class="empty">Пусто</li>
      </ul>
    </section>`,
};

const timersView = {
  setup() {
    const form = reactive({ kind: "reminder", label: "", due: "" });
    function fmt(ts) {
      return new Date(ts * 1000).toLocaleString("ru-RU", { timeZone: "Europe/Moscow" });
    }
    async function add() {
      if (!form.label.trim() || !form.due) { toast("Заполни название и время", true); return; }
      try {
        await api("job", {
          kind: form.kind, label: form.label,
          due: new Date(form.due + ":00+03:00").getTime() / 1000,
        });
        form.label = ""; form.due = "";
        toast("Сохранено");
        await reload();
      } catch (e) { toast(e.message, true); }
    }
    async function cancel(id) {
      try { await api("job", { action: "cancel", id }); await reload(); }
      catch (e) { toast(e.message, true); }
    }
    return { store, JOB_STATUS, form, fmt, add, cancel };
  },
  template: `
    <section class="card">
      <h2>Таймеры и напоминания</h2>
      <ul class="list">
        <li v-for="j in store.snapshot?.jobs || []" :key="j.id">
          <span class="list-text">{{ j.label }}
            <small class="muted">{{ fmt(j.due) }} · {{ JOB_STATUS[j.status] || j.status }}</small></span>
          <button class="btn tiny danger" @click="cancel(j.id)">Отменить</button>
        </li>
        <li v-if="!(store.snapshot?.jobs || []).length" class="empty">Активных нет</li>
      </ul>
      <form class="stack" @submit.prevent="add">
        <div class="chips nowrap">
          <button class="chip" type="button" :class="{ on: form.kind === 'reminder' }" @click="form.kind = 'reminder'">Напоминание</button>
          <button class="chip" type="button" :class="{ on: form.kind === 'alarm' }" @click="form.kind = 'alarm'">Будильник</button>
          <button class="chip" type="button" :class="{ on: form.kind === 'timer' }" @click="form.kind = 'timer'">Таймер</button>
        </div>
        <input v-model="form.label" maxlength="500" placeholder="О чём напомнить" aria-label="О чём напомнить">
        <div class="row">
          <input type="datetime-local" v-model="form.due" aria-label="Когда">
          <button class="btn primary" type="submit">Сохранить</button>
        </div>
      </form>
    </section>`,
};

const moreView = {
  setup() {
    function openDiag() { store.screen = "diag"; }
    return { store, openDiag };
  },
  template: `
    <section class="card">
      <h2>Ещё</h2>
      <div class="menu">
        <button class="menu-item" @click="store.screen = 'plans'">Составные задания <span>→</span></button>
        <button class="menu-item" @click="store.screen = 'memory'">Долговременная память <span>→</span></button>
        <button class="menu-item" @click="store.screen = 'history'">История разговора <span>→</span></button>
        <button class="menu-item" @click="store.screen = 'settings'">Настройки <span>→</span></button>
        <button class="menu-item" @click="store.screen = 'scenarios'">Сценарии <span>→</span></button>
        <button class="menu-item" @click="store.screen = 'profile'">Профиль <span>→</span></button>
        <button class="menu-item" v-if="store.role === 'admin'" @click="store.screen = 'users'">Пользователи <span>→</span></button>
        <button class="menu-item" @click="store.screen = 'calendar'">Календарь <span>→</span></button>
        <button class="menu-item" @click="openDiag()">Состояние сервера <span>→</span></button>
        <button class="menu-item" @click="store.screen = 'about'">О панели <span>→</span></button>
      </div>
    </section>`,
  methods: {
    openDiag() {
      this.store.screen = "diag";
    },
  },
};

const plansView = {
  setup() { return { store, PLAN_STATUS, STEP_STATUS }; },
  template: `
    <section class="card">
      <div class="card-head"><h2>Составные задания</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <ul class="list">
        <li v-for="p in store.snapshot?.plans || []" :key="p.id" class="stacked">
          <span class="list-text">{{ p.label }}
            <small class="muted">{{ PLAN_STATUS[p.status] || p.status }}</small></span>
          <button class="btn tiny danger" @click="cancelPlan(p.id)">Отменить план</button>
          <ol class="steps">
            <li v-for="s in p.steps" :key="s.id">{{ s.desc }} — {{ STEP_STATUS[s.status] || s.status }}
              <span v-if="s.error" class="err">({{ s.error }})</span>
              <button v-if="['pending','failed'].includes(s.status)" class="btn tiny"
                      @click="cancelStep(p.id, s.id)">Отменить шаг</button></li>
          </ol>
        </li>
        <li v-if="!(store.snapshot?.plans || []).length" class="empty">Активных заданий нет</li>
      </ul>
    </section>`,
  methods: {
    async cancelPlan(id) {
      try { await api("plan", { action: "cancel_plan", id }); await reload(); }
      catch (e) { toast(e.message, true); }
    },
    async cancelStep(planId, stepId) {
      try { await api("plan", { action: "cancel_step", step_id: stepId }); await reload(); }
      catch (e) { toast(e.message, true); }
    },
  },
};

const memoryView = {
  setup() {
    const form = reactive({ kind: "fact", title: "" });
    const search = ref("");
    async function add() {
      if (!form.title.trim()) return;
      try { await api("memory", { action: "add", kind: form.kind, title: form.title });
        form.title = ""; await reload(); toast("Записано"); }
      catch (e) { toast(e.message, true); }
    }
    async function find() {
      try {
        const r = await api("memory", { action: "search", query: search.value });
        store.memResults = r.results;
      } catch (e) { toast(e.message, true); }
    }
    function startEdit(m) {
      store.memEditing = m.id; store.memTitle = m.title; store.memBody = m.body || "";
    }
    async function saveEdit(id) {
      try {
        await api("memory", { action: "update", id, title: store.memTitle, body: store.memBody });
        store.memEditing = 0; await reload(); toast("Записи обновлены");
      } catch (e) { toast(e.message, true); }
    }
    async function del(id) {
      try { await api("memory", { action: "delete", id }); await reload(); }
      catch (e) { toast(e.message, true); }
    }
    async function rebuild() {
      try {
        const r = await api("memory", { action: "rebuild" });
        toast(r.report && r.report.reason ? r.report.reason
          : "Индекс перестроен: записей " + (r.report ? r.report.rows : 0));
      } catch (e) { toast(e.message, true); }
    }
    function fmt(ts) { return new Date(ts * 1000).toLocaleDateString("ru-RU"); }
    return { store, MEM_KINDS, form, search, add, find, startEdit, saveEdit, del, rebuild, fmt };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>Долговременная память</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <form class="row" @submit.prevent="add">
        <select v-model="form.kind" aria-label="Тип записи">
          <option v-for="(label, kind) in MEM_KINDS" :key="kind" :value="kind">{{ label }}</option>
        </select>
        <input v-model="form.title" maxlength="300" placeholder="Новая запись" aria-label="Новая запись">
        <button class="btn primary" type="submit">Добавить</button>
      </form>
      <form class="row" @submit.prevent="find">
        <input v-model="search" maxlength="300" placeholder="Поиск по памяти" aria-label="Поиск по памяти">
        <button class="btn" type="submit">Найти</button>
      </form>
      <ul v-if="store.memResults" class="list">
        <li v-for="r in store.memResults" :key="'s' + r.id">
          <span class="list-text"><small class="muted">[{{ (MEM_KINDS[r.kind] || r.kind) }} · {{ r.method }} {{ r.score }}]</small>
            {{ r.title }} <small class="muted">{{ r.body }}</small></span>
        </li>
        <li v-if="!store.memResults.length" class="empty">Ничего не найдено</li>
      </ul>
      <ul class="list">
        <li v-for="m in store.snapshot?.memory || []" :key="m.id" class="stacked">
          <span v-if="store.memEditing !== m.id" class="list-text">
            <small class="muted">[{{ m.status === 'superseded' ? 'устарело' : (MEM_KINDS[m.kind] || m.kind) }}]</small>
            {{ m.title }} <small class="muted">{{ m.body }} · {{ fmt(m.created) }}</small>
          </span>
          <span v-if="store.memEditing === m.id" class="stack edit">
            <input v-model="store.memTitle" maxlength="300" aria-label="Заголовок">
            <textarea v-model="store.memBody" maxlength="2000" aria-label="Текст"></textarea>
            <span class="row">
              <button class="btn tiny primary" @click="saveEdit(m.id)">Сохранить</button>
              <button class="btn tiny" @click="store.memEditing = 0">Отмена</button>
            </span>
          </span>
          <span v-if="store.memEditing !== m.id" class="row">
            <button v-if="m.status === 'active'" class="btn tiny" @click="startEdit(m)">Исправить</button>
            <button class="btn tiny danger" @click="del(m.id)">Удалить</button>
          </span>
        </li>
      </ul>
      <button class="btn" @click="rebuild">Перестроить индекс поиска</button>
    </section>`,
};

const historyView = {
  setup() { return { store }; },
  template: `
    <section class="card">
      <div class="card-head"><h2>История разговора</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Последние 20 реплик. В приватном режиме история не сохраняется.</p>
      <ul class="list">
        <li v-for="(h, i) in store.snapshot?.history || []" :key="i">
          <span class="list-text"><b>{{ h.role === 'user' ? 'Вы' : 'Помощник' }}:</b> {{ h.content }}</span>
        </li>
      </ul>
      <button class="btn danger" @click="clear">Очистить историю</button>
    </section>`,
  methods: {
    async clear() {
      if (!confirm("Очистить историю разговоров?")) return;
      try { await api("history", { action: "clear" }); await reload(); toast("История очищена"); }
      catch (e) { toast(e.message, true); }
    },
  },
};

const settingsView = {
  setup() {
    return {
      store,
      setTheme(t) { applyTheme(t); },
      async saveToggles() {
        const checked = (sel) => { const el = document.querySelector(sel); return !!(el && el.checked); };
        const value = (sel) => { const el = document.querySelector(sel); return el ? el.value : "short"; };
        try {
          await api("settings", {
            notifications: checked("#set-notifications"),
            private: checked("#set-private"),
            dnd: checked("#set-quiet") ? [23, 8] : null,
            verbosity: value("#set-verbosity"),
          });
          await reload(); toast("Настройки сохранены");
        } catch (e) { toast(e.message, true); }
      },
    };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>Настройки</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <label class="check"><input id="set-notifications" type="checkbox"
        :checked="!!store.snapshot?.settings?.notifications"> Сообщать о завершении уборки и проблемах устройств</label>
      <label class="check"><input id="set-private" type="checkbox"
        :checked="!!store.snapshot?.settings?.private"> Не сохранять историю разговоров</label>
      <label class="check"><input id="set-quiet" type="checkbox"
        :checked="!!store.snapshot?.settings?.dnd"> Обычные уведомления молчат с 23:00 до 08:00</label>
      <label class="row">Ответы
        <select id="set-verbosity">
          <option value="short" :selected="store.snapshot?.settings?.verbosity !== 'long'">Короткие</option>
          <option value="long" :selected="store.snapshot?.settings?.verbosity === 'long'">Подробные</option>
        </select>
      </label>
      <label class="row">Тема
        <span class="chips">
          <button class="chip" :class="{ on: store.theme === 'system' }" @click="setTheme('system')">Как в системе</button>
          <button class="chip" :class="{ on: store.theme === 'light' }" @click="setTheme('light')">Светлая</button>
          <button class="chip" :class="{ on: store.theme === 'dark' }" @click="setTheme('dark')">Тёмная</button>
        </span>
      </label>
      <button class="btn primary" @click="saveToggles">Сохранить настройки</button>
    </section>`,
};

const profileView = {
  setup() {
    const profile = reactive({ email: "" });
    const newPassword = ref("");
    api("profile").then((d) => { profile.email = d.email || ""; }).catch(() => {});
    async function saveEmail() {
      try { await api("profile", { email: profile.email }); toast("Почта сохранена"); }
      catch (e) { toast(e.message, true); }
    }
    async function savePassword() {
      try {
        await api("profile/password", { password: newPassword.value });
        newPassword.value = ""; toast("Пароль изменён");
      } catch (e) { toast(e.message, true); }
    }
    return { store, profile, newPassword, saveEmail, savePassword };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>Профиль</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Почта нужна для восстановления пароля; пароль меняется без старого.</p>
      <input v-model="profile.email" type="email" placeholder="Почта для восстановления" aria-label="Почта">
      <button class="btn" @click="saveEmail">Сохранить почту</button>
      <input v-model="newPassword" type="password" placeholder="Новый пароль" aria-label="Новый пароль">
      <button class="btn" @click="savePassword">Сменить пароль</button>
    </section>`,
};

const scenariosView = {
  setup() {
    const SCENES = [
      ["away", "Я ушёл", ["tv_off", "music_off"]],
      ["sleep", "Я ложусь", ["tv_off", "music_off"]],
      ["cinema", "Режим кино", ["tv_on", "music_off"]],
    ];
    const SCENE_ACTIONS = [
      ["tv_off", "Выключить ТВ"], ["tv_on", "Включить ТВ и Emby"],
      ["music_off", "Пауза музыки"], ["vacuum_all", "Убрать всю квартиру"],
      ["vacuum_mop_all", "Помыть всю квартиру"], ["vacuum_dock", "Пылесос на базу"],
      ["lotok_clean", "Очистить лоток"],
    ];
    const newSc = reactive({ label: "", actions: [] });
    const custom = computed(() => store.snapshot?.custom_scenarios || []);
    function sceneValues(key, defaults) {
      const s = (store.snapshot && store.snapshot.settings) || {};
      return s["scene_" + key] || defaults;
    }
    async function saveScene(key) {
      const box = document.querySelector("#scene-" + key);
      const value = Array.from(box.querySelectorAll("input:checked")).map((c) => c.dataset.action);
      try { await api("settings", { ["scene_" + key]: value }); await reload(); toast("Сценарий сохранён"); }
      catch (e) { toast(e.message, true); }
    }
    async function saveCustom() {
      if (!newSc.label.trim() || !newSc.actions.length) { toast("Название и хотя бы одно действие", true); return; }
      const list = [...custom.value, { label: newSc.label.trim(), actions: newSc.actions }];
      try { await api("settings", { custom_scenarios: list }); newSc.label = ""; newSc.actions = [];
        await reload(); toast("Сценарий добавлен"); }
      catch (e) { toast(e.message, true); }
    }
    async function removeCustom(index) {
      const list = custom.value.filter((_, i) => i !== index);
      try { await api("settings", { custom_scenarios: list }); await reload(); toast("Сценарий удалён"); }
      catch (e) { toast(e.message, true); }
    }
    function toggleAction(sc, action) {
      const i = sc.actions.indexOf(action);
      if (i >= 0) sc.actions.splice(i, 1); else sc.actions.push(action);
    }
    return { store, SCENES, SCENE_ACTIONS, custom, newSc, sceneValues, saveScene, saveCustom, removeCustom, toggleAction };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>Сценарии</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Голосом: «я ушёл», «я ложусь», «режим кино» или «включи сценарий <название>».</p>
      <div v-for="[key, label, defaults] in SCENES" :key="key" class="scene">
        <p class="scene-title">{{ label }}</p>
        <div :id="'scene-' + key">
          <label v-for="[action, text] in SCENE_ACTIONS" :key="action" class="check">
            <input type="checkbox" :data-action="action"
                   :checked="sceneValues(key, defaults).includes(action)"> {{ text }}
          </label>
        </div>
        <button class="btn tiny" @click="saveScene(key)">Сохранить сценарий</button>
      </div>
      <div class="scene">
        <p class="scene-title">Мои сценарии</p>
        <ul class="list">
          <li v-for="(sc, i) in custom" :key="i">
            <span class="list-text">{{ sc.label }}
              <small class="muted">{{ sc.actions.join(", ") }}</small></span>
            <button class="btn tiny danger" @click="removeCustom(i)">Удалить</button>
          </li>
          <li v-if="!custom.length" class="empty">Пока пусто</li>
        </ul>
        <input v-model="newSc.label" maxlength="40" placeholder="Название сценария" aria-label="Название сценария">
        <div>
          <label v-for="[action, text] in SCENE_ACTIONS" :key="action" class="check">
            <input type="checkbox" :checked="newSc.actions.includes(action)"
                   @change="toggleAction(newSc, action)"> {{ text }}
          </label>
        </div>
        <button class="btn" @click="saveCustom">Добавить сценарий</button>
      </div>
    </section>`,
};

const usersView = {
  setup() {
    const users = ref([]);
    const newUser = reactive({ username: "", password: "" });
    async function loadUsers() {
      if (store.role !== "admin") return;
      try { users.value = (await api("users")).users; } catch (e) { users.value = []; }
    }
    loadUsers();
    async function addUser() {
      try {
        await api("users", { username: newUser.username, password: newUser.password });
        newUser.username = ""; newUser.password = "";
        await loadUsers(); toast("Пользователь добавлен");
      } catch (e) { toast(e.message, true); }
    }
    async function removeUser(username) {
      try {
        await api("users", { action: "remove", username });
        await loadUsers(); toast("Пользователь удалён");
      } catch (e) { toast(e.message, true); }
    }
    return { store, users, newUser, addUser, removeUser };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>Пользователи</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Учётки для входа в панель; пароль выдаётся при создании.</p>
      <ul class="list">
        <li v-for="u in users" :key="u.username">
          <span class="list-text">{{ u.username }} <small class="muted">{{ u.role === 'admin' ? 'админ' : 'пользователь' }}</small></span>
          <button class="btn tiny danger" @click="removeUser(u.username)">Удалить</button>
        </li>
      </ul>
      <input v-model="newUser.username" placeholder="Логин" aria-label="Логин пользователя">
      <input v-model="newUser.password" type="password" placeholder="Пароль" aria-label="Пароль пользователя">
      <button class="btn" @click="addUser">Добавить</button>
    </section>`,
};

const calendarView = {
  setup() {
    const calendar = ref("");
    async function saveCalendar() {
      try { await api("settings", { calendar_ics: calendar.value }); calendar.value = ""; await reload(); toast("Календарь обновлён"); }
      catch (e) { toast(e.message, true); }
    }
    async function removeCalendar() {
      try { await api("settings", { calendar_ics: "" }); await reload(); toast("Календарь отключён"); }
      catch (e) { toast(e.message, true); }
    }
    return { store, calendar, saveCalendar, removeCalendar };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>Календарь</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Закрытая ссылка ICS; события на сегодня появятся в утренней сводке.</p>
      <input v-model="calendar" type="url" placeholder="https://…/calendar.ics" aria-label="Ссылка ICS">
      <div class="row">
        <button class="btn" @click="saveCalendar">Подключить</button>
        <button class="btn" @click="removeCalendar">Отключить</button>
      </div>
      <p class="muted">{{ store.snapshot?.settings?.calendar_connected ? 'Календарь подключён' : 'Календарь не подключён' }}</p>
    </section>`,
};

const diagView = {
  setup() {
    return {
      store,
      async run() {
        store.diagBusy = true;
        try { store.diag = await api("diag"); }
        catch (e) { toast(e.message, true); }
        finally { store.diagBusy = false; }
      },
    };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>Состояние</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Проверка только читает: сервисы, устройства, подключение, ошибки за сутки. Секреты не показываются.</p>
      <button class="btn primary" :disabled="store.diagBusy" @click="run">
        {{ store.diagBusy ? "Проверяю…" : "Проверить состояние" }}</button>
      <div v-if="store.diag" class="stack">
        <ul class="list">
          <li v-for="(state, name) in store.diag.services" :key="name">
            <span class="list-text">{{ name.replace('kolonka-', '') }}</span>
            <span class="badge" :class="state === 'active' ? 'ok' : 'bad'">{{ state }}</span>
          </li>
        </ul>
        <p>Устройства: пылесос {{ store.diag.vacuum && typeof store.diag.vacuum === 'object'
            ? (store.diag.vacuum.state || '?') + (store.diag.vacuum.battery != null ? ' (заряд ' + store.diag.vacuum.battery + '%)' : '')
            : (store.diag.vacuum || '—') }}; лоток: {{ store.diag.lotok || '—' }};
          Emby: {{ store.diag.emby ? 'отвечает' : 'не отвечает' }}; ТВ: {{ store.diag.tv || '—' }};
          колонка: {{ store.diag.connections ? 'подключена' : 'нет подключений' }}</p>
        <p>Модель: {{ store.diag.llm_fallback ? 'резервная (основная недоступна)' : 'основная' }};
          ошибок за сутки: {{ (store.diag.errors || []).length }}</p>
        <ul class="list errors">
          <li v-for="(e, i) in (store.diag.errors || []).slice(0, 6)" :key="i"><small>{{ e }}</small></li>
          <li v-if="!(store.diag.errors || []).length" class="empty">Ошибок за сутки не найдено</li>
        </ul>
      </div>
    </section>`,
};

const aboutView = {
  setup() {
    return {
      store, PANEL_VERSION, origin: window.location.origin,
      async logout() {
        if (!confirm("Отключить этот телефон? Нужен будет новый код.")) return;
        try {
          await api("logout", {});
          store.messages = [];
          store.screen = "chat";
          await reload();
        } catch (e) { toast(e.message, true); }
      },
    };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2>О панели</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <ul class="list">
        <li><span class="list-text">Версия веб-панели</span><span class="badge ok">{{ PANEL_VERSION }}</span></li>
        <li><span class="list-text">Адрес сервера</span><span class="muted">{{ origin }}</span></li>
        <li><span class="list-text">Android-приложение</span><span class="muted">обновляется само: меню «Ещё → О приложении»</span></li>
      </ul>
      <button class="btn danger" @click="logout">Отключить этот телефон</button>
    </section>`,
};

const SVG_CHAT = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>';
const SVG_ITEMS = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></svg>';
const SVG_TIMERS = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/></svg>';
const SVG_MORE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M5 12h.01M12 12h.01M19 12h.01"/></svg>';

const tabBar = {
  setup() {
    return {
      store,
      tabs: [
        ["chat", "Чат", SVG_CHAT],
        ["items", "Записи", SVG_ITEMS],
        ["timers", "Таймеры", SVG_TIMERS],
        ["more", "Ещё", SVG_MORE],
      ],
    };
  },
  template: `
    <nav class="tabbar">
      <button v-for="[id, label, icon] in tabs" :key="id" class="tab"
              :class="{ on: store.screen === id }" @click="store.screen = id">
        <span class="tab-icon" v-html="icon"></span><span>{{ label }}</span>
      </button>
    </nav>`,
};

const app = createApp({
  setup() {
    return { store, MAIN_SCREENS, PANEL_VERSION };
  },
  mounted() { reload(); },
  template: `
    <div class="app" :class="{ paired: store.paired }">
      <login-view v-if="!store.paired && !store.loading" />
      <p v-else-if="store.loading" class="hint center">Загрузка…</p>
      <div v-else class="shell">
        <header class="topbar">
          <div>
            <h1>Мой помощник</h1>
            <p class="muted" v-if="store.snapshot">{{ store.snapshot.location }} · {{ store.snapshot.timezone }}</p>
          </div>
          <span class="badge">v{{ PANEL_VERSION }}</span>
        </header>
        <main class="content">
          <chat-view v-if="store.screen === 'chat'" />
          <items-view v-else-if="store.screen === 'items'" />
          <timers-view v-else-if="store.screen === 'timers'" />
          <more-view v-else-if="store.screen === 'more'" />
          <plans-view v-else-if="store.screen === 'plans'" />
          <memory-view v-else-if="store.screen === 'memory'" />
          <history-view v-else-if="store.screen === 'history'" />
          <settings-view v-else-if="store.screen === 'settings'" />
<profile-view v-else-if="store.screen === 'profile'" />
<scenarios-view v-else-if="store.screen === 'scenarios'" />
<users-view v-else-if="store.screen === 'users'" />
<calendar-view v-else-if="store.screen === 'calendar'" />
          <diag-view v-else-if="store.screen === 'diag'" />
          <about-view v-else-if="store.screen === 'about'" />
        </main>
        <tab-bar v-if="MAIN_SCREENS.includes(store.screen)" />
      </div>
      <div v-if="store.message" class="toast" :class="{ err: store.isError }">{{ store.message }}</div>
    </div>`,
});

app.component("login-view", loginView);
app.component("chat-view", chatView);
app.component("items-view", itemsView);
app.component("timers-view", timersView);
app.component("more-view", moreView);
app.component("plans-view", plansView);
app.component("memory-view", memoryView);
app.component("history-view", historyView);
app.component("settings-view", settingsView);
app.component("profile-view", profileView);
app.component("scenarios-view", scenariosView);
app.component("users-view", usersView);
app.component("calendar-view", calendarView);
app.component("diag-view", diagView);
app.component("about-view", aboutView);
app.component("tab-bar", tabBar);
app.mount("#app");