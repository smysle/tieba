/* 贴吧工具箱 · 监控提醒中心 */
import {
  $, $$, api, esc, safeHttpUrl, fmtTs, ago, copyText, toast, confirmDialog,
  navigate, sharedContext, updateGlobalAlertsBadge, updateGlobalRadarIndicator, splitTokens,
  makeAbortController, abortController, isAbortError, createTimerBag,
  withBusy, openModal, closeModal, registerModalCloseHook, syncSegmented,
  renderMonitorPill, formatSourceSummary, pollUnavailableReason, syncWatchIdType, showPane
} from './core.js';
import { openSettings, saveBrowserNotify } from './settings.js';

const POLL_INTERVAL_MS = 8000;
const PAGE_SIZE = 30;
const BROWSER_NOTIFY_STORAGE_KEY = 'guatan_alerts_browser_notify';

const SCOPE_META = {
  all: {
    label: '全部监控源',
    shortLabel: '全站',
    keyLabel: '范围目标',
    placeholder: ''
  },
  forum: {
    label: '指定贴吧',
    shortLabel: '贴吧',
    keyLabel: '目标贴吧名称',
    placeholder: '输入吧名（不带“吧”字），例如：憨批'
  },
  thread: {
    label: '指定帖子',
    shortLabel: '帖子',
    keyLabel: '目标帖子链接或 TID',
    placeholder: 'https://tieba.baidu.com/p/123456789 或纯数字 TID'
  },
  user: {
    label: '指定用户',
    shortLabel: '内部数字 ID',
    keyLabel: '目标贴吧用户',
    placeholder: '用户名 / 内部数字 ID / 贴吧号'
  }
};

const PRESET_CONFIGS = {
  ip: {
    scopeKind: 'all',
    events: { post: true, reply: true, ip: false },
    autoSource: true,
    highlights: ['#rule-field-ip'],
    focusSelector: '#rule-ip-filters'
  },
  user: {
    scopeKind: 'user',
    events: { post: true, reply: true, ip: true },
    autoSource: true,
    highlights: ['#rule-field-user', '#rule-scope-key-wrap'],
    focusSelector: '#rule-scope-key'
  },
  forum_ip: {
    scopeKind: 'forum',
    events: { post: true, reply: true, ip: false },
    autoSource: true,
    highlights: ['#rule-field-ip', '#rule-field-keyword', '#rule-scope-key-wrap'],
    focusSelector: '#rule-scope-key'
  }
};

const HIGHLIGHT_FIELDS = ['#rule-field-ip', '#rule-field-user', '#rule-field-keyword', '#rule-scope-key-wrap'];

const QUICK_SOURCE_PLACEHOLDERS = {
  user: '用户名 / 内部数字 ID / 贴吧号',
  forum: '吧名，例如：憨批',
  thread: '贴吧帖子链接或 TID'
};

const EVENT_LABELS = {
  post: '新帖',
  reply: '回帖',
  ip_change: 'IP 变更'
};

const DELIVERY_META = {
  email_preview: {
    label: '站内已达 · 邮箱待接入',
    tone: 'tone-preview',
    banner: '邮箱通道尚未启用，本条提醒已写入站内收件箱，并按标准纯文本邮件模板生成以下预览。配置 SMTP 后可自动发信。'
  },
  in_app_only: {
    label: '站内已达',
    tone: 'tone-inapp',
    banner: '本规则仅开启站内提醒；以下为系统生成的标准邮件内容预览，随时可复制转发。'
  },
  email_queued: {
    label: '邮件等候发送',
    tone: 'tone-pending',
    banner: '邮件已进入发送队列，正在等候发送。'
  },
  email_pending: {
    label: 'SMTP 发送中',
    tone: 'tone-pending',
    banner: '正在通过 SMTP 发送邮件，等待服务器确认。'
  },
  email_sent: {
    label: '邮件已发送',
    tone: 'tone-sent',
    banner: 'SMTP 服务器已接受全部收件地址。'
  },
  email_failed: {
    label: '邮件失败',
    tone: 'tone-failed',
    banner: '邮件发送失败，站内提醒仍已完整保留；请检查设置中的 SMTP 参数或网络连通性。'
  },
  email_cancelled: {
    label: '邮件已取消',
    tone: 'tone-preview',
    banner: '邮件任务已取消，可在站内查看这条提醒。'
  },
  email_unknown: {
    label: '邮件投递结果未知',
    tone: 'tone-preview',
    banner: '尚无法确认邮件是否发出，请核对收件箱后再决定是否补发。'
  },
  email_partial: {
    label: 'SMTP 部分接受',
    tone: 'tone-preview',
    banner: '邮件服务器仅接受了部分收件地址，请核对投递记录。'
  }
};

const SVG_MAIL =
  '<svg class="svg-icon svg-icon-sm" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<rect x="3" y="5" width="18" height="14" rx="2"></rect>' +
    '<path d="M3 7l9 6 9-6"></path>' +
  '</svg>';

const SVG_PIN =
  '<svg class="svg-icon svg-icon-sm" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path>' +
    '<circle cx="12" cy="10" r="3"></circle>' +
  '</svg>';

const SVG_USER =
  '<svg class="svg-icon svg-icon-sm" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<circle cx="12" cy="8" r="4"></circle>' +
    '<path d="M5 20a7 7 0 0 1 14 0"></path>' +
  '</svg>';

const SVG_EXT =
  '<svg class="svg-icon svg-icon-sm" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<path d="M14 5h5v5"></path>' +
    '<path d="M10 14L19 5"></path>' +
    '<path d="M19 14v4a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h4"></path>' +
  '</svg>';

const delayTimers = createTimerBag();

const state = {
  active: false,
  initialized: false,
  pollTimer: null,
  fetchAbort: null,
  fetchSeq: 0,
  alerts: [],
  rules: [],
  sources: [],
  notify: { browser_notify: false, email: {} },
  monitor: null,
  unread: 0,
  total: 0,
  filteredTotal: 0,
  hasMore: false,
  loadedFilter: '',
  inboxRevision: null,
  snapshot: '',
  pendingRule: null,
  filterUnread: false,
  filterRuleId: '',
  filterKind: '',
  search: '',
  preset: 'ip',
  editingRuleId: null,
  previewAlert: null,
  browserNotifyEnabled: false,
  maxSeenAlertId: null,
  notificationTimer: null,
  notificationAbort: null,
  snap: { rules: '', filterRuleOpts: '', sources: '', alerts: '' }
};

/* ---------------------------------------------------------------- 辅助函数 */
function abortFetch() {
  abortController(state.fetchAbort);
  state.fetchAbort = null;
}

function parseFilterTokens(raw) {
  return splitTokens(raw, { sep: /[,，、;\n\r\t]+/, dedupe: true, caseInsensitive: true });
}

function readLocalBrowserPref() {
  try {
    return localStorage.getItem(BROWSER_NOTIFY_STORAGE_KEY) === '1';
  } catch {
    return false;
  }
}

function writeLocalBrowserPref(enabled) {
  try {
    localStorage.setItem(BROWSER_NOTIFY_STORAGE_KEY, enabled ? '1' : '0');
  } catch {
    /* ignore storage error */
  }
}

function isNotificationSupported() {
  return typeof window !== 'undefined' && typeof window.Notification === 'function';
}

/* ---------------------------------------------------------------- 表单与预设联动 */
function syncHotIpChips() {
  const activeSet = new Set(parseFilterTokens($('#rule-ip-filters')?.value || '').map((s) => s.toLowerCase()));
  $$('#rule-hot-ips .hot-ip-chip').forEach((btn) => {
    const ip = (btn.dataset.ip || '').toLowerCase();
    const on = activeSet.has(ip);
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}

function syncScopeUI() {
  const kind = $('#rule-scope-kind')?.value || 'all';
  const meta = SCOPE_META[kind] || SCOPE_META.all;
  const isAll = kind === 'all';
  $('#rule-scope-key-wrap')?.classList.toggle('hidden', isAll);
  $('#rule-auto-source-wrap')?.classList.toggle('hidden', isAll || state.editingRuleId !== null);
  const labelEl = $('#rule-scope-key-label');
  if (labelEl) { labelEl.textContent = meta.keyLabel; }
  const inputEl = $('#rule-scope-key');
  if (inputEl && meta.placeholder) {
    inputEl.placeholder = meta.placeholder;
  }
  syncWatchIdType($('#rule-id-type'), inputEl, kind === 'user');
}

function applyPreset(preset, { focus = false, preserveInputs = false } = {}) {
  const valid = Object.prototype.hasOwnProperty.call(PRESET_CONFIGS, preset) ? preset : 'ip';
  const cfg = PRESET_CONFIGS[valid];
  state.preset = valid;

  syncSegmented('#alerts-presets', '.preset-pill', valid, 'preset', 'aria-pressed');

  if (!preserveInputs) {
    if ($('#rule-scope-kind')) { $('#rule-scope-kind').value = cfg.scopeKind; }
    if ($('#rule-ev-post')) { $('#rule-ev-post').checked = cfg.events.post; }
    if ($('#rule-ev-reply')) { $('#rule-ev-reply').checked = cfg.events.reply; }
    if ($('#rule-ev-ip')) { $('#rule-ev-ip').checked = cfg.events.ip; }
    if ($('#rule-auto-source')) { $('#rule-auto-source').checked = cfg.autoSource; }
  }

  syncScopeUI();
  HIGHLIGHT_FIELDS.forEach((sel) => {
    $(sel)?.classList.toggle('field-highlight', cfg.highlights.includes(sel));
  });

  if (focus) {
    $(cfg.focusSelector)?.focus();
  }
}

function setBuilderOpen(open) {
  const toggle = $('#alerts-toggle-builder');
  $('#alerts-builder-card').classList.toggle('hidden', !open);
  toggle.setAttribute('aria-expanded', String(open));
  toggle.textContent = open ? '收起表单' : (state.editingRuleId ? '继续编辑' : '新建规则');
}

function resetRuleForm({ keepPreset = false } = {}) {
  state.editingRuleId = null;
  if ($('#alerts-form-title')) { $('#alerts-form-title').textContent = '新建监控规则'; }
  const badge = $('#alerts-form-badge');
  if (badge) {
    badge.textContent = '';
    badge.className = 'badge hidden';
  }
  if ($('#rule-submit-btn')) { $('#rule-submit-btn').textContent = '保存规则'; }
  $('#rule-cancel-edit')?.classList.add('hidden');

  ['#rule-name', '#rule-scope-key', '#rule-ip-filters', '#rule-user-filters', '#rule-keyword-filters'].forEach((sel) => {
    const el = $(sel);
    if (el) { el.value = ''; }
  });
  if ($('#rule-cooldown')) { $('#rule-cooldown').value = '60'; }
  if ($('#rule-auto-source')) { $('#rule-auto-source').checked = true; }
  if ($('#rule-ch-email')) { $('#rule-ch-email').checked = true; }
  $('#rule-id-type').value = 'auto';

  applyPreset(keepPreset ? state.preset : 'ip');
  syncHotIpChips();
  renderRules(true);
}

function populateRuleFormForEdit(rule) {
  if (!rule) { return; }
  setBuilderOpen(true);
  state.editingRuleId = Number(rule.id);

  if ($('#alerts-form-title')) { $('#alerts-form-title').textContent = `编辑监控规则 #${rule.id}`; }
  const badge = $('#alerts-form-badge');
  if (badge) {
    badge.textContent = '编辑中';
    badge.className = 'badge';
  }
  if ($('#rule-submit-btn')) { $('#rule-submit-btn').textContent = '更新规则'; }
  $('#rule-cancel-edit')?.classList.remove('hidden');

  const scopeKind = SCOPE_META[rule.scope_kind] ? rule.scope_kind : 'all';
  if ($('#rule-scope-kind')) { $('#rule-scope-kind').value = scopeKind; }
  if ($('#rule-scope-key')) { $('#rule-scope-key').value = rule.scope_key || ''; }
  // 服务端已把盯人规则的目标解析为内部数字 ID。
  $('#rule-id-type').value = scopeKind === 'user' ? 'uid' : 'auto';
  if ($('#rule-name')) { $('#rule-name').value = rule.name || ''; }
  if ($('#rule-ip-filters')) { $('#rule-ip-filters').value = (rule.ip_filters || []).join(', '); }
  if ($('#rule-user-filters')) { $('#rule-user-filters').value = (rule.user_filters || []).join(', '); }
  if ($('#rule-keyword-filters')) { $('#rule-keyword-filters').value = (rule.keyword_filters || []).join(', '); }
  if ($('#rule-cooldown')) { $('#rule-cooldown').value = String(rule.cooldown_sec ?? 60); }

  const events = new Set(rule.target_events || ['post', 'reply']);
  if ($('#rule-ev-post')) { $('#rule-ev-post').checked = events.has('post'); }
  if ($('#rule-ev-reply')) { $('#rule-ev-reply').checked = events.has('reply'); }
  if ($('#rule-ev-ip')) { $('#rule-ev-ip').checked = events.has('ip_change'); }

  const channels = new Set(rule.notify_channels || ['in_app', 'email']);
  if ($('#rule-ch-email')) { $('#rule-ch-email').checked = channels.has('email'); }

  const inferredPreset = scopeKind === 'user'
    ? 'user'
    : (scopeKind === 'forum' ? 'forum_ip' : 'ip');
  applyPreset(inferredPreset, { preserveInputs: true });
  syncScopeUI();
  syncHotIpChips();
  renderRules(true);

  $('#alerts-builder-card')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  $('#rule-name')?.focus();
}

function consumeAlertDraft(params) {
  let draft = sharedContext && sharedContext.pendingAlertDraft
    ? { ...sharedContext.pendingAlertDraft }
    : null;
  if (sharedContext && sharedContext.pendingAlertDraft) {
    sharedContext.pendingAlertDraft = null;
  }

  if (!draft && params && (params.get('preset') || params.get('ip') || params.get('user') || params.get('forum'))) {
    draft = {
      preset: params.get('preset') || '',
      ip: params.get('ip') || '',
      user: params.get('user') || '',
      forum: params.get('forum') || '',
      keyword: params.get('keyword') || '',
      scope_kind: params.get('scope_kind') || '',
      scope_key: params.get('scope_key') || '',
      id_type: params.get('id_type') || 'auto',
      name: params.get('name') || ''
    };
  }
  if (!draft) { return; }

  setBuilderOpen(true);
  resetRuleForm();

  const targetPreset = draft.preset
    || (draft.user && !draft.ip ? 'user' : (draft.forum ? 'forum_ip' : 'ip'));
  applyPreset(targetPreset);

  if (draft.scope_kind && SCOPE_META[draft.scope_kind]) {
    $('#rule-scope-kind').value = draft.scope_kind;
  } else if (draft.forum) {
    $('#rule-scope-kind').value = 'forum';
  }
  if (draft.scope_key) {
    $('#rule-scope-key').value = String(draft.scope_key);
  } else if (draft.forum) {
    $('#rule-scope-key').value = String(draft.forum);
  } else if (draft.user && $('#rule-scope-kind')?.value === 'user') {
    $('#rule-scope-key').value = String(draft.user);
  }

  if (draft.ip) {
    $('#rule-ip-filters').value = Array.isArray(draft.ip) ? draft.ip.join(', ') : String(draft.ip);
  }
  if ($('#rule-scope-kind').value === 'user') {
    $('#rule-id-type').value = draft.id_type || 'auto';
  } else if (draft.user) {
    $('#rule-user-filters').value = Array.isArray(draft.user) ? draft.user.join(', ') : String(draft.user);
  }
  if (draft.keyword) {
    $('#rule-keyword-filters').value = Array.isArray(draft.keyword) ? draft.keyword.join(', ') : String(draft.keyword);
  }
  if (draft.name) {
    $('#rule-name').value = String(draft.name);
  }

  syncScopeUI();
  syncHotIpChips();

  delayTimers.add(() => {
    if (!state.active) { return; }
    $('#alerts-builder-card')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    const scopeKind = $('#rule-scope-kind')?.value || 'all';
    if (scopeKind !== 'all' && !($('#rule-scope-key')?.value || '').trim()) {
      $('#rule-scope-key')?.focus();
    } else if (draft.ip) {
      $('#rule-ip-filters')?.focus();
    } else {
      $('#rule-name')?.focus();
    }
  }, 40);

  if (draft.ip) {
    toast(`已预填「${draft.ip}」IP 监控规则，点击「保存规则」即可生效`);
  } else if (draft.user) {
    toast(`已预填「${draft.user}」盯人规则，点击「保存规则」即可生效`);
  }
}

/* ---------------------------------------------------------------- 渲染：状态条、规则、监控源与收件箱 */
function renderStatusBar() {
  const mon = state.monitor || {};
  updateGlobalRadarIndicator({ monitor: mon });
  renderMonitorPill($('#alerts-mon-pill'), !!mon.running, '监控引擎运行中', '监控引擎未启动');

  const enabledRules = state.rules.filter((r) => r.enabled).length;
  const rulesEl = $('#alerts-stat-rules');
  if (rulesEl) { rulesEl.textContent = String(enabledRules); }

  const unreadEl = $('#alerts-stat-unread');
  if (unreadEl) { unreadEl.textContent = String(state.unread); }

  const totalEl = $('#alerts-stat-total');
  if (totalEl) { totalEl.textContent = String(state.total); }
  const backlog = $('#alerts-backlog');
  const queue = [];
  if (mon.pending_alerts) { queue.push(`待分发 ${mon.pending_alerts} 条`); }
  if (mon.pending_emails) { queue.push(`待确认邮件 ${mon.pending_emails} 封`); }
  backlog.textContent = queue.join(' · ');
  backlog.classList.toggle('hidden', !queue.length);

  const inboxBadge = $('#alerts-inbox-badge');
  if (inboxBadge) {
    inboxBadge.textContent = `${state.unread} 未读`;
    inboxBadge.className = state.unread > 0 ? 'badge' : 'badge ghost-badge';
  }

  const emailCfg = (state.notify && state.notify.email) || {};
  const emailChip = $('#alerts-email-chip');
  const emailChipText = $('#alerts-email-chip-text');
  const emailChLabel = $('#rule-ch-email-label');

  if (emailChip && emailChipText) {
    emailChip.classList.remove('is-ready', 'is-warn');
    if (emailCfg.enabled && emailCfg.configured) {
      emailChip.classList.add('is-ready');
      emailChipText.textContent = `邮箱已启用 · ${(emailCfg.to_addrs || []).length || 1} 个收件人`;
    } else if (emailCfg.enabled) {
      emailChip.classList.add('is-warn');
      emailChipText.textContent = '邮箱已勾选 · SMTP 参数待完善';
    } else {
      emailChipText.textContent = '邮箱暂未接入 · 仅站内与预览';
    }
  }
  if (emailChLabel) {
    emailChLabel.textContent = (emailCfg.enabled && emailCfg.configured)
      ? '邮箱提醒（SMTP 已启用，自动发信）'
      : '邮箱提醒（暂未接入，先存邮件预览）';
  }

  updateGlobalAlertsBadge(state.unread);
  renderBrowserNotifyButton();
}

function renderBrowserNotifyButton() {
  const btn = $('#alerts-btn-browser-notify');
  const label = $('#alerts-browser-notify-label');
  if (!btn || !label) { return; }

  if (!isNotificationSupported()) {
    btn.classList.remove('accent');
    btn.setAttribute('aria-pressed', 'false');
    label.textContent = '桌面通知：不支持';
    return;
  }

  const perm = Notification.permission;
  if (perm === 'denied') {
    btn.classList.remove('accent');
    btn.setAttribute('aria-pressed', 'false');
    label.textContent = '桌面通知：已被拒';
    return;
  }

  const active = !!state.browserNotifyEnabled && perm === 'granted';
  btn.classList.toggle('accent', active);
  btn.classList.toggle('ghost', !active);
  btn.setAttribute('aria-pressed', active ? 'true' : 'false');
  label.textContent = active ? '桌面通知：开' : '桌面通知：关';
}

function renderRules(force = false) {
  const list = state.rules || [];
  const countEl = $('#alerts-rules-count');
  if (countEl) { countEl.textContent = String(list.length); }

  const box = $('#alerts-rules-list');
  const empty = $('#alerts-rules-empty');
  if (box) {
    if (empty) { empty.classList.toggle('hidden', list.length > 0); }
    const rulesSnap = JSON.stringify([state.editingRuleId, list]);
    if (force || rulesSnap !== state.snap.rules) {
      state.snap.rules = rulesSnap;
      if (!list.length) {
        box.innerHTML = '';
      } else {
        box.innerHTML = list.map((rule) => {
          const scopeMeta = SCOPE_META[rule.scope_kind] || SCOPE_META.all;
          const scopeText = rule.scope_kind === 'all'
            ? '全部监控源'
            : `${scopeMeta.shortLabel}：${rule.scope_key || '—'}`;
          const tags = [];
          (rule.ip_filters || []).forEach((ip) => {
            tags.push(`<span class="rule-tag tag-ip">IP:${esc(ip)}</span>`);
          });
          (rule.user_filters || []).forEach((u) => {
            tags.push(`<span class="rule-tag tag-user">人:${esc(u)}</span>`);
          });
          (rule.keyword_filters || []).forEach((kw) => {
            tags.push(`<span class="rule-tag tag-kw">词:${esc(kw)}</span>`);
          });
          const evLabels = (rule.target_events || []).map((ev) => EVENT_LABELS[ev] || ev).join(' / ');
          const chLabels = (rule.notify_channels || []).map((ch) => (ch === 'email' ? '邮件' : '站内')).join('+');
          const isEditing = state.editingRuleId === Number(rule.id);

          return `<article class="rule-card${rule.enabled ? '' : ' is-paused'}${isEditing ? ' is-editing' : ''}" data-rule-id="${esc(rule.id)}">` +
            `<div class="rule-card-top">` +
              `<div class="rule-title-wrap">` +
                `<span class="dot ${rule.enabled ? '' : 'paused'}" aria-hidden="true"></span>` +
                `<strong class="rule-name">${esc(rule.name || `规则 #${rule.id}`)}</strong>` +
              `</div>` +
              `<span class="rule-scope-pill scope-${esc(rule.scope_kind || 'all')}">${esc(scopeText)}</span>` +
            `</div>` +
            `<div class="rule-tags-row">` +
              (evLabels ? `<span class="rule-tag tag-ev">${esc(evLabels)}</span>` : '') +
              tags.join('') +
            `</div>` +
            `<div class="rule-meta-row">` +
              `<span>命中 <b>${Number(rule.hit_count) || 0}</b> 次</span>` +
              `<span>${rule.last_hit_at ? `最近 ${esc(ago(rule.last_hit_at))}` : '尚未命中'}</span>` +
              `<span>冷却 ${Number(rule.cooldown_sec) || 0}s</span>` +
              `<span>${esc(chLabels || '站内')}</span>` +
            `</div>` +
            `<div class="rule-actions-row">` +
              `<button class="icon-btn" type="button" data-rule-act="toggle">${rule.enabled ? '暂停' : '启用'}</button>` +
              `<button class="icon-btn" type="button" data-rule-act="edit">编辑</button>` +
              `<button class="icon-btn" type="button" data-rule-act="test">模拟测试</button>` +
              `<button class="icon-btn icon-btn-danger" type="button" data-rule-act="del">删除</button>` +
            `</div>` +
          `</article>`;
        }).join('');
      }
    }
  }

  // 仅在规则 ID 或名称集合变化时重建筛选下拉框，避免轮询关闭打开中的 <select>
  const sel = $('#alerts-filter-rule');
  if (sel) {
    const optSnap = JSON.stringify(list.map((r) => [r.id, r.name || '']));
    if (force || optSnap !== state.snap.filterRuleOpts) {
      state.snap.filterRuleOpts = optSnap;
      const opts = ['<option value="">全部规则</option>'].concat(
        list.map((r) => `<option value="${esc(r.id)}">${esc(r.name || `规则 #${r.id}`)}</option>`)
      );
      sel.innerHTML = opts.join('');
    }
    if (state.filterRuleId && list.some((r) => String(r.id) === String(state.filterRuleId))) {
      if (sel.value !== String(state.filterRuleId)) {
        sel.value = String(state.filterRuleId);
      }
    } else if (state.filterRuleId) {
      state.filterRuleId = '';
      sel.value = '';
    }
  }
}

function renderSources(force = false) {
  const sources = state.sources || [];
  const countEl = $('#alerts-sources-count');
  if (countEl) { countEl.textContent = String(sources.length); }

  const box = $('#alerts-sources-list');
  const empty = $('#alerts-sources-empty');
  if (!box) { return; }

  if (empty) { empty.classList.toggle('hidden', sources.length > 0); }

  const snap = JSON.stringify([state.monitor?.running, sources]);
  if (!force && snap === state.snap.sources) { return; }
  state.snap.sources = snap;

  if (!sources.length) {
    box.innerHTML = '';
    return;
  }

  box.innerHTML = sources.map((src) => {
    const info = formatSourceSummary(src);
    const pollReason = pollUnavailableReason(state.monitor, src);
    const sub = [];
    if (info.kind === 'user') {
      if (info.userIp) { sub.push(`IP属地 ${esc(info.userIp)}`); }
      if (info.meta.posts_hidden && info.meta.replies_hidden) {
        sub.push('发言隐藏 · 仅盯资料/IP');
      }
    }
    if (!src.last_poll) {
      sub.push('等待首次抓取');
    }
    sub.push(...info.statusParts);

    return `<div class="compact-source-row" data-src-id="${esc(src.id)}" data-src-kind="${esc(info.kind)}" data-src-key="${esc(src.key)}">` +
      `<div class="compact-source-main">` +
        `<div class="compact-source-top">` +
          `<span class="source-kind ${info.kind}">${esc(info.kindLabel)}</span>` +
          `<button class="compact-source-title" type="button" title="${esc(info.title)}" data-src-act="open">${esc(info.title)}</button>` +
        `</div>` +
        `<div class="compact-source-sub"><span class="dot ${info.dotClass}"></span><span>${sub.join(' · ')}</span></div>` +
      `</div>` +
      `<div class="compact-source-actions">` +
        `<button class="icon-btn" type="button" data-src-act="poll" title="${esc(pollReason || '立即抓一次')}" aria-disabled="${!!pollReason}">抓</button>` +
        `<button class="icon-btn" type="button" data-src-act="toggle">${src.enabled ? '停' : '开'}</button>` +
      `</div>` +
    `</div>`;
  }).join('');
}

function renderAlerts(force = false) {
  const alerts = state.alerts || [];
  const box = $('#alerts-list');
  const empty = $('#alerts-empty');
  if (!box) { return; }

  if (empty) { empty.classList.toggle('hidden', alerts.length > 0); }
  $('#alerts-filter-count').textContent = `共 ${state.filteredTotal} 条`;
  $('#alerts-more-wrap').classList.toggle('hidden', !state.hasMore);
  $('#alerts-load-more').textContent = state.filteredTotal > alerts.length
    ? `加载更多提醒（已显示 ${alerts.length} / ${state.filteredTotal}）`
    : '加载更多提醒';

  const snap = JSON.stringify(alerts);
  if (!force && snap === state.snap.alerts) { return; }
  state.snap.alerts = snap;

  if (!alerts.length) {
    box.innerHTML = '';
    return;
  }

  box.innerHTML = alerts.map((a) => {
    const unread = !a.read;
    const evLabel = EVENT_LABELS[a.event_kind] || a.event_kind || '动态';
    const reasons = Array.isArray(a.matched_reasons) ? a.matched_reasons : [];
    const delivery = DELIVERY_META[a.delivery_status] || DELIVERY_META.in_app_only;
    const safeUrl = safeHttpUrl(a.url);
    const hasLink = safeUrl !== '#';
    const authorDisplay = a.author || (a.author_id ? `内部数字 ID ${a.author_id}` : '');
    const authorQuery = a.author_id ? String(a.author_id) : (a.author || '');
    const authorType = a.author_id ? 'uid' : 'username';

    return `<article class="alert-card${unread ? ' is-unread' : ''}" data-alert-id="${esc(a.id)}">` +
      `<div class="alert-card-top">` +
        `<div class="alert-badges">` +
          (unread ? '<span class="alert-unread-dot" aria-label="未读"></span>' : '') +
          `<span class="alert-ev-tag ev-${esc(a.event_kind || 'post')}">${esc(evLabel)}</span>` +
          reasons.map((r) => `<span class="reason-chip">${esc(r)}</span>`).join('') +
        `</div>` +
        `<span class="alert-time" title="${esc(fmtTs(a.created_at))}">${esc(ago(a.created_at) || fmtTs(a.created_at) || '刚刚')}</span>` +
      `</div>` +

      `<div class="alert-title-line">` +
        (a.forum ? `<span class="badge ghost-badge">${esc(a.forum)}吧</span>` : '') +
        (a.floor ? `<span class="floor-no">#${esc(a.floor)}</span>` : '') +
        `<h3 class="alert-title">${esc(a.title || '新发帖动态提醒')}</h3>` +
      `</div>` +

      (a.summary ? `<p class="alert-summary">${esc(a.summary)}</p>` : '') +

      `<div class="alert-meta-strip">` +
        (authorDisplay
          ? `<button class="alert-author-btn" type="button" data-alert-profile="${esc(authorQuery)}" data-alert-ptype="${esc(authorType)}" title="点击前往用户档案页查档">${SVG_USER}<span>${esc(authorDisplay)}</span></button>`
          : '') +
        (a.ip_address ? `<span class="alert-ip-badge">${SVG_PIN}<span>IP属地 ${esc(a.ip_address)}</span></span>` : '') +
        (a.rule_name ? `<span class="meta-chip">规则 <b>${esc(a.rule_name)}</b></span>` : '') +
        `<span class="delivery-pill ${delivery.tone}" title="${esc(a.delivery_note || delivery.label)}">${esc(delivery.label)}</span>` +
      `</div>` +

      `<div class="alert-actions-row">` +
        (hasLink
          ? `<a class="btn ghost small" href="${esc(safeUrl)}" target="_blank" rel="noreferrer">${SVG_EXT}<span>原帖</span></a>`
          : '') +
        `<button class="btn ghost small" type="button" data-alert-act="email">${SVG_MAIL}<span>邮件预览</span></button>` +
        `<button class="btn ghost small" type="button" data-alert-act="toggle-read">${unread ? '标为已读' : '标为未读'}</button>` +
        `<button class="btn ghost small alert-del-btn" type="button" data-alert-act="del">删除</button>` +
      `</div>` +
    `</article>`;
  }).join('');
}

/* ---------------------------------------------------------------- 桌面通知独立轮询 */
function canNotify() {
  return state.browserNotifyEnabled && isNotificationSupported() && Notification.permission === 'granted';
}

function syncBrowserNotifications(enabled) {
  if (typeof enabled === 'boolean' && enabled !== state.browserNotifyEnabled) {
    state.browserNotifyEnabled = enabled;
    writeLocalBrowserPref(enabled);
  }
  renderBrowserNotifyButton();
  if (!canNotify()) {
    clearTimeout(state.notificationTimer);
    state.notificationTimer = null;
    abortController(state.notificationAbort);
    state.notificationAbort = null;
    state.maxSeenAlertId = null;
  } else if (!state.notificationTimer && !state.notificationAbort) {
    pollNotifications();
  }
}

function showNotification(latest, count) {
  const title = count > 1 ? `[贴吧监控] ${count} 条新提醒` : `[贴吧监控] ${latest.rule_name || '新动态提醒'}`;
  const body = [
    count > 1 ? `最新命中 · ${latest.rule_name || '新动态'}` : (latest.matched_reasons || []).join(' · '),
    latest.author ? `发帖人：${latest.author}${latest.ip_address ? `（${latest.ip_address}）` : ''}` : '',
    latest.title || latest.summary || ''
  ].filter(Boolean).join('\n');
  const notification = new Notification(title, {
    body: body.slice(0, 180),
    tag: `tieba-alert-${latest.id}`
  });
  notification.addEventListener('click', () => {
    window.focus();
    navigate('alerts');
    notification.close();
  });
}

async function pollNotifications() {
  state.notificationTimer = null;
  if (!canNotify() || state.notificationAbort) { return; }
  const ctrl = makeAbortController();
  state.notificationAbort = ctrl;
  const previous = state.maxSeenAlertId;
  try {
    // 首次建立起点，后续每轮只取一次未读汇总，不受收件箱筛选和页数影响。
    const suffix = previous === null ? '' : `?after_id=${previous}`;
    const data = await api('/api/alerts/summary' + suffix, { silent401: true, signal: ctrl?.signal });
    if (state.notificationAbort !== ctrl || !canNotify()) { return; }
    if (data.browser_notify === false) {
      syncBrowserNotifications(false);
      return;
    }
    updateGlobalAlertsBadge(data.unread);
    updateGlobalRadarIndicator({ monitor: { running: data.monitor_running } });
    if (data.latest && data.new_unread) { showNotification(data.latest, data.new_unread); }
    state.maxSeenAlertId = data.cursor;
  } catch {
    // 读取摘要或通知创建失败时保留上一次成功的位置。
  } finally {
    if (state.notificationAbort === ctrl) {
      state.notificationAbort = null;
      if (canNotify()) { state.notificationTimer = setTimeout(pollNotifications, POLL_INTERVAL_MS); }
    }
  }
}

async function toggleBrowserNotify(btn) {
  if (!isNotificationSupported()) {
    toast('当前浏览器不支持桌面通知，可继续使用站内提醒与邮件预览', true);
    return;
  }

  await withBusy(btn, async () => {
    const enabled = !canNotify();
    try {
      if (enabled && Notification.permission === 'default') {
        await Notification.requestPermission();
      }
      if (enabled && Notification.permission !== 'granted') {
        toast('浏览器未授予通知权限，可在地址栏权限设置中开启', true);
        return;
      }
      const res = await saveBrowserNotify(enabled);
      state.notify = res.config?.notify || { ...state.notify, browser_notify: enabled };
      syncBrowserNotifications(state.notify.browser_notify);
      toast(enabled ? '已开启桌面通知，请保持工具箱页面打开。浏览器休眠时提醒可能延迟' : '已关闭浏览器桌面通知');
    } catch (err) {
      toast(`更新桌面通知失败：${err.message}`, true);
    }
  });
}

/* ---------------------------------------------------------------- 邮件预览弹窗 */
function openEmailPreview(alert) {
  if (!alert) { return; }
  state.previewAlert = alert;

  const modal = $('#modal-alert-email');
  if (!modal) { return; }

  const delivery = DELIVERY_META[alert.delivery_status] || DELIVERY_META.in_app_only;
  const emailCfg = (state.notify && state.notify.email) || {};

  if ($('#alert-email-title')) { $('#alert-email-title').textContent = '提醒邮件预览'; }
  if ($('#alert-email-sub')) {
    $('#alert-email-sub').textContent = alert.rule_name
      ? `规则：${alert.rule_name} · ${delivery.label}`
      : delivery.label;
  }

  const banner = $('#alert-email-banner');
  if (banner) {
    banner.className = `email-status-banner ${delivery.tone}`;
    banner.textContent = alert.delivery_note
      ? `${delivery.banner}（备注：${alert.delivery_note}）`
      : delivery.banner;
  }

  const target = alert.payload?.email_target;
  const toText = target
    ? target.to_addrs?.join(', ') || '当时未配置收件邮箱'
    : '当前配置（历史记录未保存收件人） · ' + (emailCfg.to_addrs?.join(', ') || '未设置');
  const fromText = target
    ? target.from_addr || '当时未配置发件邮箱'
    : '当前配置（历史记录未保存发件人） · ' + (emailCfg.from_addr || emailCfg.username || '未设置');

  if ($('#alert-email-subject')) {
    $('#alert-email-subject').textContent = alert.email_subject || `[贴吧监控] ${alert.title || '新动态提醒'}`;
  }
  if ($('#alert-email-to')) { $('#alert-email-to').textContent = toText; }
  if ($('#alert-email-from')) { $('#alert-email-from').textContent = fromText; }
  if ($('#alert-email-time')) {
    $('#alert-email-time').textContent = fmtTs(alert.created_at) || '刚刚';
  }
  if ($('#alert-email-body')) {
    $('#alert-email-body').textContent = alert.email_body || '（暂无邮件正文内容）';
  }

  openModal('modal-alert-email', { focusEl: $('#alert-email-close') });
}

/* ---------------------------------------------------------------- 数据拉取与链式轮询 */
async function loadAlertsData({ silent = false, manual = false, append = false, poll = false } = {}) {
  const filters = new URLSearchParams({ compact: '1' });
  if (state.filterUnread) { filters.set('unread', '1'); }
  if (state.filterRuleId) { filters.set('rule_id', state.filterRuleId); }
  if (state.filterKind) { filters.set('kind', state.filterKind); }
  if (state.search) { filters.set('q', state.search); }
  const filter = filters.toString();
  if (filter !== state.loadedFilter) {
    state.alerts = [];
    state.hasMore = false;
    state.filteredTotal = 0;
    state.loadedFilter = filter;
    state.inboxRevision = null;
    state.snapshot = '';
    renderAlerts();
  }
  if (append && !state.hasMore) { return null; }
  abortFetch();
  const ctrl = makeAbortController();
  state.fetchAbort = ctrl;
  const seq = ++state.fetchSeq;
  const pages = Math.max(1, Math.ceil(state.alerts.length / PAGE_SIZE));
  const target = append ? state.alerts.length + PAGE_SIZE : pages * PAGE_SIZE;
  const rows = new Map();
  if (append) {
    state.alerts.forEach((alert) => rows.set(alert.id, alert));
  }

  try {
    let data, more;
    let offset = rows.size;
    let revision = append ? state.inboxRevision : null;
    let restarts = 0;
    if (poll && state.snapshot) { filters.set('if_snapshot', state.snapshot); }
    do {
      const limit = Math.min(200, target - rows.size);
      filters.set('limit', String(limit));
      filters.set('offset', String(offset));
      data = await api(`/api/alerts?${filters}`, { silent401: silent, signal: ctrl?.signal });
      if (seq !== state.fetchSeq || !state.active) { return null; }
      if (data.unchanged) {
        state.monitor = data.monitor;
        renderStatusBar();
        return data;
      }
      filters.delete('if_snapshot');
      const page = data.alerts || [];
      // 翻页期间若有插入、删除或已读变化，重新读取当前展示范围，避免偏移引起重漏。
      const changed = revision != null && revision !== data.inbox_revision;
      if (offset && (changed || (append && data.filtered_total != null && data.filtered_total !== state.filteredTotal)
        || page.some((alert) => rows.has(alert.id)))) {
        if (++restarts > 2) { throw new Error('提醒列表正在更新，请稍后刷新'); }
        append = false;
        rows.clear();
        offset = 0;
        revision = null;
        continue;
      }
      revision = data.inbox_revision;
      page.forEach((alert) => rows.set(alert.id, alert));
      offset += page.length;
      more = page.length > 0 && (data.has_more ?? page.length === limit);
      if (!more) { break; }
    } while (rows.size < target);

    state.alerts = [...rows.values()];
    state.snapshot = data.snapshot || '';
    state.inboxRevision = revision;
    state.hasMore = more;
    state.filteredTotal = data.filtered_total ?? state.alerts.length;
    state.rules = data.rules || [];
    state.sources = data.sources || [];
    state.notify = data.notify || { browser_notify: false, email: {} };
    state.monitor = data.monitor || null;
    state.unread = Number(data.unread) || 0;
    state.total = data.total ?? state.alerts.length;

    syncBrowserNotifications(state.notify.browser_notify);
    renderStatusBar();
    renderRules();
    if (filters.has('rule_id') && !state.filterRuleId) {
      return loadAlertsData({ silent });
    }
    renderSources();
    renderAlerts();

    if (manual) { toast('已刷新监控与提醒'); }
    return data;
  } catch (err) {
    if (isAbortError(err) || seq !== state.fetchSeq || !state.active) { return null; }
    if (!silent) { toast(err.message || '加载提醒失败', true); }
    return null;
  } finally {
    if (seq === state.fetchSeq) { state.fetchAbort = null; }
  }
}

function schedulePoll() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
  if (!state.active || document.hidden) { return; }
  state.pollTimer = setTimeout(async () => {
    if (!state.active || document.hidden) { return; }
    if (!state.fetchAbort) { await loadAlertsData({ silent: true, poll: true }); }
    schedulePoll();
  }, POLL_INTERVAL_MS);
}

function stopPoll() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
}

export async function refreshAlertsSummary(opts = {}) {
  try {
    const data = await api('/api/alerts/summary', { silent401: !!opts.silent401 });
    updateGlobalRadarIndicator({ monitor: { running: data.monitor_running } });
    syncBrowserNotifications(data.browser_notify);
    state.unread = Number(data.unread) || 0;
    updateGlobalAlertsBadge(state.unread);
    if (state.active) {
      loadAlertsData({ silent: true });
    }
    return data;
  } catch {
    return null;
  }
}

/* ---------------------------------------------------------------- 交互处理 */
async function ruleRequestId(payload) {
  const body = JSON.stringify(payload);
  if (state.pendingRule?.body === body) { return state.pendingRule; }
  const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  let key = '';
  let id = '';
  if (crypto.subtle) {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(body));
    key = 'rule:pending:' + hex(new Uint8Array(digest));
    try { id = sessionStorage.getItem(key); } catch { /* 仅在本页重试 */ }
  }
  if (!id) { id = hex(crypto.getRandomValues(new Uint8Array(16))); }
  if (key) {
    try { sessionStorage.setItem(key, id); } catch { /* 仅在本页重试 */ }
  }
  state.pendingRule = { body, id, key };
  return state.pendingRule;
}

async function handleRuleSubmit(event) {
  event.preventDefault();

  const scopeKind = $('#rule-scope-kind')?.value || 'all';
  const scopeKey = ($('#rule-scope-key')?.value || '').trim();
  const ipFilters = parseFilterTokens($('#rule-ip-filters')?.value || '');
  const userFilters = parseFilterTokens($('#rule-user-filters')?.value || '');
  const keywordFilters = parseFilterTokens($('#rule-keyword-filters')?.value || '');

  const targetEvents = [];
  if ($('#rule-ev-post')?.checked) { targetEvents.push('post'); }
  if ($('#rule-ev-reply')?.checked) { targetEvents.push('reply'); }
  if ($('#rule-ev-ip')?.checked) { targetEvents.push('ip_change'); }

  if (scopeKind !== 'all' && !scopeKey) {
    toast(`请填写${(SCOPE_META[scopeKind] || {}).keyLabel || '范围目标'}`, true);
    $('#rule-scope-key')?.focus();
    return;
  }
  if (!targetEvents.length) {
    toast('请至少勾选一种监听动态（新主题帖 / 回帖 / IP 属地变更）', true);
    return;
  }
  const onlyIpChange = targetEvents.length === 1 && targetEvents[0] === 'ip_change';
  if (scopeKind !== 'user' && !onlyIpChange && !ipFilters.length && !userFilters.length && !keywordFilters.length) {
    toast('请至少填写一项 IP 属地、发帖人或关键词筛选条件，避免无条件刷屏', true);
    $('#rule-ip-filters')?.focus();
    return;
  }

  const notifyChannels = ['in_app'];
  if ($('#rule-ch-email')?.checked) { notifyChannels.push('email'); }

  const rawCooldown = parseInt($('#rule-cooldown')?.value || '60', 10);
  const cooldownSec = Number.isFinite(rawCooldown)
    ? Math.max(0, Math.min(86400, rawCooldown))
    : 60;

  // 规则名留空时交由后端自动生成（可自动解析盯人目标的真实昵称）
  const name = ($('#rule-name')?.value || '').trim();

  const payload = {
    name,
    scope_kind: scopeKind,
    scope_key: scopeKind === 'all' ? '' : scopeKey,
    target_events: targetEvents,
    ip_filters: ipFilters,
    user_filters: userFilters,
    keyword_filters: keywordFilters,
    notify_channels: notifyChannels,
    cooldown_sec: cooldownSec
  };
  if (scopeKind === 'user') { payload.id_type = $('#rule-id-type').value || 'auto'; }

  await withBusy($('#rule-submit-btn'), async () => {
    try {
      if (state.editingRuleId !== null) {
        const updated = await api(`/api/rules/${encodeURIComponent(String(state.editingRuleId))}`, {
          method: 'POST',
          body: payload
        });
        toast(updated.schedule_warning || '监控规则已更新', !!updated.schedule_warning);
        resetRuleForm({ keepPreset: true });
      } else {
        payload.auto_add_source = !!$('#rule-auto-source')?.checked;
        const request = await ruleRequestId(payload);
        payload.request_id = request.id;
        const res = await api('/api/rules', { method: 'POST', body: payload });
        state.pendingRule = null;
        if (request.key) {
          try { sessionStorage.removeItem(request.key); } catch { /* 当前页已完成 */ }
        }
        if (res.schedule_warning) {
          toast(res.schedule_warning, true);
        } else if (res.source) {
          toast('规则已保存，并已自动加入后台监控源');
        } else {
          toast('监控规则已保存');
        }
        resetRuleForm({ keepPreset: true });
      }
      setBuilderOpen(false);
      showPane($('#alerts-panes'), 'rules');
      await loadAlertsData({ silent: true });
    } catch (err) {
      toast(err.message || '保存规则失败', true);
    }
  });
}

async function triggerTestAlert(ruleId = null, triggerBtn = null) {
  const payload = {};
  const explicitRule = ruleId !== null && ruleId !== undefined && String(ruleId) !== '';
  if (explicitRule) {
    payload.rule_id = Number(ruleId);
  } else if (state.filterRuleId) {
    payload.rule_id = Number(state.filterRuleId);
  }

  await withBusy(triggerBtn || $('#alerts-btn-test'), async () => {
    try {
      const res = await api('/api/alerts/test', { method: 'POST', body: payload });
      const createdId = res && res.alert ? Number(res.alert.id) : 0;
      showPane($('#alerts-panes'), 'inbox');

      // 卡片触发特定规则测试时，若当前筛选为其他规则则自动切换至目标规则
      if (explicitRule && state.filterRuleId && String(state.filterRuleId) !== String(ruleId)) {
        state.filterRuleId = String(ruleId);
        const sel = $('#alerts-filter-rule');
        if (sel) { sel.value = state.filterRuleId; }
      }

      await loadAlertsData({ silent: true });

      if (createdId && !state.alerts.some((a) => Number(a.id) === createdId)) {
        state.filterUnread = false;
        state.filterRuleId = '';
        state.filterKind = '';
        state.search = '';
        $('#alerts-filter-kind').value = '';
        $('#alerts-search').value = '';
        $('#alerts-clear-search').classList.add('hidden');
        syncReadFilterSeg();
        const sel = $('#alerts-filter-rule');
        if (sel) { sel.value = ''; }
        await loadAlertsData({ silent: true });
      }
      toast('已生成模拟提醒，点击提醒卡上的「邮件预览」可查看完整邮件模板');
    } catch (err) {
      toast(err.message || '模拟触发失败', true);
    }
  });
}

function syncReadFilterSeg() {
  syncSegmented('#alerts-read-seg', '.seg-mini-btn', state.filterUnread ? '1' : 'all', 'unread', 'aria-pressed');
}

async function handleQuickAddSource(event) {
  event.preventDefault();
  const kind = $('#alerts-qsrc-kind')?.value || 'user';
  const keyInput = $('#alerts-qsrc-key');
  const key = (keyInput?.value || '').trim();
  if (!key) {
    toast(`请输入${QUICK_SOURCE_PLACEHOLDERS[kind] || '监控目标'}`, true);
    keyInput?.focus();
    return;
  }

  await withBusy($('#alerts-qsrc-btn'), async () => {
    try {
      const body = { kind, key, interval: 120 };
      if (kind === 'user') { body.id_type = $('#alerts-qsrc-id-type').value || 'auto'; }
      await api('/api/sources', { method: 'POST', body });
      if (keyInput) { keyInput.value = ''; }
      toast('已添加监控对象');
      await loadAlertsData({ silent: true });
    } catch (err) {
      toast(err.message || '添加监控对象失败', true);
    }
  });
}

/* ---------------------------------------------------------------- 生命周期 */
export function initAlerts() {
  if (state.initialized) { return; }
  state.initialized = true;
  syncBrowserNotifications(readLocalBrowserPref());

  registerModalCloseHook('modal-alert-email', () => {
    state.previewAlert = null;
  });

  // 顶部快捷操作
  $('#alerts-toggle-builder').addEventListener('click', (event) => {
    const open = event.currentTarget.getAttribute('aria-expanded') !== 'true';
    setBuilderOpen(open);
    if (open) { $('#rule-scope-kind').focus(); }
  });
  $('#alerts-btn-test')?.addEventListener('click', (event) => triggerTestAlert(null, event.currentTarget));
  $('#alerts-empty-test')?.addEventListener('click', (event) => triggerTestAlert(null, event.currentTarget));
  $('#alerts-btn-config')?.addEventListener('click', () => openSettings('notify'));
  $('#alerts-email-chip')?.addEventListener('click', () => openSettings('notify'));
  $('#alerts-btn-refresh')?.addEventListener('click', (event) => {
    withBusy(event.currentTarget, () => loadAlertsData({ manual: true }));
  });

  // 快捷预设切换
  $('#alerts-presets')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-preset]');
    if (!btn) { return; }
    applyPreset(btn.dataset.preset, { focus: true });
  });

  // 范围类型切换
  $('#rule-scope-kind')?.addEventListener('change', () => {
    syncScopeUI();
    const kind = $('#rule-scope-kind')?.value || 'all';
    if (kind !== 'all') {
      $('#rule-scope-key')?.focus();
    }
  });
  $('#rule-id-type').addEventListener('change', syncScopeUI);

  // 热门 IP 快选芯片
  $('#rule-hot-ips')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-ip]');
    if (!btn) { return; }
    const ip = (btn.dataset.ip || '').trim();
    if (!ip) { return; }
    const input = $('#rule-ip-filters');
    if (!input) { return; }
    const list = parseFilterTokens(input.value);
    const idx = list.findIndex((item) => item.toLowerCase() === ip.toLowerCase());
    if (idx >= 0) {
      list.splice(idx, 1);
    } else {
      list.push(ip);
    }
    input.value = list.join(', ');
    syncHotIpChips();
  });

  $('#rule-ip-filters')?.addEventListener('input', syncHotIpChips);

  // 规则表单提交 / 取消编辑 / 重置
  $('#alerts-rule-form')?.addEventListener('submit', handleRuleSubmit);
  $('#rule-cancel-edit')?.addEventListener('click', () => {
    resetRuleForm({ keepPreset: true });
    setBuilderOpen(false);
    $('#alerts-toggle-builder').focus();
    toast('已取消编辑');
  });
  $('#rule-reset-btn')?.addEventListener('click', () => {
    resetRuleForm({ keepPreset: false });
  });

  // 规则列表操作
  $('#alerts-rules-list')?.addEventListener('click', async (event) => {
    const btn = event.target.closest('[data-rule-act]');
    if (!btn) { return; }
    const card = btn.closest('[data-rule-id]');
    if (!card) { return; }
    const ruleId = Number(card.dataset.ruleId);
    const rule = state.rules.find((r) => Number(r.id) === ruleId);
    const act = btn.dataset.ruleAct;

    if (act === 'toggle') {
      await withBusy(btn, async () => {
        try {
          const res = await api(`/api/rules/${encodeURIComponent(String(ruleId))}/toggle`, {
            method: 'POST',
            body: {}
          });
          toast(res.enabled ? '规则已启用' : '规则已暂停');
          await loadAlertsData({ silent: true });
        } catch (err) {
          toast(err.message || '切换失败', true);
        }
      });
    } else if (act === 'edit') {
      if (rule) { populateRuleFormForEdit(rule); }
    } else if (act === 'test') {
      await triggerTestAlert(ruleId, btn);
    } else if (act === 'del') {
      const ok = await confirmDialog({
        title: '删除监控规则',
        message: `确认删除规则「${(rule && rule.name) || `#${ruleId}`}」？已生成的历史提醒记录不会被删除。`,
        confirmText: '确认删除',
        danger: true
      });
      if (!ok) { return; }
      await withBusy(btn, async () => {
        try {
          await api(`/api/rules/${encodeURIComponent(String(ruleId))}`, { method: 'DELETE' });
          if (state.editingRuleId === ruleId) {
            resetRuleForm({ keepPreset: true });
          }
          toast('已删除监控规则');
          await loadAlertsData({ silent: true });
        } catch (err) {
          toast(err.message || '删除规则失败', true);
        }
      });
    }
  });

  // 快捷添加监控对象
  function syncQuickSource() {
    const inp = $('#alerts-qsrc-key');
    const kind = $('#alerts-qsrc-kind').value;
    inp.placeholder = QUICK_SOURCE_PLACEHOLDERS[kind] || '输入监控目标';
    syncWatchIdType($('#alerts-qsrc-id-type'), inp, kind === 'user');
  }
  $('#alerts-qsrc-kind').addEventListener('change', syncQuickSource);
  $('#alerts-qsrc-id-type').addEventListener('change', syncQuickSource);
  syncQuickSource();
  $('#alerts-quick-source-form')?.addEventListener('submit', handleQuickAddSource);

  // 当前监控对象操作
  $('#alerts-sources-list')?.addEventListener('click', async (event) => {
    const btn = event.target.closest('[data-src-act]');
    if (!btn) { return; }
    const row = btn.closest('[data-src-id]');
    if (!row) { return; }
    const srcId = row.dataset.srcId;
    const kind = row.dataset.srcKind;
    const key = row.dataset.srcKey;
    const act = btn.dataset.srcAct;

    if (act === 'open') {
      if (kind === 'user' && key) {
        navigate('profile', { q: key, type: 'uid' });
      } else if (kind === 'thread' && key) {
        navigate('radar', { tid: key });
      } else if (kind === 'hot') {
        navigate('radar', { hot: '1' });
      } else {
        navigate('radar');
      }
    } else if (act === 'poll') {
      const source = state.sources.find((src) => String(src.id) === srcId);
      const reason = pollUnavailableReason(state.monitor, source);
      if (reason) { toast(reason, true); return; }
      await withBusy(btn, async () => {
        try {
          await api(`/api/sources/${encodeURIComponent(srcId)}/poll`, { method: 'POST', body: {} });
          toast('已加入抓取队列');
          delayTimers.add(() => { if (state.active) { loadAlertsData({ silent: true }); } }, 1200);
        } catch (err) {
          toast(err.message || '触发抓取失败', true);
          if (err.status === 409) { loadAlertsData({ silent: true }); }
        }
      });
    } else if (act === 'toggle') {
      await withBusy(btn, async () => {
        try {
          await api(`/api/sources/${encodeURIComponent(srcId)}/toggle`, { method: 'POST', body: {} });
          await loadAlertsData({ silent: true });
        } catch (err) {
          toast(err.message || '切换监控源失败', true);
        }
      });
    }
  });

  // 收件箱筛选与批量操作
  $('#alerts-load-more').addEventListener('click', (event) => {
    withBusy(event.currentTarget, () => loadAlertsData({ append: true }));
  });

  $('#alerts-read-seg')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-unread]');
    if (!btn) { return; }
    const wantUnread = btn.dataset.unread === '1';
    if (wantUnread === state.filterUnread) { return; }
    state.filterUnread = wantUnread;
    syncReadFilterSeg();
    loadAlertsData();
  });

  $('#alerts-filter-rule')?.addEventListener('change', function onRuleFilter() {
    state.filterRuleId = this.value || '';
    loadAlertsData();
  });

  $('#alerts-filter-kind').addEventListener('change', (event) => {
    state.filterKind = event.currentTarget.value;
    loadAlertsData();
  });
  const search = $('#alerts-search');
  const applySearch = () => {
    state.search = search.value.trim();
    $('#alerts-clear-search').classList.toggle('hidden', !state.search);
    loadAlertsData();
  };
  $('#alerts-search-form').addEventListener('submit', (event) => {
    event.preventDefault();
    applySearch();
  });
  search.addEventListener('input', () => {
    if (!search.value && state.search) { applySearch(); }
  });
  $('#alerts-clear-search').addEventListener('click', () => {
    search.value = '';
    applySearch();
    search.focus();
  });

  $('#alerts-btn-browser-notify')?.addEventListener('click', (event) => {
    toggleBrowserNotify(event.currentTarget);
  });

  $('#alerts-btn-read-all')?.addEventListener('click', (event) => {
    withBusy(event.currentTarget, async () => {
      try {
        const res = await api('/api/alerts/read-all', { method: 'POST', body: {} });
        toast(res.updated ? `已将 ${res.updated} 条提醒标为已读` : '当前没有未读提醒');
        await loadAlertsData({ silent: true });
      } catch (err) {
        toast(err.message || '操作失败', true);
      }
    });
  });

  $('#alerts-btn-clear-read')?.addEventListener('click', async (event) => {
    const ok = await confirmDialog({
      title: '清空已读提醒',
      message: '确认清空所有已读提醒记录？未读提醒和监控规则将会保留。',
      confirmText: '清空已读',
      danger: true
    });
    if (!ok) { return; }
    await withBusy(event.currentTarget, async () => {
      try {
        const res = await api('/api/alerts/clear', { method: 'POST', body: { read_only: true } });
        toast(`已清空 ${res.deleted || 0} 条已读提醒`);
        await loadAlertsData({ silent: true });
      } catch (err) {
        toast(err.message || '清空失败', true);
      }
    });
  });

  // 提醒卡片内操作
  $('#alerts-list')?.addEventListener('click', async (event) => {
    const profBtn = event.target.closest('[data-alert-profile]');
    if (profBtn) {
      const q = profBtn.dataset.alertProfile || '';
      const type = profBtn.dataset.alertPtype || 'username';
      if (q) { navigate('profile', { q, type }); }
      return;
    }

    const actBtn = event.target.closest('[data-alert-act]');
    if (!actBtn) { return; }
    const card = actBtn.closest('[data-alert-id]');
    if (!card) { return; }
    const alertId = Number(card.dataset.alertId);
    const alert = state.alerts.find((item) => Number(item.id) === alertId);
    const act = actBtn.dataset.alertAct;

    if (act === 'email') {
      if (alert) { openEmailPreview(alert); }
    } else if (act === 'toggle-read') {
      if (!alert) { return; }
      const nextRead = !alert.read;
      await withBusy(actBtn, async () => {
        try {
          const res = await api(`/api/alerts/${encodeURIComponent(String(alertId))}/read`, {
            method: 'POST',
            body: { read: nextRead }
          });
          alert.read = nextRead;
          if (typeof res.unread === 'number') {
            state.unread = res.unread;
          }
          if (state.filterUnread && nextRead) {
            state.alerts = state.alerts.filter((item) => Number(item.id) !== alertId);
            state.filteredTotal = Math.max(0, state.filteredTotal - 1);
          }
          renderStatusBar();
          renderAlerts(true);
        } catch (err) {
          toast(err.message || '更新状态失败', true);
        }
      });
    } else if (act === 'del') {
      const ok = await confirmDialog({
        title: '删除提醒记录',
        message: '确定删除该条提醒记录？此操作不可撤销。',
        confirmText: '确认删除',
        danger: true
      });
      if (!ok) { return; }
      await withBusy(actBtn, async () => {
        try {
          const res = await api(`/api/alerts/${encodeURIComponent(String(alertId))}`, {
            method: 'DELETE'
          });
          state.alerts = state.alerts.filter((item) => Number(item.id) !== alertId);
          if (typeof res.unread === 'number') {
            state.unread = res.unread;
          }
          state.total = Math.max(0, state.total - 1);
          state.filteredTotal = Math.max(0, state.filteredTotal - 1);
          renderStatusBar();
          renderAlerts(true);
          toast('已删除该条提醒');
        } catch (err) {
          toast(err.message || '删除失败', true);
        }
      });
    }
  });

  // 邮件预览弹窗按钮
  $('#alert-email-close')?.addEventListener('click', () => closeModal('modal-alert-email'));
  $('#alert-email-config')?.addEventListener('click', () => {
    closeModal('modal-alert-email');
    openSettings('notify');
  });
  $('#alert-email-copy')?.addEventListener('click', () => {
    const alert = state.previewAlert;
    const subject = $('#alert-email-subject')?.textContent || (alert && alert.email_subject) || '';
    const body = $('#alert-email-body')?.textContent || (alert && alert.email_body) || '';
    const fullText = `主题：${subject}\n\n${body}`;
    copyText(fullText)
      .then(() => toast('邮件内容已复制到剪贴板'))
      .catch(() => toast('复制失败，请手动选中复制', true));
  });

  // 可见性只控制收件箱渲染，桌面通知在浏览器唤醒时立即补查。
  document.addEventListener('visibilitychange', async () => {
    if (!document.hidden) {
      clearTimeout(state.notificationTimer);
      state.notificationTimer = null;
      syncBrowserNotifications();
    }
    if (!state.active) { return; }
    if (document.hidden) {
      stopPoll();
    } else {
      await loadAlertsData({ silent: true });
      schedulePoll();
    }
  });

  applyPreset('ip');
  syncHotIpChips();
  syncReadFilterSeg();
  renderBrowserNotifyButton();
}

export async function activateAlerts(params) {
  state.active = true;
  document.title = '监控提醒中心 · 贴吧工具箱';
  showPane($('#alerts-panes'), 'inbox');
  consumeAlertDraft(params);
  await loadAlertsData();
  if (state.active) {
    schedulePoll();
  }
}

export function deactivateAlerts() {
  state.active = false;
  closeModal('modal-alert-email');
  stopPoll();
  delayTimers.clear();
  abortFetch();
  state.fetchSeq += 1;
}
