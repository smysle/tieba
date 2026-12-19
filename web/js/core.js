/* 贴吧工具箱 · 公共核心（零依赖 ES Module，严格 CSP 合规） */

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const TOKEN_STORAGE_KEY = 'guatan_token';

export const sharedContext = {
  radarState: null,
  pendingProfileForCard: null,
  pendingAlertDraft: null,
  collageQueue: [],
  authRequired: false,
  activeRoute: 'home',
  onAuthUpdated: null
};

/* ---------------------------------------------------------------- 安全转义 */
export function esc(value) {
  return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;'
  }[ch]));
}

export function safeHttpUrl(url) {
  const s = String(url || '').trim();
  return /^https?:\/\//i.test(s) ? s : '#';
}

export function safeMediaSrc(src) {
  const s = String(src || '').trim();
  if (!s) { return ''; }
  if (/^\/(?:media|covers|api\/profile)\//.test(s) && !s.startsWith('//') && !s.includes('..')) {
    return s;
  }
  if (/^blob:/i.test(s)) {
    const origin = (typeof location !== 'undefined' && location.origin && location.origin !== 'null')
      ? location.origin
      : '';
    if (origin && s.toLowerCase().startsWith(`blob:${origin.toLowerCase()}/`)) {
      return s;
    }
    return '';
  }
  if (/^data:image\/(?:png|jpe?g|gif|webp|avif|bmp|x-icon)(?:;charset=[^;,]+)?(?:;base64)?,/i.test(s)) {
    return s;
  }
  return '';
}

function safeSameOriginPath(url) {
  const s = String(url || '').trim();
  if (!s || !s.startsWith('/') || s.startsWith('//')) { return '#'; }
  return s;
}

/* ---------------------------------------------------------------- 格式化与通用工具 */
function pad(n) {
  return n < 10 ? '0' + n : String(n);
}

export function fmtTs(ts) {
  if (!ts) { return ''; }
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) { return ''; }
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function fmtIso(iso) {
  if (!iso) { return ''; }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) { return String(iso); }
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function ago(ts) {
  if (!ts) { return ''; }
  const delta = Math.max(0, Date.now() / 1000 - Number(ts));
  if (delta < 45) { return '刚刚'; }
  if (delta < 3600) { return `${Math.floor(delta / 60)} 分钟前`; }
  if (delta < 86400) { return `${Math.floor(delta / 3600)} 小时前`; }
  return `${Math.floor(delta / 86400)} 天前`;
}

export function spanText(seconds) {
  const s = Math.max(0, Number(seconds) || 0);
  if (s < 60) { return `${Math.round(s)} 秒`; }
  if (s < 3600) { return `${Math.round(s / 60)} 分钟`; }
  if (s < 86400) { return `${Math.floor(s / 3600)} 小时`; }
  return `${Math.floor(s / 86400)} 天 ${Math.floor((s % 86400) / 3600)} 小时`;
}

export function formatNum(val) {
  if (val === null || val === undefined || val === '') { return '—'; }
  const n = Number(val);
  if (!Number.isFinite(n)) { return String(val); }
  if (Math.abs(n) >= 100000000) { return `${(n / 100000000).toFixed(1)}亿`; }
  if (Math.abs(n) >= 10000) { return `${(n / 10000).toFixed(1)}万`; }
  return n.toLocaleString('zh-CN');
}

export function parseTid(raw) {
  const text = String(raw || '').trim();
  if (/^\d+$/.test(text)) { return parseInt(text, 10); }
  let m = text.match(/(?:\/p\/|tid=|kz=)(\d{5,})/);
  if (m) { return parseInt(m[1], 10); }
  m = text.match(/\b(\d{8,})\b/);
  return m ? parseInt(m[1], 10) : null;
}

export function splitTokens(raw, { sep = /[,，、;\n\r\t]+/, dedupe = true, caseInsensitive = false } = {}) {
  const parts = String(raw || '')
    .split(sep)
    .map((s) => s.trim())
    .filter(Boolean);
  if (!dedupe) { return parts; }
  const seen = new Set();
  const out = [];
  for (const item of parts) {
    const key = caseInsensitive ? item.toLowerCase() : item;
    if (!seen.has(key)) {
      seen.add(key);
      out.push(item);
    }
  }
  return out;
}

export async function withBusy(btn, fn) {
  if (!btn) { return fn(); }
  if (btn.dataset.busy === '1' || btn.disabled) { return undefined; }
  btn.dataset.busy = '1';
  btn.disabled = true;
  try {
    return await fn();
  } finally {
    delete btn.dataset.busy;
    btn.disabled = false;
  }
}

export function makeAbortController() {
  return typeof AbortController === 'function' ? new AbortController() : null;
}

export function abortController(ctrl) {
  if (ctrl) {
    try { ctrl.abort(); } catch { /* ignore */ }
  }
}

export function isAbortError(err) {
  return !!(err && err.name === 'AbortError');
}

export function createTimerBag() {
  const timers = new Set();
  return {
    add(fn, ms) {
      const id = setTimeout(() => {
        timers.delete(id);
        fn();
      }, ms);
      timers.add(id);
      return id;
    },
    clear() {
      timers.forEach((id) => clearTimeout(id));
      timers.clear();
    }
  };
}

export function safeFilename(raw, fallback = 'tieba-toolbox') {
  const cleaned = String(raw === null || raw === undefined ? '' : raw)
    .trim()
    .replace(/[^\w\u4e00-\u9fa5-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 80);
  return cleaned || fallback;
}

export const PROFILE_PLACEHOLDERS = {
  username: '输入贴吧用户名或粘贴贴吧主页链接 / 分享口令',
  uid: '输入内部数字 ID（如 123456789）',
  tieba_uid: '输入贴吧号（如 87654321）',
  netease_id: '输入网易云音乐数字用户 ID'
};

export function syncWatchIdType(select, input, isUser) {
  select.classList.toggle('hidden', !isUser);
  if (isUser) {
    input.placeholder = select.value === 'username'
      ? '输入贴吧用户名'
      : PROFILE_PLACEHOLDERS[select.value] || '用户名 / 内部数字 ID / 贴吧号';
  }
}

const PROFILE_SHARE_HOME_RE = /tieba\.baidu\.com\/home\/main\b/i;
const PROFILE_SHARE_CODE_RE = /(?:贴吧号|tieba_uid|(?:^|[^A-Za-z0-9_])UID)\s*[:：=\s]\s*[0-9]{4,16}/i;

export function resolveProfileQueryType(q, selectedType = 'username') {
  const text = String(q === null || q === undefined ? '' : q).trim();
  if (text && (PROFILE_SHARE_HOME_RE.test(text) || PROFILE_SHARE_CODE_RE.test(text))) {
    return 'auto';
  }
  return selectedType || 'username';
}

export function resolveVipBadge(vip) {
  const v = vip && typeof vip === 'object' ? vip : {};
  const rawStatus = v.status !== null && v.status !== undefined && v.status !== ''
    ? Number(v.status)
    : null;
  const status = rawStatus !== null && Number.isFinite(rawStatus) ? rawStatus : null;
  const rawLevel = Number(v.level);
  const level = Number.isFinite(rawLevel) && rawLevel > 0 ? Math.floor(rawLevel) : 0;
  const isYear = Boolean(v.is_year) || status === 3;
  const active = status !== null ? (status === 1 || status >= 3) : (level > 0 || isYear);
  const showLevelTag = active && (isYear || level >= 5);
  const displayLevel = isYear ? (level > 0 ? level : 5) : (level > 0 ? level : 1);
  const mode = !active ? 'none' : (showLevelTag ? 'year5' : 'classic');
  const defaultLabel = status !== null && status > 3
    ? '超级会员'
    : (isYear ? '年费会员' : '贴吧会员');
  const label = String(v.label || '').trim() || defaultLabel;
  return { active, mode, status, level, displayLevel, isYear, showLevelTag, label };
}

export function hasVisibleVipInfo(vip) {
  if (!vip || typeof vip !== 'object') { return false; }
  const label = String(vip.label || '').trim();
  return (Number(vip.level) || 0) > 0
    || (Number(vip.status) || 0) > 0
    || Boolean(vip.is_year)
    || (Boolean(label) && label !== '非会员');
}

/* ---------------------------------------------------------------- Toast */
let toastTimer = null;
export function toast(message, isError = false) {
  const node = $('#toast');
  if (!node) { return; }
  node.textContent = String(message || '');
  node.classList.toggle('err', !!isError);
  node.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    node.classList.remove('show');
  }, 2800);
}

/* ---------------------------------------------------------------- 剪贴板与图片 */
function fallbackCopyText(text) {
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.className = 'sr-copy-textarea';
    document.body.appendChild(ta);
    ta.select();
    try {
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (ok) { resolve(); } else { reject(new Error('copy failed')); }
    } catch (err) {
      document.body.removeChild(ta);
      reject(err);
    }
  });
}

export function copyText(text) {
  const str = String(text === null || text === undefined ? '' : text);
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    return navigator.clipboard.writeText(str).catch(() => fallbackCopyText(str));
  }
  return fallbackCopyText(str);
}

function canvasToBlob(canvas) {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) { resolve(blob); }
      else { reject(new Error('导出图片失败')); }
    }, 'image/png');
  });
}

export async function copyCanvasImage(canvas) {
  const blob = await canvasToBlob(canvas);
  if (navigator.clipboard && typeof navigator.clipboard.write === 'function' && typeof ClipboardItem === 'function') {
    await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
    return true;
  }
  throw new Error('当前浏览器环境不支持直接复制图片，请点击「保存为图片」');
}

export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename || 'download';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

export async function downloadCanvasPng(canvas, filename) {
  const blob = await canvasToBlob(canvas);
  downloadBlob(blob, filename || 'tieba-toolbox.png');
}

export function loadImage(src) {
  return new Promise((resolve, reject) => {
    const safe = safeMediaSrc(src);
    if (!safe) {
      reject(new Error('图片地址无效'));
      return;
    }
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('图片加载失败'));
    img.src = safe;
  });
}

/* ---------------------------------------------------------------- 控件与无障碍辅助 */
export function bindKeyboardActivate(container, selector, handler) {
  if (!container) { return; }
  container.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') { return; }
    if (event.target.closest('button, a, input, select, textarea')) { return; }
    const target = event.target.closest(selector);
    if (!target || !container.contains(target)) { return; }
    event.preventDefault();
    handler(target, event);
  });
}

export function bindActivate(container, selector, handler, { ignoreSelector = '' } = {}) {
  if (!container) { return; }
  container.addEventListener('click', (event) => {
    if (ignoreSelector && event.target.closest(ignoreSelector)) { return; }
    const target = event.target.closest(selector);
    if (!target || !container.contains(target)) { return; }
    handler(target, event);
  });
  container.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') { return; }
    if (event.target.closest('button, a, input, select, textarea')) { return; }
    if (ignoreSelector && event.target.closest(ignoreSelector)) { return; }
    const target = event.target.closest(selector);
    if (!target || !container.contains(target)) { return; }
    event.preventDefault();
    handler(target, event);
  });
}

export function syncSegmented(container, selector, activeValue, dataAttr, ariaAttr = 'aria-pressed') {
  const root = typeof container === 'string' ? $(container) : container;
  if (!root) { return; }
  $$(selector, root).forEach((el) => {
    const on = el.dataset[dataAttr] === activeValue;
    el.classList.toggle('active', on);
    if (ariaAttr) {
      el.setAttribute(ariaAttr, on ? 'true' : 'false');
    }
  });
}

/* ---------------------------------------------------------------- 共享状态灯与监控源摘要 */
const SOURCE_KIND_LABELS = { thread: '帖', forum: '吧', user: '人', hot: '榜' };

export function showPane(group, name) {
  group.closest('.view-shell').dataset.pane = name;
  for (const button of group.querySelectorAll('button[data-pane]')) {
    button.setAttribute('aria-pressed', String(button.dataset.pane === name));
  }
}

export function renderMonitorPill(el, running, onlineText, offlineText) {
  if (!el) { return; }
  el.className = `pill ${running ? 'online' : 'offline'}`;
  el.innerHTML = `<i></i><span>${esc(running ? onlineText : offlineText)}</span>`;
}

export function formatSourceSummary(src) {
  const kind = Object.prototype.hasOwnProperty.call(SOURCE_KIND_LABELS, src.kind) ? src.kind : 'thread';
  const kindLabel = SOURCE_KIND_LABELS[kind] || '源';
  const title = (src.thread && src.thread.title) || src.title || src.key;
  const dotClass = !src.enabled ? 'paused' : (src.status === 'error' ? 'err' : '');
  const meta = src.meta || {};
  const userIp = String((meta.user && meta.user.ip_address) || meta.last_ip || '').trim();
  const statusParts = [];
  if (src.last_poll) {
    statusParts.push(esc(ago(src.last_poll)));
  }
  if (src.status === 'fetching') {
    statusParts.push('<span class="src-fetching">抓取中…</span>');
  } else if (src.status === 'error') {
    statusParts.push(`<span class="src-error" title="${esc(src.last_error || '')}">上次失败</span>`);
  }
  return { kind, kindLabel, title, dotClass, meta, userIp, statusParts };
}

export function pollUnavailableReason(monitor, source) {
  if (!source) { return '该监控源已不存在'; }
  if (!source.enabled) { return '该监控源已暂停，请先启用监控源'; }
  if (!monitor?.running) { return '监控引擎未启动，暂时无法手动抓取'; }
  return '';
}

/* ---------------------------------------------------------------- 令牌与 401 处理 */
function readStoredToken() {
  try {
    return (sessionStorage.getItem(TOKEN_STORAGE_KEY) || '').trim();
  } catch {
    return '';
  }
}

let authToken = readStoredToken();
let tokenVerified = false;
let expiredToken = '';
let changingToken = false;

export function getAuthToken() {
  return authToken;
}

function storeToken(value) {
  authToken = value;
  tokenVerified = !!value;
  try {
    if (value) { sessionStorage.setItem(TOKEN_STORAGE_KEY, value); }
    else { sessionStorage.removeItem(TOKEN_STORAGE_KEY); }
  } catch {
    // 浏览器禁用会话存储时，仅在当前页面使用已验证的令牌。
  }
}

function updateTokenIndicator() {
  const btn = $('#btn-token');
  const label = $('#btn-token-label');
  if (!btn || !label) { return; }
  const show = !!authToken || sharedContext.authRequired;
  btn.classList.toggle('hidden', !show);
  btn.classList.toggle('needed', sharedContext.authRequired && !tokenVerified);
  btn.classList.toggle('ready', tokenVerified);
  if (tokenVerified) { label.textContent = '已验证'; }
  else if (expiredToken) { label.textContent = '已失效'; }
  else { label.textContent = authToken ? '待验证' : '需令牌'; }
}

function rejectToken(sentToken) {
  if (sentToken !== authToken) { return; }
  if (sentToken) {
    expiredToken = sentToken;
    storeToken('');
  }
  sharedContext.authRequired = true;
  updateTokenIndicator();
}

export async function setAuthToken(token, { silent = false, restoring = false } = {}) {
  if (changingToken) { throw new Error('正在更新令牌，请稍后重试'); }
  changingToken = true;
  const value = String(token || '').trim();
  const headers = { 'Content-Type': 'application/json' };
  if (value) {
    headers['X-Guatan-Token'] = value;
  } else {
    expiredToken = '';
    storeToken('');
    updateTokenIndicator();
  }
  try {
    let res;
    try {
      res = await fetch(value ? '/api/auth/session' : '/api/auth/logout', {
        method: 'POST', headers, body: '{}', credentials: 'same-origin'
      });
    } catch {
      throw new Error(value ? '网络异常，暂时无法验证令牌，请重试' : '本地令牌已清除，网络异常，请重试退出服务端会话');
    }
    if (res.status === 401) {
      if (authToken === value || !authToken) { rejectToken(authToken); }
      if (tokenVerified) { throw new Error('新令牌无效（401），当前仍在使用原令牌'); }
      throw new Error(restoring ? '已保存的访问令牌已失效（401），请重新输入' : '访问令牌无效（401），请检查后重试');
    }
    const data = await res.json().catch(() => null);
    if (!res.ok || data?.ok !== true) {
      const detail = data?.error || `HTTP ${res.status}`;
      throw new Error(value ? `令牌验证失败：${detail}` : `本地令牌已清除，服务端退出失败：${detail}`);
    }
    if (value) {
      storeToken(value);
      expiredToken = '';
      sharedContext.authRequired = false;
      updateTokenIndicator();
    }
  } finally {
    changingToken = false;
  }
  if (!silent && typeof sharedContext.onAuthUpdated === 'function') {
    sharedContext.onAuthUpdated(value);
  }
}

export async function syncAuthSession() {
  if (!authToken) { return; }
  try {
    await setAuthToken(authToken, { silent: true, restoring: true });
  } catch (err) {
    toast(err.message, true);
  }
}

export function clearAuthToken(opts = {}) {
  return setAuthToken('', opts);
}

let pendingTokenPromise = null;
let tokenModalResolver = null;
let tokenModalForRetry = false;

function promptAuthToken(reason = '', { forRetry = false } = {}) {
  if (pendingTokenPromise) {
    if (forRetry) { tokenModalForRetry = true; }
    return pendingTokenPromise;
  }
  const modal = $('#modal-token');
  const input = $('#token-modal-input');
  const sub = $('#token-modal-sub');
  if (!modal || !input) {
    return Promise.resolve(false);
  }
  tokenModalForRetry = !!forRetry;
  if (sub) {
    sub.textContent = expiredToken ? '访问令牌已失效（401），请重新输入' : reason || '服务端开启了访问令牌校验，请填入 X-Guatan-Token';
  }
  input.value = getAuthToken() || expiredToken;
  openModal('modal-token', { focusEl: input });

  pendingTokenPromise = new Promise((resolve) => {
    tokenModalResolver = (saved) => {
      const r = resolve;
      pendingTokenPromise = null;
      tokenModalResolver = null;
      tokenModalForRetry = false;
      hideModalEl('modal-token');
      r(saved);
    };
  });
  return pendingTokenPromise;
}

/* ---------------------------------------------------------------- API 封装 */
export async function api(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  let sentToken = getAuthToken();
  const buildInit = () => {
    const headers = { ...(options.headers || {}) };
    if (method === 'POST' || options.body !== undefined) {
      if (!headers['Content-Type']) {
        headers['Content-Type'] = 'application/json';
      }
    }
    if (sentToken) {
      headers['X-Guatan-Token'] = sentToken;
    }
    const init = { method, headers, credentials: 'same-origin' };
    if (options.body !== undefined) {
      init.body = typeof options.body === 'string' ? options.body : JSON.stringify(options.body);
    }
    if (options.signal) {
      init.signal = options.signal;
    }
    return init;
  };

  let res = await fetch(path, buildInit());
  if (res.status === 401) {
    // 旧请求晚到的 401 不能注销刚换取的新会话。
    rejectToken(sentToken);
    if (!options.silent401 && !tokenVerified) {
      const provided = await promptAuthToken('当前请求需要访问令牌（401）', { forRetry: true });
      if (provided && getAuthToken()) {
        sentToken = getAuthToken();
        res = await fetch(path, buildInit());
        if (res.status === 401) { rejectToken(sentToken); }
      }
    }
  }

  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok || data.ok === false) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

/* ---------------------------------------------------------------- 全局指示灯与红点 */
export function updateGlobalRadarIndicator(state) {
  const pill = $('#global-radar-pill');
  const label = $('#global-radar-label');
  if (!pill || !label) { return; }
  const mon = state && state.monitor;
  if (!mon) {
    pill.classList.remove('online', 'offline');
    label.textContent = '雷达';
    return;
  }
  const running = !!mon.running;
  pill.classList.toggle('online', running);
  pill.classList.toggle('offline', !running);
  label.textContent = running ? '雷达在线' : '雷达待机';
}

export function updateGlobalAlertsBadge(unread) {
  const badge = $('#nav-alerts-badge');
  if (!badge) { return; }
  const n = Math.max(0, Number(unread) || 0);
  badge.classList.toggle('hidden', n <= 0);
  badge.textContent = n > 99 ? '99+' : String(n);
}

/* ---------------------------------------------------------------- 统一弹窗管理 */
const MODAL_STACK_TOP_FIRST = [
  'modal-confirm',
  'modal-token',
  'modal-report',
  'modal-alert-email',
  'modal-legacy-card',
  'modal-media',
  'modal-zodiac',
  'modal-story',
  'modal-forum',
  'modal-hot',
  'modal-settings'
];

const FOCUSABLE_SELECTOR = [
  'button:not([disabled])',
  'a[href]',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])'
].join(', ');

const modalPrevFocus = new Map();
const modalCloseHooks = new Map();
const modalCloseGuards = new Map();
const closingModals = new Set();

export function registerModalCloseGuard(id, fn) {
  if (typeof fn === 'function') { modalCloseGuards.set(id, fn); }
  else { modalCloseGuards.delete(id); }
}

export function registerModalCloseHook(id, fn) {
  if (id && typeof fn === 'function') {
    modalCloseHooks.set(id, fn);
  }
}

function getVisibleFocusables(root) {
  return $$(FOCUSABLE_SELECTOR, root).filter((el) => el.offsetParent !== null);
}

function getTopOpenModal() {
  for (const id of MODAL_STACK_TOP_FIRST) {
    const el = document.getElementById(id);
    if (el && !el.classList.contains('hidden')) {
      return el;
    }
  }
  return null;
}

function hideModalEl(id) {
  const el = document.getElementById(id);
  if (el) { el.classList.add('hidden'); }
  const prev = modalPrevFocus.get(id);
  modalPrevFocus.delete(id);
  const top = getTopOpenModal();
  document.body.classList.toggle('modal-open', !!top);
  if (top) {
    const target = (prev && prev.isConnected && !prev.disabled && top.contains(prev) && prev.offsetParent !== null)
      ? prev
      : getVisibleFocusables(top)[0];
    if (target && typeof target.focus === 'function') {
      try { target.focus(); } catch { /* ignore */ }
    }
    return;
  }
  if (prev && prev.isConnected && typeof prev.focus === 'function') {
    try { prev.focus(); } catch { /* ignore */ }
  }
}

export function openModal(id, { focusEl = null } = {}) {
  const el = document.getElementById(id);
  if (!el) { return; }
  if (el.classList.contains('hidden')) {
    const active = document.activeElement;
    if (active && active !== document.body) {
      modalPrevFocus.set(id, active);
    }
  }
  el.classList.remove('hidden');
  document.body.classList.add('modal-open');
  setTimeout(() => {
    if (el.classList.contains('hidden')) { return; }
    const target = (focusEl && focusEl.offsetParent !== null)
      ? focusEl
      : getVisibleFocusables(el)[0];
    if (target && typeof target.focus === 'function') {
      try { target.focus(); } catch { /* ignore */ }
    }
  }, 20);
}

export async function closeModal(id) {
  if (!id) { return; }
  if (id === 'modal-confirm' && confirmResolver) {
    confirmResolver(false);
    return;
  }
  if (id === 'modal-token' && tokenModalResolver) {
    tokenModalResolver(false);
    return;
  }
  const el = document.getElementById(id);
  if (!el || el.classList.contains('hidden')) {
    return;
  }
  const guard = modalCloseGuards.get(id);
  if (guard) {
    if (closingModals.has(id)) { return; }
    closingModals.add(id);
    try {
      if (await guard() === false) { return; }
    } catch (err) {
      toast(err.message || '暂时无法关闭，请重试', true);
      return;
    } finally {
      closingModals.delete(id);
    }
  }
  if (id === 'modal-report') {
    const frame = $('#report-frame');
    if (frame) { frame.src = 'about:blank'; }
  }
  if (id === 'modal-media') {
    const img = $('#media-img');
    if (img) { img.removeAttribute('src'); }
  }
  const hook = modalCloseHooks.get(id);
  if (hook) {
    try { hook(); } catch { /* ignore */ }
  }
  hideModalEl(id);
}

/* ---------------------------------------------------------------- 确认弹窗 */
let confirmResolver = null;

export function confirmDialog({
  title = '请确认',
  message = '',
  confirmText = '确定',
  cancelText = '取消',
  danger = false
} = {}) {
  const modal = $('#modal-confirm');
  if (!modal) {
    return Promise.resolve(false);
  }
  if (confirmResolver) {
    confirmResolver(false);
  }
  $('#confirm-title').textContent = title;
  $('#confirm-message').textContent = message;
  const okBtn = $('#confirm-ok');
  const cancelBtn = $('#confirm-cancel');
  okBtn.textContent = confirmText;
  cancelBtn.textContent = cancelText;
  okBtn.classList.toggle('danger', !!danger);
  okBtn.classList.toggle('primary', !danger);
  openModal('modal-confirm', { focusEl: okBtn });

  return new Promise((resolve) => {
    confirmResolver = (accepted) => {
      const r = resolve;
      confirmResolver = null;
      hideModalEl('modal-confirm');
      r(accepted);
    };
  });
}

/* ---------------------------------------------------------------- 共享报告/公示页弹窗 */
export function openReportModal({ url, title = '报告预览', sub = '', downloadUrl = '', downloadName = '' }) {
  const safeUrl = safeSameOriginPath(url);
  if (safeUrl === '#') {
    toast('报告地址无效', true);
    return;
  }
  const frame = $('#report-frame');
  const openLink = $('#report-open');
  const dlLink = $('#report-download');
  if (frame) { frame.src = safeUrl; }
  if (openLink) { openLink.href = safeUrl; }
  if (dlLink) {
    const safeDl = downloadUrl ? safeSameOriginPath(downloadUrl) : '#';
    if (safeDl !== '#') {
      dlLink.href = safeDl;
      dlLink.download = downloadName || 'report.md';
      dlLink.classList.remove('hidden');
    } else {
      dlLink.classList.add('hidden');
      dlLink.removeAttribute('href');
    }
  }
  $('#report-title').textContent = title;
  $('#report-sub').textContent = sub;
  openModal('modal-report', { focusEl: $('#report-close') });
}

/* ---------------------------------------------------------------- 后台任务追踪 */
const activeJobs = new Map();

function defaultJobStatus(kind, job) {
  if (job.status === 'error') {
    return `失败：${job.error || '未知错误'}`;
  }
  if (job.status === 'done') {
    if (kind === 'vision') {
      const r = job.result || {};
      return `识图完成：${r.done || 0} 张成功${r.failed ? ` / ${r.failed} 失败` : ''}`;
    }
    if (kind === 'story') { return '事件报告已完成'; }
    if (kind === 'forum') { return '批量扒吧已完成'; }
    if (kind === 'lottery') { return '开奖完成'; }
    return '报告已完成';
  }
  if (kind === 'vision') { return '识图中…'; }
  if (kind === 'story') { return '合并多贴中…'; }
  if (kind === 'forum') { return '批量扒吧中…'; }
  if (kind === 'lottery') { return '抓取楼层并公证开奖中…'; }
  return '生成中…';
}

export function hasRunningJob(predicate) {
  for (const job of activeJobs.values()) {
    if (predicate(job)) { return true; }
  }
  return false;
}

export function trackJob(jobInfo) {
  const info = { ...jobInfo, errors: 0, timer: null };
  activeJobs.set(info.id, info);
  if (info.boxEl) { info.boxEl.classList.remove('hidden'); }
  if (info.statusEl) { info.statusEl.textContent = defaultJobStatus(info.kind, { status: 'running' }); }
  if (info.logsEl) { info.logsEl.innerHTML = ''; }

  const finish = (failedMsg) => {
    clearTimeout(info.timer);
    activeJobs.delete(info.id);
    if (info.button) { info.button.disabled = false; }
    if (failedMsg) {
      if (info.statusEl) { info.statusEl.textContent = failedMsg; }
      toast(failedMsg, true);
    }
  };

  const poll = async () => {
    try {
      const data = await api(`/api/jobs/${encodeURIComponent(info.id)}`);
      const job = data.job;
      info.errors = 0;
      if (info.statusEl) {
        info.statusEl.textContent = defaultJobStatus(info.kind, job);
      }
      if (info.logsEl) {
        const logs = job.logs || [];
        const tail = info.tailLimit ? logs.slice(-info.tailLimit) : logs;
        info.logsEl.innerHTML = tail.map((line) => `<div>${esc(line.text)}</div>`).join('');
        info.logsEl.scrollTop = info.logsEl.scrollHeight;
      }
      if (job.status === 'running') {
        info.timer = setTimeout(poll, 1200);
        return;
      }
      finish();
      if (job.status === 'done') {
        if (typeof info.onDone === 'function') { info.onDone(job); }
      } else {
        toast(job.error || '任务失败', true);
        if (typeof info.onError === 'function') { info.onError(job); }
      }
    } catch (err) {
      if (err && err.status === 404) {
        finish('任务不存在或已过期');
        return;
      }
      info.errors += 1;
      if (info.errors >= 5) {
        finish(`查询任务状态多次失败：${err ? err.message : '网络异常'}`);
        return;
      }
      info.timer = setTimeout(poll, 2500);
    }
  };

  poll();
}

/* ---------------------------------------------------------------- Hash 路由 */
const KNOWN_ROUTES = new Set(['home', 'profile', 'workshop', 'lottery', 'radar', 'alerts', 'bot']);

export function parseHash() {
  const raw = (location.hash || '').replace(/^#/, '');
  const [pathPart, queryPart = ''] = raw.split('?');
  const cleaned = pathPart.replace(/^\/+|\/+$/g, '').toLowerCase();
  const route = !cleaned ? 'home' : (KNOWN_ROUTES.has(cleaned) ? cleaned : 'home');
  return { route, params: new URLSearchParams(queryPart) };
}

function routeHash(route, params) {
  const target = KNOWN_ROUTES.has(route) ? route : 'home';
  const qs = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => {
    if (v !== undefined && v !== null && String(v) !== '') {
      qs.set(k, String(v));
    }
  });
  const suffix = qs.toString();
  return target === 'home'
    ? (suffix ? `#/?${suffix}` : '#/')
    : `#/${target}${suffix ? '?' + suffix : ''}`;
}

// 同一页面内只同步已显示的内容，避免再次触发路由加载和表单回填。
export function replaceRoute(route, params = {}) {
  if (parseHash().route !== route) { return; }
  const hash = routeHash(route, params);
  if (location.hash !== hash) { history.replaceState(history.state, '', hash); }
}

export function navigate(route, params = {}) {
  const hash = routeHash(route, params);
  if (location.hash === hash) {
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  } else {
    location.hash = hash;
  }
}

/* ---------------------------------------------------------------- 全局绑定初始化 */
let coreInitialized = false;

export function initCoreBindings() {
  if (coreInitialized) { return; }
  coreInitialized = true;

  updateTokenIndicator();
  $$('.pane-switch').forEach((group) => {
    group.addEventListener('click', (event) => {
      const button = event.target.closest('button[data-pane]');
      if (button) { showPane(group, button.dataset.pane); }
    });
  });
  // 方向键只在标签组内移动，保留浏览器原生的输入与翻页快捷键。
  document.addEventListener('keydown', (event) => {
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) { return; }
    const current = event.target.closest('[role="tab"]');
    const list = current?.closest('[role="tablist"]');
    if (!list || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) { return; }
    const tabs = $$('[role="tab"]:not(:disabled)', list).filter((tab) => tab.getClientRects().length);
    const pos = tabs.indexOf(current);
    if (pos < 0) { return; }
    event.preventDefault();
    const last = tabs.length - 1;
    const step = event.key === 'ArrowLeft' ? -1 : 1;
    const index = event.key === 'Home' ? 0 : event.key === 'End' ? last : (pos + step + tabs.length) % tabs.length;
    tabs[index].focus();
    tabs[index].click();
  });

  $('#btn-token')?.addEventListener('click', () => {
    promptAuthToken('更新或清除当前浏览器会话的访问令牌', { forRetry: false });
  });

  $('#token-modal-close')?.addEventListener('click', () => {
    closeModal('modal-token');
  });

  $('#token-modal-clear')?.addEventListener('click', (event) => {
    withBusy(event.currentTarget, async () => {
      try {
        await clearAuthToken({ silent: tokenModalForRetry });
        $('#token-modal-input').value = '';
        $('#token-modal-sub').textContent = '已清除访问令牌';
      } catch (err) {
        $('#token-modal-sub').textContent = err.message;
      }
    });
  });

  $('#token-modal-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    const val = ($('#token-modal-input')?.value || '').trim();
    if (!val) {
      toast('请先输入访问令牌', true);
      return;
    }
    const submitBtn = event.currentTarget.querySelector('button[type="submit"]');
    withBusy(submitBtn, async () => {
      const isRetry = tokenModalForRetry;
      const resolver = tokenModalResolver;
      try {
        await setAuthToken(val, { silent: isRetry });
      } catch (err) {
        if (resolver === tokenModalResolver) {
          $('#token-modal-sub').textContent = err.message;
          $('#token-modal-input')?.focus();
        }
        return;
      }
      if (resolver !== tokenModalResolver) { return; }
      toast('访问令牌已保存');
      if (tokenModalResolver) {
        tokenModalResolver(true);
      } else {
        hideModalEl('modal-token');
      }
      if (isRetry) { sharedContext.onAuthUpdated?.(val, { forRetry: true }); }
    });
  });

  $('#confirm-ok')?.addEventListener('click', () => {
    if (confirmResolver) { confirmResolver(true); }
  });
  $('#confirm-cancel')?.addEventListener('click', () => {
    if (confirmResolver) { confirmResolver(false); }
  });

  $('#report-close')?.addEventListener('click', () => closeModal('modal-report'));

  $$('.modal').forEach((modal) => {
    modal.addEventListener('click', (event) => {
      if (event.target === modal) {
        closeModal(modal.id);
      }
    });
  });

  document.addEventListener('keydown', (event) => {
    const topModal = getTopOpenModal();
    if (!topModal) { return; }

    if (event.key === 'Escape') {
      event.preventDefault();
      closeModal(topModal.id);
      return;
    }

    if (event.key === 'Tab') {
      const focusables = getVisibleFocusables(topModal);
      if (!focusables.length) {
        event.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (event.shiftKey) {
        if (document.activeElement === first || !topModal.contains(document.activeElement)) {
          event.preventDefault();
          last.focus();
        }
      } else if (document.activeElement === last || !topModal.contains(document.activeElement)) {
        event.preventDefault();
        first.focus();
      }
    }
  });

  // 报告 iframe 内点击复制 Markdown 的 postMessage 桥接
  window.addEventListener('message', (ev) => {
    const frame = $('#report-frame');
    if (!frame || ev.source !== frame.contentWindow) { return; }
    if (!ev.data || ev.data.type !== 'guatan-copy-md' || typeof ev.data.text !== 'string') { return; }
    copyText(ev.data.text)
      .then(() => toast('Markdown 已复制'))
      .catch(() => toast('复制失败，请点击「下载 .md」', true));
  });
}
