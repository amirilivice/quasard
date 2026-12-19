/* Панель помощника — Vue 3 приложение. Экраны: чат, записи, таймеры, ещё
   (планы, память, история, настройки, диагностика, о приложении). */
const { createApp, reactive, ref, computed, watch, onMounted, onUnmounted, nextTick } = Vue;

const PANEL_VERSION = "3.47.0";

function freshDrafts() {
  // Только в памяти текущей сессии. Переход на другой экран не отправляет форму.
  const timers = {};
  for (const kind of ["reminder", "alarm", "timer"]) timers[kind] = { kind, label: "", due: "", dur: "" };
  return {
    items: { shopping: "", todo: "", note: "", fact: "" },
    timers, timerKind: "reminder", timerBusy: false, timerShortcut: false,
    manualScene: { label: "", actions: [], saving: false },
    scenes: {}, settings: null,
    memory: { kind: "fact", title: "", busy: false, query: "", queryId: 0 },
  };
}

const store = reactive({
  paired: false,
  loading: true,
  snapshot: null,
  screen: "home",
  scenarioFrom: "more",
  pendingNav: null,
  scEditorOpen: false,
  scDirty: false,
  dataAt: 0,
  message: "",
  isError: false,
  messages: [],
  askBusy: false,
  askElapsed: 0,
  chatDraft: "",
  chatFocusDraft: false,
  chatFailure: null,
  chatSession: 0,
  sayOut: localStorage.getItem("say_out") === "1",
  role: null,
  itemKind: "shopping",
  drafts: freshDrafts(),
  itemWriteBusy: false,
  itemNotice: "",
  itemUndo: null,
  diag: null,
  diagBusy: false,
  memEditing: 0,
  memTitle: "",
  memBody: "",
  memResults: null,
  update: null,
  error: "",
  loadError: "",
  theme: "light",
  dark: false,
  diagAt: 0,
});

// The chat component unmounts on navigation. Its request belongs to the login session.
let activeAsk = null;
function finishAsk(ask) {
  if (activeAsk !== ask) return;
  clearInterval(ask.clock);
  activeAsk = null;
  store.askBusy = false;
  store.askElapsed = 0;
}
function cancelAsk(silent = false) {
  const ask = activeAsk;
  if (!ask) return;
  finishAsk(ask);
  ask.ctrl.abort();
  if (!silent) store.messages.push({
    role: "notice", text: "Ожидание остановлено. Команда могла выполниться. Проверь результат перед повтором.",
  });
}

function resetChatSession() {
  cancelAsk(true);
  store.chatSession++;
  store.messages = [];
  store.chatDraft = "";
  store.chatFocusDraft = false;
  store.chatFailure = null;
  store.askBusy = false;
  store.drafts = freshDrafts();
  store.diag = null;
  store.diagAt = 0;
  store.diagBusy = false;
  store.snapshot = null;
  store.message = "";
  store.loadError = "";
  store.role = null;
  store.itemKind = "shopping";
  store.dataAt = 0;
  store.memResults = null;
  store.memEditing = 0;
  store.memBody = store.memTitle = "";
  store.itemWriteBusy = false;
  store.itemNotice = "";
  store.itemUndo = null;
}


const THEME_KEY = "panel_theme";
const LIGHT_MQ = window.matchMedia("(prefers-color-scheme: light)");
function applyTheme(t) {
  const mode = t === "light" || t === "dark" ? t : "system";
  const th = mode === "system" ? (LIGHT_MQ.matches ? "light" : "dark") : mode;
  document.documentElement.dataset.theme = th;
  try { localStorage.setItem(THEME_KEY, mode); } catch (e) { /* приватный режим */ }
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = th === "light" ? "#f5f6f8" : "#131519";
  const scheme = document.querySelector('meta[name="color-scheme"]');
  if (scheme) scheme.content = th === "light" ? "light" : "dark";
  store.theme = mode;
  store.dark = th === "dark";
}
LIGHT_MQ.addEventListener("change", () => { if (store.theme === "system") applyTheme("system"); });
applyTheme(localStorage.getItem(THEME_KEY) || "light");

async function api(path, body, timeoutMs = 30000, ctrl = new AbortController()) {
  const session = store.chatSession;
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  let r, d;
  try {
    r = await fetch("/assistant/" + path, {
      method: body ? "POST" : "GET",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
      credentials: "same-origin",
      signal: ctrl.signal,
    });
    try { d = await r.json(); }
    catch (e) {
      if (e.name === "AbortError" || r.ok) throw e;
      d = {};
    }
  } catch (e) {
    if (e.name === "SyntaxError") throw new Error("Сервер прислал неполный ответ.");
    if (e.name === "AbortError") throw new Error("Сервер долго не отвечает. Попробуй снова.");
    throw new Error("Нет связи с сервером. Проверь сеть и попробуй снова.");
  } finally {
    clearTimeout(timer);
  }
  if (session !== store.chatSession) throw new Error("Сеанс завершён.");
  if (!r.ok) {
    // Протухшая сессия должна возвращать на экран сопряжения, а не крутить тосты.
    if (r.status === 401 && store.paired) { resetChatSession(); store.paired = false; }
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

// Observe open lists only. A foreground reload after a write always takes priority.
let readGeneration = 0;
let readingData = 0;
function observeVisible(screens, refresh) {
  function sync() {
    if (store.paired && !document.hidden && screens.includes(store.screen)) refresh();
  }
  const clock = setInterval(sync, 12000);
  document.addEventListener("visibilitychange", sync);
  window.addEventListener("pageshow", sync);
  onUnmounted(() => {
    clearInterval(clock);
    document.removeEventListener("visibilitychange", sync);
    window.removeEventListener("pageshow", sync);
  });
  return sync;
}

function canSync() {
  return !store.itemWriteBusy && !store.itemNotice && !store.drafts.timerBusy && !store.loadError;
}

async function reload(background = false) {
  if (background && (readingData || !canSync())) return false;
  const generation = ++readGeneration;
  readingData++;
  const hadSession = store.paired;
  const session = store.chatSession;
  try {
    const snapshot = await api("data");
    if (session !== store.chatSession || generation !== readGeneration) return false;
    if (background && !canSync()) return false;
    store.snapshot = snapshot;
    store.paired = true;
    store.role = store.snapshot.role || null;
    store.error = "";
    store.loadError = "";
    store.dataAt = Math.floor(Date.now() / 1000);
    seedChat();
    return true;
  } catch (e) {
    if (generation !== readGeneration || (session !== store.chatSession && e.status !== 401)) return false;
    // На первом входе 401 — это не ошибка, а состояние «нужен логин»: тост тут лишний.
    // Сбой при живой сессии не выбрасывает на вход, а показывает блок с повтором.
    const silent = !hadSession && e.status === 401;
    if (e.status === 401) {
      store.paired = false;
      store.role = null;
      store.error = silent ? "" : e.message;
    } else {
      store.loadError = e.message;
      // Без живой сессии экрана входа нет — объясняем сбой прямо там.
      if (!hadSession) store.error = e.message;
    }
    if (!silent && !background) toast(e.message, true);
    return false;
  } finally {
    readingData--;
    if (generation === readGeneration) store.loading = false;
  }
}

async function retry() {
  const session = store.chatSession;
  store.loading = true;
  if (await reload() && session === store.chatSession && !store.itemWriteBusy) store.itemNotice = "";
}

function seedChat() {
  // Чат на каждом входе начинался пустым, хотя /data отдаёт последние реплики.
  if (store.messages.length) return;
  const rows = (store.snapshot && store.snapshot.history) || [];
  store.messages = rows.slice().reverse().map((h) => ({ role: h.role, text: h.content }));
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

// Геометрия пиктограмм задаётся здесь, без сетевых шрифтов и внешнего SVG.
const glyphs = {
  wave: "M3 10v4m4.5-9v14M12 2v20m4.5-15v10M21 9v6",
  home: "M3 10 10.7 3.5a2 2 0 0 1 2.6 0L21 10v9a2 2 0 0 1-2 2h-4v-7H9v7H5a2 2 0 0 1-2-2Z",
  chat: "M5 19 3 22v-9a9 9 0 1 1 3.1 6.8ZM8 12h.2M12 12h.2M16 12h.2",
  items: "M4 5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2ZM9 3v18m4-13h3m-3 4h3",
  timers: "M20.5 13.5a8.5 8.5 0 1 1-17 0 8.5 8.5 0 0 1 17 0ZM10 2h4m-2 3V2m6 5 2-2m-8 4v5l3 1.5",
  more: "M3 5q0-2 2-2h3q2 0 2 2v3q0 2-2 2H5q-2 0-2-2ZM14 5q0-2 2-2h3q2 0 2 2v3q0 2-2 2h-3q-2 0-2-2ZM3 16q0-2 2-2h3q2 0 2 2v3q0 2-2 2H5q-2 0-2-2ZM17.5 14v7M14 17.5h7",
  scenarios: "m13.5 2-10 12h7l-1 8 11-13H13Z",
  settings: "M3 7h3m5 0h10M3 17h10m5 0h3m-10-10a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Zm7 10a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z",
  diag: "M11 18H4q-2 0-2-2V6q0-2 2-2h14q2 0 2 2v1M6 21h5m-2-3v3m5-9q0-2 2-2h4q2 0 2 2v7q0 2-2 2h-4q-2 0-2-2Zm4 6h.01",
  profile: "M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21a8 7 0 1 1 16 0",
  about: "M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 0 1 19 0ZM12 7.3v.2M11 11h1v5h1",
  help: "M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 0 1 19 0ZM9.4 9a2.7 2.7 0 1 1 4.1 2.35c-1.6 1-1.5 1.4-1.5 2.2m0 3.4v.1",
  moon: "M20.8 14.2A9.2 9.2 0 0 1 9.8 3.1a9.2 9.2 0 1 0 11 11.1Z",
  sun: "M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0ZM12 1v2m0 18v2M1 12h2m18 0h2M4.2 4.2l1.5 1.5m12.6 12.6 1.5 1.5m0-15.6-1.5 1.5M5.7 18.3l-1.5 1.5",
  refresh: "M3 10a9 9 0 0 1 16-3l1.5 2M21 4v5h-5m5 5a9 9 0 0 1-16 3l-1.5-2M3 20v-5h5",
  right: "m9 6 6 6-6 6",
  arrow: "M3 12h17m-6-6 6 6-6 6",
  note: "M13 4H5Q3 4 3 6v13q0 2 2 2h13q2 0 2-2v-8M9 15l1-4L19 2l3 3-9 9Z",
  shopping: "M4 7h16l1 12q0 2-2 2H5q-2 0-2-2ZM8 9V6a4 4 0 0 1 8 0v3",
  todo: "M21 12v7q0 2-2 2H5q-2 0-2-2V5q0-2 2-2h11M8 11l4 4L22 4",
  plans: "M5 3h6v6H5ZM13 15h6v6h-6ZM8 9v6q0 3 3 3h2",
  calendar: "M3 7q0-2 2-2h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2ZM7 3v4m10-4v4M3 10h18m-14 5h2m4 0h2",
  history: "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v6l4 2",
  memory: "M5 21V5q0-2 2-2h10q2 0 2 2v16l-7-5Z",
  events: "M2 12h5l3-9 4 18 3-9h5",
  users: "M13 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM2 21a7 6 0 1 1 14 0m1-17a4 4 0 0 1 0 8m1 3q4 1 4 6",
  weather: "M5 12a7 7 0 0 1 13-2 5 5 0 0 1 0 10H6a4 4 0 1 1-1-8ZM14 3a5 5 0 0 1 7 6",
  maintenance: "M12 3q6 0 6 8l2 5H4l2-5q0-8 6-8ZM10 20q2 2 4 0",
};
const symbolIcon = {
  props: { name: String },
  setup() { return { glyphs }; },
  template: `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path :d="glyphs[name]" /></svg>`,
};

// Независимый от состояния устройств циферблат показывает время дома.
const stationArt = {
  props: { clock: String },
  setup(props) {
    const digits = ["75557","26227","71747","71717","55711","74717","74757","71111","75757","75717"];
    const lights = computed(() => {
      const points = [];
      let x = 0;
      for (const digit of props.clock || "") {
        if (digit === ":") {
          points.push([x, 1], [x, 3]);
          x += 2;
        } else if (digits[digit]) {
          [...digits[digit]].forEach((bits, y) => {
            for (let i = 0; i < 3; i++) if (Number(bits) & (4 >> i)) points.push([x + i, y]);
          });
          x += 4;
        }
      }
      return points;
    });
    return { lights };
  },
  template: `
    <svg class="station-art" viewBox="0 0 360 265" aria-hidden="true">
      <image href="/assistant/static/station-344.webp" width="360" height="257" y="2"/>
      <g transform="translate(137 167) scale(5.35)">
        <circle v-for="([x,y],i) in lights" :key="i" :cx="x" :cy="y" r=".37" fill="white"/>
      </g>
    </svg>`,
};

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
    <main class="welcome">
      <div class="login-art" aria-hidden="true">
        <div class="sound-rings"></div>
        <station-art/>
      </div>
      <div class="pair">
        <div class="brand"><img class="brand-icon" alt="" width="38" height="38" src="/assistant/static/kolonka-344.png"/>Колонка</div>
        <h1>Вход в панель</h1>
        <p class="muted">Учетную запись для дома создаёт администратор.</p>
        <form @submit.prevent="submit">
          <label>Логин
            <input v-model="data.username" autocomplete="username" autocapitalize="none"
                   placeholder="Логин" required aria-label="Логин">
          </label>
          <label>Пароль
            <input v-model="data.password" type="password" autocomplete="current-password"
                   placeholder="Пароль" required aria-label="Пароль">
          </label>
          <button class="btn primary" type="submit">Войти</button>
        </form>
        <p v-if="!recover"><button class="btn tiny" type="button" @click="recover = true">Забыли пароль?</button></p>
        <div v-else class="stack">
          <input v-model="recoverEmail" type="email" placeholder="Почта из профиля" aria-label="Почта">
          <button class="btn" type="button" @click="sendRecover">Отправить ссылку</button>
        </div>
        <p class="err" v-if="store.error">{{ store.error }}</p>
      </div>
    </main>`,
};

function stationLabel(state) {
  if (state === "online") return "На связи";
  if (state === "offline") return "Нет связи с колонкой";
  if (state === "ambiguous") return "Колонка не определена";
  return "Связь не проверена";
}

const homeView = {
  setup() {
    const today = ref(null);
    const todayFailed = ref(false);
    const todayLoading = ref(false);
    const todayAt = ref(0);
    const now = ref(Math.floor(Date.now() / 1000));
    // Пересчитываем ближайшее событие локально, без повторного запроса.
    let clock;
    function tick() {
      now.value = Math.floor(Date.now() / 1000);
      clock = setTimeout(tick, 60000 - Date.now() % 60000 + 20);
    }
    tick();
    onUnmounted(() => clearTimeout(clock));
    async function loadToday() {
      if (todayLoading.value) return;
      const session = store.chatSession;
      todayLoading.value = true;
      try {
        const data = await api("today");
        if (session !== store.chatSession) return;
        if (!Array.isArray(data?.timeline) || data.timeline.some(t => !t || typeof t !== "object" || Array.isArray(t))) {
          throw new Error("Сводка недоступна");
        }
        today.value = data;
        todayAt.value = now.value = Math.floor(Date.now() / 1000);
        todayFailed.value = false;
      } catch (e) {
        if (e.status === 401 || e.status === 403 || session !== store.chatSession) {
          today.value = null;
          todayAt.value = 0;
        }
        todayFailed.value = true;
      } finally { todayLoading.value = false; }
    }
    loadToday();
    observeVisible(["home"], loadToday);
    function formatter(options) {
      const timeZone = store.snapshot?.timezone || "Europe/Moscow";
      try { return new Intl.DateTimeFormat("ru-RU", { ...options, timeZone }); }
      catch { return new Intl.DateTimeFormat("ru-RU", { ...options, timeZone: "Europe/Moscow" }); }
    }
    const time = computed(() => formatter({ hour: "2-digit", minute: "2-digit" }));
    const date = computed(() => formatter({ day: "numeric", month: "short", year: "numeric" }));
    function otherDay(ts) {
      const day = date.value.format(ts * 1000);
      return day === date.value.format(now.value * 1000) ? "" : day;
    }
    function stamp(ts) {
      if (!ts) return "Время неизвестно";
      const day = otherDay(ts);
      return (day ? day + " · " : "") + time.value.format(ts * 1000);
    }
    function statusLabel(status) {
      if (status === "pending") return "ожидает";
      if (Object.prototype.hasOwnProperty.call(JOB_STATUS, status)) return JOB_STATUS[status];
      return typeof status === "string" && status.trim() ? "Статус неизвестен (" + status + ")" : "Статус неизвестен";
    }
    const entries = computed(() => (today.value?.timeline || []).map((t, i) => {
      const due = typeof t.due === "string" || typeof t.due === "number" ? Number(t.due) : 0;
      return { key: i, label: String(t.label || "").trim() || "Без названия", status: t.status,
        due: due > 0 && Number.isFinite(new Date(due * 1000).getTime()) ? due : null };
    }).sort((a, b) => (a.due || Infinity) - (b.due || Infinity)));
    const next = computed(() => entries.value.find(t => t.due > now.value && (t.status === "active" || t.status === "pending")));
    const others = computed(() => entries.value.filter(t => t !== next.value));
    const counts = computed(() => [
      ["Покупки", today.value?.shopping, "shopping"], ["Дела", today.value?.todos, "todo"],
      ["Шаги в заданиях", today.value?.steps, "plans"],
    ]);
    const extras = computed(() => [
      ["weather", "Погода", today.value?.weather, "blue"],
      ["calendar", "Календарь", today.value?.calendar, "lilac"],
      ["maintenance", "Обслуживание", today.value?.maintenance, "orange"],
    ].filter(([, , value]) => value));
    const selectedDate = ref("");
    const week = computed(() => !todayFailed.value && Array.isArray(today.value?.agenda)
      ? today.value.agenda.filter(day => day?.date && Array.isArray(day.events)) : []);
    const selectedDay = computed(() => week.value.find(day => day.date === selectedDate.value) ||
      week.value.find(day => day.events.length) || week.value[0]);
    const eventKinds = { reminder: "Напоминание", alarm: "Будильник", action: "По расписанию", plan: "Задание" };
    const dayEmpty = computed(() => today.value && !week.value[0]?.events.length && !entries.value.length &&
      !counts.value.some(([, n]) => Number(n) > 0) && !extras.value.length);
    const freshness = computed(() => {
      const at = todayAt.value ? " · данные на " + stamp(todayAt.value) : "";
      if (todayLoading.value) return "Обновляем сводку…" + at;
      if (todayFailed.value) return at ? "Не удалось обновить" + at : "Сводка недоступна";
      return "Сводка на " + stamp(todayAt.value);
    });
    const resume = computed(() => !!store.chatDraft.trim());
    function goto(target, event) {
      if (target === "newTimer") { store.drafts.timerShortcut = true; target = "timers"; }
      if (target === "notes") { store.itemKind = "note"; target = "items"; }
      if (target === "shopping" || target === "todo") { store.itemKind = target; target = "items"; }
      // Keyboard / assistive activation can move straight to the composer.
      // Pointer navigation should not force open a mobile keyboard.
      if (target === "chat" && event.detail === 0) store.chatFocusDraft = true;
      if (target === "scenarios") store.scenarioFrom = "home";
      store.screen = target;
    }
    return { stationLabel, today, todayAt, todayFailed, todayLoading, loadToday, stamp, otherDay, time, statusLabel, next, others,
      now, counts, extras, dayEmpty, freshness, resume, goto, week, selectedDate, selectedDay, eventKinds };
  },
  template: `
    <div class="home-grid">
      <section class="station" aria-labelledby="stationName">
        <div class="sound-rings" aria-hidden="true"></div>
        <div class="station-copy">
          <h2 id="stationName">Станция Мини</h2>
          <button type="button" class="station-card" @click="goto('diag', $event)">
            <span class="station-status" role="status" :data-state="todayFailed ? '' : today?.station">
              {{ stationLabel(todayFailed ? null : today?.station) }}
            </span>
            <ui-icon name="right"/>
          </button>
          <button type="button" class="home-chat" @click="goto('chat', $event)">
            <ui-icon name="wave"/>
            <span v-if="resume">Продолжить<small>Черновик разговора</small></span>
            <span v-else>Спросить колонку</span>
          </button>
        </div>
        <station-art :clock="time.format(now * 1000)" />
      </section>
      <section class="quick" aria-labelledby="quickHeading">
        <h2 id="quickHeading">Быстрые действия</h2>
        <div class="quick-grid">
          <button type="button" class="lilac" @click="goto('notes', $event)"><img class="icon" alt="" src="/assistant/static/key-note.svg" width="38" height="38"/>Заметки</button>
          <button type="button" class="orange" @click="goto('newTimer', $event)"><img class="icon" alt="" src="/assistant/static/key-timer.svg" width="38" height="38"/>Таймер</button>
          <button type="button" class="mint" data-home-scenario @click="goto('scenarios', $event)"><img class="icon" alt="" src="/assistant/static/key-scene.svg" width="38" height="38"/>Сценарии</button>
          <button type="button" class="blue" @click="goto('diag', $event)"><img class="icon" alt="" src="/assistant/static/key-device.svg" width="38" height="38"/>Устройства</button>
        </div>
      </section>
      <section class="agenda card" aria-labelledby="home-agenda">
        <header class="home-refresh">
          <div>
            <h2 id="home-agenda">Мой день</h2>
            <p class="status-strip" :class="{ 'home-error': todayFailed }" role="status">{{ freshness }}</p>
          </div>
          <button type="button" class="circle-btn" aria-label="Обновить сводку" title="Обновить сводку"
                  :aria-disabled="todayLoading" @click="loadToday"><ui-icon name="refresh"/></button>
        </header>
        <div v-if="next" class="home-lead">
          <h3>Ближайшее событие</h3>
          <div class="home-event">
            <strong class="home-time">
              <small v-if="otherDay(next.due)">{{ otherDay(next.due) }}</small>{{ time.format(next.due * 1000) }}
            </strong>
            <div class="home-subject">{{ next.label }}<small>{{ statusLabel(next.status) }}</small></div>
          </div>
        </div>
        <p v-else-if="!today" class="home-empty">{{ todayLoading ? 'Загружаем события…' : 'Нет данных о событиях.' }}</p>
        <p v-else-if="dayEmpty" class="home-empty">{{ todayFailed || otherDay(todayAt) ? 'В последней сводке планов нет.' : 'На сегодня ничего не запланировано.' }}</p>
        <p v-else-if="!others.length" class="home-empty">Событий по времени нет.</p>
        <ul v-if="others.length" class="home-events" aria-label="Другие события">
          <li v-for="t in others" :key="t.key">
            <strong>{{ stamp(t.due) }}</strong>
            <span>{{ t.label }}<small>{{ statusLabel(t.status) }}</small></span>
          </li>
        </ul>
        <details v-if="selectedDay" class="home-week">
          <summary>Ближайшие 7 дней</summary>
          <div class="week-days" role="group" aria-label="Дни расписания">
            <button type="button" v-for="d in week" :key="d.date" :aria-pressed="selectedDay.date === d.date"
                    :aria-label="d.weekday + ', ' + d.label + ', событий ' + d.events.length"
                    @click="selectedDate = d.date">
              <span>{{ d.short }}</span>
              <strong>{{ d.label.split(' ')[0] }}</strong>
              <i :class="{ marked: d.events.length }"></i>
            </button>
          </div>
          <div aria-live="polite">
            <h3>{{ selectedDay.weekday }}, {{ selectedDay.label }}</h3>
            <ul v-if="selectedDay.events.length" class="home-events">
              <li v-for="(e, i) in selectedDay.events" :key="i">
                <strong>{{ e.time }}</strong><span>{{ e.label }}<small>{{ eventKinds[e.kind] }}</small></span>
              </li>
            </ul>
            <p v-else class="home-empty">В расписании колонки на этот день пусто.</p>
          </div>
        </details>
        <button class="home-timers" type="button" @click="goto('timers', $event)">Все таймеры <ui-icon name="arrow"/></button>
      </section>
      <section class="home-records card" aria-labelledby="home-records">
        <h2 id="home-records">Списки и задания</h2>
        <button type="button" v-for="[label, n, target] in counts" :key="target"
                :data-record="target" @click="goto(target, $event)">
          <ui-icon :name="target"/>
          <span>{{ label }}</span><strong v-if="n != null">{{ n }}</strong><ui-icon name="right"/>
        </button>
      </section>
      <section v-if="extras.length" class="home-extra card" aria-labelledby="home-brief">
        <h2 id="home-brief">Сводка дома</h2>
        <div v-for="[icon, label, value, tone] in extras" :key="icon" :class="tone">
          <ui-icon :name="icon"/><div><h3>{{ label }}</h3><p>{{ value }}</p></div>
        </div>
      </section>
    </div>`,
};

const chatView = {
  setup() {
    const draft = computed({ get: () => store.chatDraft, set: (value) => { store.chatDraft = value; } });
    const input = ref(null);
    const log = ref(null);
    const awayFromLatest = ref(false);
    let observer;
    const noVoice = typeof window !== "undefined" && !("speechSynthesis" in window);
    const prompts = [
      { label: "Планы на сегодня", text: "Что у меня сегодня?" },
      { label: "Очередь ЗГПД", text: "Что дальше в очереди ЗГПД?" },
      { label: "Найти заметку", text: "Найди заметку про " },
    ];
    function atLatest(el) {
      return el.scrollHeight - el.scrollTop - el.clientHeight <= 48;
    }
    function syncLatest() {
      const current = log.value;
      awayFromLatest.value = !!current && !atLatest(current);
    }
    function followLog(force = false) {
      const current = log.value;
      if (!current) return;
      const follow = force || atLatest(current);
      nextTick(() => {
        if (log.value !== current) return;
        if (follow) current.scrollTop = current.scrollHeight;
        syncLatest();
      });
    }
    function jumpToLatest() {
      const current = log.value;
      if (!current) return;
      // Focus stays in the conversation when its temporary navigation button disappears.
      current.focus({ preventScroll: true });
      current.scrollTop = current.scrollHeight;
      syncLatest();
    }
    onMounted(() => {
      followLog(true);
      if (typeof ResizeObserver !== "undefined" && log.value) {
        observer = new ResizeObserver(syncLatest);
        observer.observe(log.value);
      }
      if (store.chatFocusDraft) {
        store.chatFocusDraft = false;
        nextTick(() => input.value?.focus());
      }
    });
    onUnmounted(() => observer?.disconnect());
    watch(() => [store.messages.length, store.chatFailure, store.askBusy], () => followLog(),
      { flush: "pre" });
    function prefill(text) {
      if (!draft.value.trim()) draft.value = text;
      nextTick(() => {
        input.value?.focus();
        if (input.value) input.value.setSelectionRange(draft.value.length, draft.value.length);
      });
    }
    async function send(failure = null) {
      const text = (failure ? failure.text : draft.value).trim();
      if (!text || store.askBusy) return;
      if (failure && failure.uncertain &&
          !confirm("Ответ не получен. Команда могла выполниться. Проверил результат и хочешь отправить повторно?")) return;
      if (!failure) {
        draft.value = "";
        store.messages.push({ role: "user", text });
      }
      const session = store.chatSession;
      store.chatFailure = null;
      store.askBusy = true;
      const ask = { ctrl: new AbortController(), sayOut: store.sayOut };
      activeAsk = ask;
      const start = performance.now();
      store.askElapsed = 0;
      ask.clock = setInterval(() => {
        if (activeAsk === ask) store.askElapsed = Math.floor((performance.now() - start) / 1000);
      }, 1000);
      followLog(true);
      try {
        const r = await api("ask", { text, say_out: ask.sayOut }, 120000, ask.ctrl);
        if (activeAsk !== ask || store.chatSession !== session) return;
        store.messages.push({ role: "assistant", text: r.answer || "Ответ пуст." });
        if (ask.sayOut && store.sayOut && !r.spoken) speak(r.answer);
      } catch (e) {
        if (activeAsk !== ask || store.chatSession !== session) return;
        store.chatFailure = { text, uncertain: !e.status || e.status >= 500, reason: e.message };
      } finally {
        finishAsk(ask);
      }
    }
    function saveSayOut() {
      try { localStorage.setItem("say_out", store.sayOut ? "1" : "0"); } catch (e) { /* приватный режим */ }
    }
    return { store, draft, input, log, noVoice, prompts, prefill, send, cancelAsk, saveSayOut,
      awayFromLatest, jumpToLatest, syncLatest };
  },
  template: `
    <section class="chat" aria-labelledby="chatTitle">
      <header class="chat-heading">
        <img class="chat-product" alt="" width="79" height="56" src="/assistant/static/station-344.webp"/>
        <div><h2 id="chatTitle">Разговор</h2><p class="muted">Станция Мини</p></div>
      </header>
      <div ref="log" id="conversationLog" class="chat-log" role="log" tabindex="0"
           aria-label="История разговора" aria-live="polite" @scroll.passive="syncLatest">
        <div v-for="(m, i) in store.messages" :key="i" class="bubble" :class="m.role">
          <span v-if="m.role !== 'notice'" class="chat-speaker">{{ m.role === 'user' ? 'Ты' : 'Колонка' }}</span>
          <div class="bubble-text">{{ m.text }}</div>
        </div>
        <div v-if="store.chatFailure" class="chat-error">
          <div><p class="err"><strong>{{ store.chatFailure.uncertain ? 'Ответ не получен' : 'Запрос не принят' }}</strong>: {{ store.chatFailure.text }}</p>
            <p class="muted">{{ store.chatFailure.uncertain ? 'Команда могла выполниться. Проверь результат перед повтором.' : store.chatFailure.reason }}</p></div>
          <button class="btn tiny" type="button" @click="send(store.chatFailure)">Повторить</button>
        </div>
        <div v-if="store.askBusy" class="bubble assistant muted" role="status">Жду ответа… <span v-if="store.askElapsed" aria-hidden="true">{{ store.askElapsed }} с</span></div>
        <p v-if="!store.messages.length && !store.askBusy" class="hint">Начни с вопроса или возьми пример ниже.</p>
      </div>
      <div v-if="awayFromLatest" class="chat-jump-row">
        <button class="btn tiny chat-jump" type="button" aria-controls="conversationLog"
                @click="jumpToLatest">К последним репликам <span aria-hidden="true">↓</span></button>
      </div>
      <details class="chat-prompts">
        <summary>Примеры команд</summary>
        <div class="row"><button v-for="p in prompts" :key="p.label" class="btn tiny" type="button" @click="prefill(p.text)">{{ p.label }}</button></div>
        <p class="muted">Пример подставляется в поле, но не отправляется за тебя.</p>
      </details>
      <form class="chat-input" @submit.prevent="send()">
        <input ref="input" v-model="draft" maxlength="1000" placeholder="Напиши…" aria-label="Вопрос или команда" autocomplete="off">
        <button v-if="store.askBusy" class="btn" type="button" @click="cancelAsk()">Не ждать</button>
        <button v-else class="btn primary" type="submit" :disabled="!draft.trim()">Спросить</button>
      </form>
      <label class="check chat-voice"><input type="checkbox" v-model="store.sayOut" @change="saveSayOut"> Озвучивать ответы</label>
      <p v-if="noVoice" class="hint">Браузер не умеет озвучивать ответы — они будут только текстом.</p>
    </section>`,
};

const itemsView = {
  setup() {
    const title = computed({
      get: () => store.drafts.items[store.itemKind],
      set: (value) => { store.drafts.items[store.itemKind] = value; },
    });
    const retryBusy = ref(false);
    const itemRefresh = ref(null);
    const itemUndoButton = ref(null);
    const entry = ref(null);
    const checklist = computed(() => store.itemKind === "shopping" || store.itemKind === "todo");
    const query = ref("");
    const reading = ref(null);
    const noteDialog = ref(null);
    const edit = ref(null);
    const editBusy = ref(false);
    const editMessage = ref("");
    const editConflict = ref(false);
    const latestNote = ref(null);
    const compareBusy = ref(false);
    const compareMessage = ref("");
    const readerStatus = ref("");
    const noteSearch = ref(null);
    let noteOpener = null;
    function items() {
      return ((store.snapshot && store.snapshot.items) || []).filter((i) => i.kind === store.itemKind);
    }
    function norm(s) {
      return String(s || "").toLowerCase().replace(/ё/g, "е").replace(/\s+/g, " ").trim();
    }
    function matches(it) {
      const q = norm(query.value);
      if (!q || store.itemKind !== "note") return true;
      return norm(it.title).includes(q) || norm(it.value).includes(q);
    }
    function filtered() {
      return items().filter(matches);
    }
    function escChar(ch) {
      if (ch === "ё" || ch === "е") return "[ёе]";
      return ch.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    }
    function highlightRe() {
      const parts = query.value.trim().split(/\s+/).filter(Boolean);
      if (!parts.length) return null;
      return new RegExp(parts.map((w) => w.split("").map(escChar).join("")).join("\\s+"), "gi");
    }
    // Разбиение на сегменты для безопасной подсветки: текст остаётся текстом, HTML не вставляется.
    function segments(text) {
      const raw = String(text || "");
      const re = highlightRe();
      if (!re) return [{ text: raw, match: false }];
      const rx = new RegExp(re.source, "gi");
      const out = [];
      let last = 0;
      let m;
      while ((m = rx.exec(raw)) !== null) {
        if (m.index > last) out.push({ text: raw.slice(last, m.index), match: false });
        out.push({ text: m[0], match: true });
        last = rx.lastIndex;
        if (m.index === rx.lastIndex) rx.lastIndex += 1;
      }
      if (last < raw.length) out.push({ text: raw.slice(last), match: false });
      return out.length ? out : [{ text: raw, match: false }];
    }
    function noteBody(it) {
      const value = String(it.value || "");
      return value.trim() === String(it.title || "").trim() ? "" : value;
    }
    function notePreview(it) {
      const value = noteBody(it);
      if (value.length <= 180) return value;
      const match = highlightRe()?.exec(value);
      let from = match ? Math.max(0, match.index - 35) : 0;
      if (from && match) {
        const boundary = value.slice(from, match.index).search(/\s/);
        if (boundary >= 0) from += boundary + 1;
      }
      const till = Math.min(value.length, Math.max(from + 180, match ? match.index + match[0].length + 30 : 0));
      return (from ? "…" : "") + value.slice(from, till).trim() + (till < value.length ? "…" : "");
    }
    function openNote(it, button) {
      noteOpener = button;
      reading.value = it;
      edit.value = null;
      editMessage.value = "";
      readerStatus.value = "";
      nextTick(() => noteDialog.value?.showModal());
    }
    function canDiscardNote() {
      if (editBusy.value) return false;
      const e = edit.value;
      if (!e || (e.title === e.originalTitle && e.value === e.originalValue)) return true;
      return confirm("Закрыть черновик заметки без сохранения?");
    }
    function closeNote() {
      if (canDiscardNote()) noteDialog.value?.close();
    }
    function clearEditConflict() {
      editConflict.value = false; latestNote.value = null; compareMessage.value = "";
    }
    function startNoteEdit() {
      const current = reading.value;
      if (!current?.revision) return;
      const title = String(current.title || "");
      const value = String(current.value || "");
      edit.value = { title, value, originalTitle: title, originalValue: value,
                     titleOnly: !value.trim(), id: current.id, revision: current.revision };
      editMessage.value = "";
      readerStatus.value = "";
      clearEditConflict();
      nextTick(() => noteDialog.value?.querySelector("textarea, input")?.focus());
    }
    function endNoteEdit() {
      if (!canDiscardNote()) return;
      edit.value = null;
      editMessage.value = "";
      nextTick(() => noteDialog.value?.querySelector(".note-edit-btn")?.focus());
    }
    async function saveNote() {
      if (editBusy.value || !edit.value) return;
      const e = edit.value;
      if (editConflict.value) return;
      const title = e.title.trim();
      if (!title) { editMessage.value = "Введите текст заметки."; return; }
      editBusy.value = true;
      editMessage.value = "";
      try {
        const updated = await api("note/edit", { id: e.id, revision: e.revision, title, value: e.value });
        reading.value = { ...reading.value, title, value: e.value, revision: updated.revision };
        edit.value = null;
        readerStatus.value = "Изменения сохранены";
        nextTick(() => noteDialog.value?.querySelector(".note-edit-btn")?.focus());
        await reload();
      } catch (e) {
        editConflict.value = e.status === 409;
        editMessage.value = editConflict.value
          ? "Заметка изменилась в другом месте. Черновик остался здесь; текст не перезаписан."
          : e.message;
      } finally { editBusy.value = false; }
    }
    async function compareNote() {
      const current = edit.value;
      if (!current || compareBusy.value || !editConflict.value) return;
      compareBusy.value = true; compareMessage.value = "";
      try {
        const snap = await api("data");
        if (edit.value !== current) return;
        latestNote.value = snap.items?.find((i) => i.id === current.id && i.kind === "note") || null;
        if (!latestNote.value) compareMessage.value = "Заметка больше не доступна. Черновик не изменён.";
      } catch (e) {
        if (edit.value === current) compareMessage.value = e.message;
      } finally { compareBusy.value = false; }
    }
    function useLatestAsBase() {
      if (!edit.value || !latestNote.value) return;
      if (!confirm("Заменить черновик актуальной версией заметки?")) return;
      reading.value = latestNote.value;
      startNoteEdit();
    }
    function restoreNoteFocus() {
      reading.value = null;
      const button = noteOpener;
      noteOpener = null;
      edit.value = null;
      nextTick(() => { if (button?.isConnected) button.focus(); else noteSearch.value?.focus(); });
    }
    async function copyNote() {
      if (!reading.value) return;
      try {
        await navigator.clipboard.writeText(noteBody(reading.value).trim() ? noteBody(reading.value) : reading.value.title);
        readerStatus.value = "Текст заметки скопирован";
      } catch {
        readerStatus.value = "Не удалось скопировать. Текст можно выделить вручную.";
      }
    }
    function switchKind(kind) {
      store.itemKind = kind;
      query.value = "";
    }
    const emptyText = computed(() => {
      if (!store.snapshot) {
        return store.loadError ? "Сервер недоступен: записи не загружены." : "Загрузка…";
      }
      if (store.itemKind === "note" && norm(query.value) && !filtered().length) {
        return "Ничего не найдено по запросу «" + query.value.trim() + "»";
      }
      if (store.itemNotice || store.loadError) return "Не удалось проверить актуальный список.";
      if (store.itemKind === "shopping") return "Список покупок пуст";
      if (store.itemKind === "todo") return "Открытых дел нет";
      return "Пусто";
    });
    async function refreshItems() {
      if (store.itemWriteBusy || retryBusy.value) return;
      const session = store.chatSession;
      retryBusy.value = true;
      try {
        if (await reload() && session === store.chatSession) {
          store.itemNotice = "";
          await nextTick();
          if (store.screen === "items" && document.activeElement === document.body) entry.value?.focus();
        }
      } finally { retryBusy.value = false; }
    }
    const blocked = computed(() => store.itemWriteBusy || retryBusy.value || !!store.itemNotice || !!store.loadError);
    function offerUndo(receipt, payload, title) {
      const seconds = Number(receipt?.seconds);
      if (receipt?.id !== payload.id || !/^[A-Za-z0-9_-]{32}$/.test(receipt?.token || "")
          || !Number.isFinite(seconds) || seconds <= 0 || seconds > 90) return;
      const expiresAt = Date.now() + seconds * 1000;
      const token = receipt.token;
      store.itemUndo = { id: receipt.id, token, title, expiresAt };
      setTimeout(() => {
        if (store.itemUndo?.token === token) store.itemUndo = null;
      }, seconds * 1000);
    }
    async function mutateItem(payload, draft, undoTitle, path = "item") {
      if (blocked.value) return;
      const session = store.chatSession;
      store.itemWriteBusy = true;
      try {
        const response = await api(path, payload);
        if (session !== store.chatSession) return;
        if (response.ok !== true) throw new Error("Сервер не подтвердил изменение.");
        if (path === "item/undo") {
          store.itemUndo = null;
          toast("Запись возвращена в список");
        } else if (undoTitle) {
          store.itemUndo = null;
          offerUndo(response.undo, payload, undoTitle);
        }
        if (draft !== undefined && store.drafts.items[payload.kind] === draft) store.drafts.items[payload.kind] = "";
        if (!(await reload()) && session === store.chatSession) store.itemNotice = "stale";
      } catch (e) {
        if (session === store.chatSession) {
          if (path === "item/undo" && e.status === 409) {
            store.itemUndo = null;
            toast("Отмена больше недоступна", true);
          } else store.itemNotice = "uncertain";
        }
      } finally {
        if (session === store.chatSession) {
          store.itemWriteBusy = false;
          await nextTick();
          if (store.screen === "items" && document.activeElement === document.body) {
            (store.itemNotice && itemRefresh.value ? itemRefresh.value
              : itemUndoButton.value || entry.value)?.focus();
          }
        }
      }
    }
    function add() {
      if (!title.value.trim()) return;
      return mutateItem({ kind: store.itemKind, title: title.value }, title.value);
    }
    function act(it, action) {
      if (blocked.value || !it || !it.id) return;
      if (action === "delete" && !confirm("Удалить запись?\n«" + it.title + "»")) return;
      if (action === "done" && checklist.value) {
        return mutateItem({ action, id: it.id, want_undo: true }, undefined, it.title);
      }
      return mutateItem({ action, id: it.id });
    }
    function undoItem() {
      const item = store.itemUndo;
      if (!item || blocked.value) return;
      if (item.expiresAt <= Date.now()) { store.itemUndo = null; return; }
      return mutateItem({ id: item.id, token: item.token }, undefined, undefined, "item/undo");
    }
    return { store, ITEM_KINDS, title, query, items, filtered, segments, emptyText, switchKind, add, act,
             blocked, retryBusy, refreshItems, itemRefresh, itemUndoButton, entry, checklist, undoItem,
             reading, noteDialog, noteBody, notePreview, openNote, closeNote, restoreNoteFocus, copyNote,
             noteSearch, edit, editBusy, editMessage, editConflict, latestNote, compareBusy, compareMessage,
             readerStatus, startNoteEdit, endNoteEdit, saveNote, compareNote, useLatestAsBase };
  },
  template: `
    <section class="card records-page" :class="{ 'notes-page': store.itemKind === 'note' }">
      <h2><ui-icon name="items"/>Записи</h2>
      <div class="chips">
        <button v-for="(label, kind) in ITEM_KINDS" :key="kind"
                class="chip" :class="{ on: store.itemKind === kind }"
                :aria-pressed="store.itemKind === kind"
                @click="switchKind(kind)"><ui-icon :name="kind === 'fact' ? 'memory' : kind"/>{{ label }}</button>
      </div>
      <div v-if="store.itemKind === 'note'" class="row search-row">
        <input ref="noteSearch" v-model="query" type="search" maxlength="200" placeholder="Поиск по заметкам"
               aria-label="Поиск по заметкам">
        <button v-if="query" class="btn tiny" type="button"
                aria-label="Очистить поиск по заметкам" @click="query = ''">Очистить</button>
      </div>
      <form class="row" @submit.prevent="add">
        <input ref="entry" v-model="title" maxlength="1000" placeholder="Новая запись" aria-label="Новая запись">
        <button class="btn primary" type="submit" :disabled="blocked">Добавить</button>
      </form>
      <p v-if="store.itemWriteBusy" class="muted" role="status">Сохраняю изменение…</p>
      <div v-if="store.itemNotice" class="record-notice">
        <p role="status">{{ store.itemNotice === 'uncertain'
          ? 'Не удалось подтвердить изменение. Обнови список перед повтором.'
          : 'Изменение принято, но список не обновился.' }}</p>
        <button ref="itemRefresh" class="btn tiny" type="button" :disabled="retryBusy"
                @click="refreshItems">Обновить список</button>
      </div>
      <div v-if="store.itemUndo && checklist" class="record-notice record-undo">
        <p role="status">Отмечено готовым: <strong>{{ store.itemUndo.title }}</strong></p>
        <button ref="itemUndoButton" class="btn tiny" type="button" :disabled="blocked" @click="undoItem">Вернуть в список</button>
      </div>
      <ul class="list" :class="{ 'notes-list': store.itemKind === 'note' }">
        <li v-for="it in filtered()" :key="it.id" :class="{ 'note-card': store.itemKind === 'note' }">
          <span class="list-text" :class="{ done: it.done }">
            <strong v-if="store.itemKind === 'note'" class="note-title"><span v-for="(seg, si) in segments(it.title)" :key="si" :class="{ hl: seg.match }">{{ seg.text }}</span></strong>
            <span v-else v-for="(seg, si) in segments(it.title)" :key="si" :class="{ hl: seg.match }">{{ seg.text }}</span>
            <small v-if="store.itemKind === 'note' && noteBody(it).trim()" class="note-preview muted"><span v-for="(seg, si) in segments(notePreview(it))" :key="si" :class="{ hl: seg.match }">{{ seg.text }}</span></small>
          </span>
          <span class="list-actions">
            <button v-if="store.itemKind === 'note'" class="btn tiny" type="button" @click="openNote(it, $event.currentTarget)">Открыть</button>
            <button v-if="checklist && !it.done" type="button"
                    class="btn tiny" :disabled="blocked" :aria-label="'Отметить готовым: ' + it.title"
                    @click="act(it, 'done')">Готово</button>
            <button class="btn tiny danger" type="button" :disabled="blocked"
                    :class="{ 'note-delete': store.itemKind === 'note' }" :aria-label="'Удалить: ' + it.title"
                    @click="act(it, 'delete')">Удалить</button>
          </span>
        </li>
        <li v-if="!filtered().length" class="empty">{{ emptyText }}</li>
      </ul>
      <dialog ref="noteDialog" class="note-dialog" v-if="reading" aria-labelledby="noteDialogTitle"
              @close="restoreNoteFocus" @cancel.prevent="closeNote">
        <h3 id="noteDialogTitle">{{ edit ? 'Редактировать заметку' : (reading.title || 'Заметка') }}</h3>
        <form v-if="edit" class="note-edit-form" @submit.prevent="saveNote">
          <label v-if="!edit.titleOnly">Заголовок
            <input v-model="edit.title" maxlength="1000" :disabled="editBusy">
          </label>
          <label v-if="edit.titleOnly">Текст заметки
            <textarea v-model="edit.title" maxlength="1000" rows="5" :disabled="editBusy"></textarea>
          </label>
          <label v-else>Текст заметки
            <textarea v-model="edit.value" maxlength="4000" rows="5" :disabled="editBusy"></textarea>
          </label>
          <p v-if="editMessage" class="note-edit-error" role="alert">{{ editMessage }}</p>
          <div class="note-conflict" v-if="editConflict">
            <button type="button" class="btn tiny" :disabled="compareBusy" @click="compareNote">Показать актуальную версию</button>
            <p v-if="compareMessage" role="status" class="muted">{{ compareMessage }}</p>
            <div v-if="latestNote" class="note-conflict-version">
              <strong>Актуальная версия</strong>
              <p v-if="noteBody(latestNote).trim()" class="muted">{{ latestNote.title }}</p>
              <div class="note-full" tabindex="0" aria-label="Актуальный текст">{{ noteBody(latestNote).trim() ? noteBody(latestNote) : latestNote.title }}</div>
              <button type="button" class="btn tiny" @click="useLatestAsBase">Заменить черновик актуальным</button>
            </div>
          </div>
          <footer class="note-dialog-actions">
            <button class="btn tiny" type="button" :disabled="editBusy" @click="endNoteEdit">Назад</button>
            <button class="btn primary" type="submit" :disabled="editBusy || editConflict">{{ editBusy ? 'Сохраняю…' : 'Сохранить' }}</button>
          </footer>
        </form>
        <template v-else>
          <div class="note-full" tabindex="0" aria-label="Текст заметки">{{ noteBody(reading).trim() ? noteBody(reading) : reading.title }}</div>
          <p v-if="readerStatus" class="note-reader-status muted" role="status">{{ readerStatus }}</p>
          <footer class="note-dialog-actions">
            <button class="btn tiny" type="button" @click="copyNote">Копировать</button>
            <button v-if="reading.revision" class="btn tiny note-edit-btn" type="button" @click="startNoteEdit">Изменить</button>
            <button class="btn primary" type="button" autofocus @click="closeNote">Закрыть</button>
          </footer>
        </template>
      </dialog>
    </section>`,
};

// Длительность таймера: «30 сек», «15 мин», «1 ч 30 мин», голое число — минуты. Секунды или null.
function parseDuration(raw) {
  const t = String(raw || "").trim().toLowerCase().replace(/,/g, ".").replace(/\s+/g, " ");
  if (!t) return null;
  const re = /(\d+(?:\.\d+)?)\s*(секунд[а-яё]*|минут[а-яё]*|час[а-яё]*|сек|мин|с|м|ч)?/g;
  let total = 0, count = 0, covered = 0, bare = false, m;
  while ((m = re.exec(t)) !== null) {
    if (t.slice(covered, m.index).trim() !== "") return null;
    covered = m.index + m[0].length;
    if (!m[2]) {
      if (count !== 0 || bare) return null;
      bare = true;
      total += parseFloat(m[1]) * 60;
    } else if (m[2][0] === "с") total += parseFloat(m[1]);
    else if (m[2][0] === "м") total += parseFloat(m[1]) * 60;
    else total += parseFloat(m[1]) * 3600;
    count++;
  }
  if (!count || covered !== t.length) return null;
  return Math.round(total);
}

const KIND_FORMS = {
  reminder: { labelCaption: "О чём напомнить", timeCaption: "Когда", mode: "datetime" },
  alarm: { labelCaption: "Название", timeCaption: "Во сколько", mode: "datetime" },
  timer: { labelCaption: "Название", timeCaption: "На сколько", mode: "duration",
           placeholder: "30 сек, 15 мин или 1 ч 30 мин" },
};

const timersView = {
  setup() {
    const drafts = store.drafts;
    const shortcut = drafts.timerShortcut;
    drafts.timerShortcut = false;
    if (shortcut) drafts.timerKind = "timer";
    const form = computed(() => drafts.timers[drafts.timerKind]);
    const errs = reactive({ label: "", time: "" });
    const busy = computed(() => drafts.timerBusy);
    const current = computed(() => KIND_FORMS[drafts.timerKind] || KIND_FORMS.reminder);
    const formHeading = ref(null);
    const list = computed(() => (store.snapshot?.jobs || []).slice()
      .sort((a, b) => (Number(a.due) || Infinity) - (Number(b.due) || Infinity)));
    const kinds = new Map([["timer", "Таймер"], ["alarm", "Будильник"],
      ["reminder", "Напоминание"], ["action", "По расписанию"]]);
    function kindLabel(j) { return kinds.get(j.kind) || "Задание"; }
    function statusLabel(j) {
      return (j.status === "pending" ? "ожидает" : JOB_STATUS[j.status]) || "статус неизвестен";
    }
    const jobDate = new Intl.DateTimeFormat("ru-RU", {
      timeZone: "Europe/Moscow", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
    });
    function date(ts) {
      const dt = new Date(Number(ts) * 1000);
      return Number(ts) > 0 && Number.isFinite(dt.getTime()) ? dt : null;
    }
    const yearAt = new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow", year: "numeric" });
    function fmt(ts) {
      const dt = date(ts);
      if (!dt) return "Время неизвестно";
      const stamp = jobDate.format(dt);
      return yearAt.format(dt) === yearAt.format(new Date()) ? stamp : stamp + " · " + yearAt.format(dt);
    }
    function iso(ts) { const dt = date(ts); return dt ? dt.toISOString() : undefined; }
    function goToForm() {
      formHeading.value?.scrollIntoView({ block: "start" });
      formHeading.value?.focus({ preventScroll: true });
    }
    onMounted(() => shortcut ? goToForm() : window.scrollTo(0, 0));
    function pickKind(kind) {
      drafts.timerKind = kind;
      errs.label = ""; errs.time = "";
    }
    async function add() {
      if (busy.value) return;
      errs.label = ""; errs.time = "";
      const k = current.value;
      const target = form.value;
      const submitted = { ...target };
      if (!submitted.label.trim()) {
        errs.label = submitted.kind === "reminder" ? "Напиши, о чём напомнить" : "Напиши название";
        return;
      }
      let due;
      if (k.mode === "duration") {
        const secs = parseDuration(submitted.dur);
        if (!secs || secs <= 0) {
          errs.time = "Укажи длительность, например 15 мин или 1 ч 30 мин";
          return;
        }
        due = Date.now() / 1000 + secs;
      } else {
        if (!submitted.due) {
          errs.time = "Выбери дату и время";
          return;
        }
        due = new Date(submitted.due + ":00+03:00").getTime() / 1000;
      }
      drafts.timerBusy = true;
      try {
        await api("job", { kind: submitted.kind, label: submitted.label, due });
        if (drafts !== store.drafts) return;
        const unchanged = Object.keys(submitted).every((key) => target[key] === submitted[key]);
        if (unchanged) Object.assign(target, { label: "", due: "", dur: "" });
        toast(unchanged ? "Сохранено" : "Сохранено. Новые правки остались в черновике.");
        await reload();
      } catch (e) { if (drafts === store.drafts) toast(e.message, true); }
      finally { drafts.timerBusy = false; }
    }
    async function cancel(job) {
      if (!confirm("Отменить «" + (job.label || kindLabel(job)) + "»?")) return;
      try { await api("job", { action: "cancel", id: job.id }); await reload(); }
      catch (e) { toast(e.message, true); }
    }
    const SHORT_DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"];
    function repeat(days) {
      const set = [...new Set(days || [])].sort((a, b) => a - b);
      if (!set.length) return "";
      if (set.length === 7) return "каждый день";
      if (set.join() === "0,1,2,3,4") return "по будням";
      if (set.join() === "5,6") return "по выходным";
      return "повтор: " + set.map((d) => SHORT_DAYS[d]).join(", ");
    }
    return { store, form, errs, busy, current, pickKind, fmt, iso, add, cancel, repeat,
      list, kindLabel, statusLabel, formHeading, goToForm };
  },
  template: `
    <section class="timers-page" aria-labelledby="timers-title">
      <header class="card timers-heading">
        <div><h2 id="timers-title"><ui-icon name="timers"/>Таймеры и напоминания</h2>
          <p class="muted">Таймеры, будильники и дела по расписанию.</p>
        </div>
        <button class="btn primary" type="button" @click="goToForm">Создать</button>
      </header>
      <div class="timers-grid">
        <section class="card timer-agenda" aria-labelledby="timer-agenda-title">
          <div class="timer-agenda-head"><h3 id="timer-agenda-title">Запланировано</h3>
            <span class="muted" v-if="store.snapshot">Время московское</span>
          </div>
          <p v-if="store.loadError && store.snapshot" class="muted timer-state" role="status">Не удалось обновить. Показаны последние загруженные данные.</p>
          <p v-if="!store.snapshot" class="muted timer-state" role="status">{{ store.loadError ? 'Расписание недоступно.' : 'Загружаем расписание…' }}</p>
          <ul v-else class="list timer-agenda-list">
            <li v-for="j in list" :key="j.id" class="timer-entry">
              <div class="timer-entry-top">
                <span class="timer-tag">{{ kindLabel(j) }}</span>
                <span class="timer-entry-status muted">{{ statusLabel(j) }}</span>
              </div>
              <strong class="timer-caption">{{ j.label || 'Без названия' }}</strong>
              <div class="timer-entry-meta">
                <time :datetime="iso(j.due)">{{ fmt(j.due) }}</time>
                <span v-if="repeat(j.recurrence)" class="muted timer-repeat"> · {{ repeat(j.recurrence) }}</span>
                <button class="btn tiny timer-cancel" type="button" :aria-label="'Отменить: ' + (j.label || kindLabel(j))" @click="cancel(j)">Отменить</button>
              </div>
            </li>
            <li v-if="!list.length" class="empty timer-state">{{ store.loadError ? 'Последний загруженный список был пуст.' : 'Активных нет' }}</li>
          </ul>
        </section>
        <section class="card timer-form-panel" aria-labelledby="timer-form-title">
          <h3 id="timer-form-title" tabindex="-1" ref="formHeading">Создать событие</h3>
      <form class="stack" @submit.prevent="add">
        <div class="chips timer-form-kinds" role="group" aria-label="Тип события">
          <button class="chip" type="button" :class="{ on: form.kind === 'reminder' }" :aria-pressed="form.kind === 'reminder'" @click="pickKind('reminder')">Напоминание</button>
          <button class="chip" type="button" :class="{ on: form.kind === 'alarm' }" :aria-pressed="form.kind === 'alarm'" @click="pickKind('alarm')">Будильник</button>
          <button class="chip" type="button" :class="{ on: form.kind === 'timer' }" :aria-pressed="form.kind === 'timer'" @click="pickKind('timer')">Таймер</button>
        </div>
        <div class="fieldcol">
          <span class="hint">{{ current.labelCaption }}</span>
          <input v-model="form.label" maxlength="500" :placeholder="current.labelCaption" :aria-label="current.labelCaption"
                 @input="errs.label = ''">
          <small v-if="errs.label" class="err" role="alert">{{ errs.label }}</small>
        </div>
        <div class="row timer-form-time">
          <div class="fieldcol">
            <span class="hint">{{ current.timeCaption }}</span>
            <input v-if="current.mode === 'duration'" type="text" v-model="form.dur"
                   :placeholder="current.placeholder" :aria-label="current.timeCaption" @input="errs.time = ''">
            <input v-else type="datetime-local" v-model="form.due" :aria-label="current.timeCaption" @input="errs.time = ''">
            <small v-if="errs.time" class="err" role="alert">{{ errs.time }}</small>
          </div>
          <button class="btn primary" type="submit" :disabled="busy">Сохранить</button>
        </div>
      </form>
        </section>
      </div>
    </section>`,
};

const moreView = {
  setup() {
    onMounted(() => window.scrollTo(0, 0));
    return { store };
  },
  template: `
    <section class="more-page" aria-labelledby="more-page-title">
      <header class="card more-heading"><h2 id="more-page-title"><ui-icon name="more"/>Ещё</h2>
        <p class="muted">Управление домом, память, поддержка и настройки.</p>
      </header>
      <div class="more-grid">
        <section class="card more-group" aria-labelledby="more-home">
          <h3 id="more-home">Управление домом</h3>
          <div class="menu">
          <button class="menu-item" type="button" data-more-dest="scenarios" @click="store.scenarioFrom = 'more'; store.screen = 'scenarios'"><ui-icon name="scenarios"/><span>Сценарии</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="plans" @click="store.screen = 'plans'"><ui-icon name="plans"/><span>Составные задания</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="events" @click="store.screen = 'events'"><ui-icon name="events"/><span>Журнал дома</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="calendar" @click="store.screen = 'calendar'"><ui-icon name="calendar"/><span>Календарь</span><span class="more-arrow" aria-hidden="true">›</span></button>
          </div>
        </section>
        <section class="card more-group" aria-labelledby="more-voice">
          <h3 id="more-voice">Разговор и память</h3>
          <div class="menu">
          <button class="menu-item" type="button" data-more-dest="history" @click="store.screen = 'history'"><ui-icon name="history"/><span>История разговора</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="memory" @click="store.screen = 'memory'"><ui-icon name="memory"/><span>Долговременная память</span><span class="more-arrow" aria-hidden="true">›</span></button>
          </div>
        </section>
        <section class="card more-group" aria-labelledby="more-support">
          <h3 id="more-support">Справка и диагностика</h3>
          <div class="menu">
          <button class="menu-item" type="button" data-more-dest="help" @click="store.screen = 'help'"><ui-icon name="help"/><span>Справка</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="diag" @click="store.screen = 'diag'"><ui-icon name="diag"/><span>Состояние сервера</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="about" @click="store.screen = 'about'"><ui-icon name="about"/><span>О панели</span><span class="more-arrow" aria-hidden="true">›</span></button>
          </div>
        </section>
        <section class="card more-group" aria-labelledby="more-account">
          <h3 id="more-account">Аккаунт и настройки</h3>
          <div class="menu">
          <button class="menu-item" type="button" data-more-dest="settings" @click="store.screen = 'settings'"><ui-icon name="settings"/><span>Настройки</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="profile" @click="store.screen = 'profile'"><ui-icon name="profile"/><span>Профиль</span><span class="more-arrow" aria-hidden="true">›</span></button>
          <button class="menu-item" type="button" data-more-dest="users" v-if="store.role === 'admin'" @click="store.screen = 'users'"><ui-icon name="users"/><span>Пользователи</span><span class="more-arrow" aria-hidden="true">›</span></button>
          </div>
        </section>
      </div>
    </section>`,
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
      if (!confirm("Отменить составное задание целиком?")) return;
      try { await api("plan", { action: "cancel_plan", id }); await reload(); }
      catch (e) { toast(e.message, true); }
    },
    async cancelStep(planId, stepId) {
      if (!confirm("Отменить этот шаг задания?")) return;
      try { await api("plan", { action: "cancel_step", step_id: stepId }); await reload(); }
      catch (e) { toast(e.message, true); }
    },
  },
};

const memoryView = {
  setup() {
    const form = store.drafts.memory;
    const search = computed({ get: () => form.query, set: (query) => { form.query = query; } });
    async function add() {
      if (form.busy || !form.title.trim()) return;
      const { kind, title } = form;
      form.busy = true;
      try {
        await api("memory", { action: "add", kind, title });
        if (form !== store.drafts.memory) return;
        if (form.title === title && form.kind === kind) form.title = "";
        await reload();
        toast("Записано");
      } catch (e) { if (form === store.drafts.memory) toast(e.message, true); }
      finally { form.busy = false; }
    }
    async function find() {
      const id = ++form.queryId;
      try {
        const r = await api("memory", { action: "search", query: search.value });
        if (form === store.drafts.memory && id === form.queryId) store.memResults = r.results;
      } catch (e) { if (form === store.drafts.memory) toast(e.message, true); }
    }
    function startEdit(m) {
      store.memEditing = m.id; store.memTitle = m.title; store.memBody = m.body || "";
    }
    async function saveEdit(id) {
      if (form.busy) return;
      form.busy = true;
      try {
        await api("memory", { action: "update", id, title: store.memTitle, body: store.memBody });
        store.memEditing = 0; await reload(); toast("Записи обновлены");
      } catch (e) { toast(e.message, true); }
      finally { form.busy = false; }
    }
    async function del(id) {
      if (!confirm("Удалить запись из памяти?")) return;
      try { await api("memory", { action: "delete", id }); await reload(); }
      catch (e) { toast(e.message, true); }
    }
    async function rebuild() {
      if (form.busy) return;
      form.busy = true;
      try {
        const r = await api("memory", { action: "rebuild" }, 120000);
        toast(r.report && r.report.reason ? r.report.reason
          : "Индекс перестроен: записей " + (r.report ? r.report.rows : 0));
      } catch (e) { toast(e.message, true); }
      finally { form.busy = false; }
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
        <button class="btn primary" type="submit" :disabled="form.busy">Добавить</button>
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
  setup() {
    const query = ref("");
    const role = ref("");
    const busy = ref(false);
    const searchField = ref(null);
    const norm = (value) => String(value || "").toLowerCase().replace(/ё/g, "е").replace(/\s+/g, " ").trim();
    const rows = computed(() => store.snapshot?.history || []);
    const filtered = computed(() => rows.value.filter(h =>
      (!role.value || h.role === role.value) && norm(h.content).includes(norm(query.value))));
    const fmtDay = new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow",
      day: "numeric", month: "long", year: "numeric" });
    function fmt(ts) {
      const d = new Date(Number(ts) * 1000);
      return Number(ts) > 0 && Number.isFinite(d.getTime()) ? d.toLocaleTimeString("ru-RU", {
        timeZone: "Europe/Moscow", hour: "2-digit", minute: "2-digit" }) : "Время неизвестно";
    }
    const groups = computed(() => {
      const byDay = new Map();
      for (const h of filtered.value) {
        const d = new Date(Number(h.created) * 1000);
        const label = Number(h.created) > 0 && Number.isFinite(d.getTime()) ? fmtDay.format(d) : "Без даты";
        if (!byDay.has(label)) byDay.set(label, []);
        byDay.get(label).push(h);
      }
      return [...byDay];
    });
    function clearSearch() {
      query.value = "";
      searchField.value?.focus();
    }
    async function clear() {
      if (busy.value || !confirm("Очистить историю разговоров?")) return;
      busy.value = true;
      try { await api("history", { action: "clear" }); await reload(); toast("История очищена"); }
      catch (e) { toast(e.message, true); }
      finally { busy.value = false; }
    }
    onMounted(() => window.scrollTo(0, 0));
    return { store, fmt, query, role, busy, searchField, rows, filtered, groups, clearSearch, clear };
  },
  template: `
    <section class="card history-page" aria-labelledby="history-title">
      <div class="card-head history-heading"><h2 id="history-title">История разговора</h2>
        <button class="btn tiny" type="button" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Последние 20 реплик. В приватном режиме история не сохраняется.</p>
      <p v-if="store.loadError && store.snapshot" class="muted" role="status">Не удалось обновить. Показаны последние загруженные реплики.</p>
      <template v-if="rows.length">
        <div class="history-search">
          <input ref="searchField" v-model="query" type="search" maxlength="160" placeholder="Найти в истории" aria-label="Поиск по истории">
          <button v-if="query" class="btn tiny" type="button" @click="clearSearch">Очистить поиск</button>
        </div>
        <div class="chips history-roles" role="group" aria-label="Кто говорил">
          <button v-for="[value, label] in [['','Все'],['user','Мои фразы'],['assistant','Ответы']]" class="chip" type="button"
             :key="label" :class="{ on: role === value }" :aria-pressed="role === value" @click="role = value">{{ label }}</button>
        </div>
        <p v-if="query.trim() || role" class="muted history-count" role="status">Найдено: {{ filtered.length }} из {{ rows.length }}</p>
      </template>
      <section v-for="[day, dayRows] in groups" :key="day" class="history-day">
        <h3>{{ day }}</h3>
        <ul class="list">
          <li v-for="(h, i) in dayRows" :key="i" class="history-entry" :class="{ 'history-user': h.role === 'user' }">
            <div class="history-voice"><b>{{ h.role === 'user' ? 'Вы' : 'Помощник' }}</b>
              <small class="muted">{{ fmt(h.created) }}</small></div>
            <div class="history-text">{{ h.content }}</div>
          </li>
        </ul>
      </section>
      <ul v-if="!groups.length" class="list"><li class="empty">{{ store.loadError && !store.snapshot ? 'История недоступна' : !store.snapshot ? 'Загрузка…' : !rows.length ? 'История пуста' : 'Реплик с таким фильтром нет' }}</li></ul>
      <button v-if="rows.length" class="btn danger history-clear" type="button" :disabled="busy" @click="clear">Очистить историю</button>
    </section>`,
};

const EVENT_KINDS = [
  ["lotok_cleaned", "Лоток убирался"],
  ["lotok_error", "Лотку нужна помощь"],
  ["vacuum", "Пылесос"],
  ["consumables", "Расходники"],
  ["job_done", "Задание сработало"],
  ["job_failed", "Задание не выполнилось"],
  ["todo_done", "Дело закрыто"],
  ["device_offline", "Связь потеряна"],
  ["device_online", "Связь вернулась"],
];

const eventsView = {
  setup() {
    const kind = ref("");
    const rows = ref(null);
    const failed = ref(false);
    const digest = ref("");
    const pet = ref("");
    let requestNo = 0;
    let summaryNo = 0;
    async function load() {
      const current = ++requestNo;
      const selected = kind.value;
      failed.value = false;
      rows.value = null;
      try {
        const response = await api("events?kind=" + encodeURIComponent(selected));
        if (current !== requestNo) return;
        rows.value = Array.isArray(response.events) ? response.events : [];
      } catch {
        if (current === requestNo) failed.value = true;
      }
    }
    function refresh() {
      load();
      const current = ++summaryNo;
      for (const [path, key, destination] of [["weekly", "digest", digest], ["pet", "line", pet]]) {
        api(path).then(value => {
          if (current === summaryNo) destination.value = value[key] || "";
        }).catch(() => { if (current === summaryNo) destination.value = ""; });
      }
    }
    refresh();
    onMounted(() => window.scrollTo(0, 0));
    onUnmounted(() => { requestNo++; summaryNo++; });
    function tsDate(seconds) {
      const d = new Date(Number(seconds) * 1000);
      return Number(seconds) > 0 && Number.isFinite(d.getTime()) ? d : null;
    }
    function fmt(seconds, options, fallback) {
      const d = tsDate(seconds);
      if (!d) return fallback;
      let timeZone = store.snapshot?.timezone || "Europe/Moscow";
      try { return new Intl.DateTimeFormat("ru-RU", { ...options, timeZone }).format(d); }
      catch { return new Intl.DateTimeFormat("ru-RU", { ...options, timeZone: "Europe/Moscow" }).format(d); }
    }
    const grouped = computed(() => {
      const dates = new Map();
      for (const event of rows.value || []) {
        const day = fmt(event.ts, { day: "numeric", month: "long", year: "numeric" }, "Без даты");
        if (!dates.has(day)) dates.set(day, []);
        dates.get(day).push(event);
      }
      return [...dates];
    });
    function time(seconds) { return fmt(seconds, { hour: "2-digit", minute: "2-digit" }, "Время неизвестно"); }
    return { store, kind, rows, failed, load, refresh, time, grouped, EVENT_KINDS, digest, pet };
  },
  template: `
    <section class="card journal-page" aria-labelledby="journal-title">
      <div class="card-head journal-heading"><h2 id="journal-title">Журнал дома</h2>
        <button class="btn tiny" type="button" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Что происходило дома: уборки, задания, расходники и связь с устройствами.</p>
      <div v-if="digest || pet" class="journal-summary">
        <h3>За неделю</h3>
        <p v-if="digest" class="muted">{{ digest }}</p>
        <p v-if="pet" class="muted">{{ pet }}</p>
      </div>
      <div class="journal-controls">
        <label class="journal-filter"><span class="muted">Тип событий</span>
          <select v-model="kind" @change="load">
            <option value="">Все события</option>
            <option v-for="[key, label] in EVENT_KINDS" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <button class="btn tiny" type="button" @click="refresh">Обновить</button>
      </div>
      <p v-if="failed" class="err journal-state" role="status">Не удалось загрузить журнал. Нажми «Обновить».</p>
      <section v-for="[day, events] in grouped" :key="day" class="journal-day">
        <h3>{{ day }}</h3>
        <ul class="list">
          <li v-for="e in events" :key="e.id" class="journal-event">
            <small class="muted">{{ time(e.ts) }} · {{ e.label || 'Событие' }}</small>
            <strong>{{ e.title || e.label || 'Без названия' }}</strong>
          </li>
        </ul>
      </section>
      <ul v-if="!grouped.length && !failed" class="list"><li class="empty">{{ rows === null ? 'Загружаем…' : 'Событий пока нет' }}</li></ul>
    </section>`,
};

const settingsView = {
  setup() {
    const saved = store.snapshot?.settings || {};
    const drafts = store.drafts;
    const values = reactive(drafts.settings || {
      notifications: !!saved.notifications, private: !!saved.private,
      quiet: !!saved.dnd, from: saved.dnd?.[0] ?? 23, to: saved.dnd?.[1] ?? 8,
      verbosity: saved.verbosity === "long" ? "long" : "short",
    });
    watch(values, () => { drafts.settings = values; }, { flush: "sync" });
    const busy = ref(false);
    const hour = (value, fallback) => {
      const n = parseInt(value, 10);
      return Number.isFinite(n) ? Math.min(23, Math.max(0, n)) : fallback;
    };
    async function saveToggles() {
      if (busy.value) return;
      busy.value = true;
      const sent = { ...values };
      try {
        await api("settings", {
          notifications: sent.notifications,
          private: sent.private,
          dnd: sent.quiet ? [hour(sent.from, 23), hour(sent.to, 8)] : null,
          verbosity: sent.verbosity,
        });
        if (drafts !== store.drafts) return;
        if (await reload() && Object.keys(sent).every((key) => sent[key] === values[key])) drafts.settings = null;
        toast("Настройки сохранены");
      } catch (e) { if (drafts === store.drafts) toast(e.message, true); }
      finally { busy.value = false; }
    }
    return { store, values, busy, saveToggles, setTheme: applyTheme };
  },
  template: `
    <section class="card preferences">
      <div class="card-head"><h2><ui-icon name="settings"/>Настройки</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <h3>Уведомления и приватность</h3>
      <label class="check"><input id="set-notifications" type="checkbox"
        v-model="values.notifications"> Сообщать о завершении уборки и проблемах устройств</label>
      <label class="check"><input id="set-private" type="checkbox"
        v-model="values.private"> Не сохранять историю разговоров</label>
      <label class="check"><input id="set-quiet" type="checkbox"
        v-model="values.quiet"> Обычные уведомления молчат в тихие часы</label>
      <div class="row">
        <label class="row">с <input id="set-dnd-from" type="number" min="0" max="23"
          v-model="values.from" aria-label="Час начала тишины"></label>
        <label class="row">до <input id="set-dnd-to" type="number" min="0" max="23"
          v-model="values.to" aria-label="Час конца тишины"></label>
      </div>
      <h3>Разговор и оформление</h3>
      <label class="row">Ответы
        <select id="set-verbosity" v-model="values.verbosity">
          <option value="short">Короткие</option>
          <option value="long">Подробные</option>
        </select>
      </label>
      <label class="row">Тема
        <span class="chips">
          <button class="chip" :class="{ on: store.theme === 'system' }" :aria-pressed="store.theme === 'system'" @click="setTheme('system')">Как в системе</button>
          <button class="chip" :class="{ on: store.theme === 'light' }" :aria-pressed="store.theme === 'light'" @click="setTheme('light')">Светлая</button>
          <button class="chip" :class="{ on: store.theme === 'dark' }" :aria-pressed="store.theme === 'dark'" @click="setTheme('dark')">Тёмная</button>
        </span>
      </label>
      <button class="btn primary" @click="saveToggles" :disabled="busy">Сохранить настройки</button>
    </section>`,
};

const profileView = {
  setup() {
    const profile = reactive({ email: "" });
    const newPassword = ref("");
    api("profile").then((d) => { profile.email = d.email || ""; }).catch(() => toast("Не удалось загрузить профиль", true));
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
      ["music_off", "Пауза музыки"], ["music_on", "Включить музыку"], ["vacuum_all", "Убрать всю квартиру"],
      ["vacuum_mop_all", "Помыть всю квартиру"], ["vacuum_dock", "Пылесос на базу"],
      ["lotok_clean", "Очистить лоток"],
    ];
    const newSc = store.drafts.manualScene;
    const custom = computed(() => store.snapshot?.custom_scenarios || []);
    const ACTION_SEARCH_HINTS = {
      tv_off: "выключить телевизор тв экран выкл",
      tv_on: "включить телевизор тв экран эмби",
      music_off: "пауза музыка стоп згпд выключить тишина",
      music_on: "включить музыка играть згпд",
      vacuum_all: "убрать пылесос всю квартиру уборка сухая",
      vacuum_mop_all: "помыть пылесос влажную уборку квартиру",
      vacuum_dock: "пылесос базу парковка",
      lotok_clean: "очистить лоток наполнитель",
    };
    const actionQuery = ref("");
    const visibleActions = computed(() => {
      const q = actionQuery.value.trim().toLowerCase();
      if (!q) return SCENE_ACTIONS;
      const tokens = q.split(/\s+/).filter(Boolean);
      return SCENE_ACTIONS.filter(([action, text]) => {
        const hay = (text + " " + (ACTION_SEARCH_HINTS[action] || "")).toLowerCase();
        return tokens.every((t) => hay.includes(t));
      });
    });
    function sceneValues(key, defaults) {
      const s = (store.snapshot && store.snapshot.settings) || {};
      return store.drafts.scenes[key] ?? s["scene_" + key] ?? defaults;
    }
    function editScene(key) {
      const box = document.querySelector("#scene-" + key);
      store.drafts.scenes[key] = Array.from(box.querySelectorAll("input:checked")).map((c) => c.dataset.action);
    }
    async function saveScene(key) {
      editScene(key);
      const scenes = store.drafts.scenes, sent = scenes[key];
      try {
        await api("settings", { ["scene_" + key]: sent });
        if (scenes !== store.drafts.scenes) return;
        if (await reload() && scenes[key] === sent) delete scenes[key];
        toast("Сценарий сохранён");
      } catch (e) { if (scenes === store.drafts.scenes) toast(e.message, true); }
    }
    async function saveCustom() {
      if (newSc.saving) return;
      if (!newSc.label.trim() || !newSc.actions.length) { toast("Название и хотя бы одно действие", true); return; }
      if (custom.value.length >= 12) { toast("Не больше двенадцати сценариев", true); return; }
      const sent = { label: newSc.label.trim(), actions: [...newSc.actions] };
      newSc.saving = true;
      try {
        await api("settings", { custom_scenarios: [...custom.value, sent] });
        if (newSc !== store.drafts.manualScene) return;
        if (newSc.label.trim() === sent.label && JSON.stringify(newSc.actions) === JSON.stringify(sent.actions)) {
          newSc.label = ""; newSc.actions = [];
        }
        await reload(); toast("Сценарий добавлен");
      } catch (e) { if (newSc === store.drafts.manualScene) toast(e.message, true); }
      finally { newSc.saving = false; }
    }
    async function removeCustom(index) {
      if (!confirm("Удалить свой сценарий?")) return;
      if (editingIndex.value === index) editingIndex.value = -1;
      else if (editingIndex.value > index) editingIndex.value -= 1;
      const list = custom.value.filter((_, i) => i !== index);
      try { await api("settings", { custom_scenarios: list }); await reload(); toast("Сценарий удалён"); }
      catch (e) { toast(e.message, true); }
    }
    function toggleAction(sc, action) {
      const i = sc.actions.indexOf(action);
      if (i >= 0) sc.actions.splice(i, 1); else sc.actions.push(action);
    }
    const freeText = ref("");
    const freeLabel = ref("");
    const freeSteps = ref([]);
    const freeTouched = ref(false);
    const editingIndex = ref(-1);
    const STATUS_LABELS = { ok: "понятно", unknown: "не распознано", negation: "отрицание", ambiguous: "уточнить" };
    // Защита несохранённого черновика: сравниваем форму со снимком загрузки, а не с фактом правок.
    const pendingGuard = ref(null);
    const guardDialog = ref(null);
    const editorOpen = ref(false);
    const saving = ref(false);
    const saveHint = ref("");
    let editorGeneration = 0;
    function changeEditor() {
      editorGeneration++;
      saveHint.value = "";
    }
    function focusScenario(id) {
      nextTick(() => document.getElementById(id)?.focus());
    }
    function resetEditor() {
      changeEditor();
      freeText.value = ""; freeLabel.value = ""; freeSteps.value = [];
      freeTouched.value = false; editingIndex.value = -1;
      guardBase.value = formSnapshot();
    }
    function newEditor() {
      if (isDirty()) { openGuard("new"); return; }
      resetEditor(); editorOpen.value = true; focusScenario("scEditorTitle");
    }
    function closeEditor() {
      if (isDirty()) { openGuard("close"); return; }
      resetEditor(); editorOpen.value = false; focusScenario("scNew");
    }
    function formSnapshot() {
      return JSON.stringify({ l: freeLabel.value, t: freeText.value.trim(),
        s: freeSteps.value.map((st) => [st.action || st.text || "", st.status || "", Number(st.delayMin) || 0]) });
    }
    const guardBase = ref(formSnapshot());
    function isDirty() { return formSnapshot() !== guardBase.value; }
    function openGuard(kind, arg) {
      pendingGuard.value = { kind, arg };
    }
    watch(guardDialog, (dialog, previous, onCleanup) => {
      if (!dialog) return;
      dialog.showModal();
      if (typeof ResizeObserver === "undefined") return;
      // When the keyboard or viewport shrinks the dialog, keep its focused action in view.
      const observer = new ResizeObserver(() => {
        dialog.querySelector(":focus")?.scrollIntoView({ block: "nearest" });
      });
      observer.observe(dialog);
      onCleanup(() => observer.disconnect());
    }, { flush: "post" });
    function guardContinue() {
      pendingGuard.value = null;
      store.pendingNav = null;
      if (editorOpen.value) focusScenario("scEditorTitle");
    }
    function guardDiscard() {
      const p = pendingGuard.value;
      pendingGuard.value = null;
      if (!p) return;
      if (p.kind === "switch") loadScenario(p.arg);
      else if (p.kind === "close") {
        resetEditor(); editorOpen.value = false; focusScenario("scNew");
      } else if (p.kind === "new") {
        resetEditor(); editorOpen.value = true; focusScenario("scEditorTitle");
      } else if (p.kind === "nav") {
        const target = p.arg;
        resetEditor(); editorOpen.value = false;
        store.pendingNav = null;
        store.screen = target;
      } else store.screen = store.scenarioFrom;
    }
    function trapTab(e) {
      const els = ["guardStay", "guardDrop"].map((id) => document.getElementById(id)).filter(Boolean);
      if (!els.length) return;
      const idx = els.indexOf(document.activeElement);
      let next;
      if (e.shiftKey) next = idx <= 0 ? els[els.length - 1] : els[idx - 1];
      else next = idx === -1 || idx === els.length - 1 ? els[0] : els[idx + 1];
      if (next) next.focus();
    }
    function refocusGuard() {
      const el = document.getElementById("guardStay");
      if (el) el.focus();
    }
    function leaveEditor() {
      if (isDirty()) { openGuard("back"); return; }
      store.screen = store.scenarioFrom;
    }
    // Нижняя навигация видима и на «Сценариях»: переход по вкладке не должен
    // молча терять несохранённый черновик — ведём его через тот же guard.
    watch(editorOpen, (v) => { store.scEditorOpen = v; }, { immediate: true });
    watch(() => isDirty(), (v) => {
      store.scDirty = v;
      if (!v) saveHint.value = "";
    }, { immediate: true });
    watch(() => store.pendingNav, (target) => {
      if (target && editorOpen.value && isDirty()) openGuard("nav", target);
    });
    onUnmounted(() => { editorGeneration++; store.scEditorOpen = false; store.scDirty = false; store.pendingNav = null; });
    async function parseFree() {
      const text = freeText.value.trim();
      if (!text) { toast("Опиши, что должен сделать сценарий", true); return; }
      try {
        const r = await api("scenario/parse", { text }, 120000);
        freeSteps.value = (r.steps || []).map((s) => ({ ...s, delayMin: (Number(s.delay_s) || 0) / 60 }));
        freeTouched.value = true;
      } catch (e) { toast(e.message, true); }
    }
    function moveStep(i, delta) {
      const list = freeSteps.value;
      const j = i + delta;
      if (j < 0 || j >= list.length) return;
      const a = list[i]; list[i] = list[j]; list[j] = a;
      // Фокус следует за перемещённым шагом, иначе клавиатура теряет контекст.
      const sel = delta < 0 ? "up" : "down";
      const other = delta < 0 ? "down" : "up";
      nextTick(() => {
        const at = document.querySelector(`[data-move="${sel}-${j}"]`);
        const el = at && !at.disabled ? at : document.querySelector(`[data-move="${other}-${j}"]`);
        if (el) el.focus();
      });
    }
    function dropStep(i) { freeSteps.value.splice(i, 1); }
    async function saveFree() {
      if (saving.value || !editorOpen.value) return;
      const unclear = freeSteps.value.filter((s) => s.status !== "ok");
      if (unclear.length) { toast("В разборе есть непонятные шаги — убери их или допиши текст", true); return; }
      if (!freeSteps.value.length) { toast("Разбор пуст: шаг не распознан", true); return; }
      if (!freeLabel.value.trim()) { toast("Дай сценарию название", true); return; }
      if (editingIndex.value < 0 && custom.value.length >= 12) { toast("Не больше двенадцати сценариев", true); return; }
      // Задержки передаём явно (в том числе пустые): иначе сервер переносит старые
      // задержки по preserve_scenario_delays и намерение «убрать задержку» теряется.
      const delays = {};
      for (const s of freeSteps.value) {
        const sec = Math.round((Number(s.delayMin) || 0) * 60);
        if (sec > 0 && s.action) delays[s.action] = sec;
      }
      const entry = { label: freeLabel.value.trim(), actions: freeSteps.value.map((s) => s.action),
                      text: freeText.value.trim(), delays };
      const list = [...custom.value];
      const index = editingIndex.value >= 0 ? editingIndex.value : list.length;
      list[index] = entry;
      const submitted = formSnapshot();
      const generation = editorGeneration;
      const session = store.chatSession;
      const current = () => generation === editorGeneration && editorOpen.value
        && session === store.chatSession && store.paired && store.screen === "scenarios";
      saving.value = true;
      saveHint.value = "";
      try {
        await api("settings", { custom_scenarios: list });
        if (session !== store.chatSession || !store.paired) return;
        const refreshed = await reload();
        if (!current()) return;
        // Пользователь мог продолжать правки и во время записи, и во время чтения.
        // Следующее сохранение обновляет тот же сценарий, включая только что созданный.
        editingIndex.value = index;
        guardBase.value = submitted;
        if (isDirty()) {
          saveHint.value = "Сценарий сохранён. Новые правки ещё не сохранены.";
          return;
        }
        if (pendingGuard.value) guardContinue();
        resetEditor(); editorOpen.value = false; focusScenario("scLibraryTitle");
        toast(refreshed ? "Сценарий сохранён" : "Сохранено, но список не обновился", !refreshed);
      } catch (e) {
        if (current()) toast(e.message, true);
      } finally { saving.value = false; }
    }
    const ACTION_LABELS = Object.fromEntries(SCENE_ACTIONS);
    // Отложенные запуски: состояние берём только с сервера, локально ничего не дорисовываем.
    const runsByLabel = ref({});
    const runsError = ref({});
    const runsBusy = ref(false);
    const RUN_STATUS = { active: "ожидает", paused: "ожидает", done: "выполнено", cancelled: "отменено", executing: "выполняется" };
    function runStatusText(run) {
      if (run.status === "failed") return run.missed ? "пропущено при простое" : "ошибка";
      return RUN_STATUS[run.status] || run.status;
    }
    function fmtDelay(sec) {
      sec = Math.round(Number(sec) || 0);
      if (sec <= 0) return "";
      if (sec < 60) return sec + " с";
      if (sec < 3600) return Math.round(sec / 60) + " мин";
      const h = Math.floor(sec / 3600);
      const m = Math.round((sec % 3600) / 60);
      return m ? h + " ч " + m + " мин" : h + " ч";
    }
    function delayText(sc, action) {
      const d = sc.delays ? sc.delays[action] : undefined;
      return typeof d === "number" && d > 0 ? "через " + fmtDelay(d) : "";
    }
    function stepDelayText(step) {
      return fmtDelay(Math.round((Number(step.delayMin) || 0) * 60));
    }
    function fmtDue(due) {
      const tz = (store.snapshot && store.snapshot.timezone) || undefined;
      try {
        const d = new Date(due * 1000);
        const time = d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", timeZone: tz });
        const sameDay = d.toLocaleDateString("ru-RU", { timeZone: tz }) === new Date().toLocaleDateString("ru-RU", { timeZone: tz });
        return sameDay ? "сегодня " + time
          : d.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", timeZone: tz }) + " " + time;
      } catch (e) { return ""; }
    }
    const runsFlying = new Set();
    async function fetchRuns(label) {
      if (!label || runsFlying.has(label)) return;
      runsFlying.add(label);
      try {
        const r = await api("scenario/runs?label=" + encodeURIComponent(label));
        runsByLabel.value = { ...runsByLabel.value, [label]: r.runs || [] };
        runsError.value = { ...runsError.value, [label]: false };
      } catch (e) {
        runsError.value = { ...runsError.value, [label]: true };
      } finally {
        runsFlying.delete(label);
      }
    }

    function runsFor(label) { return runsByLabel.value[label] || []; }
    async function cancelRun(sc, run) {
      if (runsBusy.value) return;
      runsBusy.value = true;
      try {
        await api("scenario/cancel", { id: run.id, label: sc.label });
        toast("Отложенный шаг отменён");
      } catch (e) { toast(e.message, true); }
      finally { runsBusy.value = false; await fetchRuns(sc.label); }
    }
    watch(custom, (list) => { (list || []).forEach((sc) => fetchRuns(sc.label)); }, { immediate: true });
    let runsTimer = null;
    onMounted(() => { runsTimer = setInterval(() => (custom.value || []).forEach((sc) => fetchRuns(sc.label)), 15000); });
    onUnmounted(() => { if (runsTimer) clearInterval(runsTimer); });
    function editCustom(i) {
      if (isDirty()) { openGuard("switch", i); return; }
      loadScenario(i);
    }
    function loadScenario(i) {
      changeEditor();
      const sc = custom.value[i];
      freeText.value = sc.text || "";
      freeLabel.value = sc.label;
      editingIndex.value = i;
      // Порядок шагов восстанавливаем из сохранённых действий, а не разбором текста:
      // иначе ручная перестановка теряется при правке.
      freeSteps.value = (sc.actions || []).map((a) => ({
        status: "ok", action: a, label: ACTION_LABELS[a] || a, text: ACTION_LABELS[a] || a, note: "",
        delayMin: sc.delays && typeof sc.delays[a] === "number" && sc.delays[a] > 0 ? sc.delays[a] / 60 : 0,
      }));
      freeTouched.value = true;
      guardBase.value = formSnapshot();
      editorOpen.value = true; focusScenario("scEditorTitle");
    }
    function makeCopy() {
      if (editingIndex.value < 0) { toast("Открой сохранённый сценарий, чтобы сделать копию", true); return; }
      changeEditor();
      const src = custom.value[editingIndex.value];
      freeLabel.value = ((src?.label || freeLabel.value || "Сценарий") + " копия").slice(0, 40);
      editingIndex.value = -1;
      toast("Копия в черновике: «Сохранить сценарий» запишет её, оригинал не изменён");
    }
    async function runCustom(sc) {
      if (runsBusy.value) return;
      runsBusy.value = true;
      try {
        const r = await api("scenario/run", { label: sc.label });
        toast((r.replies || []).join(" ") || "Сценарий выполнен");
      } catch (e) { toast(e.message, true); }
      finally { runsBusy.value = false; }
      await fetchRuns(sc.label);
    }
    return { store, SCENES, SCENE_ACTIONS, custom, newSc, sceneValues, editScene, saveScene, saveCustom, removeCustom,
             toggleAction, freeText, freeLabel, freeSteps, freeTouched, editingIndex, STATUS_LABELS,
             parseFree, moveStep, dropStep, saveFree, saving, saveHint, editCustom, makeCopy, runCustom,
             pendingGuard, guardDialog, guardContinue, guardDiscard, leaveEditor, trapTab, refocusGuard,
             ACTION_LABELS, fetchRuns, runsFor, runsError, runsBusy, runStatusText, fmtDue, delayText, cancelRun,
             actionQuery, visibleActions, stepDelayText, editorOpen, newEditor, closeEditor };
  },
  template: `
    <section class="card scenario-page" aria-labelledby="scPageTitle">
      <div class="scenario-head">
        <div><h2 id="scPageTitle"><ui-icon name="scenarios"/>Сценарии</h2>
          <p class="muted">Собирай несколько действий в одну команду для колонки.</p></div>
        <button class="btn tiny" type="button" @click="leaveEditor()">Назад</button>
      </div>
      <button id="scNew" class="btn primary scenario-new" type="button" @click="newEditor()"><span aria-hidden="true">+</span> Новый сценарий</button>
      <div class="scene scenario-editor" v-show="editorOpen" aria-labelledby="scEditorTitle">
        <div class="card-head">
          <h3 id="scEditorTitle" tabindex="-1">{{ editingIndex < 0 ? 'Черновик сценария' : 'Редактирование сценария' }}</h3>
          <button type="button" class="btn tiny" @click="closeEditor()">Закрыть редактор</button>
        </div>
        <p class="muted" role="status">{{ saveHint || 'Опиши шаги своими словами, проверь порядок и задержки, затем сохрани.' }}</p>
        <textarea id="scFreeText" v-model="freeText" rows="3" maxlength="500"
          aria-label="Описание сценария" placeholder="например: выключи телевизор, поставь музыку на паузу и отправь пылесос на базу"></textarea>
        <div class="row">
          <button id="scParse" class="btn tiny" @click="parseFree">Разобрать</button>
          <input id="scFreeLabel" v-model="freeLabel" maxlength="40" placeholder="Название сценария"
            aria-label="Название сценария">
          <button id="scSave" class="btn tiny primary" type="button" @click="saveFree"
                  :aria-disabled="saving" :aria-busy="saving">Сохранить сценарий</button>
          <button id="scCopy" v-show="editingIndex >= 0" class="btn tiny" @click="makeCopy">Сделать копию</button>
        </div>
        <ul class="list" v-if="freeSteps.length">
          <li v-for="(step, i) in freeSteps" :key="i" :data-status="step.status" class="stacked">
            <span class="list-text">{{ step.label || step.text }}
              <small class="muted">{{ STATUS_LABELS[step.status] }}{{ step.note ? " — " + step.note : "" }}</small></span>
            <span class="row">
              <button class="btn tiny" :data-move="'up-' + i" :disabled="i === 0"
                :aria-label="'Шаг «' + (step.label || step.text) + '» выше'"
                @click="moveStep(i, -1)">↑</button>
              <button class="btn tiny" :data-move="'down-' + i" :disabled="i === freeSteps.length - 1"
                :aria-label="'Шаг «' + (step.label || step.text) + '» ниже'"
                @click="moveStep(i, 1)">↓</button>
              <label class="step-delay">через
                <input type="number" min="0" step="any" v-model.number="step.delayMin"
                       :aria-label="'Отложить шаг «' + (step.label || step.text) + '», минут'">
                мин
              </label>
              <button class="btn tiny danger" @click="dropStep(i)">Убрать</button>
            </span>
          </li>
        </ul>
        <p class="muted" v-else-if="freeTouched">Разбор пуст: шаг не распознан.</p>
        <div class="plan-preview" v-if="freeSteps.length" aria-live="polite">
          <p class="scene-title">Что получится</p>
          <ol>
            <li v-for="(step, i) in freeSteps" :key="'preview-' + i">{{ step.label || step.text }}<template v-if="stepDelayText(step)"> — через {{ stepDelayText(step) }}</template><template v-if="step.status !== 'ok'"> ({{ STATUS_LABELS[step.status] }})</template></li>
          </ol>
          <p class="muted">Превью ничего не выполняет: сохранение и запуск — разные действия.</p>
        </div>
      </div>
      <div class="scene scenario-library">
        <h3 id="scLibraryTitle" tabindex="-1">Мои сценарии</h3>
        <ul class="list">
          <li v-for="(sc, i) in custom" :key="i" class="sc-item">
            <span class="list-text"><strong class="scenario-name">{{ sc.label }}</strong>
              <small class="muted scenario-steps"><span v-for="(a, ai) in sc.actions" :key="a">{{ ai ? ", " : "" }}{{ ACTION_LABELS[a] || a }}<template v-if="delayText(sc, a)"> · {{ delayText(sc, a) }}</template></span></small>
              <ul class="runs" v-if="runsFor(sc.label).length || runsError[sc.label]">
                <li v-if="runsError[sc.label]" class="muted">Не удалось загрузить отложенные шаги. <button class="btn tiny" type="button" @click="fetchRuns(sc.label)">Повторить</button></li>
                <li v-for="run in runsFor(sc.label)" :key="run.id" class="run-line">
                  <span class="muted">{{ runStatusText(run) }}<template v-if="fmtDue(run.due)"> · {{ fmtDue(run.due) }}</template></span>
                  <button v-if="run.status === 'active' || run.status === 'paused'" class="btn tiny danger"
                          :disabled="runsBusy" @click="cancelRun(sc, run)">Отменить</button>
                </li>
              </ul>
            </span>
            <span class="row scenario-card-actions">
              <button class="btn tiny primary" :disabled="runsBusy" @click="runCustom(sc)">Запустить</button>
              <button class="btn tiny" @click="editCustom(i)">Изменить</button>
              <button class="btn tiny danger scenario-remove" @click="removeCustom(i)">Удалить</button>
            </span>
          </li>
          <li v-if="!custom.length" class="empty">Сохранённых сценариев пока нет. Создай первый кнопкой «Новый сценарий».</li>
        </ul>
      </div>
      <details class="scenario-disclosure" id="scManual">
        <summary>Собрать вручную <span class="muted">{{ newSc.label || newSc.actions.length ? 'Есть черновик' : 'Выбрать готовые действия из списка' }}</span></summary>
        <div class="scene scenario-manual">
        <input v-model="newSc.label" maxlength="40" placeholder="Название сценария" aria-label="Название сценария">
        <div class="row">
          <input type="search" v-model="actionQuery" placeholder="Поиск действия: ТВ, музыка, пылесос, лоток…" aria-label="Поиск по действиям">
        </div>
        <div>
          <label v-for="[action, text] in visibleActions" :key="action" class="check">
            <input type="checkbox" :checked="newSc.actions.includes(action)"
                   @change="toggleAction(newSc, action)"> {{ text }}
          </label>
          <p class="muted" v-if="!visibleActions.length">Ничего не найдено — попробуй «ТВ», «музыка», «пылесос» или «лоток».</p>
        </div>
        <button class="btn" :disabled="newSc.saving" @click="saveCustom">Добавить сценарий</button>
      </div>
      </details>
      <details class="scenario-disclosure" id="scBuiltIn">
        <summary>Встроенные сценарии <span class="muted">Я ушёл · Я ложусь · Режим кино</span></summary>
      <div v-for="[key, label, defaults] in SCENES" :key="key" class="scene">
        <p class="scene-title">{{ label }}</p>
        <div :id="'scene-' + key">
          <label v-for="[action, text] in SCENE_ACTIONS" :key="action" class="check">
            <input type="checkbox" :data-action="action"
                   :checked="sceneValues(key, defaults).includes(action)" @change="editScene(key)"> {{ text }}
          </label>
        </div>
        <button class="btn tiny" @click="saveScene(key)">Сохранить сценарий</button>
      </div>
      </details>
      <dialog v-if="pendingGuard" ref="guardDialog" class="guard-overlay" aria-modal="true"
              aria-labelledby="guardTitle" aria-describedby="guardWarning"
              @cancel.prevent="guardContinue" @keydown.tab.prevent="trapTab" @click.self="refocusGuard">
        <div class="guard-card">
          <p id="guardTitle" class="scene-title">Несохранённые изменения</p>
          <p id="guardWarning" class="muted">В черновике есть изменения — при выходе они будут потеряны.</p>
          <div class="row">
            <button id="guardStay" class="btn tiny" autofocus @click="guardContinue">Продолжить редактирование</button>
            <button id="guardDrop" class="btn tiny danger" @click="guardDiscard">Выйти без сохранения</button>
          </div>
        </div>
      </dialog>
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
    const busy = ref(false);
    async function addUser() {
      if (busy.value) return;
      busy.value = true;
      try {
        await api("users", { username: newUser.username, password: newUser.password });
        newUser.username = ""; newUser.password = "";
        await loadUsers(); toast("Пользователь добавлен");
      } catch (e) { toast(e.message, true); }
      finally { busy.value = false; }
    }
    async function removeUser(username) {
      if (!confirm("Удалить учётку «" + username + "» вместе со всеми её данными?")) return;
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
      if (!confirm("Отключить календарь?")) return;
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
      stationLabel,
      async run() {
        store.diagBusy = true;
        const session = store.chatSession;
        try {
          const result = await api("diag", undefined, 120000);
          if (session !== store.chatSession) return;
          store.diag = result;
          store.diagAt = Date.now();
        } catch (e) { if (session === store.chatSession) toast(e.message, true); }
        finally { if (session === store.chatSession) store.diagBusy = false; }
      },
    };
  },
  template: `
    <section class="card">
      <div class="card-head"><h2><ui-icon name="diag"/>Состояние</h2>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <p class="muted">Проверка запрашивает состояние сервисов и устройств. Отчёт остаётся в панели до выхода.</p>
      <button class="btn primary" :disabled="store.diagBusy" @click="run">
        {{ store.diagBusy ? "Проверяю…" : "Проверить состояние" }}</button>
      <div v-if="store.diag" class="stack">
        <ul class="list">
          <li v-for="(state, name) in store.diag.services" :key="name">
            <span class="list-text">{{ name.replace('kolonka-', '') }}</span>
            <span class="badge" :class="state === 'active' ? 'ok' : 'bad'">{{ state }}</span>
          </li>
        </ul>
        <h3>Проверка от {{ new Date(store.diagAt).toLocaleString('ru-RU') }}</h3>
        <dl class="device-readings">
          <div><dt>Станция Мини</dt><dd>{{ stationLabel(store.diag.station) }}</dd></div>
          <div v-if="store.diag.asr">
            <dt>Распознавание речи</dt>
            <dd>{{ store.diag.asr.local_ready ? 'GigaAM готова' : 'GigaAM не загружена' }}
              <span v-if="store.diag.asr.cooldown_s"> · облако на паузе ещё {{ store.diag.asr.cooldown_s }} с</span>
            </dd>
          </div>
          <div v-if="store.diag.asr?.last">
            <dt>Последняя фраза</dt>
            <dd>{{ ({gigaam: 'GigaAM', openai: 'OpenAI'})[store.diag.asr.last.backend] || 'Другой движок' }}
              <span v-if="store.diag.asr.last.prepared"> · начато в паузе{{ store.diag.asr.last.full_clip ? ' по полной записи' : '' }}</span>
              · ожидание {{ store.diag.asr.last.ms }} мс{{ store.diag.asr.last.recognized ? '' : ' · без текста' }}</dd>
          </div>
          <div v-if="store.diag.asr?.last?.reply_ms != null">
            <dt>До отправки звука ответа</dt>
            <dd>{{ store.diag.asr.last.reply_ms }} мс после записи
              <span v-if="store.diag.asr.last.quiet_ms != null"> · около {{ store.diag.asr.last.reply_ms + store.diag.asr.last.quiet_ms }} мс с паузой в конце речи</span>
            </dd>
          </div>
          <template v-if="store.diag.asr?.recent?.count">
            <div>
              <dt>Голосовые ответы после записи</dt>
              <dd>За 2 с или быстрее · {{ store.diag.asr.recent.within_2s }} из {{ store.diag.asr.recent.count }}
                · медиана {{ store.diag.asr.recent.median_ms }} мс · максимум {{ store.diag.asr.recent.max_ms }} мс</dd>
            </div>
            <div v-if="store.diag.asr.recent.with_pause">
              <dt>С паузой в конце речи</dt>
              <dd>За 2 с или быстрее · {{ store.diag.asr.recent.with_pause.within_2s }} из {{ store.diag.asr.recent.with_pause.count }}
                · медиана около {{ store.diag.asr.recent.with_pause.median_ms }} мс</dd>
            </div>
          </template>
          <div><dt>Пылесос</dt><dd>{{ store.diag.vacuum && typeof store.diag.vacuum === 'object'
            ? (store.diag.vacuum.state || 'Нет данных') + (store.diag.vacuum.battery != null ? ' · ' + store.diag.vacuum.battery + '%' : '')
            : (store.diag.vacuum || 'Нет данных') }}</dd></div>
          <div><dt>Лоток</dt><dd>{{ store.diag.lotok || 'Нет данных' }}</dd></div>
          <div><dt>Emby</dt><dd>{{ store.diag.emby == null ? 'Нет данных' : store.diag.emby ? 'Отвечает' : 'Не отвечает' }}</dd></div>
          <div><dt>Телевизор</dt><dd>{{ store.diag.tv || 'Нет данных' }}</dd></div>
          <div><dt>Всего соединений с сервером</dt><dd>{{ store.diag.connections ?? 'Нет данных' }}</dd></div>
          <div><dt>Модель</dt><dd>{{ store.diag.llm_fallback ? 'Резервная' : 'Основная' }}</dd></div>
          <div v-if="store.diag.local_llm?.last_answer">
            <dt>Последний ответ модели</dt>
            <dd>{{ store.diag.local_llm.last_answer.source }} · первая фраза за {{ store.diag.local_llm.last_answer.ms }} мс</dd>
          </div>
          <div v-if="store.diag.local_llm">
            <dt>Прогрев резерва</dt>
            <dd>{{ store.diag.local_llm.warming ? 'Идёт прогрев' : store.diag.local_llm.warmed ? 'Выполнен' : 'Ожидание' }}</dd>
          </div>
          <div v-if="store.diag.local_llm?.last_phrase_ms != null">
            <dt>Первая фраза резерва</dt><dd>{{ store.diag.local_llm.last_phrase_ms }} мс</dd>
          </div>
        </dl>
        <p class="muted">Статус показывает соединение колонки с сервером на момент проверки. Микрофон и звук проверяются отдельно.</p>
        <h3>Ошибки за сутки · {{ (store.diag.errors || []).length }}</h3>
        <ul class="list errors">
          <li v-for="(e, i) in (store.diag.errors || [])" :key="i"><small>{{ e }}</small></li>
          <li v-if="!(store.diag.errors || []).length" class="empty">Ошибок за сутки не найдено</li>
        </ul>
      </div>
    </section>`,
};

const HELP_SECTIONS = [
  { title: "Начать разговор", items: [
    { q: "Алиса, давай поговорим", a: "Чтобы обратиться к колонке, скажи «Алиса» и задай вопрос. Во время диалога можно отвечать сразу." },
    { q: "стоп · замолчи · заткнись", a: "Пока колонка говорит, прерывает её ответ. При выборе из списка «стоп» отменяет выбор. Чтобы остановить саму музыку, скажи «поставь музыку на паузу»." },
    { q: "начнём сначала", a: "Забывает текущий разговор и начинает с чистого листа." },
    { q: "который час · какое сегодня число", a: "Скажет время и дату голосом, без экрана." },
  ] },
  { title: "Громкость и звук", items: [
    { q: "погромче · потише", a: "Меняет громкость колонки на шаг." },
    { q: "приглуши музыку · музыку потише, пожалуйста · убавь звук на колонке", a: "Уменьшает громкость самой колонки на один шаг. Воспроизведение продолжается." },
    { q: "сделай музыку погромче", a: "Увеличивает громкость колонки на один шаг." },
    { q: "поставь громкость пять", a: "Ставит уровень от нуля до десяти." },
    { q: "включи блютуз · выключи блютуз", a: "Переключает bluetooth колонки." },
  ] },
  { title: "Покупки и списки", items: [
    { q: "добавь молоко и хлеб в покупки", a: "Кладёт оба пункта в список покупок." },
    { q: "список покупок", a: "Прочитает, что нужно купить." },
    { q: "я купил молоко", a: "Уберёт пункт из покупок." },
    { q: "очисти список покупок", a: "Удалит все пункты сразу." },
  ] },
  { title: "Дела и заметки", items: [
    { q: "добавь дело позвонить маме", a: "Записывает дело в список задач." },
    { q: "мои дела", a: "Прочитает список дел с номерами." },
    { q: "дело выполнено 2", a: "Закроет дело по номеру или названию." },
    { q: "запиши заметку купить билеты", a: "Сохранит заметку; можно сразу попросить напоминание." },
    { q: "запиши в заметки: проверить тормоза перед выездом", a: "Сохранит весь текст одной заметкой; двоеточие или запятая после «заметки» не обязательны." },
    { q: "допиши к заметке про корм: купить ещё два пауча", a: "Дописывает текст к существующей заметке — исходный текст сохраняется; продолжение «и ещё добавь: …» работает в том же разговоре." },
    { q: "найди заметку билеты", a: "Ищет по заметкам." },
  ] },
  { title: "Память", items: [
    { q: "запомни, что мы решили ехать в мае", a: "Сохранит решение или факт в долговременную память." },
    { q: "что ты помнишь про машину", a: "Восстановит сохранённое по теме." },
    { q: "исправь память: машина теперь красная", a: "Обновит запись вместо новой." },
    { q: "забудь, что я говорил про отпуск", a: "Уберёт тему из памяти." },
    { q: "я положил ключи на полку", a: "Запомнит, где лежит вещь; на «где ключи» ответит полкой." },
  ] },
  { title: "Таймеры и напоминания", items: [
    { q: "таймер на десять минут", a: "Поставит таймер и предупредит заранее." },
    { q: "напомни в семь вечером про таблетки", a: "Создаст напоминание; спросит, о чём, если время не названо." },
    { q: "разбуди меня в шесть тридцать", a: "Поставит будильник." },
    { q: "какие у меня таймеры", a: "Перечислит активные задания и составные планы." },
    { q: "отмени таймер · пауза · продолжи", a: "Управляет таймером: отмена, пауза, продолжение." },
    { q: "продли на пять минут", a: "Добавит время к последнему таймеру." },
  ] },
  { title: "Дом и устройства", items: [
    { q: "как дела дома", a: "Сводка: пылесос, лоток, ТВ и Emby — всё ли дома в порядке." },
    { q: "убери кухню", a: "Отправит пылесос убирать комнату." },
    { q: "убери всю квартиру · помой всю квартиру", a: "Запустит уборку или мытьё по всей квартире." },
    { q: "напомни после уборки", a: "Напомнит, когда пылесос вернётся на базу." },
    { q: "что с расходниками", a: "Скажет, заполнен ли контейнер лотка и на сколько дней хватит дезодоранта." },
    { q: "опорожнил контейнер", a: "Обнулит счётчик использований контейнера — говори после реальной замены." },
    { q: "разровнять наполнитель", a: "Разровняет наполнитель в лотке." },
    { q: "сколько раз кот сегодня ходил в лоток", a: "Посещения и уборки за сегодня; назовёт имя питомца, если оно известно." },
    { q: "включи вечернюю сводку", a: "Каждый вечер будет коротко рассказывать, как прошёл день." },
    { q: "доброе утро", a: "Утренняя сводка: погода, планы, задачи на день." },
  ] },
  { title: "Погода", items: [
    { q: "какая погода", a: "Погода дома, без уточнения города." },
    { q: "погода завтра в Казани", a: "Прогноз в другом городе — называй город точно." },
    { q: "если город не найден", a: "Колонка честно скажет об этом и покажет погоду дома." },
  ] },
  { title: "Телевизор, Эмби и ЗГПД", items: [
    { q: "включи телевизор", a: "Телевизор: включит экран и откроет Эмби; если Эмби не открылся, честно скажет, что телевизор включён. Можно выбрать в сценарии: «Включить ТВ и Emby»." },
    { q: "выключи телевизор", a: "Телевизор: выключит экран. Можно выбрать в сценарии: «Выключить ТВ»." },
    { q: "сделай громче · тише · выключи звук", a: "Телевизор: громкость и звук самого телевизора; если телевизор не ответил, скажет об этом честно." },
    { q: "переключи телевизор на HDMI", a: "Телевизор: вход переключать пока не умею — подтверждённого переключения HDMI нет, колонка честно об этом скажет." },
    { q: "включи фильм Форсаж · включи сериал Клиника", a: "Эмби: найдёт в каталоге и включит на телевизоре; если запуск не подтвердился, скажет об этом честно — приём команды не означает воспроизведение." },
    { q: "включи третью серию второго сезона", a: "Эмби: возьмёт точную серию по номеру сезона и серии из каталога Эмби." },
    { q: "включи девятую серию одиннадцатого сезона «Клиники»", a: "Эмби: включит точную серию по номерам сезона и серии; если запуск не подтвердился, честно скажет об этом." },
    { q: "найди в Эмби фильм про космос", a: "Эмби: только поиск по каталогу — до трёх результатов: название, год, тип; ничего не включает, ищет по названию, не по сюжету." },
    { q: "найди в Эмби вторую серию одиннадцатого сезона Клиники", a: "Эмби: найдёт точную пару сезона и серии; при одинаковых названиях уточнит год; ничего не запускает." },
    { q: "включи первый · номер два", a: "Эмби: выберет результат сразу после поиска и только в том же разговоре; список из прошлого разговора не принимается." },
    { q: "пауза · стоп", a: "Вне разговора «стоп» ставит воспроизведение на паузу. Если одновременно играют музыка и видео, назови нужный плеер. Например, «пауза на телевизоре»." },
    { q: "продолжи смотреть", a: "Эмби: продолжит просмотр с прежнего места; когда музыка и телевизор активны одновременно, сначала уточнит, к чему относится команда." },
    { q: "перезапусти Эмби", a: "Эмби: перезапустит именно приложение Эмби на телевизоре; сервер и другие приложения не затрагиваются." },
    { q: "следующая серия · предыдущая серия · начни сначала", a: "Эмби: навигация по сериям и перезапуск просмотра с начала." },
    { q: "что идет · сколько осталось", a: "Эмби: расскажет, что сейчас на телевизоре и сколько осталось." },
    { q: "перемотай вперед на две минуты", a: "Эмби: перемотка текущей серии; если телевизор не подтвердил перемотку, скажет об этом честно." },
    { q: "включи русские субтитры · английскую озвучку", a: "Эмби: субтитры, дорожки и скорость; если режим недоступен, скажет честно." },
    { q: "отметь просмотренным · добавь в избранное", a: "Эмби: отметки для текущей серии или фильма." },
    { q: "включи музыку", a: "ЗГПД: включит твою волну. Можно выбрать в сценарии: «Включить музыку»." },
    { q: "останови музыку · поставь музыку на паузу", a: "ЗГПД: поставит музыку на паузу. Можно выбрать в сценарии: «Пауза музыки»." },
    { q: "пропусти эту песню · переключи на другой трек", a: "Переходит к следующей песне в очереди ЗГПД." },
    { q: "не переключай трек · не выключай музыку", a: "Оставляет музыку как есть. Уже выполненную команду эта фраза не отменяет." },
    { q: "что сейчас играет", a: "Назовёт текущий трек, если у колонки есть свежие данные о нём." },
    { q: "включи песню …", a: "ЗГПД: найдёт конкретный трек или исполнителя и включит." },
    { q: "поставь трек следующим · добавь в очередь", a: "ЗГПД: поставит найденный трек следующим; нужно, чтобы музыка уже играла — иначе честно скажет и ничего не поставит." },
    { q: "что дальше в очереди ЗГПД?", a: "Озвучит следующие треки очереди — не более трёх; воспроизведение и порядок при этом не меняются." },
    { q: "дальше · назад · что играет · нравится", a: "ЗГПД: управление очередью, текущий трек и оценки, которые подстраивают волну." },
  ] },
  { title: "Готовка", items: [
    { q: "давай приготовим омлет", a: "Подберёт рецепт и поведёт по шагам." },
    { q: "следующий шаг · предыдущий шаг", a: "Листает рецепт." },
    { q: "таймер на этот шаг", a: "Поставит таймер на время текущего шага." },
  ] },
];

function helpMatches(item, needle) {
  // Поиск своими словами: каждое слово запроса (от 4 букв) должно находиться —
  // точной подстрокой или общим началом слова (девятая ↔ девятую). Короткие запросы
  // (< 4 букв у всех слов) ищутся прежней точной подстрокой.
  const hay = (item.q + " " + item.a).toLowerCase();
  if (hay.includes(needle)) return true;
  const tokens = needle.split(/\s+/).filter((w) => w.length >= 4);
  if (!tokens.length) return false;
  const words = hay.split(/\s+/);
  return tokens.every((t) => {
    const stem = t.slice(0, 4);
    return words.some((w) => w.includes(t) || w.startsWith(stem));
  });
}

const helpView = {
  setup() {
    const query = ref("");
    const needle = computed(() => query.value.trim().toLowerCase());
    const copied = ref("");
    const copyFailed = ref("");
    const helpSearch = ref(null);
    const featured = { q: "Есть ли 9-я серия 11-го сезона Клиники?",
                       a: "Проверит каталог Emby и не включит телевизор." };
    let copyTimer = null;
    const sections = computed(() => {
      if (!needle.value) return HELP_SECTIONS;
      return HELP_SECTIONS
        .map((s) => ({ title: s.title, items: s.items.filter((i) => helpMatches(i, needle.value)) }))
        .filter((s) => s.items.length);
    });
    const total = computed(() => sections.value.reduce((sum, section) => sum + section.items.length, 0));
    function openInChat(it) {
      if (!store.chatDraft.trim()) store.chatDraft = it.q;
      else toast("В чате уже есть черновик. Я его не заменил.");
      store.chatFocusDraft = true;
      store.screen = "chat";
    }
    function clearHelpSearch() {
      query.value = "";
      nextTick(() => helpSearch.value?.focus());
    }
    onMounted(() => nextTick(() => window.scrollTo(0, 0)));
    onUnmounted(() => { if (copyTimer) clearTimeout(copyTimer); });
    async function copy(it) {
      if (copyTimer) clearTimeout(copyTimer);
      copied.value = "";
      copyFailed.value = "";
      try {
        await navigator.clipboard.writeText(it.q);
        copied.value = it.q;
      } catch (err) {
        copyFailed.value = it.q;
      }
      copyTimer = setTimeout(() => { copied.value = ""; copyFailed.value = ""; }, 1500);
    }
    function copyLabel(it) {
      if (copied.value === it.q) return "скопировано";
      if (copyFailed.value === it.q) return "не скопировано";
      return "копировать";
    }
    return { store, query, needle, sections, copy, copyLabel, featured, openInChat, helpSearch, clearHelpSearch, total };
  },
  template: `
    <section class="card help-page" aria-labelledby="helpTitle">
      <div class="card-head help-heading">
        <div><p class="help-kicker">КОЛОНКА</p><h2 id="helpTitle">Справка</h2>
          <p class="hint">Найди нужную команду и попробуй её в чате или голосом.</p></div>
        <button class="btn tiny" @click="store.screen = 'more'">← Назад</button></div>
      <div class="help-search-row">
        <input ref="helpSearch" type="search" v-model="query" placeholder="Например: таймер, Эмби…" aria-label="Поиск по справке">
        <button v-if="needle" class="btn tiny" type="button" aria-label="Очистить поиск по справке" @click="clearHelpSearch">Очистить</button>
      </div>
      <p v-if="needle" class="muted help-count" role="status">Найдено примеров: {{ total }}</p>
      <aside v-else class="help-featured">
        <p class="help-kicker">ПРОВЕРКА БЕЗ ЗАПУСКА</p><p class="help-q">{{ featured.q }}</p>
        <p class="help-a">{{ featured.a }}</p>
        <button class="btn tiny primary" type="button" aria-label="Подставить пример проверки серии в чат" @click="openInChat(featured)">В чат</button>
      </aside>
      <ul v-if="!sections.length" class="list"><li class="empty">Ничего не найдено. Попробуй другое слово.</li></ul>
      <details v-for="s in sections" :key="s.title" class="help-cat" :open="!!needle">
        <summary>{{ s.title }} <span class="muted">({{ s.items.length }})</span></summary>
        <ul class="help-list">
          <li v-for="it in s.items" :key="it.q">
            <p class="help-q">«{{ it.q }}»</p>
            <p class="help-a">{{ it.a }}</p>
            <div class="help-actions">
              <button class="btn tiny" type="button" :aria-label="'Подставить в чат: ' + it.q" @click="openInChat(it)">В чат</button>
              <button class="btn tiny" type="button" :aria-label="'Скопировать фразу: ' + it.q" @click="copy(it)">{{ copyLabel(it) }}</button>
            </div>
          </li>
        </ul>
      </details>
      <p class="hint">Кнопка «В чат» только заполняет поле. Команда отправится, когда нажмёшь «Спросить».</p>
    </section>`,
};

const aboutView = {
  setup() {
    return {
      store, PANEL_VERSION, origin: window.location.origin,
      async logout() {
        if (!confirm("Отключить этот телефон? Понадобятся логин и пароль.")) return;
        try {
          await api("logout", {});
          resetChatSession();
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

const tabBar = {
  setup() {
    const bar = ref(null);
    const wide = window.matchMedia("(min-width: 1000px)");
    const desktop = ref(wide.matches);
    const tabs = computed(() => [
      ["home", "Дом"], ["chat", "Чат"], ["items", "Записи"], ["timers", "Таймеры"],
      ...(desktop.value ? [["scenarios", "Сценарии"], ["diag", "Устройства"]] : []),
      ["more", "Ещё"],
    ]);
    const activeId = computed(() => {
      if (desktop.value && ["settings", "profile"].includes(store.screen)) return store.screen;
      return tabs.value.some(([id]) => id === store.screen) ? store.screen : "more";
    });
    function updateSize() {
      desktop.value = wide.matches;
      const nav = bar.value;
      const height = nav && getComputedStyle(nav).position === "fixed" ? nav.offsetHeight : 0;
      document.documentElement.style.setProperty("--nav-inset", height + "px");
    }
    let observer;
    onMounted(() => {
      wide.addEventListener("change", updateSize);
      updateSize();
      if (typeof ResizeObserver === "undefined") return;
      observer = new ResizeObserver(updateSize);
      observer.observe(bar.value);
    });
    onUnmounted(() => {
      wide.removeEventListener("change", updateSize);
      observer?.disconnect();
      document.documentElement.style.removeProperty("--nav-inset");
    });
    function go(id) {
      if (id === store.screen) return;
      if (store.screen === "scenarios" && store.scEditorOpen && store.scDirty) {
        store.pendingNav = id;
        return;
      }
      if (id === "scenarios") store.scenarioFrom = store.screen === "home" ? "home" : "more";
      store.screen = id;
    }
    return { bar, activeId, go, tabs, desktop };
  },
  template: `
    <aside class="rail" aria-label="Навигация">
      <div v-if="desktop" class="brand"><img class="brand-icon" alt="" width="38" height="38" src="/assistant/static/kolonka-344.png"/>Колонка</div>
      <nav ref="bar" class="tabbar" aria-label="Основные разделы">
        <button v-for="[id, label] in tabs" :key="id" class="tab" type="button"
                :class="{ on: activeId === id }" :data-tab="id"
                :aria-current="activeId === id ? 'page' : null" @click="go(id)">
          <ui-icon :name="id"/><span>{{ label }}</span>
        </button>
      </nav>
      <div v-if="desktop" class="rail-footer">
        <button class="tab" v-for="[id,label] in [['settings','Настройки'],['profile','Профиль']]" :key="id"
                type="button" :data-tab="id" :class="{ on: activeId === id }"
                :aria-current="activeId === id ? 'page' : null" @click="go(id)">
          <ui-icon :name="id"/><span>{{ label }}</span>
        </button>
      </div>
    </aside>`,
};

const app = createApp({
  setup() {
    const content = ref(null);
    const showInfo = ref(false);
    const dark = computed(() => store.dark);
    const toggleTheme = () => applyTheme(dark.value ? "light" : "dark");
    const now = ref(Date.now());
    const clock = setInterval(() => { now.value = Date.now(); }, 60000);
    onUnmounted(() => clearInterval(clock));
    const day = computed(() => {
      const format = { weekday: "long", day: "numeric", month: "long" };
      try {
        return new Intl.DateTimeFormat("ru-RU", { ...format, timeZone: store.snapshot?.timezone || "Europe/Moscow" }).format(now.value);
      } catch {
        return new Intl.DateTimeFormat("ru-RU", { ...format, timeZone: "Europe/Moscow" }).format(now.value);
      }
    });
    const sync = observeVisible(["items", "timers", "plans", "history", "memory"], () => reload(true));
    watch(() => store.screen, async (screen, previous) => {
      sync();
      showInfo.value = false;
      if (document.activeElement?.closest(".rail")) window.scrollTo(0, 0);
      await nextTick();
      const main = content.value;
      if (!main || !store.paired || store.screen !== screen) return;
      // Preserve focus set by the destination, and by persistent navigation.
      if (document.activeElement !== document.body) return;
      if (previous === "scenarios") {
        const opener = main.querySelector(screen === "home" ? "[data-home-scenario]" : '[data-more-dest="scenarios"]');
        if (opener) { opener.focus(); return; }
      }
      const title = main.querySelector("h2") || main;
      title.tabIndex = -1;
      title.focus();
    }, { flush: "post" });
    return { store, PANEL_VERSION, retry, content, showInfo, dark, toggleTheme, day };
  },
  mounted() { reload(); },
  template: `
    <div class="app" :class="{ paired: store.paired }">
      <login-view v-if="!store.paired && !store.loading" />
      <p v-else-if="store.loading" class="hint center">Загрузка…</p>
      <div v-else class="shell" :class="{ 'shell--home': store.screen === 'home' }">
        <tab-bar/>
        <header class="mast" :class="{ 'home-header': store.screen === 'home' }">
          <div class="page-id">
            <h1 v-if="store.screen === 'home'">Дом</h1>
            <span v-else class="mini-brand"><img class="brand-icon" alt="" width="38" height="38" src="/assistant/static/kolonka-344.png"/>Колонка</span>
            <p class="date">{{ day }}</p>
          </div>
          <div class="mast-tools">
            <button type="button" class="circle-btn" aria-label="О панели" title="О панели"
                    :aria-expanded="showInfo" aria-controls="homeInfo" @click="showInfo = !showInfo">
              <ui-icon name="about"/>
            </button>
            <button type="button" class="circle-btn" :aria-label="dark ? 'Светлая тема' : 'Тёмная тема'"
                    :title="dark ? 'Светлая тема' : 'Тёмная тема'" @click="toggleTheme">
              <ui-icon :name="dark ? 'sun' : 'moon'"/>
            </button>
          </div>
          <p v-show="showInfo" id="homeInfo">Мой помощник · v{{ PANEL_VERSION }}<template v-if="store.snapshot">
            · {{ store.snapshot.location }} · {{ store.snapshot.timezone }}</template></p>
        </header>
        <div v-if="store.loadError" class="card load-error">
          <p class="err">Не удалось загрузить данные: {{ store.loadError }}</p>
          <button class="btn" @click="retry">Повторить</button>
        </div>
        <main ref="content" class="content" aria-label="Содержимое раздела">
          <home-view v-if="store.screen === 'home'" />
          <chat-view v-else-if="store.screen === 'chat'" />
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
<events-view v-else-if="store.screen === 'events'" />
          <diag-view v-else-if="store.screen === 'diag'" />
          <help-view v-else-if="store.screen === 'help'" />
          <about-view v-else-if="store.screen === 'about'" />
        </main>
      </div>
      <div v-if="store.message" class="toast" :class="{ err: store.isError }"
           role="status" aria-live="polite">{{ store.message }}</div>
    </div>`,
});

app.component("ui-icon", symbolIcon);
app.component("station-art", stationArt);
app.component("login-view", loginView);
app.component("home-view", homeView);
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
app.component("events-view", eventsView);
app.component("diag-view", diagView);
app.component("help-view", helpView);
app.component("about-view", aboutView);
app.component("tab-bar", tabBar);
app.mount("#app");
