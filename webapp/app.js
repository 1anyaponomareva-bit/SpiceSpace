(() => {
  'use strict';

  const tg = window.Telegram?.WebApp ?? null;

  const BACKEND_META = (
    document.querySelector('meta[name="spicespace-backend"]')?.content || ''
  ).trim();
  const BACKEND_URL = (BACKEND_META || window.location.origin || '').replace(/\/+$/, '');
  const BOT_USERNAME = (
    document.querySelector('meta[name="spicespace-bot-username"]')?.content || 'SpiceSpacebot'
  ).replace(/^@/, '');

  /** Fallback user id when initData string is empty (URL param or initDataUnsafe). */
  let BACKEND_TELEGRAM_ID = null;

  const MONTHS = ['янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
  const MONTHS_EN = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const WEEKDAYS_SHORT = ['Вс', 'Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'];
  const WEEKDAYS_EN = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

  let profile = null;
  let tasks = [];
  let calendarData = null;
  let activeTab = 'home';
  /** User-visible times on home screen (survives stale API reloads). */
  let displayTimesCache = null;

  function getTelegramId() {
    const fromUrl = new URLSearchParams(window.location.search).get('telegram_id');
    if (fromUrl) {
      const tid = String(fromUrl).trim();
      if (/^\d+$/.test(tid)) return tid;
    }
    const user = tg?.initDataUnsafe?.user;
    if (user?.id) return String(user.id);
    return null;
  }

  function timesStorageKey() {
    const uid = tg?.initDataUnsafe?.user?.id || BACKEND_TELEGRAM_ID || getTelegramId() || '0';
    return `spicespace_display_times_v1_${uid}`;
  }

  function loadDisplayTimesFromStorage() {
    try {
      const raw = localStorage.getItem(timesStorageKey());
      if (!raw) return null;
      const o = JSON.parse(raw);
      const morning = formatTimeHHMM(o.morning, null);
      const evening = formatTimeHHMM(o.evening, null);
      if (morning && evening) return { morning, evening };
    } catch (_) {}
    return null;
  }

  function saveDisplayTimesToStorage(morning, evening) {
    const morningHm = formatTimeHHMM(morning, null);
    const eveningHm = formatTimeHHMM(evening, null);
    if (!morningHm || !eveningHm) return;
    try {
      localStorage.setItem(
        timesStorageKey(),
        JSON.stringify({ morning: morningHm, evening: eveningHm }),
      );
    } catch (_) {}
  }

  // What was on the screen last time, shown at once while fresh data loads (25.11.2026).
  // Only what the home screen draws; per person, kept 14 days, removed on reset or sign-in trouble.
  const SNAP_FIELDS = [
    'name', 'main_goal', 'final_goal', 'raw_goal', 'weekly_goal', 'current_week', 'weekly_score',
    'week_cycle_days', 'today_task', 'task_completed', 'today_completed', 'program_day', 'streak',
    'display_streak', 'cycle_start_date', 'morning_time', 'evening_time', 'daily_time',
    'language_code', 'timezone',
  ];
  const SNAP_TODAY = ['today_task', 'task_completed', 'today_completed', 'week_cycle_days', 'program_day'];

  function snapshotKey() {
    const uid = tg?.initDataUnsafe?.user?.id || getTelegramId();
    return uid ? `spicespace_snapshot_v1_${uid}` : null;
  }

  function saveSnapshot() {
    const key = snapshotKey();
    if (!key || !profile) return;
    const p = {};
    SNAP_FIELDS.forEach((k) => { if (profile[k] !== undefined) p[k] = profile[k]; });
    try {
      localStorage.setItem(key, JSON.stringify({
        day: localISODate(), at: Date.now(), profile: p, tasks, calendar: calendarData,
      }));
    } catch (_) {}
  }

  function clearSnapshot() {
    const key = snapshotKey();
    try { if (key) localStorage.removeItem(key); } catch (_) {}
  }

  function loadSnapshot() {
    const key = snapshotKey();
    if (!key) return null;
    try {
      const snap = JSON.parse(localStorage.getItem(key) || 'null');
      if (!snap?.profile?.name || Date.now() - snap.at > 14 * 86400000) return null;
      snap.today = snap.day === localISODate();
      if (!snap.today) {
        SNAP_TODAY.forEach((k) => delete snap.profile[k]); // yesterday's step is not today's
        snap.tasks = [];
        snap.calendar = null;
      }
      return snap;
    } catch (_) {
      return null;
    }
  }

  function paintSnapshot(tgUser) {
    const snap = loadSnapshot();
    if (!snap) return false;
    try {
      profile = snap.profile;
      tasks = Array.isArray(snap.tasks) ? snap.tasks : [];
      calendarData = snap.calendar;
      applyLanguageFromProfile(profile);
      showMain();
      renderAll(tgUser);
      if (!snap.today) document.getElementById('task-list').innerHTML = '';
      if (calendarData && typeof renderCalendar === 'function') renderCalendar(calendarData);
      return true;
    } catch (e) {
      console.error('snapshot failed:', e);
      clearSnapshot();
      profile = null;
      tasks = [];
      calendarData = null;
      return false;
    }
  }

  function appendTelegramIdQuery(url) {
    if (tg?.initData || url.includes('telegram_id=')) return url;
    const tid = BACKEND_TELEGRAM_ID || getTelegramId();
    if (!tid) return url;
    const sep = url.includes('?') ? '&' : '?';
    return `${url}${sep}telegram_id=${encodeURIComponent(tid)}`;
  }

  async function apiFetch(path, opts = {}) {
    if (!BACKEND_URL) {
      return { ok: false, status: 0, json: async () => ({}) };
    }
    const headers = { ...(opts.headers || {}) };
    if (tg?.initData && !headers.Authorization) {
      headers.Authorization = `tma ${tg.initData}`;
    }
    let url = `${BACKEND_URL}${path.startsWith('/') ? path : `/${path}`}`;
    url = appendTelegramIdQuery(url);
    return fetch(url, { ...opts, headers, cache: 'no-store' });
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function localISODate(d = new Date()) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const da = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${da}`;
  }

  function parseISODate(iso) {
    const [y, m, d] = iso.split('-').map(Number);
    return new Date(y, m - 1, d);
  }

  function dowKeyFromDate(d) {
    return ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'][d.getDay()];
  }

  function mondayIndex(d = new Date()) {
    return (d.getDay() + 6) % 7;
  }

  function formatTodayTag() {
    const d = new Date();
    const lang = window.userLang || 'en';
    if (lang === 'en') {
      return `${WEEKDAYS_EN[d.getDay()]} ${d.getDate()} ${MONTHS_EN[d.getMonth()]}`;
    }
    return `${WEEKDAYS_SHORT[d.getDay()]} ${d.getDate()} ${MONTHS[d.getMonth()]}`;
  }

  function pluralizeDays(n) {
    const lang = window.userLang || 'en';
    if (lang === 'en') {
      return Math.abs(n) === 1 ? t('streak_day_one') : t('streak_days');
    }
    const a = Math.abs(n) % 100;
    const b = a % 10;
    if (a > 10 && a < 20) return t('streak_days');
    if (b > 1 && b < 5) return t('streak_day_few');
    if (b === 1) return t('streak_day_one');
    return t('streak_days');
  }

  function weekBadgeText(week) {
    return `${t('week_label')} ${week} ${t('of_12')}`;
  }

  function applyGreeting() {
    const el = document.getElementById('greeting');
    if (!el) return;
    const h = new Date().getHours();
    let g = t('greeting_morning');
    if (h >= 12 && h < 18) g = t('greeting_day');
    else if (h >= 18 && h < 23) g = t('greeting_evening');
    else if (h >= 23 || h < 5) g = t('greeting_night');
    el.textContent = g;
  }

  function capFirst(s) {
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
  }

  // 30.11.2026 (Anya): one sticker on the home screen chosen by the goal sphere; she can pick her own.
  const STICKERS = ['money-fan', 'fit-woman', 'belly', 'gym-view', 'gua-sha', 'robe', 'pearl', 'orchid',
    'soul-body-mind', 'city', 'books', 'bow', 'envelope', 'coffee-top', 'bear-mug', 'palm', 'hibiscus', 'sailboats', 'lamp', 'pillows', 'glasses', 'avocado-plate',
    'book', 'coconut',
    // 30.11.2026: the rest of Anya's pictures
    'yoga-woman', 'jade-roller', 'sleep-mask', 'poodle', 'latte-top', 'matcha-top', 'iced-matcha', 'avocado-toast', 'money', 'key', 'ace-lucky', 'eight-ball',
    'alarm-600', 'alarm-530', 'foam-roller', 'wrist-weights', 'scrunchie',
    'pine', 'caviar-toast', 'car-tree', 'candy-cane-2', 'cozy-tree'];
  const STK_KEY = 'home_sticker';
  let ownSticker = null;

  function stickerUrl(name) {
    return `./stickers/${name}.webp?v=20261130`;
  }

  function sphereSticker(prof) {
    const goal = `${prof?.main_goal || ''} ${prof?.weekly_goal || ''}`.toLowerCase();
    const care = /уход|кож|лиц|массаж|скраб|волос|маск|сон|спать|медитац|дыхан|spa|skin|massage|sleep|meditat/;
    const sphere = String(prof?.cycle_flags?.fe_sphere || '');
    if (sphere === 'money') return 'money-fan';
    if (sphere === 'work') return 'city';
    if (sphere === 'love') return 'bow';
    if (sphere === 'inner') return 'gua-sha';
    if (sphere === 'health') return care.test(goal) ? 'gua-sha' : 'fit-woman';
    // typed sphere or an older goal: by the words of the goal
    if (/деньг|доход|заработ|руб|₽|\$|клиент|продаж|money|income|earn/.test(goal)) return 'money-fan';
    if (care.test(goal)) return 'gua-sha';
    if (/трен|спорт|зал|бег|йог|пилатес|фигур|вес|кг|похуд|питан|тело|workout|gym|run|yoga|weight|body/.test(goal)) return 'fit-woman';
    if (/работ|проект|бизнес|карьер|учё|учеб|книг|курс|work|career|business|study/.test(goal)) return 'city';
    return 'envelope';
  }

  // 30.11.2026 (Anya): she can put her own photo; kept in Telegram (CloudStorage, in parts) and on the device
  const OWN = 'own';
  const OWN_IMG_KEY = 'home_sticker_img';
  const OWN_PART = 3800; // a CloudStorage value is up to 4096 chars
  let ownImg = '';

  function currentSticker() {
    if (ownSticker === OWN && ownImg) return OWN;
    return STICKERS.includes(ownSticker) ? ownSticker : sphereSticker(profile);
  }

  function paintSticker() {
    const img = document.getElementById('hero-stk-img');
    if (!img) return;
    const name = currentSticker();
    const url = name === OWN ? ownImg : stickerUrl(name);
    if (img.getAttribute('src') !== url) img.setAttribute('src', url);
    img.classList.toggle('is-own', name === OWN);
    const en = (window.userLang || 'en') === 'en';
    const label = document.getElementById('hero-stk-btn');
    if (label) label.textContent = en ? 'change' : 'сменить';
    const heading = document.getElementById('stk-heading');
    if (heading) heading.textContent = en ? 'pick your picture' : 'выбери свою картинку';
    const sub = document.getElementById('stk-sub');
    if (sub) sub.textContent = en ? "you'll see it every morning" : 'её будешь видеть каждое утро';
  }

  function cloud() {
    try { return tg?.isVersionAtLeast?.('6.9') ? tg.CloudStorage : null; } catch (_) { return null; }
  }

  function loadOwnSticker() {
    try {
      ownSticker = localStorage.getItem(STK_KEY) || null;
      ownImg = localStorage.getItem(OWN_IMG_KEY) || '';
    } catch (_) {}
    const cs = cloud();
    if (!cs) return;
    try {
      cs.getItems([STK_KEY, `${OWN_IMG_KEY}_n`], (err, vals) => {
        if (err || !vals) return;
        if (vals[STK_KEY]) ownSticker = vals[STK_KEY];
        const n = Number(vals[`${OWN_IMG_KEY}_n`] || 0);
        if (!n) { paintSticker(); return; }
        const keys = Array.from({ length: n }, (_, i) => `${OWN_IMG_KEY}_${i}`);
        cs.getItems(keys, (err2, parts) => {
          if (!err2 && parts) {
            const data = keys.map((k) => parts[k] || '').join('');
            if (data.startsWith('data:image/')) {
              ownImg = data;
              try { localStorage.setItem(OWN_IMG_KEY, data); } catch (_) {}
            }
          }
          paintSticker();
        });
      });
    } catch (_) {}
  }

  function saveOwnSticker(name) {
    ownSticker = name;
    try { localStorage.setItem(STK_KEY, name); } catch (_) {}
    try { cloud()?.setItem(STK_KEY, name); } catch (_) {}
  }

  function saveOwnImage(data) {
    ownImg = data;
    try { localStorage.setItem(OWN_IMG_KEY, data); } catch (_) {}
    const cs = cloud();
    if (!cs) return;
    try {
      const n = Math.ceil(data.length / OWN_PART);
      for (let i = 0; i < n; i += 1) cs.setItem(`${OWN_IMG_KEY}_${i}`, data.slice(i * OWN_PART, (i + 1) * OWN_PART));
      cs.setItem(`${OWN_IMG_KEY}_n`, String(n));
    } catch (_) {}
  }

  // her photo made small: up to 420 px, jpeg, about 30-60 KB
  function shrinkPhoto(file) {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const im = new Image();
      im.onload = () => {
        const k = Math.min(1, 420 / Math.max(im.naturalWidth, im.naturalHeight));
        const c = document.createElement('canvas');
        c.width = Math.max(1, Math.round(im.naturalWidth * k));
        c.height = Math.max(1, Math.round(im.naturalHeight * k));
        const ctx = c.getContext('2d');
        ctx.fillStyle = '#fff';
        ctx.fillRect(0, 0, c.width, c.height);
        ctx.drawImage(im, 0, 0, c.width, c.height);
        URL.revokeObjectURL(url);
        resolve(c.toDataURL('image/jpeg', 0.8));
      };
      im.onerror = () => { URL.revokeObjectURL(url); reject(new Error('image')); };
      im.src = url;
    });
  }

  function pickOwnPhoto(sheet) {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = 'image/*';
    input.addEventListener('change', async () => {
      const file = input.files && input.files[0];
      if (!file) return;
      try {
        const data = await shrinkPhoto(file);
        saveOwnImage(data);
        saveOwnSticker(OWN);
        paintSticker();
        sheet.hidden = true;
        try { tg?.HapticFeedback?.notificationOccurred('success'); } catch (_) {}
      } catch (_) {
        alert((window.userLang || 'en') === 'en' ? 'Could not open this photo' : 'Не получилось открыть это фото');
      }
    });
    input.click();
  }

  function openStickerSheet() {
    const grid = document.getElementById('stk-grid');
    const sheet = document.getElementById('stk-sheet');
    if (!grid || !sheet) return;
    const en = (window.userLang || 'en') === 'en';
    const current = currentSticker();
    grid.innerHTML = '';
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'stk-opt stk-opt--add';
    add.innerHTML = `<span class="stk-add__plus">+</span><span class="stk-add__txt">${en ? 'my photo' : 'своё фото'}</span>`;
    add.addEventListener('click', () => pickOwnPhoto(sheet));
    grid.appendChild(add);
    const choose = (name) => {
      saveOwnSticker(name);
      paintSticker();
      sheet.hidden = true;
      try { tg?.HapticFeedback?.selectionChanged(); } catch (_) {}
    };
    const tile = (name, src, own) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'stk-opt' + (own ? ' stk-opt--own' : '') + (name === current ? ' is-on' : '');
      const im = document.createElement('img');
      im.src = src;
      im.alt = '';
      im.loading = 'lazy';
      b.appendChild(im);
      b.addEventListener('click', () => choose(name));
      grid.appendChild(b);
    };
    if (ownImg) tile(OWN, ownImg, true);
    STICKERS.forEach((name) => tile(name, stickerUrl(name), false));
    sheet.hidden = false;
  }

  function bindSticker() {
    const label = document.getElementById('hero-stk-btn');
    label?.addEventListener('click', openStickerSheet);
    document.getElementById('hero-stk-img')?.addEventListener('click', openStickerSheet);
    document.getElementById('stk-backdrop')?.addEventListener('click', () => {
      document.getElementById('stk-sheet').hidden = true;
    });
  }

  function pickName(user, prof) {
    const own = String(prof?.name || '').trim();
    // the placeholder saved when Space did not understand the name is not shown
    if (own && !['подруга', 'friend'].includes(own.toLowerCase())) return capFirst(own);
    const n = (user?.first_name || user?.username || '').trim();
    return n ? capFirst(n) : t('friend_default');
  }

  function applyStaticI18n() {
    document.documentElement.lang = window.userLang || 'en';

    const setText = (sel, key) => {
      const el = document.querySelector(sel);
      if (el) el.textContent = t(key);
    };

    setText('#sync-banner .sync-banner__text', 'sync_banner_text');
    setText('#sync-banner-open', 'sync_open');
    setText('#empty-state .empty-state__title', 'no_goal_title');
    setText('#empty-state .empty-state__text', 'no_goal_text');
    setText('#empty-open-bot', 'go_to_bot');
    setText('.welcome-title', 'welcome_title');
    setText('.welcome-desc', 'welcome_desc');
    setText('#welcome-start-btn', 'welcome_btn');
    setText('.welcome-trial', 'welcome_trial');

    const setLabelWithSvg = (selector, key) => {
      const el = document.querySelector(selector);
      if (!el) return;
      const svg = el.querySelector('svg');
      el.textContent = '';
      if (svg) el.appendChild(svg);
      el.append(` ${t(key)}`);
    };

    setLabelWithSvg('.month-card .card-label', 'goal_12weeks');
    setText('.week-card .card-label', 'goal_week');
    setLabelWithSvg('.today-card .card-label', 'tasks_today');
    setText('.streak-card .card-label', 'streak_label');
    setText('.time-item:first-child .time-label', 'morning_time');
    setText('.time-item:nth-child(3) .time-label', 'evening_time');

    const editTimesBtn = document.getElementById('edit-times-btn');
    if (editTimesBtn) editTimesBtn.textContent = t('change_btn');

    const editNameBtn = document.getElementById('edit-name-btn');
    if (editNameBtn) editNameBtn.setAttribute('aria-label', t('edit_name'));

    setText('#btn-change-12w', 'change_goal_12w');
    setText('#btn-change-weekly', 'change_goal_weekly');
    setText('#btn-reset', 'settings_reset');
    setText('#btn-subscription', 'settings_subscription');
    setText('#btn-support', 'settings_support');
    setText('#btn-stop', 'settings_stop');
    setText('#settings-lang-label', 'settings_language');
    document.querySelectorAll('.lang-chip').forEach((b) => {
      b.classList.toggle('active', b.dataset.lang === (window.userLang || 'en'));
    });

    setText('.calendar-title', 'weeks_12');
    const legends = document.querySelectorAll('.calendar-legend .legend-item');
    const legendKeys = ['done_label', 'partial_label', 'no_label', 'no_data_label', 'future_label'];
    legends.forEach((el, i) => {
      if (legendKeys[i]) {
        const dot = el.querySelector('.legend-dot');
        el.textContent = '';
        if (dot) el.appendChild(dot);
        el.append(` ${t(legendKeys[i])}`);
      }
    });

    const tabHome = document.querySelector('.tab-bar__btn[data-tab="home"]');
    const tabCal = document.querySelector('.tab-bar__btn[data-tab="calendar"]');
    if (tabHome) tabHome.textContent = t('tab_home');
    if (tabCal) tabCal.textContent = t('tab_progress');

    setText('#edit-name-heading', 'edit_name_title');
    const nameInput = document.getElementById('edit-name-input');
    if (nameInput) nameInput.placeholder = t('name_placeholder');
    setText('#edit-name-cancel', 'cancel');
    setText('#edit-name-save', 'save');

    setText('#edit-times-heading', 'times_sheet_title');
    const morningLbl = document.querySelector('label.edit-times-sheet__field');
    const eveningLbl = document.querySelectorAll('label.edit-times-sheet__field')[1];
    if (morningLbl) {
      const inp = morningLbl.querySelector('input');
      const savedVal = inp?.value;
      morningLbl.textContent = '';
      morningLbl.append(t('morning_field'));
      if (inp) {
        if (savedVal) inp.value = savedVal;
        morningLbl.appendChild(inp);
      }
    }
    if (eveningLbl) {
      const inp = eveningLbl.querySelector('input');
      const savedVal = inp?.value;
      eveningLbl.textContent = '';
      eveningLbl.append(t('evening_field'));
      if (inp) {
        if (savedVal) inp.value = savedVal;
        eveningLbl.appendChild(inp);
      }
    }
    setText('#edit-times-cancel', 'cancel');
    setText('#edit-times-save', 'save');
    applySubscriptionI18n();
  }

  function applySubscriptionI18n() {
    document.querySelectorAll('#screen-subscription [data-i18n]').forEach((el) => {
      const key = el.getAttribute('data-i18n');
      const val = key ? t(key) : '';
      if (val && val !== key) el.textContent = val;
    });
    const back = document.getElementById('sub-back');
    if (back) back.textContent = t('sub_back');
    renderSubscriptionStatus(profile);
  }

  function formatSubDaysLeft(days, dateIso) {
    return t('sub_days_left')
      .replace('{days}', String(days))
      .replace('{daysLabel}', pluralizeDays(days));
  }

  function formatSubDate(iso) {
    const d = parseISODate(iso);
    const lang = window.userLang || 'en';
    if (lang === 'en') {
      return `${MONTHS_EN[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}`;
    }
    return `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`;
  }

  function profilePremiumActive(prof) {
    if (!prof?.subscription_end || !isPremiumActive(prof)) return false;
    const premium = prof.is_premium;
    if (premium === false || premium === 0 || premium === '0') return false;
    if (typeof premium === 'string' && premium.toLowerCase() === 'false') return false;
    return true;
  }

  function isPremiumActive(prof) {
    if (!prof?.subscription_end) return false;
    const end = parseISODate(prof.subscription_end);
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    end.setHours(0, 0, 0, 0);
    return end >= today;
  }

  // The plan cards are a choice (Anya, 23.11.2026: «тыкала, думала это 2 кнопки»)
  let selectedPlan = '3m';

  function renderSelectedPlan() {
    document.querySelectorAll('#subscription-plans .plan-card').forEach((el) => {
      el.setAttribute('aria-checked', String(el.dataset.plan === selectedPlan));
    });
    const btn = document.getElementById('sub-subscribe');
    const price = document.getElementById(`sub-price-${selectedPlan}`)?.textContent || '';
    if (btn) {
      btn.textContent = t('sub_subscribe_plan')
        .replace('{plan}', t(`sub_plan_${selectedPlan}`))
        .replace('{price}', price);
    }
  }

  function selectPlan(plan) {
    if (!plan || plan === selectedPlan) return;
    selectedPlan = plan;
    haptic('light');
    renderSelectedPlan();
  }

  function renderSubscriptionStatus(prof) {
    const statusEl = document.getElementById('sub-status');
    const daysEl = document.getElementById('sub-days');
    const plansEl = document.getElementById('subscription-plans');
    const subBtn = document.getElementById('sub-subscribe');
    const noteEl = document.getElementById('sub-note');
    const cancelBtn = document.getElementById('sub-cancel');
    if (!statusEl || !daysEl) return;
    const sub = prof?.subscription || {};
    const p1 = document.getElementById('sub-price-1m');
    const p3 = document.getElementById('sub-price-3m');
    if (p1 && sub.price_1m) p1.textContent = sub.price_1m;
    if (p3 && sub.price_3m) p3.textContent = sub.price_3m;
    renderSelectedPlan();
    const active = sub.active ?? profilePremiumActive(prof);
    const until = sub.until || prof?.subscription_end || '';
    if (active && until) {
      const end = parseISODate(until);
      const today = new Date();
      today.setHours(0, 0, 0, 0);
      end.setHours(0, 0, 0, 0);
      const days = Math.ceil((end - today) / (1000 * 60 * 60 * 24));
      statusEl.textContent = t('sub_active_until').replace('{date}', formatSubDate(until));
      statusEl.classList.add('sub-status--active');
      const renew = sub.auto_renew ? t('sub_renews') : (sub.plan ? t('sub_ends') : '');
      daysEl.textContent = [formatSubDaysLeft(days, until), renew].filter(Boolean).join(' · ');
    } else if (sub.trial && sub.trial_until) {
      statusEl.textContent = t('sub_trial_until').replace('{date}', formatSubDate(sub.trial_until));
      statusEl.classList.remove('sub-status--active');
      daysEl.textContent = '';
    } else if (sub.available && !sub.paywall) {
      statusEl.textContent = t('sub_free_now');
      statusEl.classList.remove('sub-status--active');
      daysEl.textContent = '';
    } else if (sub.available) {
      statusEl.textContent = t('sub_inactive');
      statusEl.classList.remove('sub-status--active');
      daysEl.textContent = '';
    } else {
      statusEl.textContent = t('sub_unavailable');
      statusEl.classList.remove('sub-status--active');
      daysEl.textContent = '';
    }
    // While paid days remain, a second purchase would only waste them.
    const canBuy = Boolean(sub.available) && !active;
    if (plansEl) plansEl.hidden = !canBuy;
    if (subBtn) subBtn.hidden = !canBuy;
    if (noteEl) noteEl.hidden = !canBuy;
    if (cancelBtn) cancelBtn.hidden = !(active && sub.auto_renew);
  }

  async function startSubscriptionCheckout() {
    const btn = document.getElementById('sub-subscribe');
    if (btn) btn.disabled = true;
    try {
      const resp = await apiFetch('/api/subscribe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ plan: selectedPlan }),
      });
      if (!resp.ok) {
        alert(t('sub_invoice_error'));
        return;
      }
      haptic('light');
      if (tg) tg.close();
    } catch (e) {
      console.error('subscribe failed:', e);
      alert(t('sub_invoice_error'));
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function cancelAutoRenew() {
    const sub = profile?.subscription || {};
    const until = sub.until ? formatSubDate(sub.until) : '';
    if (!confirm(t('sub_cancel_confirm').replace('{date}', until))) return;
    const btn = document.getElementById('sub-cancel');
    if (btn) btn.disabled = true;
    try {
      const resp = await apiFetch('/api/subscription/cancel', { method: 'POST' });
      if (!resp.ok) {
        alert(t('sub_cancel_failed'));
        return;
      }
      const data = await resp.json();
      if (profile && data?.subscription) profile.subscription = data.subscription;
      hapticSuccess();
      renderSubscriptionStatus(profile);
    } catch (e) {
      console.error('cancel failed:', e);
      alert(t('sub_cancel_failed'));
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function openSubscriptionScreen() {
    const screen = document.getElementById('screen-subscription');
    const home = document.getElementById('screen-home');
    const cal = document.getElementById('screen-calendar');
    if (home) {
      home.hidden = true;
      home.classList.remove('screen--active');
    }
    if (cal) {
      cal.hidden = true;
      cal.classList.remove('screen--active');
    }
    if (screen) {
      screen.hidden = false;
      screen.classList.add('screen--active');
    }
    const tabBar = document.getElementById('tab-bar');
    if (tabBar) tabBar.hidden = true;
    await loadProfile({ skipRender: true });
    applySubscriptionI18n();
    renderSubscriptionStatus(profile);
    haptic('light');
  }

  function closeSubscriptionScreen() {
    const screen = document.getElementById('screen-subscription');
    if (screen) {
      screen.hidden = true;
      screen.classList.remove('screen--active');
    }
    const tabBar = document.getElementById('tab-bar');
    if (tabBar) tabBar.hidden = false;
    switchTab(activeTab || 'home');
  }

  function bindSubscription() {
    document.getElementById('btn-support')?.addEventListener('click', () => {
      const url = 'https://t.me/panomareva';
      if (tg?.openTelegramLink) {
        try { tg.openTelegramLink(url); return; } catch (_) {}
      }
      window.open(url, '_blank');
    });
    document.getElementById('btn-subscription')?.addEventListener('click', () => {
      openSubscriptionScreen();
    });
    document.getElementById('sub-back')?.addEventListener('click', () => {
      closeSubscriptionScreen();
    });
    document.querySelectorAll('#subscription-plans .plan-card').forEach((el) => {
      el.addEventListener('click', () => selectPlan(el.dataset.plan));
    });
    document.getElementById('sub-subscribe')?.addEventListener('click', () => {
      startSubscriptionCheckout();
    });
    document.getElementById('sub-cancel')?.addEventListener('click', () => {
      cancelAutoRenew();
    });
  }

  function applyLanguageFromProfile(prof) {
    const urlLang = new URLSearchParams(window.location.search).get('lang');
    if (urlLang === 'ru' || urlLang === 'en') {
      window.userLang = urlLang;
    } else {
      const lc = String(prof?.language_code || tg?.initDataUnsafe?.user?.language_code || '').toLowerCase();
      window.userLang = lc.startsWith('ru') ? 'ru' : 'en';
    }
    document.documentElement.lang = window.userLang;
    applyStaticI18n();
    applyGreeting();
  }

  // Language chips in settings (Anya, 21.11.2026): the bot then writes in this language too.
  function bindLanguageSwitch(rerender) {
    document.querySelectorAll('.lang-chip').forEach((btn) => {
      btn.addEventListener('click', () => {
        const lang = btn.dataset.lang === 'ru' ? 'ru' : 'en';
        if (lang === (window.userLang || 'en')) return;
        haptic();
        window.userLang = lang;
        try {
          const url = new URL(window.location.href);
          url.searchParams.set('lang', lang);
          window.history.replaceState(null, '', url.toString());
        } catch (_) {}
        applyStaticI18n();
        applyGreeting();
        try { rerender(); } catch (_) {}
        syncLanguageCode();
      });
    });
  }

  function syncLanguageCode() {
    const lang = window.userLang || 'en';
    if (profile?.language_code === lang) return;
    if (profile) profile.language_code = lang;
    apiFetch('/api/profile/language', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ language_code: lang }),
    }).catch(() => {});
  }

  function haptic(type = 'light') {
    try { tg?.HapticFeedback?.impactOccurred?.(type); } catch (_) {}
  }

  function hapticSuccess() {
    try { tg?.HapticFeedback?.notificationOccurred?.('success'); } catch (_) {}
  }

  function setCanEditName(enabled) {
    const btn = document.getElementById('edit-name-btn');
    if (btn) btn.hidden = !enabled;
  }

  function setGoalActionsVisible(visible) {
    ['btn-change-12w', 'btn-change-weekly'].forEach((id) => {
      const btn = document.getElementById(id);
      if (btn) btn.hidden = !visible;
    });
  }

  function setCanEditTimes(enabled) {
    const btn = document.getElementById('edit-times-btn');
    if (btn) btn.hidden = !enabled;
  }

  function formatTimeHHMM(raw, fallback) {
    const s = String(raw || '').trim();
    const m = s.match(/^(\d{1,2}):(\d{2})/);
    if (!m) return fallback;
    return `${String(Number(m[1])).padStart(2, '0')}:${m[2]}`;
  }

  function formatTime(hhmm) {
    if (!hhmm) return '';
    const parts = String(hhmm).trim().match(/^(\d{1,2}):(\d{2})/);
    if (!parts) return String(hhmm);
    const h = Number(parts[1]);
    const m = Number(parts[2]);
    const period = h >= 12 ? 'PM' : 'AM';
    const hour = h % 12 || 12;
    return `${hour}:${String(m).padStart(2, '0')} ${period}`;
  }

  function formatTimeForDisplay(hhmm, fallback) {
    return formatTime(formatTimeHHMM(hhmm, fallback));
  }

  function profileMorningTime(prof) {
    // daily_time is canonical in Supabase; morning_time may be stale.
    return formatTimeHHMM(prof?.daily_time || prof?.morning_time, '09:00');
  }

  function profileEveningTime(prof) {
    return formatTimeHHMM(prof?.evening_time, '21:00');
  }

  function applyTimesToProfile(prof, morning, evening) {
    const base = { ...(prof || {}) };
    if (morning) {
      const mt = formatTimeHHMM(morning, null);
      if (mt) {
        base.morning_time = mt;
        base.daily_time = mt;
      }
    }
    if (evening) {
      const et = formatTimeHHMM(evening, null);
      if (et) base.evening_time = et;
    }
    return base;
  }

  function syncDisplayTimesCache(morning, evening) {
    const m = formatTimeHHMM(morning, null);
    const e = formatTimeHHMM(evening, null);
    if (!displayTimesCache) {
      displayTimesCache = { morning: '09:00', evening: '21:00' };
    }
    if (m) displayTimesCache.morning = m;
    if (e) displayTimesCache.evening = e;
    saveDisplayTimesToStorage(displayTimesCache.morning, displayTimesCache.evening);
    return displayTimesCache;
  }

  function getDisplayTimes(prof) {
    if (displayTimesCache?.morning && displayTimesCache?.evening) {
      return { ...displayTimesCache };
    }
    const stored = loadDisplayTimesFromStorage();
    if (stored) {
      syncDisplayTimesCache(stored.morning, stored.evening);
      return { ...displayTimesCache };
    }
    const p = prof || profile;
    return {
      morning: profileMorningTime(p),
      evening: profileEveningTime(p),
    };
  }

  /** Paint home-screen 🌅/🌙 times (localStorage + cache beat stale API). */
  function paintMainScreenTimes(morning, evening) {
    const stored = loadDisplayTimesFromStorage();
    const cache = syncDisplayTimesCache(
      morning ?? stored?.morning ?? displayTimesCache?.morning,
      evening ?? stored?.evening ?? displayTimesCache?.evening,
    );
    const m = cache.morning;
    const e = cache.evening;
    document.querySelectorAll(
      '#morning-time-val, .time-value--morning, .times-card .time-item:first-child .time-value',
    ).forEach((el) => {
      el.textContent = m;
      el.setAttribute('data-hm', m);
    });
    document.querySelectorAll(
      '#evening-time-val, .time-value--evening, .times-card .time-item:nth-child(3) .time-value',
    ).forEach((el) => {
      el.textContent = e;
      el.setAttribute('data-hm', e);
    });
    return cache;
  }

  function initTelegram() {
    if (!tg) return;
    document.body.classList.add('tg-app');
    try { tg.ready(); } catch (_) {}
    try { tg.expand(); } catch (_) {}
    try { tg.disableVerticalSwipes?.(); } catch (_) {}
    try {
      const pageBg = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim() || '#F5F4F0';
      tg.setHeaderColor?.(pageBg);
      tg.setBackgroundColor?.(pageBg);
    } catch (_) {}
    const h = tg.viewportStableHeight || tg.viewportHeight;
    if (h && Number.isFinite(h)) {
      document.documentElement.style.setProperty('--tg-app-height', `${h}px`);
    }
  }

  function buildDemoProfile() {
    return {
      name: t('demo_name'),
      main_goal: t('demo_goal'),
      weekly_goal: '',
      streak: 0,
      display_streak: 0,
      current_week: 1,
      weekly_score: 0,
      morning_time: '09:00',
      evening_time: '21:00',
    };
  }

  function profileHasGoals(prof) {
    return Boolean(String(prof?.main_goal || '').trim());
  }

  function openBotChat(startPayload) {
    const payload = (startPayload || 'webapp').replace(/^\//, '');
    const link = `https://t.me/${BOT_USERNAME}?start=${encodeURIComponent(payload)}`;
    if (tg?.openTelegramLink) {
      try { tg.openTelegramLink(link); return; } catch (_) {}
    }
    window.open(link, '_blank');
  }

  async function startGoalChange(mode) {
    const path = mode === 'weekly' ? '/api/profile/change-weekly' : '/api/profile/change-12w';
    const btn = mode === 'weekly'
      ? document.getElementById('btn-change-weekly')
      : document.getElementById('btn-change-12w');
    if (btn) btn.disabled = true;
    try {
      const resp = await apiFetch(path, { method: 'POST' });
      if (!resp.ok) {
        alert(t('save_failed') || 'Could not start. Try again.');
        return;
      }
      haptic('light');
      if (tg) tg.close();
    } catch (e) {
      console.error('startGoalChange failed:', e);
      alert(t('save_failed') || 'Could not start. Try again.');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function showSyncBanner(messageKey) {
    const el = document.getElementById('sync-banner');
    const textEl = el?.querySelector('.sync-banner__text');
    if (textEl && messageKey) textEl.textContent = t(messageKey);
    if (el) el.hidden = false;
  }

  function hideSyncBanner() {
    const el = document.getElementById('sync-banner');
    if (el) el.hidden = true;
  }

  function hasTelegramSession() {
    if ((tg?.initData || '').trim()) return true;
    if (tg?.initDataUnsafe?.user?.id) return true;
    return Boolean(getTelegramId());
  }

  function shouldShowWelcomeScreen(status) {
    return (status === 401 || status === 404) && !hasTelegramSession();
  }

  function showWelcomeScreen(status) {
    if (!shouldShowWelcomeScreen(status)) {
      hideWelcomeScreen();
      return;
    }
    hideSyncBanner();
    document.getElementById('empty-state').hidden = true;
    const home = document.getElementById('screen-home');
    if (home) {
      home.hidden = true;
      home.classList.remove('screen--active');
    }
    const tabBar = document.getElementById('tab-bar');
    if (tabBar) tabBar.hidden = true;
    const cal = document.getElementById('screen-calendar');
    if (cal) {
      cal.hidden = true;
      cal.classList.remove('screen--active');
    }
    const sub = document.getElementById('screen-subscription');
    if (sub) {
      sub.hidden = true;
      sub.classList.remove('screen--active');
    }
    const welcome = document.getElementById('welcome-screen');
    if (welcome) welcome.hidden = false;
  }

  function hideWelcomeScreen() {
    const welcome = document.getElementById('welcome-screen');
    if (welcome) welcome.hidden = true;
  }

  function showMain() {
    hideWelcomeScreen();
    document.getElementById('empty-state').hidden = true;
    const home = document.getElementById('screen-home');
    if (home) {
      home.hidden = false;
      home.classList.add('screen--active');
    }
    const tabBar = document.getElementById('tab-bar');
    if (tabBar) tabBar.hidden = false;
  }

  function showIncompleteProfileState() {
    const title = document.querySelector('#empty-state .empty-state__title');
    const text = document.querySelector('#empty-state .empty-state__text');
    const btn = document.getElementById('empty-open-bot');
    if (title) title.textContent = t('incomplete_title');
    if (text) text.textContent = t('incomplete_text');
    if (btn) btn.textContent = t('incomplete_btn');
    showEmptyState();
  }

  function showEmptyState() {
    hideWelcomeScreen();
    document.getElementById('empty-state').hidden = false;
    const home = document.getElementById('screen-home');
    if (home) {
      home.hidden = true;
      home.classList.remove('screen--active');
    }
    const tabBar = document.getElementById('tab-bar');
    if (tabBar) tabBar.hidden = true;
    hideSyncBanner();
    document.getElementById('settings-block')?.classList.add('loaded');
  }

  function switchTab(tab) {
    activeTab = tab;
    const home = document.getElementById('screen-home');
    const cal = document.getElementById('screen-calendar');
    document.querySelectorAll('.tab-bar__btn').forEach((btn) => {
      const on = btn.getAttribute('data-tab') === tab;
      btn.classList.toggle('tab-bar__btn--active', on);
      btn.setAttribute('aria-current', on ? 'page' : 'false');
    });
    if (home) {
      home.classList.toggle('screen--active', tab === 'home');
      home.hidden = tab !== 'home';
    }
    if (cal) {
      cal.classList.toggle('screen--active', tab === 'calendar');
      cal.hidden = tab !== 'calendar';
    }
    if (tab === 'calendar') {
      loadPlanner();
      fetchCalendar().then((data) => {
        if (data) {
          calendarData = data;
          if (profile && data.weekly_score != null) profile.weekly_score = data.weekly_score;
          renderCalendar(data);
        } else {
          renderCalendar();
        }
      });
    }
    haptic('light');
  }

  function todayTaskCompletionStatus(prof) {
    const tc = prof?.task_completed;
    if (tc === 'true') return 'done';
    if (tc === 'false') return 'missed';
    return 'pending';
  }

  function getDayStatus(day) {
    if (day.task_completed === 'true') return 'done';
    if (day.task_completed === 'false') return 'missed';
    if (day.task_completed === 'partial') return 'partial';
    if (day.is_future) return 'future';
    if (day.is_recap_day) return 'recap';
    if (day.is_today) return 'today';
    return 'no-data';
  }

  function cycleDayStatus(d) {
    if (d.task_completed === 'true') return 'done';
    if (d.task_completed === 'false') return 'missed';
    if (d.task_completed === 'partial') return 'partial';
    if (d.is_future) return 'future';
    if (d.is_recap_day && !d.task_completed) return 'recap';
    if (d.is_today) return 'today';
    return 'empty';
  }

  function isTaskCompletedStrict(prof) {
    return todayTaskCompletionStatus(prof) === 'done';
  }

  function renderCalendar(data) {
    if (data != null) calendarData = data;
    const host = document.getElementById('calendar-grid');
    const badge = document.getElementById('calendar-week-badge');
    const dowHost = document.querySelector('.calendar-dow');
    if (dowHost) {
      const labels = ['1', '2', '3', '4', '5', '6', '7'];
      dowHost.innerHTML = `<span></span>${labels.map((d) => `<span>${d}</span>`).join('')}`;
    }
    if (!host || !calendarData) return;

    const cw = Number(calendarData.current_week || profile?.current_week || 1);
    if (badge) badge.textContent = weekBadgeText(cw);

    const days = Array.isArray(calendarData.days) ? calendarData.days : [];
    const rows = [];
    for (let w = 0; w < 12; w++) {
      const slice = days.slice(w * 7, w * 7 + 7);
      const cells = slice.map((d) => {
        const status = getDayStatus(d);
        return (
          `<div class="calendar-cell">` +
          `<div class="day-dot ${status}" title="${escapeHtml(d.date || '')}"></div>` +
          `</div>`
        );
      }).join('');
      rows.push(
        `<div class="calendar-row${w + 1 === cw ? ' calendar-row--current' : ''}">` +
        `<span class="calendar-row-label">${t('week_short')} ${w + 1}</span>${cells}</div>`
      );
    }
    host.innerHTML = rows.join('');
  }

  // «Мой планер» (Anya, 29.11.2026): the week page the bot fills in; marks today and yesterday.
  let plannerData = null;
  let plannerWeek = 0;
  let plannerBusy = false;

  async function loadPlanner() {
    try {
      const resp = await apiFetch('/api/planner');
      if (!resp.ok) return;
      plannerData = await resp.json();
      plannerWeek = Number(plannerData.current_week || 1);
      renderPlanner();
    } catch (e) {
      console.error('planner load failed:', e);
    }
  }

  function plannerDate(iso) {
    const d = new Date(`${iso}T12:00:00`);
    try {
      return d.toLocaleDateString(window.userLang === 'ru' ? 'ru-RU' : 'en-US', { day: 'numeric', month: 'short' });
    } catch (_) {
      return iso;
    }
  }

  function plField(key, value) {
    if (!value) return '';
    return `<div class="pl-field"><p class="pl-label">${escapeHtml(t(key))}</p><p class="pl-value">${escapeHtml(value)}</p></div>`;
  }

  // 30.11.2026 (Anya): the home screen of the approved mockup: «зачем», the week %, today's step with marks
  let plannerAsked = false;

  function renderHomeSub(prof) {
    const el = document.getElementById('home-sub');
    if (!el || !prof) return;
    const en = (window.userLang || 'en') === 'en';
    const day = Math.max(1, Number(prof.program_day) || programDayFromProfile(prof));
    const streak = Number(prof.streak || 0);
    let html = escapeHtml(en ? `day ${Math.min(day, 84)} of 84` : `день ${Math.min(day, 84)} из 84`);
    if (streak > 1) {
      html += ` · <i class="home-sub__dot">●</i> ${escapeHtml(en ? `${streak} days in a row` : `${streak} ${pluralizeDays(streak)} подряд`)}`;
    }
    el.innerHTML = html;
  }

  function homeWeek() {
    if (!plannerData) return null;
    const weeks = Array.isArray(plannerData.weeks) ? plannerData.weeks : [];
    const cur = Number(plannerData.current_week || 1);
    return weeks.find((w) => Number(w.n) === cur) || weeks[weeks.length - 1] || null;
  }

  // 7.12.2026 (Anya): the goal's steps - today's checklist, «мой путь», the week tracker.
  // A tap on a step: done, again - minimum, again - pause, again - nothing.
  const STEP_NEXT = { '': 'done', done: 'min', min: 'pause', pause: '' };

  function stepToday() {
    const wk = homeWeek();
    const day = wk && !wk.locked ? (wk.days || []).find((d) => d.today) : null;
    return day ? day.date : localISODate();
  }

  function stepDayLabel(iso) {
    const d = new Date(`${iso}T12:00:00`);
    try {
      return d.toLocaleDateString(window.userLang === 'ru' ? 'ru-RU' : 'en-US', { weekday: 'short', day: 'numeric', month: 'short' });
    } catch (_) {
      return iso;
    }
  }

  function renderPath() {
    const host = document.getElementById('path-card');
    if (!host) return;
    const p = plannerData && plannerData.path;
    if (!p) {
      host.hidden = true;
      return;
    }
    const en = (window.userLang || 'en') === 'en';
    const list = Array.isArray(plannerData.today_steps) ? plannerData.today_steps : [];
    const got = list.filter((s) => s.mark === 'done' || s.mark === 'min').length;
    const days = (n) => (en ? `${n} ${n === 1 ? 'day' : 'days'}` : `${n} ${pluralizeDays(n)}`);
    const L = 2 * Math.PI * 41;
    const off = L * (1 - Math.max(0, Math.min(1, Number(p.day) / Number(p.of || 84))));
    const stat = (k, v) => `<div class="path-st"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`;
    host.innerHTML =
      `<p class="card-label">${en ? 'my path' : 'мой путь'}</p>` +
      `<div class="path">` +
      `<div class="path-ring"><svg viewBox="0 0 96 96" aria-hidden="true">` +
      `<circle cx="48" cy="48" r="41" fill="none" stroke="#D3CDC6" stroke-width="6"/>` +
      `<circle cx="48" cy="48" r="41" fill="none" stroke="#8C4450" stroke-width="6" stroke-linecap="round" stroke-dasharray="${L.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}"/>` +
      `</svg><b>${escapeHtml(String(p.day))}<small>${en ? 'of 84' : 'из 84'}</small></b></div>` +
      `<div class="path-stats">` +
      stat(en ? 'in a row' : 'подряд', days(Number(p.streak || 0))) +
      stat(en ? 'left' : 'осталось', days(Number(p.left || 0))) +
      // Anya 7.12: «Сегодня выполнено шагов 1 из 3», the last line
      (list.length ? stat(en ? 'steps done today' : 'сегодня выполнено шагов', `${got} ${en ? 'of' : 'из'} ${list.length}`) : '') +
      `</div></div>`;
    host.hidden = false;
  }

  function renderStepsToday() {
    const host = document.getElementById('steps-card');
    if (!host) return;
    const list = plannerData && Array.isArray(plannerData.today_steps) ? plannerData.today_steps : [];
    if (!list.length) {
      host.hidden = true;
      return;
    }
    const en = (window.userLang || 'en') === 'en';
    const iso = stepToday();
    const markWord = { min: en ? 'minimum' : 'минимум', pause: en ? 'pause' : 'пауза' };
    const rows = list.map((s) => {
      const m = s.mark || '';
      const next = STEP_NEXT[m] ?? 'done';
      const sub = [s.when, markWord[m]].filter(Boolean).join(' · ');
      return (
        `<div class="step-row step-row--${m || 'none'}">` +
        `<button type="button" class="step-tick step-tick--${m || 'none'}" data-step="${escapeHtml(s.id)}" data-step-date="${escapeHtml(iso)}" data-step-mark="${next}" aria-label="${escapeHtml((en ? 'Mark: ' : 'Отметить: ') + s.title)}">${m === 'done' ? '✓' : ''}</button>` +
        `<span class="step-t"><span class="step-t__name">${escapeHtml(s.title)}</span><small>${escapeHtml(sub)}</small></span>` +
        `<span class="step-time">${escapeHtml(s.time || '')}</span>` +
        `</div>`
      );
    }).join('');
    host.innerHTML =
      `<div class="today-card__head"><p class="card-label">${en ? 'my checklist for today' : 'мой чек-лист на сегодня'}</p>` +
      `<span class="badge badge--muted">${escapeHtml(stepDayLabel(iso))}</span></div>` +
      `<p class="steps-hint">${en ? 'steps that repeat by your plan · tap again for minimum or pause' : 'шаги, которые повторяются по твоему плану · нажми ещё раз - минимум или пауза'}</p>` +
      `<div class="step-list">${rows}</div>` +
      `<button type="button" class="step-edit-btn" data-steps-edit="1">${en ? '✏️ change steps' : '✏️ изменить шаги'}</button>`;
    host.hidden = false;
  }

  function renderStepTracker(wk) {
    const en = (window.userLang || 'en') === 'en';
    const steps = Array.isArray(wk.steps) ? wk.steps : [];
    if (!steps.length) return '';
    const plan = steps.map((s) =>
      `<li>${escapeHtml(String(s.title || '').toLowerCase())}: ${escapeHtml(s.when || '')}${s.time ? `, ${escapeHtml(s.time)}` : ''}</li>`
    ).join('');
    const hard = String(wk.step_min || '').trim();
    let html =
      `<div class="pl-plan"><p class="pl-label">${en ? 'my plan for the week' : 'мой план на неделю'}</p>` +
      `<ul class="pl-plan__list">${plan}</ul>` +
      `<button type="button" class="step-edit-btn" data-steps-edit="1">${en ? '✏️ change steps' : '✏️ изменить шаги'}</button>` +
      (hard ? `<p class="pl-label pl-plan__hard">${en ? 'on a hard day' : 'в тяжёлый день'}</p><p class="pl-value">${escapeHtml(hard)}</p>` : '') +
      `</div>`;
    const dows = (wk.days || []).map((d) => String(d.dow || '').toLowerCase());
    const cells0 = steps[0].cells || [];
    let grid = '<span></span>' + cells0.map((c, i) =>
      `<span class="trk-hd${c.today ? ' trk-hd--today' : ''}">${escapeHtml(dows[i] || '')}</span>`
    ).join('');
    steps.forEach((s) => {
      grid += `<span class="trk-nm">${escapeHtml(s.title)}<small>${escapeHtml(s.when || '')}</small></span>`;
      (s.cells || []).forEach((c) => {
        if (!c.planned) {
          grid += '<span class="trk-cell trk-cell--off" aria-hidden="true">·</span>';
          return;
        }
        const m = c.mark || '';
        let cls = m === 'done' ? 'ok' : m === 'min' ? 'min' : m === 'pause' ? 'miss' : '';
        if (!m && !c.future && !c.today) cls = 'miss';
        const td = c.today ? ' trk-cell--td' : '';
        const mod = cls ? ` trk-cell--${cls}` : '';
        if (c.can_mark) {
          grid += `<button type="button" class="trk-cell${mod}${td}" data-step="${escapeHtml(s.id)}" data-step-date="${escapeHtml(c.date)}" data-step-mark="${STEP_NEXT[m] ?? 'done'}" aria-label="${escapeHtml((en ? 'Mark: ' : 'Отметить: ') + s.title)}">${m === 'done' ? '✓' : ''}</button>`;
        } else {
          grid += `<span class="trk-cell${mod}${td}">${m === 'done' ? '✓' : ''}</span>`;
        }
      });
    });
    const legend = en
      ? [['ok', 'done'], ['min', 'minimum'], ['miss', 'missed'], ['', 'ahead']]
      : [['ok', 'сделала'], ['min', 'минимум'], ['miss', 'пропуск'], ['', 'впереди']];
    html +=
      `<div class="trk-card"><div class="trk-head"><p class="pl-label">${en ? 'my steps this week' : 'мои шаги на неделе'}</p>` +
      (typeof wk.pct === 'number' ? `<span class="pl-pill">${en ? 'done' : 'сделано'} ${wk.pct}%</span>` : '') +
      `</div><div class="trk">${grid}</div>` +
      `<div class="trk-legend">${legend.map(([c, l]) => `<span><i class="trk-cell${c ? ` trk-cell--${c}` : ''}"></i>${escapeHtml(l)}</span>`).join('')}</div></div>`;
    return html;
  }

  // 7.12.2026 (Anya: «я не могу откорректировать шаги»): change, add and take away steps by hand.
  let stepsDraft = [];
  const STEPS_MAX = 8;

  function stepsEditorText() {
    const en = (window.userLang || 'en') === 'en';
    return en
      ? { title: 'My steps', hint: 'What you do regularly for your goal, and on which days.', name: 'Step', del: 'Remove', add: '+ new step', save: 'Save', cancel: 'Cancel', ph: 'e.g. bed by 1:00', err: 'Every step needs a name and at least one day', fail: 'Could not save. Check your connection and try again.', dows: ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'], every: 'every day' }
      : { title: 'Мои шаги', hint: 'Что ты делаешь регулярно для цели и в какие дни.', name: 'Шаг', del: 'Убрать', add: '+ новый шаг', save: 'Сохранить', cancel: 'Отмена', ph: 'например, спать до 01:00', err: 'У каждого шага нужно название и хотя бы один день', fail: 'Не получилось сохранить. Проверь интернет и попробуй ещё раз.', dows: ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'], every: 'каждый день' };
  }

  function renderStepsEditor(errMsg) {
    const box = document.getElementById('steps-editor');
    if (!box) return;
    const tx = stepsEditorText();
    const rows = stepsDraft.map((s, i) => {
      const chips = tx.dows.map((d, k) =>
        `<button type="button" class="se-day${s.days.includes(k) ? ' se-day--on' : ''}" data-se-day="${i}:${k}">${escapeHtml(d)}</button>`
      ).join('');
      const bad = s._bad ? ' se-row--bad' : '';
      return (
        `<div class="se-row${bad}">` +
        `<div class="se-row__top"><input class="se-input" type="text" maxlength="80" data-se-title="${i}" value="${escapeHtml(s.title)}" placeholder="${escapeHtml(tx.ph)}">` +
        `<button type="button" class="se-del" data-se-del="${i}" aria-label="${escapeHtml(tx.del)}">×</button></div>` +
        `<div class="se-days"><button type="button" class="se-day se-day--all${s.days.length === 7 ? ' se-day--on' : ''}" data-se-all="${i}">${escapeHtml(tx.every)}</button>${chips}</div>` +
        `</div>`
      );
    }).join('');
    box.innerHTML =
      `<div class="se-panel" role="dialog" aria-modal="true">` +
      `<p class="se-title">${escapeHtml(tx.title)}</p><p class="se-hint">${escapeHtml(tx.hint)}</p>` +
      `<div class="se-list">${rows}</div>` +
      (stepsDraft.length < STEPS_MAX ? `<button type="button" class="se-add" data-se-add="1">${escapeHtml(tx.add)}</button>` : '') +
      (errMsg ? `<p class="se-err">${escapeHtml(errMsg)}</p>` : '') +
      `<div class="se-actions"><button type="button" class="se-cancel" data-se-cancel="1">${escapeHtml(tx.cancel)}</button>` +
      `<button type="button" class="se-save" data-se-save="1">${escapeHtml(tx.save)}</button></div>` +
      `</div>`;
  }

  function openStepsEditor() {
    const all = plannerData && Array.isArray(plannerData.steps_all) ? plannerData.steps_all : [];
    stepsDraft = all.map((s) => ({ id: s.id, title: s.title, days: (s.days || []).slice() }));
    if (!stepsDraft.length) stepsDraft.push({ id: '', title: '', days: [0, 1, 2, 3, 4, 5, 6] });
    let box = document.getElementById('steps-editor');
    if (!box) {
      box = document.createElement('div');
      box.id = 'steps-editor';
      box.className = 'se-overlay';
      document.body.appendChild(box);
      box.addEventListener('input', (e) => {
        const inp = e.target.closest('[data-se-title]');
        if (inp) stepsDraft[Number(inp.getAttribute('data-se-title'))].title = inp.value;
      });
      box.addEventListener('click', onStepsEditorClick);
    }
    renderStepsEditor();
    box.hidden = false;
    document.body.classList.add('se-open');
  }

  function closeStepsEditor() {
    const box = document.getElementById('steps-editor');
    if (box) box.hidden = true;
    document.body.classList.remove('se-open');
  }

  async function onStepsEditorClick(e) {
    const tx = stepsEditorText();
    if (e.target === e.currentTarget || e.target.closest('[data-se-cancel]')) { closeStepsEditor(); return; }
    const day = e.target.closest('[data-se-day]');
    if (day) {
      const [i, k] = day.getAttribute('data-se-day').split(':').map(Number);
      const ds = stepsDraft[i].days;
      stepsDraft[i].days = ds.includes(k) ? ds.filter((x) => x !== k) : ds.concat(k).sort();
      haptic('light');
      renderStepsEditor();
      return;
    }
    const all = e.target.closest('[data-se-all]');
    if (all) {
      const i = Number(all.getAttribute('data-se-all'));
      stepsDraft[i].days = stepsDraft[i].days.length === 7 ? [] : [0, 1, 2, 3, 4, 5, 6];
      haptic('light');
      renderStepsEditor();
      return;
    }
    const del = e.target.closest('[data-se-del]');
    if (del) {
      stepsDraft.splice(Number(del.getAttribute('data-se-del')), 1);
      if (!stepsDraft.length) stepsDraft.push({ id: '', title: '', days: [0, 1, 2, 3, 4, 5, 6] });
      renderStepsEditor();
      return;
    }
    if (e.target.closest('[data-se-add]')) {
      stepsDraft.push({ id: '', title: '', days: [0, 1, 2, 3, 4, 5, 6] });
      renderStepsEditor();
      const inputs = document.querySelectorAll('#steps-editor [data-se-title]');
      inputs[inputs.length - 1]?.focus();
      return;
    }
    const save = e.target.closest('[data-se-save]');
    if (!save || save.disabled) return;
    let bad = false;
    stepsDraft.forEach((s) => { s._bad = !String(s.title).trim() || !s.days.length; bad = bad || s._bad; });
    if (bad) { renderStepsEditor(tx.err); return; }
    save.disabled = true;
    try {
      const resp = await apiFetch('/api/planner/steps', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ steps: stepsDraft.map((s) => ({ id: s.id, title: String(s.title).trim(), days: s.days })) }),
      });
      if (!resp.ok) throw new Error(`steps ${resp.status}`);
      const data = await resp.json();
      const keep = plannerWeek;
      plannerData = data;
      plannerWeek = keep;
      hapticSuccess();
      closeStepsEditor();
      renderPlanner();
      renderHomePlanner();
    } catch (err) {
      console.error('steps save failed:', err);
      renderStepsEditor(tx.fail);
    }
  }

  // 7.12.2026 (Anya: «очень тупит»): the circle fills at once, the save goes behind it, one by one.
  let stepQueue = Promise.resolve();
  let stepPending = 0;
  let stepFailed = false;

  function applyStepLocal(day, step, mark) {
    if (!plannerData) return;
    if (day === stepToday()) {
      (plannerData.today_steps || []).forEach((s) => { if (s.id === step) s.mark = mark; });
    }
    (plannerData.weeks || []).forEach((wk) => {
      if (!Array.isArray(wk.steps)) return;
      let got = 0;
      let total = 0;
      let touched = false;
      wk.steps.forEach((s) => (s.cells || []).forEach((c) => {
        if (s.id === step && c.date === day) {
          c.mark = mark;
          touched = true;
        }
        if (c.planned) {
          total += 1;
          got += c.mark === 'done' ? 1 : c.mark === 'min' ? 0.5 : 0;
        }
      }));
      if (touched && total) wk.pct = Math.round((100 * got) / total);
    });
  }

  function markStep(day, step, mark) {
    if (mark === 'done') hapticSuccess();
    else haptic('light');
    applyStepLocal(day, step, mark);
    renderPlanner();
    stepPending += 1;
    stepQueue = stepQueue.then(async () => {
      try {
        const resp = await apiFetch('/api/planner/step', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ date: day, step, mark }),
        });
        if (!resp.ok) throw new Error(`step ${resp.status}`);
        const data = await resp.json();
        if (stepPending === 1) {  // the last tap: the server's numbers (streak, percent) are the truth
          const keep = plannerWeek;
          plannerData = data;
          plannerWeek = keep;
          renderPlanner();
        }
      } catch (e) {
        console.error('step mark failed:', e);
        stepFailed = true;
      } finally {
        stepPending -= 1;
        if (stepPending === 0) {
          if (stepFailed) {
            stepFailed = false;
            alert(t('pl_mark_failed'));
            loadPlanner();
          }
          fetchCalendar().then((cal) => { if (cal) renderCalendar(cal); });
        }
      }
    });
  }

  function renderHomePlanner() {
    renderPath();
    renderStepsToday();
    const en = (window.userLang || 'en') === 'en';
    const why = document.getElementById('month-why');
    const whyText = String(plannerData?.why || '').trim();
    if (why) {
      why.hidden = !whyText;
      why.textContent = whyText ? `${en ? 'why' : 'зачем'}: ${whyText}` : '';
    }
    const wk = homeWeek();
    const note = document.getElementById('week-note');
    if (note) {
      const pctText = document.getElementById('week-pct')?.textContent || '0%';
      const pct = wk && typeof wk.pct === 'number' ? `${wk.pct}%` : pctText;
      if (wk && typeof wk.pct === 'number') {
        const fill = document.getElementById('week-fill');
        if (fill) fill.style.width = `${Math.max(0, Math.min(100, wk.pct))}%`;
      }
      note.textContent = en ? `done ${pct} · 85% is already great` : `сделано ${pct} · 85% - уже отлично`;
    }
    const host = document.getElementById('home-step');
    const list = document.getElementById('task-list');
    if (!host) return;
    const day = wk && !wk.locked ? (wk.days || []).find((d) => d.today) : null;
    if (!day || !String(day.task || '').trim()) {
      host.hidden = true;
      if (list) list.hidden = false;
      return;
    }
    const marks = [['done', 'pl_done'], ['min', 'pl_min'], ['pause', 'pl_pause']];
    const chips = day.can_mark
      ? marks.map(([m, key]) =>
        `<button type="button" class="pl-chip pl-chip--${m}${day.mark === m ? ' pl-chip--on' : ''}" data-pl-date="${escapeHtml(day.date)}" data-pl-mark="${m}" aria-pressed="${day.mark === m}">${escapeHtml(t(key))}</button>`
      ).join('')
      : '';
    const hard = String(wk.step_min || '').trim();
    host.innerHTML =
      `<p class="home-step__task">${escapeHtml(day.task)}</p>` +
      (hard ? `<p class="home-step__hard">${escapeHtml(en ? 'on a hard day' : 'в тяжёлый день')}: ${escapeHtml(hard)}</p>` : '') +
      (chips ? `<div class="pl-chips">${chips}</div>` : '');
    host.hidden = false;
    if (list) list.hidden = true;
  }

  function renderPlanner() {
    renderHomePlanner();
    const host = document.getElementById('planner');
    if (!host || !plannerData) return;
    const weeks = Array.isArray(plannerData.weeks) ? plannerData.weeks : [];
    const wk = weeks.find((w) => Number(w.n) === plannerWeek) || weeks[weeks.length - 1];
    if (!wk) {
      host.innerHTML = '';
      return;
    }
    const n = Number(wk.n);
    const nav =
      `<div class="pl-nav">` +
      `<button type="button" class="pl-arrow" data-pl-week="${n - 1}" aria-label="${escapeHtml(t('pl_prev'))}"${n <= 1 ? ' disabled' : ''}>‹</button>` +
      `<button type="button" class="pl-arrow" data-pl-week="${n + 1}" aria-label="${escapeHtml(t('pl_next'))}"${n >= weeks.length ? ' disabled' : ''}>›</button>` +
      `</div>`;
    let html =
      `<div class="pl-head"><h2 class="pl-title">${escapeHtml(t('week_label'))} ${n}</h2>` +
      `<span class="pl-pill">${n} ${escapeHtml(t('pl_of'))}</span></div>` +
      `<div class="pl-sub"><span class="pl-dates">${escapeHtml(plannerDate(wk.start))} - ${escapeHtml(plannerDate(wk.end))}</span>${weeks.length > 1 ? nav : ''}</div>`;
    if (wk.locked) {
      html +=
        `<div class="pl-locked"><p>${escapeHtml(t('pl_locked'))}</p>` +
        `<button type="button" class="pl-locked__btn" id="pl-subscribe">${escapeHtml(t('pl_locked_btn'))}</button></div>`;
      host.innerHTML = html;
      return;
    }
    html += plField('pl_goal12', plannerData.goal);
    html += plField('pl_why', plannerData.why);
    html += plField('pl_identity', plannerData.identity);
    html += plField('pl_program', plannerData.program);
    html += plField('pl_week_goal', wk.goal);
    const tracker = renderStepTracker(wk);
    if (tracker) {  // 7.12.2026: the steps one per line with their days, and the week tracker
      html += plField('pl_derail', wk.derail);
      html += tracker;
    } else {
      const stepHead = String(wk.step || '').split(',')[0].trim();
      // the first evening writes the week goal from the step: no second copy of it
      if (!(stepHead && String(wk.goal || '').startsWith(stepHead))) html += plField('pl_step', wk.step);
      html += plField('pl_step_min', wk.step_min);
      html += plField('pl_when', [wk.when, wk.weekdays].filter(Boolean).join(', '));
      html += plField('pl_derail', wk.derail);
    }
    const marks = [['done', 'pl_done'], ['min', 'pl_min'], ['pause', 'pl_pause']];
    const rows = (wk.days || []).map((d) => {
      const chips = d.can_mark
        ? marks.map(([m, key]) =>
          `<button type="button" class="pl-chip pl-chip--${m}${d.mark === m ? ' pl-chip--on' : ''}" data-pl-date="${escapeHtml(d.date)}" data-pl-mark="${m}" aria-pressed="${d.mark === m}">${escapeHtml(t(key))}</button>`
        ).join('')
        : (d.mark ? `<span class="pl-chip pl-chip--${d.mark} pl-chip--on pl-chip--static">${escapeHtml(t(`pl_${d.mark}`))}</span>` : '');
      return (
        `<div class="pl-day${d.today ? ' pl-day--today' : ''}${d.future ? ' pl-day--future' : ''}">` +
        `<div class="pl-dow"><b>${escapeHtml(d.dow)}</b><span>${escapeHtml(plannerDate(d.date).split(' ')[0])}</span></div>` +
        `<div class="pl-day__body"><p class="pl-task">${escapeHtml(d.task || '')}</p>` +
        (chips ? `<div class="pl-chips">${chips}</div>` : '') +
        `</div></div>`
      );
    }).join('');
    html += `<p class="pl-label pl-label--days">${escapeHtml(t('pl_days'))}</p><div class="pl-days">${rows}</div>`;
    const res = wk.result || {};
    html += `<div class="pl-result"><h3 class="pl-result__title">${escapeHtml(t('pl_result'))}</h3>`;
    if (typeof wk.pct === 'number') html += plField('pl_pct', `${wk.pct}%`);
    if (res.good || res.hard) {
      html += plField('pl_good', res.good) + plField('pl_hard', res.hard);
    } else {
      html += `<p class="pl-muted">${escapeHtml(t('pl_result_wait'))}</p>`;
    }
    html += `</div>`;
    host.innerHTML = html;
  }

  async function markPlannerDay(day, mark) {
    if (plannerBusy) return;
    plannerBusy = true;
    haptic('light');
    try {
      const resp = await apiFetch('/api/planner/mark', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ date: day, mark }),
      });
      if (!resp.ok) throw new Error(`mark ${resp.status}`);
      const keep = plannerWeek;
      plannerData = await resp.json();
      plannerWeek = keep;
      renderPlanner();
      if (mark === 'done') hapticSuccess();
      if (profile && day === localISODate()) {
        profile.task_completed = { done: 'true', min: 'partial', pause: 'false' }[mark];
      }
      fetchCalendar().then((data) => { if (data) renderCalendar(data); });
    } catch (e) {
      console.error('planner mark failed:', e);
      alert(t('pl_mark_failed'));
    } finally {
      plannerBusy = false;
    }
  }

  function bindPlanner() {
    document.getElementById('steps-card')?.addEventListener('click', (e) => {
      if (e.target.closest('[data-steps-edit]')) { openStepsEditor(); return; }
      const b = e.target.closest('[data-step]');
      if (b) markStep(b.getAttribute('data-step-date'), b.getAttribute('data-step'), b.getAttribute('data-step-mark'));
    });
    document.getElementById('home-step')?.addEventListener('click', (e) => {
      const chip = e.target.closest('[data-pl-mark]');
      if (chip) markPlannerDay(chip.getAttribute('data-pl-date'), chip.getAttribute('data-pl-mark'));
    });
    document.getElementById('planner')?.addEventListener('click', (e) => {
      if (e.target.closest('[data-steps-edit]')) { openStepsEditor(); return; }
      const stepBtn = e.target.closest('[data-step]');
      if (stepBtn) {
        markStep(stepBtn.getAttribute('data-step-date'), stepBtn.getAttribute('data-step'), stepBtn.getAttribute('data-step-mark'));
        return;
      }
      const chip = e.target.closest('[data-pl-mark]');
      if (chip) {
        markPlannerDay(chip.getAttribute('data-pl-date'), chip.getAttribute('data-pl-mark'));
        return;
      }
      const arrow = e.target.closest('[data-pl-week]');
      if (arrow && !arrow.disabled) {
        plannerWeek = Number(arrow.getAttribute('data-pl-week'));
        renderPlanner();
        return;
      }
      if (e.target.closest('#pl-subscribe')) openSubscriptionScreen();
    });
  }

  async function fetchCalendar() {
    const resp = await apiFetch('/api/calendar');
    if (!resp.ok) return null;
    const data = await resp.json();
    return data;
  }

  function isNoInitData() {
    return !tg?.initData && !(BACKEND_TELEGRAM_ID || getTelegramId());
  }

  function canLoadProfile() {
    return Boolean(tg?.initData || BACKEND_TELEGRAM_ID || getTelegramId());
  }


  function startDemoMode(user) {
    console.log('startDemoMode called', new Error().stack);
    profile = buildDemoProfile();
    tasks = [];
    setCanEditName(false);
    setCanEditTimes(false);
    showSyncBanner('sync_banner_text');
    showMain();
    renderAll(user);
    document.querySelector('.settings-block')?.classList.add('loaded');
  }

  /** API недоступен, но пользователь открыл из Telegram — не подменяем демо-целями. */
  function startLoadErrorMode(user, status) {
    console.log('startLoadErrorMode called', new Error().stack);
    if (status === 401 || status === 404) {
      if (shouldShowWelcomeScreen(status)) {
        showWelcomeScreen(status);
        return;
      }
    }
    profile = {
      name: pickName(user, null),
      main_goal: '',
      weekly_goal: '',
      streak: 0,
      display_streak: 0,
      current_week: 1,
      weekly_score: 0,
      morning_time: '09:00',
      evening_time: '21:00',
    };
    tasks = [];
    setCanEditName(false);
    setCanEditTimes(false);
    setGoalActionsVisible(false);
    if (status === 401 || status === 503) {
      showSyncBanner('err_auth');
    } else {
      showSyncBanner('err_load');
    }
    showMain();
    renderAll(user);
    document.querySelector('.settings-block')?.classList.add('loaded');
  }

  function todayTaskFallback() {
    return `${t('task_pending')} 🌅`;
  }

  function normalizeGoalText(text) {
    return String(text || '').trim().toLowerCase().replace(/\s+/g, ' ');
  }

  function taskEqualsWeekly(task, weekly) {
    const a = normalizeGoalText(task);
    const b = normalizeGoalText(weekly);
    if (!a || !b) return false;
    if (a === b) return true;
    if (a.length >= 12 && b.length >= 12 && (a.includes(b) || b.includes(a))) return true;
    return false;
  }

  function isValidTask(task) {
    if (!task) return false;
    if (task.length > 150) return false;
    const invalidStarts = ['Мне кажется', 'Я думаю', 'Привет', 'Слушай', 'Кстати'];
    if (invalidStarts.some((s) => task.startsWith(s))) return false;
    if (task.includes('?') && task.length < 30) return false;
    const low = task.toLowerCase();
    if (
      /^привет[,\s!👋]/.test(low)
      || low.includes('доброе утро')
      || low.includes('давай начн')
      || low.includes('продуктивн')
      || (low.match(/\?/g) || []).length >= 2
    ) {
      return false;
    }
    return true;
  }

  function displayTodayTask(prof) {
    const raw = (prof.today_task || '').trim();
    if (!isValidTask(raw)) return '';
    if (taskEqualsWeekly(raw, prof.weekly_goal)) return '';
    return raw;
  }

  function weeklyGoalText(prof) {
    const wg = (prof.weekly_goal || '').trim();
    if (wg) return wg;
    const method = (prof.method || '').trim();
    if (method) return method;
    const main = String(prof.main_goal || '').trim();
    if (main.length > 100) return `${main.slice(0, 97)}…`;
    return main || t('weekly_fallback');
  }

  function effectiveStreak(prof) {
    const p = prof || profile;
    if (!p) return 0;
    return Math.max(0, Number(p.display_streak || p.streak || 0));
  }

  function taskAppliesToday(task, todayIso) {
    if (task.status && task.status !== 'active') return false;
    const r = task.repeat || 'none';
    if (r === 'daily') return true;
    if (r === 'weekly') {
      const days = Array.isArray(task.days_of_week) ? task.days_of_week : [];
      return days.includes(dowKeyFromDate(parseISODate(todayIso)));
    }
    return (task.date || '') === todayIso;
  }

  function todayTasksList(prof, list) {
    const todayIso = localISODate();
    const out = list
      .filter((t) => taskAppliesToday(t, todayIso))
      .sort((a, b) => String(a.time || '').localeCompare(String(b.time || '')));

    const focus = displayTodayTask(prof);
    if (!focus) return out;

    const dup = out.some((t) => {
      const title = (t.title || '').trim().toLowerCase();
      return title && (title === focus.toLowerCase() || focus.toLowerCase().includes(title));
    });
    if (!dup) {
      const focusStatus = todayTaskCompletionStatus(prof);
      out.unshift({
        id: '__today_focus__',
        title: focus,
        done: focusStatus === 'done',
        missed: focusStatus === 'missed',
        status: focusStatus,
        virtual: true,
      });
    }
    return out;
  }

  function renderHeader(user, prof) {
    document.getElementById('user-name').textContent = pickName(user, prof);
    const levelBadge = document.getElementById('level-badge');
    if (levelBadge) {
      const level = prof?.level || { name: t('level_spark'), emoji: '·', key: 'spark' };
      levelBadge.textContent = `${level.emoji || '·'} ${levelName(level)}`;
    }
    const avatar = document.getElementById('avatar');
    const photo = user?.photo_url || tg?.initDataUnsafe?.user?.photo_url;
    if (avatar && photo) {
      avatar.style.backgroundImage = `url("${String(photo).replace(/"/g, '%22')}")`;
    }
  }

  function renderMonthGoal(prof) {
    const text = String(prof?.main_goal || '').trim() || '—';
    document.getElementById('month-goal').textContent = text;
  }

  function renderWeekCard(prof) {
    const week = Number(prof.current_week || 1);
    let pct = Math.max(0, Math.min(100, Number(prof.weekly_score || 0)));
    const cycle = Array.isArray(prof?.week_cycle_days) ? prof.week_cycle_days : null;
    if (cycle && cycle.length === 7) {
      const full = 100 / 6; // day 7 is the recap day, no task
      const half = full / 2;
      pct = Math.round(
        cycle.reduce((sum, d) => {
          if (d.is_recap_day) return sum;
          if (d.task_completed === 'true') return sum + full;
          if (d.task_completed === 'partial') return sum + half;
          return sum;
        }, 0),
      );
      pct = Math.max(0, Math.min(100, pct));
    }

    const hw = homeWeek();
    if (hw && typeof hw.pct === 'number') pct = Math.max(0, Math.min(100, Math.round(hw.pct)));
    document.getElementById('week-badge').textContent = weekBadgeText(week);
    document.getElementById('week-goal').textContent = weeklyGoalText(prof);
    document.getElementById('week-pct').textContent = `${pct}%`;

    const fill = document.getElementById('week-fill');
    if (fill) {
      fill.style.width = '0%';
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          fill.style.width = `${pct}%`;
        });
      });
    }
  }

  // 7.12.2026 (Anya, ТЗ этап 2б): one-time things with reminders, under the steps.
  // Not in the week percent, the streak or the 84 days. Repeating reminders stay in the old list.
  let todoBusy = false;

  function isOneTime(task) {
    return (task.repeat || 'none') === 'none';
  }

  function isoPlus(iso, n) {
    const d = parseISODate(iso);
    d.setDate(d.getDate() + n);
    return localISODate(d);
  }

  function todoDayLabel(iso, todayIso) {
    const en = (window.userLang || 'en') === 'en';
    if (iso === todayIso) return en ? 'today' : 'сегодня';
    if (iso === isoPlus(todayIso, 1)) return en ? 'tomorrow' : 'завтра';
    const d = parseISODate(iso);
    try {
      return d.toLocaleDateString(en ? 'en-US' : 'ru-RU', { weekday: 'short', day: 'numeric', month: 'short' });
    } catch (_) {
      return iso;
    }
  }

  function renderTodo(list) {
    const host = document.getElementById('todo-card');
    if (!host) return;
    if (!BACKEND_URL || !canLoadProfile()) {  // demo: nowhere to save
      host.hidden = true;
      return;
    }
    const en = (window.userLang || 'en') === 'en';
    const todayIso = localISODate();
    const weekEnd = isoPlus(todayIso, 7);
    const all = (Array.isArray(list) ? list : []).filter(isOneTime);
    const live = (x) => !x.status || x.status === 'active' || x.status === 'completed';
    const byTime = (a, b) => String(a.date || '').localeCompare(String(b.date || ''))
      || String(a.time || '99').localeCompare(String(b.time || '99'));
    const today = all.filter((x) => live(x) && x.date === todayIso).sort(byTime);
    const next = all.filter((x) => live(x) && !x.done && x.date > todayIso && x.date <= weekEnd).sort(byTime);
    const row = (x, up) => {
      const done = Boolean(x.done) || x.status === 'completed';
      const time = String(x.time || '').slice(0, 5);  // 24h, like the steps and the mockup
      const right = up ? [todoDayLabel(x.date, todayIso), time].filter(Boolean).join(' · ') : time;
      return (
        `<div class="todo-row${done ? ' todo-row--done' : ''}${up ? ' todo-row--up' : ''}">` +
        (up
          ? '<span class="todo-tick todo-tick--up" aria-hidden="true"></span>'
          : `<button type="button" class="todo-tick" data-todo="${escapeHtml(x.id)}" data-todo-done="${done ? '1' : ''}" aria-label="${escapeHtml((en ? 'Mark: ' : 'Отметить дело: ') + (x.title || ''))}">${done ? '✓' : ''}</button>`) +
        `<span class="todo-t">${escapeHtml(x.title || '')}</span>` +
        `<span class="todo-tm${x.time && !done ? ' todo-tm--bell' : ''}">${escapeHtml(right)}</span>` +
        `</div>`
      );
    };
    const dayOpts = [0, 1, 2, 3, 4, 5, 6].map((n) => {
      const iso = isoPlus(todayIso, n);
      return `<option value="${iso}">${escapeHtml(todoDayLabel(iso, todayIso))}</option>`;
    }).join('');
    host.innerHTML =
      `<p class="card-label">${en ? 'things for today' : 'дела на сегодня'}</p>` +
      `<p class="steps-hint">${en
        ? 'one-time things, so you don\'t keep them in your head. Space reminds you at the time; they don\'t count in the week'
        : 'разовые дела, чтобы не держать в голове. Спейс напомнит ко времени, в процент недели они не идут'}</p>` +
      `<div class="todo-list">${today.length ? today.map((x) => row(x, false)).join('') : `<p class="todo-empty">${en ? 'nothing for today' : 'на сегодня дел нет'}</p>`}</div>` +
      (next.length ? `<p class="todo-next">${en ? 'coming up' : 'дальше'}</p><div class="todo-list">${next.map((x) => row(x, true)).join('')}</div>` : '') +
      `<form class="todo-add" id="todo-form" autocomplete="off">` +
      `<input class="todo-input" id="todo-text" type="text" maxlength="200" placeholder="${en ? '+ new thing' : '+ новое дело'}" aria-label="${en ? 'New thing' : 'Новое дело'}" />` +
      `<div class="todo-when">` +
      `<select class="todo-input" id="todo-day" aria-label="${en ? 'When' : 'Когда'}">${dayOpts}</select>` +
      `<input class="todo-input" id="todo-time" type="time" aria-label="${en ? 'Reminder time' : 'Время напоминания'}" />` +
      `<button type="submit" class="todo-ok">ок</button>` +
      `</div></form>` +
      `<p class="todo-msg" id="todo-msg" hidden></p>`;
    host.hidden = false;
  }

  async function toggleTodo(id, wasDone) {
    if (todoBusy) return;
    todoBusy = true;
    haptic('light');
    try {
      const resp = wasDone
        ? await apiFetch(`/api/tasks/${encodeURIComponent(id)}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ done: false, status: 'active' }),
        })
        : await apiFetch(`/api/tasks/${encodeURIComponent(id)}/done`, { method: 'POST' });
      if (!resp.ok) throw new Error(`todo ${resp.status}`);
      if (!wasDone) hapticSuccess();
      tasks = await fetchTasks();
      renderTasks(profile, tasks);
    } catch (e) {
      console.error('todo mark failed:', e);
      alert(t('pl_mark_failed'));
    } finally {
      todoBusy = false;
    }
  }

  async function addTodo() {
    const en = (window.userLang || 'en') === 'en';
    const text = String(document.getElementById('todo-text')?.value || '').trim();
    if (!text || todoBusy) return;
    const day = document.getElementById('todo-day')?.value || localISODate();
    const time = document.getElementById('todo-time')?.value || '';
    todoBusy = true;
    try {
      const resp = await apiFetch('/api/tasks', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title: text[0].toUpperCase() + text.slice(1), date: day, time, repeat: 'none' }),
      });
      if (!resp.ok) throw new Error(`todo add ${resp.status}`);
      hapticSuccess();
      tasks = await fetchTasks();
      renderTasks(profile, tasks);
      const msg = document.getElementById('todo-msg');
      if (msg) {
        msg.textContent = time
          ? (en ? `Saved. I'll remind you at ${time}` : `Записала. Напомню в ${time}`)
          : (en ? 'Saved. Add a time and I\'ll remind you' : 'Записала. Поставь время, и я напомню');
        msg.hidden = false;
      }
    } catch (e) {
      console.error('todo add failed:', e);
      alert(t('save_failed') || 'Could not save. Try again.');
    } finally {
      todoBusy = false;
    }
  }

  function bindTodo() {
    const host = document.getElementById('todo-card');
    if (!host) return;
    host.addEventListener('click', (e) => {
      const b = e.target.closest('[data-todo]');
      if (b) toggleTodo(b.getAttribute('data-todo'), b.getAttribute('data-todo-done') === '1');
    });
    host.addEventListener('submit', (e) => {
      if (e.target.closest('#todo-form')) {
        e.preventDefault();
        addTodo();
      }
    });
  }

  function renderTasks(prof, list) {
    renderTodo(list);
    if (document.getElementById('todo-card')) list = (list || []).filter((x) => !isOneTime(x));
    const safeT = typeof t === 'function' ? t : (key) => key;
    const host = document.getElementById('task-list');
    const todayItems = todayTasksList(prof, list);

    if (!todayItems.length) {
      const emptyMsg = displayTodayTask(prof)
        ? safeT('tasks_empty_discuss')
        : todayTaskFallback();
      host.innerHTML = `<p class="task-empty">${escapeHtml(emptyMsg)}</p>`;
      return;
    }

    host.innerHTML = todayItems.map((task) => {
      const done = Boolean(task.done);
      const missed = Boolean(task.missed);
      const isFocus = task.id === '__today_focus__';
      const id = escapeHtml(task.id);
      const timeLabel = task.time ? formatTimeForDisplay(task.time, '') : '';
      const timeHtml = timeLabel
        ? `<span class="task-time">${escapeHtml(timeLabel)}</span>`
        : '';
      const checkDisabled = done || missed || isFocus;
      const checkLabel = done
        ? safeT('task_done_aria')
        : missed
          ? safeT('task_missed_aria')
          : isFocus
            ? safeT('task_focus_aria')
            : safeT('task_mark_aria');
      const textStyle = missed ? ' style="text-decoration:line-through;opacity:0.7"' : '';
      return `
        <div class="task-row">
          <button type="button" class="task-check${done ? ' done' : ''}${missed ? ' missed' : ''}" data-id="${id}" ${checkDisabled ? 'disabled' : ''} aria-label="${escapeHtml(checkLabel)}">${done ? '✓' : missed ? '✗' : ''}</button>
          ${timeHtml}
          <span class="task-text${done ? ' done' : ''}${missed ? ' missed' : ''}"${textStyle}>${escapeHtml(task.title || '')}</span>
        </div>`;
    }).join('');
  }

  function programDayFromProfile(prof) {
    const p = prof || profile;
    if (!p) return 0;
    const raw = String(p.cycle_start_date || '').trim();
    if (!raw) return Math.max(0, Number(p.program_day || p.streak || 0));
    try {
      const start = parseISODate(raw);
      const today = new Date();
      const startUtc = Date.UTC(start.getFullYear(), start.getMonth(), start.getDate());
      const todayUtc = Date.UTC(today.getFullYear(), today.getMonth(), today.getDate());
      const diff = Math.floor((todayUtc - startUtc) / 86400000) + 1;
      return Math.max(1, diff);
    } catch (_) {
      return Math.max(1, Number(p.program_day || p.streak || 1));
    }
  }

  function weekDayFromProfile(prof) {
    const p = prof || profile;
    if (!p) return 1;
    const fromApi = Number(p.display_streak);
    if (fromApi >= 1 && fromApi <= 7) return fromApi;
    const journey = programDayFromProfile(p);
    return ((journey - 1) % 7) + 1;
  }

  function renderStreak(prof) {
    const p = prof || profile;
    const totalDays = Math.max(1, Number(p?.program_day) || programDayFromProfile(p));
    const cycle = Array.isArray(p?.week_cycle_days) ? p.week_cycle_days : null;
    const streakCount = document.getElementById('streak-count');
    if (streakCount) {
      streakCount.textContent = totalDays > 0
        ? `${totalDays} ${pluralizeDays(totalDays)} 🔥`
        : t('streak_start');
    }

    const container = document.querySelector('.streak-circles');
    if (!container) return;
    container.innerHTML = '';

    if (cycle && cycle.length === 7) {
      const weekDay = Math.min(7, Math.max(1, weekDayFromProfile(p)));
      cycle.forEach((d, i) => {
        const dayNum = i + 1;
        const status = cycleDayStatus(d);
        const wrap = document.createElement('div');
        wrap.className = 'streak-day-wrap';
        if (d.is_future || dayNum > weekDay) {
          wrap.innerHTML = '<div class="streak-day empty"></div>';
        } else {
          const todayCls = d.is_today ? ' is-today' : '';
          const statusCls = status === 'done'
            ? ' done'
            : status === 'partial'
              ? ' partial'
              : status === 'missed'
                ? ' missed-day'
                : '';
          wrap.innerHTML = (
            `<div class="streak-day active${todayCls}${statusCls}" title="${escapeHtml(d.date || '')}">` +
            `<img src="./spicespace-logo.jpg" alt="✦" class="streak-logo-icon"/>` +
            `</div>`
          );
        }
        container.appendChild(wrap);
      });
      return;
    }

    const weekDay = Math.min(7, Math.max(1, weekDayFromProfile(p)));
    for (let i = 0; i < 7; i++) {
      const wrap = document.createElement('div');
      wrap.className = 'streak-day-wrap';
      if (i < weekDay) {
        const isToday = i === weekDay - 1;
        wrap.innerHTML = `<div class="streak-day active${isToday ? ' is-today' : ''}"><img src="./spicespace-logo.jpg" alt="✦" class="streak-logo-icon"/></div>`;
      } else {
        wrap.innerHTML = '<div class="streak-day empty"></div>';
      }
      container.appendChild(wrap);
    }
  }

  function renderTimes(prof) {
    const p = prof || profile;
    if (!p && !displayTimesCache) return;
    if (!displayTimesCache && p) {
      syncDisplayTimesCache(
        profileMorningTime(p),
        profileEveningTime(p),
      );
    }
    const dt = getDisplayTimes(p);
    paintMainScreenTimes(dt.morning, dt.evening);
  }

  function renderProfile(prof) {
    if (!prof) return;
    profile = prof;
    const user = tg?.initDataUnsafe?.user || null;
    renderAll(user);
  }

  function renderAll(user) {
    if (!profile) return;
    applyGreeting();
    renderHeader(user, profile);
    paintSticker();
    renderHomeSub(profile);
    if (!plannerData && !plannerAsked) {
      plannerAsked = true;
      loadPlanner();
    }
    renderMonthGoal(profile);
    renderWeekCard(profile);
    renderTasks(profile, tasks);
    renderStreak(profile);
    renderTimes(profile);
    const dt = getDisplayTimes(profile);
    paintMainScreenTimes(dt.morning, dt.evening);
    document.getElementById('today-date').textContent = formatTodayTag();
    renderHomePlanner();
  }

  function syncTimezone() {
    try {
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (!tz || profile?.timezone === tz) return;
      apiFetch('/api/profile/timezone', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ timezone: tz }),
      }).catch(() => {});
    } catch (_) {}
  }

  async function checkMilestone() {
    try {
      const resp = await apiFetch('/api/milestone');
      if (!resp.ok) return;
      const data = await resp.json();
      if (data?.milestone) {
        showMilestoneCard(data.milestone);
      }
    } catch (_) {}
  }

  function showMilestoneCard(milestone) {
    document.querySelector('.milestone-overlay')?.remove();

    const completedDays = Number(milestone.days) || 0;
    const totalDots = 12;
    const dotsHTML = Array.from({ length: totalDots }, (_, i) => {
      if (i < completedDays - 1) return '<div class="dot filled"></div>';
      if (i === completedDays - 1) return '<div class="dot current"></div>';
      return '<div class="dot"></div>';
    }).join('');

    const overlay = document.createElement('div');
    overlay.className = 'milestone-overlay';
    overlay.innerHTML = `
      <div class="milestone-card">
        <div class="handle"></div>
        <div class="star-wrap">
          <div class="star">✦</div>
        </div>
        <div class="days-row">
          <span class="days-number">${escapeHtml(String(completedDays))}</span>
          <span class="days-label">${escapeHtml(t('streak_days'))}</span>
        </div>
        <div class="subtitle">${escapeHtml(t('milestone_subtitle'))}</div>
        <div class="message">
          <p>${escapeHtml(milestone.message || '')}</p>
        </div>
        <div class="dots-row">${dotsHTML}</div>
        <button type="button" class="btn-milestone">${escapeHtml(t('milestone_btn'))}</button>
      </div>
    `;
    overlay.querySelector('.btn-milestone')?.addEventListener('click', () => overlay.remove());
    document.body.appendChild(overlay);
    setTimeout(() => launchConfetti(), 400);
  }

  function launchConfetti() {
    const colors = ['#F2C14E', '#ffffff', '#D9483B'];
    for (let i = 0; i < 60; i++) {
      setTimeout(() => {
        const c = document.createElement('div');
        c.className = 'confetti-piece';
        c.style.left = Math.random() * 100 + 'vw';
        c.style.background = colors[Math.floor(Math.random() * colors.length)];
        c.style.animationDuration = (0.9 + Math.random() * 0.8) + 's';
        document.body.appendChild(c);
        setTimeout(() => c.remove(), 2000);
      }, i * 20);
    }
  }

  async function profileFromResponse(resp) {
    const data = await resp.json();
    return { ok: true, profile: data.profile || data, user: data.user || null };
  }

  async function fetchProfileByTelegramId(tid) {
    if (!tid || !BACKEND_URL) return null;
    try {
      const directResp = await fetch(
        `${BACKEND_URL}/api/profile?telegram_id=${encodeURIComponent(tid)}&_t=${Date.now()}`,
        { cache: 'no-store' },
      );
      if (directResp.ok) return await profileFromResponse(directResp);
      return { ok: false, status: directResp.status };
    } catch (_) {
      return null;
    }
  }

  async function fetchProfile() {
    const resolveTid = () => BACKEND_TELEGRAM_ID || getTelegramId();
    try {
      const resp = await apiFetch(`/api/profile?_t=${Date.now()}`);
      if (!resp || resp.status === 0) {
        const fallback = await fetchProfileByTelegramId(resolveTid());
        return fallback || { ok: false, status: 0 };
      }
      if (resp.status === 401 || resp.status === 404) {
        const fallback = await fetchProfileByTelegramId(resolveTid());
        if (fallback?.ok) return fallback;
        return { ok: false, status: resp.status };
      }
      if (!resp.ok) return { ok: false, status: resp.status };
      return await profileFromResponse(resp);
    } catch (e) {
      console.error('fetchProfile error:', e);
      const fallback = await fetchProfileByTelegramId(resolveTid());
      return fallback || { ok: false, status: 0 };
    }
  }

  /**
   * Fresh profile from API (cache-bust).
   * @param {{ skipRender?: boolean }} opts — skipRender: only update `profile`, do not repaint UI
   */
  async function loadProfile(opts = {}) {
    try {
      const result = await fetchProfile();
      if (!result.ok || !result.profile) return result;
      profile = result.profile;
      hideWelcomeScreen();
      hideSyncBanner();
      if (!opts.skipRender) {
        renderProfile(profile);
      }
      return result;
    } catch (e) {
      console.error('loadProfile failed:', e);
      return { ok: false, profile: null, status: 0 };
    }
  }

  async function fetchTasks() {
    const resp = await apiFetch('/api/tasks');
    if (!resp.ok) return [];
    const data = await resp.json();
    return Array.isArray(data.tasks) ? data.tasks : [];
  }

  async function markStreakOnOpen() {
    try {
      const resp = await apiFetch('/api/mark-day', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ streak_only: true }),
      });
      if (!resp.ok) return;
      const data = await resp.json();
      const keep = getDisplayTimes(profile);
      if (data.profile) {
        profile = applyTimesToProfile(data.profile, keep.morning, keep.evening);
      } else if (profile) {
        if (data.streak != null) profile.streak = data.streak;
        if (data.display_streak != null) profile.display_streak = data.display_streak;
      }
      renderStreak(profile);
      paintMainScreenTimes(keep.morning, keep.evening);
    } catch (_) {}
  }

  async function markDay(taskCompleted = 'true') {
    const paths = ['/api/profile/mark-day', '/api/mark-day'];
    for (const path of paths) {
      const resp = await apiFetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ task_completed: taskCompleted }),
      });
      if (resp.ok) {
        const data = await resp.json();
        if (data.profile) return data.profile;
      }
      if (resp.status !== 404) break;
    }
    return null;
  }

  async function completeTask(id) {
    if (id === '__today_focus__') {
      return;
    }
    const resp = await apiFetch(`/api/tasks/${encodeURIComponent(id)}/done`, { method: 'POST' });
    if (resp.ok) tasks = await fetchTasks();
  }

  async function saveEditName() {
    const input = document.getElementById('edit-name-input');
    const newName = (input?.value || '').trim().slice(0, 50);
    if (!newName) return;

    const saveBtn = document.getElementById('edit-name-save');
    if (saveBtn) saveBtn.disabled = true;

    const resp = await apiFetch('/api/profile', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: newName }),
    });

    if (saveBtn) saveBtn.disabled = false;
    if (!resp.ok) return;

    const data = await resp.json();
    if (data.profile) profile = data.profile;
    else if (profile) profile.name = newName;

    document.getElementById('user-name').textContent = newName;
    closeEditNameSheet();
    hapticSuccess();
  }

  function openEditNameSheet() {
    const sheet = document.getElementById('edit-name-sheet');
    const input = document.getElementById('edit-name-input');
    if (!sheet || !input) return;
    const current = (profile?.name || document.getElementById('user-name')?.textContent || '').trim();
    input.value = current === '—' ? '' : current;
    sheet.hidden = false;
    setTimeout(() => input.focus(), 50);
    haptic('light');
  }

  function closeEditNameSheet() {
    const sheet = document.getElementById('edit-name-sheet');
    if (sheet) sheet.hidden = true;
  }

  function bindEditName() {
    bindSticker();
    loadOwnSticker();
    document.getElementById('edit-name-btn')?.addEventListener('click', openEditNameSheet);
    document.getElementById('edit-name-backdrop')?.addEventListener('click', closeEditNameSheet);
    document.getElementById('edit-name-cancel')?.addEventListener('click', closeEditNameSheet);
    document.getElementById('edit-name-save')?.addEventListener('click', saveEditName);
    document.getElementById('edit-name-input')?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') saveEditName();
    });
  }

  async function saveEditTimes() {
    const morningRaw = document.getElementById('et-morning')?.value || '';
    const eveningRaw = document.getElementById('et-evening')?.value || '';
    const morning = formatTimeHHMM(morningRaw, '');
    const evening = formatTimeHHMM(eveningRaw, '');
    if (!morning || !evening) return;

    const saveBtn = document.getElementById('edit-times-save');
    if (saveBtn) saveBtn.disabled = true;

    try {
      const resp = await apiFetch('/api/profile/times', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ morning_time: morning, evening_time: evening }),
      });
      if (!resp.ok) {
        alert(t('save_failed') || 'Could not save. Try again.');
        return;
      }

      const data = await resp.json();
      profile = applyTimesToProfile(data.profile || profile || {}, morning, evening);
      syncDisplayTimesCache(morning, evening);
      saveDisplayTimesToStorage(morning, evening);
      paintMainScreenTimes(morning, evening);

      const reload = await loadProfile({ skipRender: true });
      if (reload.ok && reload.profile) {
        profile = applyTimesToProfile(reload.profile, morning, evening);
      }
      paintMainScreenTimes(morning, evening);

      closeEditTimesSheet();
      requestAnimationFrame(() => paintMainScreenTimes(morning, evening));
      setTimeout(() => paintMainScreenTimes(morning, evening), 120);
      hapticSuccess();
    } catch (e) {
      console.error('Failed to save times:', e);
      alert(t('save_failed') || 'Could not save. Try again.');
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  }

  async function openEditTimesSheet() {
    const sheet = document.getElementById('edit-times-sheet');
    const morningInput = document.getElementById('et-morning');
    const eveningInput = document.getElementById('et-evening');
    if (!sheet || !morningInput || !eveningInput) return;

    if (BACKEND_URL && !isNoInitData()) {
      await loadProfile({ skipRender: true });
    }

    const dt = getDisplayTimes(profile);
    morningInput.value = dt.morning;
    eveningInput.value = dt.evening;
    paintMainScreenTimes(dt.morning, dt.evening);
    sheet.hidden = false;
    haptic('light');
  }

  function closeEditTimesSheet() {
    const sheet = document.getElementById('edit-times-sheet');
    if (sheet) sheet.hidden = true;
  }

  function bindEditTimes() {
    document.getElementById('edit-times-btn')?.addEventListener('click', openEditTimesSheet);
    document.getElementById('edit-times-backdrop')?.addEventListener('click', closeEditTimesSheet);
    document.getElementById('edit-times-cancel')?.addEventListener('click', closeEditTimesSheet);
    document.getElementById('edit-times-save')?.addEventListener('click', saveEditTimes);
  }

  function bindEvents() {
    document.getElementById('sync-banner-open')?.addEventListener('click', () => openBotChat('webapp'));
    document.getElementById('empty-open-bot')?.addEventListener('click', () => openBotChat('reonboard'));
    document.getElementById('welcome-start-btn')?.addEventListener('click', () => {
      const url = `https://t.me/${BOT_USERNAME}?start=onboarding`;
      if (tg?.openTelegramLink) {
        tg.openTelegramLink(url);
      } else {
        window.open(url, '_blank');
      }
      if (tg?.close) tg.close();
    });

    document.querySelectorAll('.tab-bar__btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const tab = btn.getAttribute('data-tab');
        if (tab) switchTab(tab);
      });
    });
    bindPlanner();
    bindTodo();

    document.getElementById('task-list')?.addEventListener('click', async (e) => {
      const btn = e.target.closest('.task-check');
      if (!btn || btn.disabled) return;
      const id = btn.getAttribute('data-id');
      if (!id) return;
      btn.disabled = true;
      await completeTask(id);
      renderTasks(profile, tasks);
      renderStreak(profile);
    });

    document.getElementById('btn-reset')?.addEventListener('click', async () => {
      if (!confirm(t('confirm_reset'))) return;
      try {
        const resp = await apiFetch('/api/profile/reset', { method: 'POST' });
        if (!resp.ok) {
          alert(t('save_failed') || 'Could not reset. Try again.');
          return;
        }
        clearSnapshot();
        if (tg) tg.close();
      } catch (e) {
        console.error('reset failed:', e);
        alert(t('save_failed') || 'Could not reset. Try again.');
      }
    });

    document.getElementById('btn-change-12w')?.addEventListener('click', async () => {
      const btn = document.getElementById('btn-change-12w');
      if (btn) btn.disabled = true;
      try {
        const resp = await apiFetch('/api/profile/change-12w', { method: 'POST' });
        if (!resp.ok) {
          alert(t('save_failed') || 'Could not start. Try again.');
          return;
        }
        haptic('light');
        if (tg) tg.close();
      } catch (e) {
        console.error('change-12w failed:', e);
        alert(t('save_failed') || 'Could not start. Try again.');
      } finally {
        if (btn) btn.disabled = false;
      }
    });
    document.getElementById('btn-change-weekly')?.addEventListener('click', () => {
      startGoalChange('weekly');
    });

    bindSubscription();

    document.getElementById('btn-stop')?.addEventListener('click', async () => {
      await apiFetch('/api/profile/stop', { method: 'POST' });
      alert(t('bot_stopped'));
      if (tg) tg.close();
    });
  }

  async function start() {
    initTelegram();
    BACKEND_TELEGRAM_ID = getTelegramId();
    hideWelcomeScreen();
    bindEvents();
    bindEditName();
    bindEditTimes();

    const tgUser = tg?.initDataUnsafe?.user || null;

    function applyFallbackI18n() {
      if (typeof window.resolveUserLang === 'function') {
        window.userLang = window.resolveUserLang();
      }
      applyStaticI18n();
      applyGreeting();
    }

    if (!BACKEND_URL) {
      applyFallbackI18n();
      document.getElementById('screen-home').hidden = false;
      return;
    }

    const painted = paintSnapshot(tgUser);
    // everything is asked for at once; before, tasks and the calendar waited for the profile
    const tasksP = fetchTasks().catch(() => []);
    const calendarP = fetchCalendar().catch(() => null);
    const result = await loadProfile(painted ? { skipRender: true } : {});

    if (!result.ok) {
      if (result.status === 401 || result.status === 404) clearSnapshot();
      else if (painted) {
        showSyncBanner('err_load'); // no connection: what was there last time stays
        return;
      }
      profile = null;
      applyFallbackI18n();
      if (shouldShowWelcomeScreen(result.status)) {
        showWelcomeScreen(result.status);
        return;
      }
      if (result.status === 404 && hasTelegramSession()) {
        showIncompleteProfileState();
        return;
      }
      if (result.status === 401 || result.status === 503) {
        showSyncBanner('err_auth');
      } else {
        showSyncBanner('err_load');
      }
      showMain();
      return;
    }

    applyLanguageFromProfile(profile);
    showMain();
    if (new URLSearchParams(window.location.search).get('tab') === 'planner') switchTab('calendar');
    // 30.11.2026: «🖼 Выбрать картинку» after the first evening opens the home page with the picker
    if (new URLSearchParams(window.location.search).get('pick') === '1') setTimeout(openStickerSheet, 700);
    const streakP = markStreakOnOpen();
    checkMilestone();
    tasks = await tasksP;
    renderTasks(profile, tasks);
    renderAll(tgUser);
    hideSyncBanner();
    setCanEditTimes(true);
    setCanEditName(true);
    setGoalActionsVisible(profileHasGoals(profile));
    const subEntry = document.getElementById('btn-subscription');
    if (subEntry) subEntry.hidden = !profile?.subscription?.available;
    renderTimes(profile);
    paintMainScreenTimes(profileMorningTime(profile), profileEveningTime(profile));
    document.querySelector('.settings-block')?.classList.add('loaded');
    calendarData = await calendarP;
    if (typeof renderCalendar === 'function') {
      renderCalendar(calendarData);
    }
    await streakP;
    saveSnapshot();
    syncTimezone();
    syncLanguageCode();
    bindLanguageSwitch(() => {
      renderTasks(profile, tasks);
      renderAll(tgUser);
      renderTimes(profile);
      paintMainScreenTimes(profileMorningTime(profile), profileEveningTime(profile));
      if (typeof renderCalendar === 'function') renderCalendar(calendarData);
      renderPlanner();
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();
