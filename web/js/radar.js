/* 贴吧工具箱 · 瓜田雷达 */
import {
  $, api, esc, safeHttpUrl, safeMediaSrc, fmtTs, ago, spanText, parseTid,
  makeAbortController, abortController, isAbortError, createTimerBag,
  toast, confirmDialog, openReportModal,
  trackJob, hasRunningJob, bindActivate, bindKeyboardActivate, sharedContext,
  updateGlobalRadarIndicator, updateGlobalAlertsBadge, navigate, parseHash, replaceRoute, withBusy,
  openModal, closeModal, registerModalCloseHook, syncSegmented,
  renderMonitorPill, formatSourceSummary, pollUnavailableReason, syncWatchIdType, showPane
} from './core.js';

const RIGHT_PANELS = ['workshop', 'stories', 'events'];
const KIND_PLACEHOLDERS = {
  thread: '贴吧链接 / tid',
  forum: '吧名，比如 nba',
  user: '用户名 / 内部数字 ID / 贴吧号',
  hot: '点击添加即可'
};

const MODE_ICON_PATHS = {
  daily: '<path d="M4 6a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6z"></path><path d="M18 8h1a2 2 0 0 1 2 2v7a3 3 0 0 1-3 3"></path><path d="M8 9h6M8 13h6M8 17h4"></path>',
  structured: '<path d="M12 3l9 4.5-9 4.5-9-4.5L12 3z"></path><path d="M3 12l9 4.5 9-4.5"></path><path d="M3 16.5L12 21l9-4.5"></path>',
  review: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"></path><path d="M3 3v5h5"></path><path d="M12 7v5l3 2"></path>',
  quick: '<path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"></path>'
};

const EVENT_META = {
  new_floors: {
    label: '新楼层',
    tone: 'ev-mint',
    svg: '<path d="M12 19V5"></path><path d="M6 11l6-6 6 6"></path>'
  },
  keyword: {
    label: '关键词命中',
    tone: 'ev-rose',
    svg: '<path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"></path>'
  },
  op: {
    label: '楼主动态',
    tone: 'ev-rose',
    svg: '<path d="M21 15a2 2 0 0 1-2 2H8l-5 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path><path d="M9 9h6M9 13h4"></path>'
  },
  error: {
    label: '监控异常',
    tone: 'ev-err',
    svg: '<path d="M10.3 3.8L1.8 18.5A2 2 0 0 0 3.5 21.5h17a2 2 0 0 0 1.7-3L13.7 3.8a2 2 0 0 0-3.4 0z"></path><path d="M12 9v4.5"></path><path d="M12 17.5h.01"></path>'
  },
  import: {
    label: '导入记录',
    tone: 'ev-mint',
    svg: '<path d="M12 3v12"></path><path d="M7 10l5 5 5-5"></path><path d="M4 19h16"></path>'
  },
  watch: {
    label: '新增监控',
    tone: 'ev-neutral',
    svg: '<path d="M2 12s3.8-6.5 10-6.5S22 12 22 12s-3.8 6.5-10 6.5S2 12 2 12z"></path><circle cx="12" cy="12" r="2.8"></circle>'
  },
  hot: {
    label: '热榜变化',
    tone: 'ev-amber',
    svg: '<path d="M12 2.5c2.2 3 5.5 5.4 5.5 10a5.5 5.5 0 1 1-11 0c0-2.1.8-4 2.1-5.5.2 1.8 1.2 3 2.4 3.4-.3-2.5.1-5.2 1-7.9z"></path>'
  },
  forum: {
    label: '吧内新帖',
    tone: 'ev-mint',
    svg: '<path d="M3 10.5L12 3l9 7.5"></path><path d="M5 9.5V20h14V9.5"></path><path d="M9.5 20v-6h5v6"></path>'
  },
  auto_watch: {
    label: '自动盯帖',
    tone: 'ev-amber',
    svg: '<circle cx="12" cy="12" r="8"></circle><circle cx="12" cy="12" r="3.5"></circle><path d="M12 2v3M12 19v3M2 12h3M19 12h3"></path>'
  },
  title: {
    label: '标题变更',
    tone: 'ev-amber',
    svg: '<path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"></path>'
  },
  system: {
    label: '系统通知',
    tone: 'ev-neutral',
    svg: '<circle cx="12" cy="12" r="8.5"></circle><circle cx="12" cy="12" r="4"></circle><path d="M12 12l5.5-5.5"></path>'
  },
  vision: {
    label: '识图完成',
    tone: 'ev-rose',
    svg: '<rect x="3" y="4" width="18" height="16" rx="2.5"></rect><circle cx="8.5" cy="9.5" r="1.5"></circle><path d="M21 16l-5-5-7 7"></path>'
  },
  alert: {
    label: '提醒命中',
    tone: 'ev-rose',
    svg: '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"></path><path d="M13.73 21a2 2 0 0 1-3.46 0"></path>'
  },
  user_post: {
    label: '盯人发帖',
    tone: 'ev-mint',
    svg: '<circle cx="9" cy="8" r="3.5"></circle><path d="M3 19c.6-3 3-4.5 6-4.5s5.4 1.5 6 4.5"></path><path d="M17 7h4M19 5v4"></path>'
  },
  user_reply: {
    label: '盯人回复',
    tone: 'ev-amber',
    svg: '<path d="M21 15a2 2 0 0 1-2 2H8l-5 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path><path d="M8 10h8M8 14h5"></path>'
  },
  user_ip: {
    label: 'IP属地变更',
    tone: 'ev-rose',
    svg: '<path d="M12 21s-6-5.4-6-10.5a6 6 0 1 1 12 0C18 15.6 12 21 12 21z"></path><circle cx="12" cy="10.5" r="2.2"></circle>'
  }
};

const delayTimers = createTimerBag();

const state = {
  active: false,
  initialized: false,
  data: null,
  tid: null,
  pendingTid: null,
  thread: null,
  stats: null,
  mode: 'all',
  q: '',
  offset: 0,
  floors: [],
  floorSet: {},
  mediaByFloor: {},
  mediaAbort: null,
  mediaOffset: 0,
  story: null,
  hasMore: false,
  loadingMore: false,
  reportMode: 'daily',
  neutral: false,
  lastCount: 0,
  kind: 'thread',
  rightTab: 'workshop',
  retry: 0,
  retryTimer: null,
  pollTimer: null,
  activateSeq: 0,
  stateSeq: 0,
  threadSeq: 0,
  threadAbort: null,
  threadMoreAbort: null,
  storySeq: 0,
  storyAbort: null,
  reportSeq: 0,
  reportAbort: null,
  hotSeq: 0,
  hotAbort: null,
  initialThreadPromise: null,
  lastKeywordsKey: '',
  sourceView: 'watch',
  sourceLimit: 40,
  snap: { sources: '', stories: '', events: '', modes: '' }
};

function isKnownThreadTid(tid) {
  if (!tid) { return false; }
  const key = String(tid);
  const threads = (state.data && state.data.threads) || [];
  if (threads.some((t) => String(t.tid) === key)) { return true; }
  const sources = (state.data && state.data.sources) || [];
  return sources.some((src) => src.kind === 'thread' && src.enabled && String(src.key) === key);
}

function threadSource(tid) {
  const key = String(tid);
  const sources = (state.data && state.data.sources) || [];
  return sources.find((src) => src.kind === 'thread' && String(src.key) === key);
}

function setRadarRightTab(tab) {
  const valid = RIGHT_PANELS.includes(tab) ? tab : 'workshop';
  state.rightTab = valid;
  syncSegmented('#radar-right-tabs', '.inspector-tab', valid, 'rpanel', 'aria-selected');
  RIGHT_PANELS.forEach((name) => {
    $(`#radar-rpanel-${name}`)?.classList.toggle('hidden', name !== valid);
  });
}

function setAddKind(kind) {
  const valid = Object.prototype.hasOwnProperty.call(KIND_PLACEHOLDERS, kind) ? kind : 'thread';
  state.kind = valid;
  syncSegmented('#kind-seg', '.seg-btn', valid, 'kind', 'aria-pressed');
  const keyInput = $('#add-key');
  if (keyInput) {
    keyInput.placeholder = KIND_PLACEHOLDERS[valid];
    syncWatchIdType($('#add-id-type'), keyInput, valid === 'user');
  }
  $('#add-forum-opts')?.classList.toggle('hidden', valid !== 'forum');
}

function setFloorTab(mode) {
  const valid = ['all', 'op', 'hot', 'starred'].includes(mode) ? mode : 'all';
  state.mode = valid;
  syncSegmented('#tabs', '.tab', valid, 'mode', 'aria-pressed');
}

/* ---------------------------------------------------------------- SVG 热度柱 */
function renderSparkSvg(values) {
  const arr = (values || []).slice(-24);
  if (!arr.some((v) => Number(v) > 0)) { return ''; }
  const bars = arr.map((raw, idx) => {
    const val = Number(raw) || 0;
    const h = Math.max(2, Math.min(20, Math.round(2 + val * 2.4)));
    const x = idx * 4;
    const y = 20 - h;
    return `<rect class="spark-bar${val > 0 ? ' hot' : ''}" x="${x}" y="${y}" width="3" height="${h}" rx="1.2"></rect>`;
  }).join('');
  return `<div class="spark"><svg class="spark-svg" viewBox="0 0 96 20" aria-hidden="true" focusable="false">${bars}</svg></div>`;
}

/* ---------------------------------------------------------------- 渲染：状态栏与徽章 */
function renderMonitor() {
  const m = (state.data && state.data.monitor) || {};
  const running = !!m.running;
  renderMonitorPill($('#monitor-pill'), running, '监控中', '已暂停');
  const uptimeEl = $('#uptime');
  if (uptimeEl) {
    uptimeEl.textContent = running
      ? `已运行 ${spanText(m.uptime)}${m.inflight && m.inflight.length ? ` · 抓取中 ${m.inflight.length}` : ''}`
      : '监控线程未启动';
    if (m.pending_alerts) { uptimeEl.textContent += ` · ${m.pending_alerts} 条提醒待分发`; }
    if (m.pending_emails) { uptimeEl.textContent += ` · ${m.pending_emails} 封邮件待确认`; }
  }
  updateGlobalRadarIndicator(state.data);
}

function renderStats() {
  const s = (state.data && state.data.stats) || {};
  const items = [
    ['监控源', s.sources || 0],
    ['帖', s.threads || 0],
    ['楼层', s.floors || 0],
    ['瓜', s.stories || 0],
    ['报告', s.reports || 0]
  ];
  const box = $('#stats');
  if (box) {
    box.innerHTML = items.map(([k, v]) => `<span class="stat">${esc(k)} <b>${esc(v)}</b></span>`).join('');
  }
}

function renderLlmBadge() {
  const el = $('#llm-badge');
  if (!el) { return; }
  const info = (state.data && state.data.llm) || {};
  el.classList.toggle('llm-on', !!info.configured);
  el.textContent = info.configured
    ? `${info.type === 'cli' ? 'CLI · ' : 'AI · '}${info.model || '已配置'}`
    : '本地规则';
  syncReportOptions();
}

function syncReportOptions() {
  const local = $('#report-local').checked;
  const cover = !!state.data?.config?.image?.configured;
  $('#report-cover-wrap').classList.toggle('hidden', !cover || local);
  $('#extra-note').disabled = local || !state.data?.llm?.configured;
}

/* ---------------------------------------------------------------- 渲染：监控源 */
function renderSources(force = false) {
  const watched = state.data?.sources || [];
  const archive = state.sourceView === 'archive';
  const list = archive ? state.data?.threads || [] : watched;
  const query = $('#source-filter').value.trim().normalize('NFKC').toLowerCase();
  const matches = query ? list.filter((item) => [
    item.key, item.tid, item.title, item.note, item.forum, item.author, item.thread?.forum, item.thread?.author
  ].some((value) => value && String(value).normalize('NFKC').toLowerCase().includes(query))) : list;
  const sources = matches.slice(0, state.sourceLimit);
  const monitor = state.data?.monitor;
  const selected = state.pendingTid ?? state.tid;
  const snap = JSON.stringify([selected, monitor?.running, state.sourceView, watched.length,
    matches.length, query, sources]);
  if (!force && snap === state.snap.sources) { return; }
  state.snap.sources = snap;

  const source = threadSource(state.tid);
  const reason = source ? pollUnavailableReason(monitor, source) : '该帖子暂未关联监控源';
  $('#btn-poll').setAttribute('aria-disabled', String(!!reason));
  $('#btn-poll').title = reason || '立即抓一次';
  $('#source-count').textContent = String(watched.length);
  $('#sources').classList.toggle('hidden', archive);
  $('#archive-threads').classList.toggle('hidden', !archive);
  $('#sources-empty').classList.toggle('hidden', archive || watched.length > 0 || !!query);
  $('#source-filter-empty').classList.toggle('hidden', sources.length > 0 || (!query && !archive));
  $('#source-filter-empty').textContent = query ? '没有符合条件的记录' : '暂无本地帖子，可粘贴帖子链接或导入楼层';
  $('#source-more-wrap').classList.toggle('hidden', sources.length >= matches.length);
  $('#source-more').textContent = `显示更多（${sources.length} / ${matches.length}）`;
  if (archive) {
    $('#archive-threads').innerHTML = sources.map((item) => {
      const current = String(selected) === String(item.tid);
      const title = item.title || `帖子 #${item.tid}`;
      const info = [item.forum && `${item.forum}吧`, item.author, `${item.floors_now || 0} 楼`, `#${item.tid}`];
      return `<button class="source archive-item${current ? ' active' : ''}" type="button" ` +
        `data-tid="${esc(item.tid)}" aria-pressed="${current}"><span class="source-title">${esc(title)}</span>` +
        `<span class="source-sub">${esc(info.filter(Boolean).join(' · '))}</span></button>`;
    }).join('');
    return;
  }
  $('#sources').innerHTML = sources.map((src) => {
    const info = formatSourceSummary(src);
    const pollReason = pollUnavailableReason(monitor, src);
    const sparkHtml = renderSparkSvg(src.spark || []);

    const sub = [];
    if (info.kind === 'thread') {
      sub.push(`${(src.thread && src.thread.floors_now) ? Number(src.thread.floors_now) : 0} 楼`);
      if (src.new_recent) { sub.push(`<span class="src-new">+${Number(src.new_recent) || 0} 新</span>`); }
    } else if (info.kind === 'forum') {
      sub.push(`每 ${Math.round((Number(src.interval) || 300) / 60)} 分钟扫新帖`);
    } else if (info.kind === 'user') {
      if (info.userIp) { sub.push(`IP属地 ${esc(info.userIp)}`); }
      if (info.meta.posts_hidden && info.meta.replies_hidden) {
        sub.push('主页隐藏 · 仅监测资料/IP');
      } else {
        sub.push(`每 ${Math.round((Number(src.interval) || 300) / 60)} 分钟盯新帖`);
      }
    } else {
      sub.push('热榜变化提醒');
    }
    sub.push(...info.statusParts);

    const isActive = info.kind === 'thread' && String(selected) === String(src.key);
    return `<div class="source${isActive ? ' active' : ''}" role="button" tabindex="0"` +
      ` data-id="${esc(src.id)}" data-kind="${esc(src.kind)}" data-key="${esc(src.key)}">` +
      `<div class="source-top"><span class="source-kind ${info.kind}">${esc(info.kindLabel)}</span>` +
      `<span class="source-title">${esc(info.title)}</span></div>` +
      `<div class="source-sub"><span class="dot ${info.dotClass}"></span>${sub.join(' · ')}</div>` +
      sparkHtml +
      `<div class="source-actions">` +
        `<button class="icon-btn" type="button" data-act="poll" title="${esc(pollReason || '立即抓一次')}" aria-disabled="${!!pollReason}">抓</button>` +
        `<button class="icon-btn" type="button" data-act="toggle">${src.enabled ? '停' : '开'}</button>` +
        `<button class="icon-btn" type="button" data-act="del">删</button>` +
      `</div></div>`;
  }).join('');

}

function handleSourceActivate(card) {
  const kind = card.dataset.kind;
  const key = card.dataset.key;
  if (kind === 'thread') {
    selectThread(parseTid(key));
  } else if (kind === 'user') {
    if (key) {
      navigate('profile', { q: key, type: 'uid' });
    } else {
      toast('该盯人源缺少内部数字 ID，无法跳转查档', true);
    }
  } else if (kind === 'hot') {
    openHot();
  } else {
    toast('该贴吧的新帖将进入右侧事件流；勾选「自动开盯」可自动转入盯帖');
  }
}

function bindSources() {
  $('#source-view').addEventListener('click', (event) => {
    const tab = event.target.closest('[data-list]');
    if (!tab) { return; }
    state.sourceView = tab.dataset.list;
    state.sourceLimit = 40;
    syncSegmented('#source-view', '.seg-mini-btn', state.sourceView, 'list', 'aria-pressed');
    renderSources(true);
  });
  $('#source-filter').addEventListener('input', () => {
    state.sourceLimit = 40;
    renderSources();
  });
  $('#source-more').addEventListener('click', () => {
    state.sourceLimit += 40;
    renderSources(true);
  });
  $('#archive-threads').addEventListener('click', (event) => {
    const card = event.target.closest('[data-tid]');
    if (card) { selectThread(parseTid(card.dataset.tid)); }
  });
  const container = $('#sources');
  if (!container) { return; }
  container.addEventListener('click', async (event) => {
    const card = event.target.closest('.source');
    if (!card) { return; }
    const id = card.dataset.id;
    const key = card.dataset.key;
    const actBtn = event.target.closest('[data-act]');
    if (actBtn) {
      event.stopPropagation();
      const act = actBtn.dataset.act;
      if (act === 'del') {
        const ok = await confirmDialog({
          title: '移除监控源',
          message: '不再监控该源？已抓入库的楼层与报告会继续保留。',
          confirmText: '确认移除',
          danger: true
        });
        if (!ok) { return; }
        await withBusy(actBtn, async () => {
          try {
            await api(`/api/sources/${encodeURIComponent(id)}`, { method: 'DELETE' });
            toast('已移除监控源');
            await refreshRadarState();
          } catch (err) {
            toast(err.message, true);
          }
        });
      } else if (act === 'toggle') {
        await withBusy(actBtn, async () => {
          try {
            await api(`/api/sources/${encodeURIComponent(id)}/toggle`, { method: 'POST', body: {} });
            await refreshRadarState();
          } catch (err) {
            toast(err.message, true);
          }
        });
      } else if (act === 'poll') {
        const source = state.data.sources.find((src) => String(src.id) === id);
        const reason = pollUnavailableReason(state.data.monitor, source);
        if (reason) { toast(reason, true); return; }
        await withBusy(actBtn, async () => {
          try {
            await api(`/api/sources/${encodeURIComponent(id)}/poll`, { method: 'POST', body: {} });
            toast('已加入抓取队列');
            delayTimers.add(() => { if (state.active) { refreshRadarState(); } }, 1200);
          } catch (err) {
            toast(err.message, true);
            if (err.status === 409) { refreshRadarState({ silent401: true }); }
          }
        });
      }
      return;
    }
    handleSourceActivate(card);
  });

  bindKeyboardActivate(container, '.source', handleSourceActivate);
}

/* ---------------------------------------------------------------- 渲染：帖子与楼层 */
function setPendingThread(tid) {
  state.pendingTid = tid;
  $('#thread-loading').classList.toggle('hidden', !tid);
  $('#thread-empty').classList.toggle('hidden', !!tid || !!state.thread);
  $('#thread-view').classList.toggle('hidden', !!tid || !state.thread);
  $('#report-list').classList.toggle('hidden', !!tid);
  $('#report-empty').classList.toggle('hidden', !!tid || !!$('#report-list').childElementCount);
  $('#btn-summarize').setAttribute('aria-disabled', String(!!tid || !state.thread));
}

function cancelThreadLoad() {
  clearTimeout(state.retryTimer);
  state.retryTimer = null;
  state.threadSeq += 1;
  abortController(state.threadAbort);
  abortController(state.threadMoreAbort);
  state.threadAbort = null;
  state.threadMoreAbort = null;
  state.loadingMore = false;
  $('#btn-load-more').disabled = false;
  setPendingThread(null);
}

function clearThread(tid) {
  if (state.pendingTid === tid || (!state.pendingTid && state.tid === tid)) {
    cancelThreadLoad();
  }
  if (state.tid !== tid) { return; }
  abortController(state.mediaAbort);
  state.mediaAbort = null;
  closeModal('modal-media');
  state.tid = null;
  state.thread = null;
  state.stats = null;
  state.floors = [];
  state.floorSet = {};
  state.mediaByFloor = {};
  state.hasMore = false;
  state.lastCount = 0;
  state.offset = 0;
  state.initialThreadPromise = null;
  $('#floors').replaceChildren();
  $('#thread-title').textContent = '';
  renderReports([]);
  setPendingThread(state.pendingTid);
  renderSources(true);
  if (state.active) {
    document.title = '瓜田雷达 · 贴吧工具箱';
    if (parseTid(parseHash().params.get('tid')) === tid) { replaceRoute('radar'); }
    if (!state.pendingTid) { showPane($('#radar-panes'), 'sources'); }
  }
}

function renderThreadHead(thread, stats) {
  $('#thread-title').textContent = thread.title || `帖 ${thread.tid}`;
  $('#thread-link').href = safeHttpUrl(`https://tieba.baidu.com/p/${encodeURIComponent(String(thread.tid))}`);
  const chips = [
    ['tid', thread.tid],
    ['吧', thread.forum || '—'],
    ['楼主', thread.author || '—'],
    ['楼层', stats?.floors ?? thread.floors_now ?? thread.floor_count ?? 0],
    ['参与', stats?.participants ?? thread.participants ?? 0],
    ['跨度', spanText((stats && stats.span) || 0)],
    ['最近', ago(thread.last_seen)]
  ];
  $('#thread-meta').innerHTML = chips.map(([k, v]) =>
    `<span class="meta-chip">${esc(k)} <b>${esc(v)}</b></span>`
  ).join('');
  if (state.active) {
    document.title = `${thread.title || '瓜田雷达'} · 瓜田雷达 · 贴吧工具箱`;
  }
}

function compileHighlightRegex(keywords) {
  const words = (keywords || []).map((w) => String(w || '').trim())
    .filter(Boolean)
    .sort((a, b) => b.length - a.length);
  if (!words.length) { return null; }
  const pattern = words.map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|');
  try {
    return new RegExp(`(${pattern})`, 'g');
  } catch {
    return null;
  }
}

function highlight(text, re) {
  const raw = String(text === null || text === undefined ? '' : text);
  if (!re) {
    return esc(raw).replace(/\n/g, '<br>');
  }
  const out = [];
  let last = 0;
  re.lastIndex = 0;
  let m;
  while ((m = re.exec(raw)) !== null) {
    if (!m[0]) {
      re.lastIndex += 1;
      continue;
    }
    if (m.index > last) {
      out.push(esc(raw.slice(last, m.index)));
    }
    out.push(`<mark>${esc(m[0])}</mark>`);
    last = m.index + m[0].length;
  }
  if (last < raw.length) {
    out.push(esc(raw.slice(last)));
  }
  return out.join('').replace(/\n/g, '<br>');
}

function renderMediaStrip(items) {
  if (!items || !items.length) { return ''; }
  const imgs = items.map((item, index) => {
    const src = safeMediaSrc(item.thumb_url || item.url);
    if (!src) { return ''; }
    return `<button type="button" class="media-thumb" data-media="${esc(item.id)}" aria-label="查看图片 ${index + 1}">` +
      `<img src="${esc(src)}" alt="" loading="lazy" decoding="async"></button>`;
  }).filter(Boolean).join('');
  return imgs ? `<div class="floor-media">${imgs}</div>` : '';
}

function floorCard(floor, highlightRe) {
  const reviewLink = (item) => {
    if (!item.content || !state.tid) { return ''; }
    const params = new URLSearchParams({ tid: state.tid, floor: floor.floor, sub_id: item.sub_id || 0 });
    return `<a class="floor-review" href="#/bot?${esc(params)}" aria-label="试写给${esc(item.user_name || '匿名')}的锐评">锐评</a>`;
  };
  const subs = (floor.subs || []).map((sub) => {
    const subMedia = state.mediaByFloor[`${floor.floor || 0}:${sub.sub_id || 0}`] || [];
    const subIp = String(sub.ip_address || '').trim();
    const subIpHtml = subIp ? ` <span class="floor-ip sub-ip">${esc(subIp)}</span>` : '';
    return `<div class="sub"><b>@${esc(sub.user_name || '匿名')}</b>${subIpHtml}：${highlight(sub.content, highlightRe)}${reviewLink(sub)}${renderMediaStrip(subMedia)}</div>`;
  }).join('');
  const mediaHtml = renderMediaStrip(state.mediaByFloor[`${floor.floor || 0}:0`] || []);
  const foot = [];
  if (floor.likes) { foot.push(`赞 ${Number(floor.likes) || 0}`); }
  if (floor.sub_count) { foot.push(`楼中楼 ${Number(floor.sub_count) || 0}`); }
  if (floor.images) { foot.push(`图 ${Number(floor.images) || 0}`); }
  const floorNo = esc(floor.floor);
  const floorIp = String(floor.ip_address || '').trim();
  return `<article class="floor ${floor.is_op ? 'op ' : ''}${floor.starred ? 'starred' : ''}" data-floor="${floorNo}">` +
    `<div class="floor-head">` +
      `<span class="floor-no">#${floorNo}</span>` +
      `<span class="floor-user">@${esc(floor.user_name || '匿名')}</span>` +
      (floor.is_op ? '<span class="op-tag">楼主</span>' : '') +
      (floorIp ? `<span class="floor-ip">IP属地 ${esc(floorIp)}</span>` : '') +
      `<span class="floor-time">${esc(fmtTs(floor.ts))}</span>` +
      reviewLink(floor) +
      `<button class="star-btn ${floor.starred ? 'on' : ''}" type="button" data-star="${floorNo}" aria-label="标记为瓜点" title="标记为瓜点" aria-pressed="${floor.starred ? 'true' : 'false'}">${floor.starred ? '★' : '☆'}</button>` +
    `</div>` +
    `<div class="floor-body">${highlight(floor.content || '（空）', highlightRe)}</div>` +
    mediaHtml +
    (foot.length ? `<div class="floor-foot">${foot.map((f) => `<span>${esc(f)}</span>`).join('')}</div>` : '') +
    (subs ? `<div class="subs">${subs}</div>` : '') +
  `</article>`;
}

function currentHighlightRegex() {
  const keywords = (state.data && state.data.config && state.data.config.monitor && state.data.config.monitor.keywords) || [];
  return compileHighlightRegex(keywords);
}

function updateFloorFooter() {
  $('#floor-count').textContent = `已加载 ${state.floors.length} 楼${state.hasMore ? '（还有更多）' : ''}`;
  $('#load-more-wrap').classList.toggle('hidden', !state.hasMore);
}

function renderFloors() {
  const highlightRe = currentHighlightRegex();
  const box = $('#floors');
  if (!state.floors.length) {
    box.innerHTML = '<div class="empty">' +
      '<div class="empty-emblem small-emblem" aria-hidden="true">' +
        '<svg class="svg-icon empty-svg" viewBox="0 0 24 24" focusable="false">' +
          '<path d="M4 6h16"></path><path d="M7 12h10"></path><path d="M10 18h4"></path>' +
        '</svg>' +
      '</div>' +
      '<p>当前筛选条件下暂无楼层。</p>' +
    '</div>';
  } else {
    box.innerHTML = state.floors.map((floor) => floorCard(floor, highlightRe)).join('');
  }
  updateFloorFooter();
}

function appendFloorCards(newFloors) {
  if (!newFloors.length) {
    updateFloorFooter();
    return;
  }
  const highlightRe = currentHighlightRegex();
  const box = $('#floors');
  if (box.querySelector('.empty')) {
    box.innerHTML = '';
  }
  box.insertAdjacentHTML('beforeend', newFloors.map((floor) => floorCard(floor, highlightRe)).join(''));
  updateFloorFooter();
}

function bindFloors() {
  $('#floors')?.addEventListener('click', (event) => {
    const media = event.target.closest('[data-media]');
    if (media) { openMedia(media.dataset.media); return; }
    const star = event.target.closest('[data-star]');
    if (!star || !state.tid) { return; }
    const floorNo = parseInt(star.dataset.star, 10);
    const floor = state.floors.find((f) => f.floor === floorNo);
    if (!floor) { return; }
    const targetTid = state.tid;
    const next = !floor.starred;
    withBusy(star, async () => {
      try {
        await api(`/api/floors/${encodeURIComponent(String(targetTid))}/${encodeURIComponent(String(floorNo))}/star`, {
          method: 'POST',
          body: { starred: next }
        });
        floor.starred = next;
        star.classList.toggle('on', next);
        star.setAttribute('aria-pressed', next ? 'true' : 'false');
        star.textContent = next ? '★' : '☆';
        star.closest('.floor')?.classList.toggle('starred', next);
        toast(next ? '已标记为瓜点，生成报告时将优先纳入' : '已取消瓜点标记');
      } catch (err) {
        toast(err.message, true);
      }
    });
  });
}

function updateMediaPreviews(data) {
  const previews = {};
  for (const item of data.media || []) {
    const key = `${item.floor}:${item.sub_id || 0}`;
    (previews[key] ||= []).push(item);
  }
  Object.assign(state.mediaByFloor, previews);
  const button = $('#btn-more-media');
  button.classList.toggle('hidden', !data.media_total);
  button.textContent = `浏览图片（${data.media_total || 0}）`;
}

async function loadThread(reset, selection = null) {
  const tid = selection ?? state.tid;
  if (!tid || !state.active || (!selection && state.pendingTid)) { return false; }
  if (!reset) {
    if (state.threadAbort || state.loadingMore || !state.hasMore) { return; }
    abortController(state.threadMoreAbort);
    const ctrlMore = makeAbortController();
    state.threadMoreAbort = ctrlMore;
    state.loadingMore = true;
    const moreBtn = $('#btn-load-more');
    if (moreBtn) { moreBtn.disabled = true; }
    const seqMore = state.threadSeq;
    const paramsMore = new URLSearchParams({
      mode: state.mode, q: state.q, limit: '60', offset: String(state.offset), with_media: '1'
    });
    try {
      const data = await api(`/api/threads/${encodeURIComponent(String(tid))}?${paramsMore.toString()}`, {
        signal: ctrlMore ? ctrlMore.signal : undefined
      });
      if (seqMore !== state.threadSeq || state.tid !== tid || !state.active) { return; }
      updateMediaPreviews(data);
      const incoming = data.floors || [];
      const fresh = [];
      incoming.forEach((f) => {
        const key = String(f.floor);
        if (!state.floorSet[key]) {
          state.floorSet[key] = true;
          state.floors.push(f);
          fresh.push(f);
        }
      });
      state.offset += incoming.length;
      state.hasMore = !!data.has_more;
      state.thread = data.thread;
      state.stats = data.stats;
      appendFloorCards(fresh);
    } catch (err) {
      if (seqMore !== state.threadSeq) { return; }
      if (err.status === 404) { clearThread(tid); }
      throw err;
    } finally {
      if (state.threadMoreAbort === ctrlMore) {
        state.threadMoreAbort = null;
      }
      if (seqMore === state.threadSeq) {
        state.loadingMore = false;
        if (moreBtn) { moreBtn.disabled = false; }
      }
    }
    return;
  }

  abortController(state.threadAbort);
  abortController(state.threadMoreAbort);
  state.threadMoreAbort = null;
  const ctrl = makeAbortController();
  state.threadAbort = ctrl;
  const seq = ++state.threadSeq;
  state.loadingMore = false;
  const loadMoreBtn = $('#btn-load-more');
  if (loadMoreBtn) { loadMoreBtn.disabled = false; }

  const mode = selection ? 'all' : state.mode;
  const q = selection ? '' : state.q;
  const params = new URLSearchParams({ mode, q, limit: '60', offset: '0', with_media: '1' });
  let data;
  try {
    data = await api(`/api/threads/${encodeURIComponent(String(tid))}?${params}`, { signal: ctrl?.signal });
  } catch (err) {
    if (seq !== state.threadSeq) { return false; }
    if (!selection && err.status === 404) { clearThread(tid); }
    throw err;
  } finally {
    if (seq === state.threadSeq) { state.threadAbort = null; }
  }
  if (seq !== state.threadSeq || !state.active) { return false; }
  if (selection) {
    state.tid = tid;
    setFloorTab(mode);
    state.q = q;
    $('#search').value = q;
  }
  state.thread = data.thread;
  state.stats = data.stats;
  state.mediaByFloor = {};
  state.mediaOffset = 0;
  updateMediaPreviews(data);
  renderThreadHead(data.thread, data.stats);
  state.floors = data.floors || [];
  state.floorSet = {};
  state.floors.forEach((f) => { state.floorSet[String(f.floor)] = true; });
  state.offset = state.floors.length;
  state.hasMore = !!data.has_more;
  state.lastCount = data.stats?.floors ?? data.thread.floors_now ?? data.thread.floor_count ?? 0;
  renderFloors();
  renderReports(data.reports || []);
  $('#btn-new-floors').classList.add('hidden');
  state.retry = 0;
  return true;
}

async function selectThread(tid, isRetry = false, openPane = true) {
  if (!tid) { return; }
  clearTimeout(state.retryTimer);
  state.retryTimer = null;

  if (!isRetry) { state.retry = 0; }
  abortController(state.mediaAbort);
  state.mediaAbort = null;
  closeModal('modal-media');
  setPendingThread(tid);
  renderSources(true);

  try {
    if (!await loadThread(true, tid) || state.pendingTid !== tid) { return false; }
    setPendingThread(null);
    renderSources(true);
    if (openPane && state.active) {
      if (parseTid(parseHash().params.get('tid')) !== tid) { replaceRoute('radar', { tid }); }
      showPane($('#radar-panes'), 'thread');
      if ($('#radar-panes').offsetWidth) { $('#radar-panes').scrollIntoView({ block: 'start' }); }
    }
    return true;
  } catch (err) {
    if (isAbortError(err) || state.pendingTid !== tid || !state.active) { return false; }
    if (err?.status === 404 && !pollUnavailableReason(state.data?.monitor, threadSource(tid)) && state.retry < 4 && state.active) {
      state.retry += 1;
      toast('首次抓取中，请稍候…');
      state.retryTimer = setTimeout(() => {
        state.retryTimer = null;
        if (state.pendingTid === tid && state.active) { selectThread(tid, true, openPane); }
      }, 2200);
    } else {
      state.retry = 0;
      setPendingThread(null);
      if (err.status === 404 && state.tid === tid) { clearThread(tid); }
      if (parseTid(parseHash().params.get('tid')) === tid) {
        replaceRoute('radar', { tid: state.tid });
      }
      if (!state.tid) { showPane($('#radar-panes'), 'sources'); }
      renderSources(true);
      toast(err.message, true);
    }
    return false;
  }
}

/* ---------------------------------------------------------------- 热榜 / 灯箱 / 识图 */
async function openHot() {
  abortController(state.hotAbort);
  const ctrl = makeAbortController();
  state.hotAbort = ctrl;
  const seq = ++state.hotSeq;

  const box = $('#hot-list');
  box.innerHTML = '<div class="empty small-empty"><span class="spinner"></span> 正在加载贴吧热榜…</div>';
  openModal('modal-hot', { focusEl: $('#hot-close') });
  try {
    const data = await api('/api/hot', { signal: ctrl ? ctrl.signal : undefined });
    if (seq !== state.hotSeq) { return; }
    const topics = data.topics || [];
    $('#hot-updated').textContent = data.updated
      ? `更新于 ${ago(data.updated)} · ${topics.length} 条`
      : '尚未抓取到数据，请等待一轮监控';
    if (!topics.length) {
      box.innerHTML = '<div class="empty small-empty">' +
        '<div class="empty-emblem small-emblem" aria-hidden="true">' +
          `<svg class="svg-icon empty-svg" viewBox="0 0 24 24" focusable="false">${EVENT_META.hot.svg}</svg>` +
        '</div>' +
        '<p>热榜暂未抓取。可点击左侧「榜」源的「抓」按钮，或等待下一轮监控。</p></div>';
      return;
    }
    box.innerHTML = topics.map((topic, index) => {
      const rawUrl = topic.url && /^https?:\/\//i.test(topic.url)
        ? topic.url
        : `https://tieba.baidu.com/hottopic/browse/hottopic?topic_id=${encodeURIComponent(topic.tid || '')}&topic_name=${encodeURIComponent(topic.title || '')}`;
      const url = safeHttpUrl(rawUrl);
      return `<div class="hot-item"><div class="hot-rank">${index + 1}</div>` +
        `<div class="hot-main"><a class="hot-title" href="${esc(url)}" target="_blank" rel="noreferrer">${esc(topic.title)}</a>` +
        (topic.desc ? `<div class="hot-desc">${esc(topic.desc)}</div>` : '') +
        `</div><div class="hot-num">${esc(topic.hot || '')}</div></div>`;
    }).join('');
  } catch (err) {
    if (isAbortError(err) || seq !== state.hotSeq) { return; }
    box.innerHTML = `<div class="empty small-empty"><p>${esc(err.message)}</p></div>`;
  }
}

async function openMedia(mediaId, offset = 0) {
  const tid = state.tid;
  if (!tid || state.pendingTid || !state.active) { return; }
  abortController(state.mediaAbort);
  const ctrl = makeAbortController();
  state.mediaAbort = ctrl;
  const params = new URLSearchParams({ limit: '1', compact: '1' });
  if (mediaId) { params.set('id', String(mediaId)); }
  else { params.set('offset', String(Math.max(0, offset))); }
  let data;
  try {
    data = await api(`/api/threads/${encodeURIComponent(tid)}/media?${params}`, { signal: ctrl?.signal });
    if (ctrl !== state.mediaAbort || tid !== state.tid || !state.active) { return; }
  } catch (err) {
    if (!isAbortError(err) && ctrl === state.mediaAbort) { toast(err.message || '图片加载失败', true); }
    return;
  }
  const item = data.media?.[0];
  if (!item) { toast('这张图片已不存在', true); return; }
  state.mediaOffset = data.offset;
  replaceRoute('radar', { tid, media: item.id });
  $('#media-number').value = String(data.offset + 1);
  $('#media-number').max = String(data.counts.total);
  $('#media-total').textContent = '/ ' + data.counts.total;
  $('#media-prev').disabled = data.offset === 0;
  $('#media-next').disabled = !data.has_more;
  const analysis = item.analysis || {};
  $('#media-title').textContent = `#${item.floor || 0} 的图片`;
  $('#media-sub').textContent = analysis.engine ? `· ${analysis.engine}` : '· 尚未识图';
  const imgSrc = safeMediaSrc(item.url || item.thumb_url || '');
  $('#media-img').classList.toggle('hidden', !imgSrc);
  $('#media-unavailable').classList.toggle('hidden', !!imgSrc);
  $('#media-unavailable').textContent = item.status === 'error'
    ? (item.error || '图片加载失败，可稍后重试识图') : '图片尚未下载，可在帖子中点击识图';
  if (imgSrc) { $('#media-img').src = imgSrc; }
  else { $('#media-img').removeAttribute('src'); }

  const rows = [
    ['类型', analysis.type || '—'],
    ['置信度', analysis.confidence === undefined ? '—' : analysis.confidence],
    ['描述', analysis.description || '—'],
    ['实体', (analysis.entities || []).join('、') || '—'],
    ['金额', (analysis.amounts || []).join('、') || '—']
  ];
  $('#media-analysis').innerHTML = rows.map(([k, v]) =>
    `<div class="m-row"><div class="m-label">${esc(k)}</div><div>${esc(String(v))}</div></div>`
  ).join('') + `<div class="m-row"><div class="m-label">OCR</div><pre>${esc(analysis.ocr_text || '（暂无识别结果，可点击帖子上的「识图」）')}</pre></div>`;
  if ($('#modal-media').classList.contains('hidden')) {
    openModal('modal-media', { focusEl: $('#media-close') });
  }
  $('#modal-media .media-body').scrollTop = 0;
}

async function runVision() {
  if (!state.tid) { toast('请先在左侧选择一个帖子', true); return; }
  setRadarRightTab('workshop');
  const targetTid = state.tid;
  const vCfg = (state.data && state.data.config && state.data.config.vision) || {};
  const limit = vCfg.configured ? (vCfg.type === 'cli' ? 3 : 12) : 8;
  const button = $('#btn-vision');
  button.disabled = true;
  try {
    const data = await api(`/api/threads/${encodeURIComponent(String(targetTid))}/vision`, {
      method: 'POST',
      body: { limit }
    });
    trackJob({
      id: data.job_id,
      kind: 'vision',
      tid: targetTid,
      button,
      boxEl: $('#job-box'),
      statusEl: $('#job-status'),
      logsEl: $('#job-logs'),
      tailLimit: 8,
      onDone: (job) => {
        const res = job.result || {};
        toast(`识图完成：成功 ${res.done || 0} 张，失败 ${res.failed || 0} 张`, !!res.failed);
        if (!state.active) { return; }
        if (state.tid === targetTid) { loadThread(true).catch(() => {}); }
        refreshRadarState();
      }
    });
  } catch (err) {
    button.disabled = false;
    toast(err.message, true);
  }
}

/* ---------------------------------------------------------------- 瓜事件与批量扒吧 */
function renderReportItemsHtml(reports) {
  return (reports || []).map((report) => {
    const isLlm = report.provider === 'llm';
    return `<div class="report-item" role="button" tabindex="0" data-report="${esc(report.id)}">` +
      `<span class="r-name">${esc(report.title || report.mode)}</span>` +
      `<span class="r-ai ${isLlm ? 'llm' : ''}">${isLlm ? 'AI' : '规则'}</span>` +
      `<span class="r-time">${esc(ago(report.created_at))}</span>` +
    `</div>`;
  }).join('');
}

function renderStories() {
  const stories = (state.data && state.data.stories) || [];
  const countEl = $('#radar-tab-stories-count');
  if (countEl) { countEl.textContent = String(stories.length); }
  const snap = JSON.stringify(stories);
  if (snap === state.snap.stories) { return; }
  state.snap.stories = snap;

  $('#story-empty').classList.toggle('hidden', stories.length > 0);
  $('#story-list').innerHTML = stories.map((story) =>
    `<div class="story-item" role="button" tabindex="0" data-story="${esc(story.id)}">` +
      `<div class="s-title">${esc(story.title || '多贴事件')}</div>` +
      `<div class="s-meta"><span>${Number(story.thread_count) || 0} 贴</span>` +
      `<span>${esc(story.forum || '')}</span>` +
      `<span>${esc(ago(story.updated_at))}</span></div>` +
    `</div>`
  ).join('');
}

async function buildStories(btn) {
  await withBusy(btn, async () => {
    try {
      const data = await api('/api/stories/build', { method: 'POST', body: { threshold: 0.55 } });
      toast(`聚类完成：${(data.stories || []).length} 个事件`);
      await refreshRadarState();
    } catch (err) {
      toast(err.message, true);
    }
  });
}

async function openStory(storyId) {
  abortController(state.storyAbort);
  const ctrl = makeAbortController();
  state.storyAbort = ctrl;
  const seq = ++state.storySeq;

  try {
    const data = await api(`/api/stories/${encodeURIComponent(storyId)}`, {
      signal: ctrl ? ctrl.signal : undefined
    });
    if (seq !== state.storySeq) { return; }
    const story = data.story;
    state.story = story;
    $('#story-title').textContent = story.title || '多贴事件';
    const stats = story.stats || {};
    $('#story-sub').textContent = [
      `${(story.threads || []).length} 贴`,
      `${stats.floors || 0} 楼`,
      `${stats.participants || 0} 人`,
      spanText(stats.span || 0)
    ].join(' · ');

    $('#story-threads').innerHTML = (story.threads || []).map((thread, index) =>
      `<div class="story-thread-row" role="button" tabindex="0" data-tid="${esc(thread.tid)}">` +
        `<span class="st-label">T${index + 1}</span>` +
        `<span class="st-title">${esc(thread.title || `帖 ${thread.tid}`)}</span>` +
        `<span class="st-role">${esc(thread.role || '相关帖')}</span>` +
      `</div>`
    ).join('');

    $('#story-timeline').innerHTML = (story.timeline || []).map((row) =>
      `<div class="tl-item"><span class="tl-time">${esc(fmtTs(row.ts))}</span>` +
      `<span class="tl-label">${esc(row.label)}${row.floor ? `#${esc(row.floor)}` : ' 开贴'}</span>` +
      `${esc(row.text || '')}<span class="tl-user"> @${esc(row.user || '匿名')}</span></div>`
    ).join('') || '<p class="hint">暂无时间线数据。</p>';

    const reports = story.reports || [];
    $('#story-report-empty').classList.toggle('hidden', reports.length > 0);
    $('#story-report-list').innerHTML = renderReportItemsHtml(reports);

    const runningStoryJob = hasRunningJob((j) => j.kind === 'story' && j.storyId === story.id);
    if (!runningStoryJob) {
      $('#story-job-box').classList.add('hidden');
    }
    openModal('modal-story', { focusEl: $('#story-close') });
  } catch (err) {
    if (!isAbortError(err) && seq === state.storySeq) {
      toast(err.message, true);
    }
  }
}

async function storySummarize() {
  if (!state.story) { return; }
  const targetStoryId = state.story.id;
  const button = $('#story-summarize');
  button.disabled = true;
  try {
    const data = await api(`/api/stories/${encodeURIComponent(targetStoryId)}/summarize`, {
      method: 'POST',
      body: { mode: state.reportMode, provider: $('#report-local').checked ? 'local' : 'auto', neutral: state.neutral }
    });
    trackJob({
      id: data.job_id,
      kind: 'story',
      storyId: targetStoryId,
      button,
      boxEl: $('#story-job-box'),
      statusEl: $('#story-job-status'),
      logsEl: $('#story-job-logs'),
      tailLimit: 8,
      onDone: (job) => {
        toast('事件报告已生成');
        if (!state.active) { return; }
        if (state.story?.id === targetStoryId && !$('#modal-story').classList.contains('hidden')) {
          openStory(targetStoryId).then(() => {
            if (state.active && state.story?.id === targetStoryId && !$('#modal-story').classList.contains('hidden')
              && job.result?.report_id) { openRadarReport(job.result.report_id); }
          });
        }
        refreshRadarState();
      }
    });
  } catch (err) {
    button.disabled = false;
    toast(err.message, true);
  }
}

function formatImportResult(data) {
  const inserted = Number(data.inserted ?? data.floors) || 0;
  if (data.inserted == null) { return `已导入 ${inserted} 条楼层`; }
  const skipped = Number(data.skipped) || 0;
  const failed = Number(data.failed) || 0;
  const first = data.errors?.[0];
  const summary = `有效 ${inserted + skipped} 行，新增 ${inserted} 行，冲突跳过 ${skipped} 行，坏行 ${failed} 行。`;
  return first ? `${summary}首条坏行在第 ${first.line} 行，${first.reason}。` : summary;
}

async function importFloors() {
  const input = $('#radar-import-file');
  const result = $('#radar-import-result');
  const file = input.files[0];
  if (!file) { result.textContent = '请先选择 JSONL 文件'; return; }
  input.disabled = true;
  result.textContent = '正在导入…';
  try {
    const jsonl = await file.text();
    if (!jsonl.trim()) { result.textContent = '文件中没有楼层记录'; return; }
    const data = await api('/api/import', { method: 'POST', body: { jsonl } });
    result.textContent = formatImportResult(data);
    if (data.inserted ?? data.floors) { await refreshRadarState({ silent401: true }); }
  } catch (err) {
    result.textContent = `导入失败：${err.message}`;
  } finally {
    input.disabled = false;
  }
}

function openForum() {
  $('#forum-log').innerHTML = '';
  openModal('modal-forum', { focusEl: $('#forum-kw') });
}

async function startForum() {
  const rawPages = parseInt($('#forum-pages').value, 10);
  const rawMin = parseInt($('#forum-min').value, 10);
  const rawLimit = parseInt($('#forum-limit').value, 10);
  const payload = {
    kw: $('#forum-kw').value.trim(),
    pages: Number.isFinite(rawPages) ? rawPages : 2,
    keyword: $('#forum-keyword').value.trim(),
    min_replies: Number.isFinite(rawMin) ? rawMin : 20,
    limit: Number.isFinite(rawLimit) ? rawLimit : 3
  };
  if (!payload.kw) { toast('请先填写吧名', true); return; }
  const button = $('#forum-start');
  button.disabled = true;
  $('#forum-log').innerHTML = '<div>已加入队列，开始抓取贴吧列表…</div>';
  try {
    const data = await api('/api/forum/crawl', { method: 'POST', body: payload });
    trackJob({
      id: data.job_id,
      kind: 'forum',
      button,
      logsEl: $('#forum-log'),
      onDone: (job) => {
        toast(`批量扒吧完成：共抓取 ${((job.result || {}).threads || []).length} 帖`);
        refreshRadarState();
      }
    });
  } catch (err) {
    button.disabled = false;
    toast(err.message, true);
  }
}

/* ---------------------------------------------------------------- 报告与事件流 */
function renderReports(list) {
  const box = $('#report-list');
  if (!list.length) {
    box.innerHTML = '';
    $('#report-empty').classList.remove('hidden');
    return;
  }
  $('#report-empty').classList.add('hidden');
  box.innerHTML = renderReportItemsHtml(list);
}

async function openRadarReport(reportId) {
  abortController(state.reportAbort);
  const ctrl = makeAbortController();
  state.reportAbort = ctrl;
  const seq = ++state.reportSeq;
  const safeId = encodeURIComponent(reportId);

  openReportModal({
    url: `/api/reports/${safeId}/html`,
    title: '吃瓜报告',
    sub: '',
    downloadUrl: `/api/reports/${safeId}/md?download=1`,
    downloadName: `guatan-${String(reportId).replace(/[^A-Za-z0-9._-]/g, '_')}.md`
  });

  try {
    const data = await api(`/api/reports/${safeId}`, { signal: ctrl ? ctrl.signal : undefined });
    if (seq !== state.reportSeq) { return; }
    const report = data.report || {};
    const meta = report.meta || {};
    $('#report-title').textContent = report.title || '吃瓜报告';
    const ignoredExtra = meta.extra_note_requested && !meta.extra_note_applied;
    $('#report-sub').textContent = [meta.mode_name, meta.engine, ignoredExtra ? '额外要求未执行' : '', meta.seconds ? `${meta.seconds}s` : '']
      .filter(Boolean).join(' · ');
  } catch {
    /* 保留基础标题 */
  }
}

function modeIconSvg(key, fallback) {
  const paths = MODE_ICON_PATHS[key];
  if (!paths) {
    return esc(fallback || '•');
  }
  return `<svg class="svg-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">${paths}</svg>`;
}

function eventIconHtml(kind) {
  const entry = EVENT_META[kind] || {
    label: '动态',
    tone: 'ev-neutral',
    svg: '<circle cx="12" cy="12" r="4"></circle>'
  };
  return `<span class="event-icon ${entry.tone}" title="${esc(entry.label)}" aria-label="${esc(entry.label)}">` +
    `<svg class="svg-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">${entry.svg}</svg>` +
  `</span>`;
}

function renderEvents() {
  const events = (state.data && state.data.events) || [];
  const countEl = $('#radar-tab-events-count');
  if (countEl) { countEl.textContent = String(events.length); }

  const knownTids = ((state.data && state.data.threads) || []).map((t) => String(t.tid))
    .concat(((state.data && state.data.sources) || []).filter((s) => s.kind === 'thread' && s.enabled).map((s) => String(s.key)));
  const snap = JSON.stringify([knownTids, events]);
  if (snap === state.snap.events) { return; }
  state.snap.events = snap;

  $('#events-empty').classList.toggle('hidden', events.length > 0);
  $('#events').innerHTML = events.map((ev) => {
    let jumpAttrs = '';
    if (ev.tid && isKnownThreadTid(ev.tid)) {
      jumpAttrs = ` role="button" tabindex="0" data-tid="${esc(ev.tid)}"`;
    } else if (ev.kind === 'alert') {
      jumpAttrs = ' role="button" tabindex="0" data-alert-jump="1"';
    } else if (ev.tid) {
      jumpAttrs = ` role="button" tabindex="0" data-ext-tid="${esc(ev.tid)}" title="点击在新窗口打开贴吧原帖"`;
    }
    const label = (EVENT_META[ev.kind] && EVENT_META[ev.kind].label) || '';
    const text = ev.text || label || '';
    return `<div class="event-item"${jumpAttrs}>` +
      eventIconHtml(ev.kind) +
      `<span class="event-text">${esc(text)}</span>` +
      `<span class="event-time">${esc(ago(ev.ts))}</span>` +
    `</div>`;
  }).join('');
}

function renderModes(force = false) {
  const modes = (state.data && state.data.modes) || [];
  if (!modes.length) { return; }
  if (!modes.some((m) => m.key === state.reportMode)) {
    state.reportMode = modes[0].key;
  }
  const snap = JSON.stringify([state.reportMode, modes]);
  if (!force && snap === state.snap.modes) { return; }
  state.snap.modes = snap;

  $('#modes').innerHTML = modes.map((mode) => {
    const active = mode.key === state.reportMode;
    return `<div class="mode-card${active ? ' active' : ''}" role="button" tabindex="0" data-mode="${esc(mode.key)}" aria-pressed="${active ? 'true' : 'false'}">` +
      `<div class="m-icon">${modeIconSvg(mode.key, mode.icon)}</div>` +
      `<div class="m-name">${esc(mode.name)}</div>` +
      `<div class="m-tag">${esc(mode.tagline)}</div>` +
    `</div>`;
  }).join('');
}

async function summarize() {
  if (state.pendingTid) { toast('正在读取帖子，请稍候'); return; }
  if (!state.tid) { toast('请先在左侧选择一个帖子', true); return; }
  setRadarRightTab('workshop');
  const targetTid = state.tid;
  const button = $('#btn-summarize');
  button.disabled = true;
  $('#job-box').classList.remove('hidden');
  $('#job-status').textContent = '排队中…';
  $('#job-logs').innerHTML = '';

  const local = $('#report-local').checked;
  const payload = {
    tid: targetTid,
    mode: state.reportMode,
    provider: local ? 'local' : 'auto',
    neutral: state.neutral,
    extra: $('#extra-note').disabled ? '' : $('#extra-note').value,
    remote_cover: !local && !!state.data?.config?.image?.configured && $('#report-remote-cover').checked
  };

  try {
    const data = await api('/api/summarize', { method: 'POST', body: payload });
    $('#report-remote-cover').checked = true;
    trackJob({
      id: data.job_id,
      kind: 'summary',
      tid: targetTid,
      button,
      boxEl: $('#job-box'),
      statusEl: $('#job-status'),
      logsEl: $('#job-logs'),
      tailLimit: 8,
      onDone: (job) => {
        toast('吃瓜报告已生成');
        if (!state.active) { return; }
        if (state.tid === targetTid && !state.pendingTid && job.result?.report_id) {
          openRadarReport(job.result.report_id);
        }
        if (state.tid === targetTid) { loadThread(true).catch(() => {}); }
        refreshRadarState();
      }
    });
  } catch (err) {
    button.disabled = false;
    toast(err.message, true);
  }
}

/* ---------------------------------------------------------------- 状态同步与路由级 5s 轮询 */
function syncThreadFromState() {
  if (!state.data || !state.thread) { return; }
  const source = threadSource(state.tid);
  const thread = (source && source.thread) || (state.data.threads || []).find((t) => String(t.tid) === String(state.tid));
  if (!thread) {
    clearThread(state.tid);
    toast('该帖子存档已移除');
    return;
  }
  if (thread.first_seen !== state.thread.first_seen) {
    if (!state.pendingTid) { selectThread(state.tid, false, false); }
    return;
  }
  const now = thread.floors_now ?? thread.floor_count ?? 0;
  const pill = $('#btn-new-floors');
  pill.classList.toggle('hidden', now === state.lastCount);
  if (now > state.lastCount) {
    pill.textContent = `有 ${now - state.lastCount} 条新楼层 · 刷新`;
  } else if (now < state.lastCount) {
    pill.textContent = '楼层已变动 · 刷新';
  }
}

export async function refreshRadarState({ silent401 = false, autoSelect = true, poll = false } = {}) {
  const seq = ++state.stateSeq;
  const currentThread = state.thread;
  try {
    const since = poll && state.data?.snapshot ? '&if_snapshot=' + encodeURIComponent(state.data.snapshot) : '';
    const data = await api('/api/state?compact=1' + since, { silent401 });
    if (seq !== state.stateSeq) { return null; }
    if (data.unchanged && state.data) {
      const monitorChanged = state.data.monitor?.running !== data.monitor?.running;
      state.data.monitor = data.monitor;
      renderMonitor();
      if (state.active && monitorChanged) { renderSources(); }
      return state.data;
    }

    const nextKwKey = JSON.stringify((data.config && data.config.monitor && data.config.monitor.keywords) || []);
    const keywordsChanged = !!state.lastKeywordsKey && nextKwKey !== state.lastKeywordsKey;
    state.lastKeywordsKey = nextKwKey;

    state.data = data;
    sharedContext.radarState = data;
    if (typeof data.unread_alerts === 'number') {
      updateGlobalAlertsBadge(data.unread_alerts);
    }
    renderMonitor();
    renderStats();
    renderLlmBadge();
    if (!state.active) { return data; }
    renderSources(false);
    renderStories();
    renderEvents();
    renderModes(false);

    if (keywordsChanged && state.floors.length) {
      renderFloors();
    }

    if (!state.tid && !state.pendingTid && autoSelect) {
      const watched = (data.sources || []).find((src) => src.kind === 'thread' && src.enabled && src.thread);
      const first = watched ? watched.thread : (data.threads || [])[0];
      if (first) {
        state.initialThreadPromise = selectThread(first.tid, false, false);
      }
    } else if (currentThread === state.thread) {
      syncThreadFromState();
    } else {
      // 状态请求发出后已经切帖，下一轮按新选中的帖子重新核对。
      state.data.snapshot = '';
    }
    return data;
  } catch (err) {
    if (seq !== state.stateSeq) { return null; }
    renderMonitorPill($('#monitor-pill'), false, '监控中', '连接断开');
    updateGlobalRadarIndicator(null);
    if (!silent401 && state.active) {
      console.warn(err);
    }
    return null;
  }
}

function scheduleRefresh() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
  if (!state.active || document.hidden) { return; }
  state.pollTimer = setTimeout(async () => {
    if (!state.active || document.hidden) { return; }
    await refreshRadarState({ poll: true });
    scheduleRefresh();
  }, 5000);
}

function stopRefresh() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
}

/* ---------------------------------------------------------------- 初始化与绑定 */
export function initRadar() {
  if (state.initialized) { return; }
  state.initialized = true;

  registerModalCloseHook('modal-hot', () => {
    abortController(state.hotAbort);
    state.hotAbort = null;
    state.hotSeq += 1;
  });
  registerModalCloseHook('modal-story', () => {
    abortController(state.storyAbort);
    state.storyAbort = null;
    state.storySeq += 1;
  });
  registerModalCloseHook('modal-report', () => {
    abortController(state.reportAbort);
    state.reportAbort = null;
    state.reportSeq += 1;
  });

  $('#btn-refresh')?.addEventListener('click', (event) => {
    withBusy(event.currentTarget, async () => {
      const data = await refreshRadarState();
      if (data) { toast('已刷新监控状态'); }
      else { toast('刷新失败：无法连接服务', true); }
    });
  });

  $('#hot-close')?.addEventListener('click', () => closeModal('modal-hot'));
  $('#story-close')?.addEventListener('click', () => closeModal('modal-story'));
  $('#forum-close')?.addEventListener('click', () => closeModal('modal-forum'));
  registerModalCloseHook('modal-media', () => {
    abortController(state.mediaAbort);
    state.mediaAbort = null;
    if (state.active && parseHash().params.has('media')) {
      replaceRoute('radar', { tid: state.tid });
    }
  });
  $('#media-img').addEventListener('error', () => {
    $('#media-img').classList.add('hidden');
    $('#media-unavailable').textContent = '图片已移除或无法读取';
    $('#media-unavailable').classList.remove('hidden');
  });
  $('#media-close').addEventListener('click', () => closeModal('modal-media'));
  $('#media-prev').addEventListener('click', () => openMedia(null, state.mediaOffset - 1));
  $('#media-next').addEventListener('click', () => openMedia(null, state.mediaOffset + 1));
  $('#media-jump').addEventListener('submit', (event) => {
    event.preventDefault();
    openMedia(null, Number($('#media-number').value) - 1);
  });
  $('#modal-media').addEventListener('keydown', (event) => {
    if (event.target.matches('input') || event.metaKey || event.altKey || event.ctrlKey) { return; }
    if (event.key === 'ArrowLeft') { $('#media-prev').click(); }
    if (event.key === 'ArrowRight') { $('#media-next').click(); }
  });

  $('#radar-right-tabs')?.addEventListener('click', (event) => {
    const tab = event.target.closest('[data-rpanel]');
    if (!tab) { return; }
    setRadarRightTab(tab.dataset.rpanel);
  });

  $('#kind-seg')?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-kind]');
    if (!button) { return; }
    setAddKind(button.dataset.kind);
  });
  $('#add-id-type').addEventListener('change', () => setAddKind(state.kind));
  $('#report-local').addEventListener('change', syncReportOptions);

  $('#btn-radar-example')?.addEventListener('click', (event) => {
    const btn = event.currentTarget;
    setAddKind('thread');
    const keyInput = $('#add-key');
    if (keyInput) {
      keyInput.value = btn.dataset.example || '';
      keyInput.focus();
    }
    toast('已填入示例链接，点击「添加」即可开始体验');
  });

  $('#btn-add')?.addEventListener('click', (event) => {
    const kind = state.kind;
    const key = $('#add-key').value.trim();
    if (kind !== 'hot' && !key) {
      toast(kind === 'user' ? '请先填写贴吧用户名、内部数字 ID 或贴吧号' : '请先填写贴吧链接或吧名', true);
      return;
    }
    const payload = { kind, key: key || 'hot', interval: parseInt($('#add-interval').value, 10) };
    if (kind === 'user') { payload.id_type = $('#add-id-type').value || 'auto'; }
    if (kind === 'forum') {
      payload.auto_watch = $('#add-auto-watch').checked;
    }
    withBusy(event.currentTarget, async () => {
      try {
        await api('/api/sources', { method: 'POST', body: payload });
        $('#add-key').value = '';
        toast(kind === 'user' ? '已加入盯人监控' : '已加入监控');
        await refreshRadarState();
        if (kind === 'thread') {
          const tid = parseTid(key);
          if (tid) { delayTimers.add(() => { if (state.active) { selectThread(tid); } }, 1800); }
        }
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  $('#add-key')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { $('#btn-add')?.click(); }
  });

  $('#tabs')?.addEventListener('click', async (event) => {
    const tab = event.target.closest('[data-mode]');
    if (!tab) { return; }
    setFloorTab(tab.dataset.mode);
    try {
      await loadThread(true);
    } catch (err) {
      if (!isAbortError(err)) { toast(err.message, true); }
    }
  });

  $('#search')?.addEventListener('keydown', async function onSearch(event) {
    if (event.key !== 'Enter') { return; }
    state.q = this.value.trim();
    try {
      await loadThread(true);
    } catch (err) {
      if (!isAbortError(err)) { toast(err.message, true); }
    }
  });

  $('#btn-load-more')?.addEventListener('click', async () => {
    try {
      await loadThread(false);
    } catch (err) {
      if (!isAbortError(err)) { toast(err.message, true); }
    }
  });
  $('#btn-more-media').addEventListener('click', () => openMedia(null, state.mediaOffset));

  $('#btn-new-floors')?.addEventListener('click', async () => {
    try {
      await loadThread(true);
    } catch (err) {
      if (!isAbortError(err)) { toast(err.message, true); }
    }
  });

  $('#btn-poll')?.addEventListener('click', (event) => {
    const targetTid = state.tid;
    const source = threadSource(targetTid);
    if (!source) { toast('该帖子暂未关联监控源', true); return; }
    const reason = pollUnavailableReason(state.data.monitor, source);
    if (reason) { toast(reason, true); return; }
    withBusy(event.currentTarget, async () => {
      try {
        await api(`/api/sources/${encodeURIComponent(String(source.id))}/poll`, { method: 'POST', body: {} });
        toast('已加入抓取队列');
        delayTimers.add(() => {
          if (state.tid === targetTid && state.active) { loadThread(true).catch(() => {}); }
        }, 2500);
      } catch (err) {
        toast(err.message, true);
        if (err.status === 409) { refreshRadarState({ silent401: true }); }
      }
    });
  });

  $('#btn-delete-thread')?.addEventListener('click', async (event) => {
    if (!state.tid) { return; }
    const targetTid = state.tid;
    const ok = await confirmDialog({
      title: '删除本帖存档',
      message: `确定彻底删除帖子 #${targetTid} 的所有已抓楼层与关联报告？此操作不可撤销。`,
      confirmText: '确认删除',
      danger: true
    });
    if (!ok) { return; }
    await withBusy(event.currentTarget, async () => {
      try {
        await api(`/api/threads/${encodeURIComponent(String(targetTid))}`, { method: 'DELETE' });
        toast('已删除帖子存档');
        clearThread(targetTid);
        await refreshRadarState({ autoSelect: false });
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  $('#neutral')?.addEventListener('change', function onNeutral() { state.neutral = this.checked; });
  $('#btn-summarize')?.addEventListener('click', summarize);
  $('#btn-vision')?.addEventListener('click', runVision);
  $('#btn-build-stories')?.addEventListener('click', (event) => buildStories(event.currentTarget));
  $('#story-summarize')?.addEventListener('click', storySummarize);
  $('#btn-forum')?.addEventListener('click', openForum);
  $('#btn-import').addEventListener('click', (event) => withBusy(event.currentTarget, importFloors));
  $('#radar-import-file').addEventListener('change', () => { $('#radar-import-result').textContent = ''; });
  $('#forum-start')?.addEventListener('click', startForum);

  bindActivate($('#modes'), '[data-mode]', (card) => {
    state.reportMode = card.dataset.mode;
    state.snap.modes = '';
    syncSegmented('#modes', '.mode-card', state.reportMode, 'mode', 'aria-pressed');
  });

  const handleReportClick = (item) => openRadarReport(item.dataset.report);
  bindActivate($('#report-list'), '[data-report]', handleReportClick);
  bindActivate($('#story-report-list'), '[data-report]', handleReportClick);
  bindActivate($('#story-list'), '[data-story]', (item) => openStory(item.dataset.story));
  bindActivate($('#story-threads'), '[data-tid]', (row) => {
    closeModal('modal-story');
    selectThread(parseInt(row.dataset.tid, 10));
  });

  bindActivate($('#events'), '[data-tid], [data-alert-jump], [data-ext-tid]', (item) => {
    if (item.dataset.tid) {
      selectThread(parseInt(item.dataset.tid, 10));
    } else if (item.dataset.alertJump) {
      navigate('alerts');
    } else if (item.dataset.extTid) {
      const url = safeHttpUrl(`https://tieba.baidu.com/p/${encodeURIComponent(item.dataset.extTid)}`);
      if (url !== '#') {
        const win = window.open(url, '_blank', 'noopener,noreferrer');
        if (!win) {
          toast(`原帖暂未入本地存档：${url}`);
        }
      }
    }
  });

  document.addEventListener('visibilitychange', async () => {
    if (!state.active) { return; }
    if (document.hidden) {
      stopRefresh();
    } else {
      await refreshRadarState();
      scheduleRefresh();
    }
  });

  setAddKind(state.kind);
  setFloorTab(state.mode);
  bindSources();
  bindFloors();
}

export async function activateRadar(params) {
  state.active = true;
  const actSeq = ++state.activateSeq;
  state.initialThreadPromise = null;
  document.title = (state.thread && state.thread.title)
    ? `${state.thread.title} · 瓜田雷达 · 贴吧工具箱`
    : '瓜田雷达 · 贴吧工具箱';

  const requested = parseTid(params.get('tid') || '');
  await refreshRadarState({ autoSelect: !requested });
  if (!state.active || actSeq !== state.activateSeq) { return; }

  if (requested) { state.initialThreadPromise = selectThread(requested); }
  showPane($('#radar-panes'), state.pendingTid || state.tid ? 'thread' : 'sources');
  if (params.has('hot')) { openHot(); }
  if (params.has('story')) { openStory(params.get('story')); }
  if (params.has('media')) {
    const mediaId = params.get('media');
    const target = state.pendingTid ?? state.tid;
    (state.initialThreadPromise || Promise.resolve(true)).then(async (loaded) => {
      if (!loaded || !state.active || actSeq !== state.activateSeq || state.tid !== target) { return; }
      await openMedia(mediaId);
    }).catch(() => {});
  }
  scheduleRefresh();
}

export function deactivateRadar() {
  state.active = false;
  state.activateSeq += 1;
  state.stateSeq += 1;
  stopRefresh();
  delayTimers.clear();

  closeModal('modal-story');
  closeModal('modal-forum');
  abortController(state.mediaAbort);
  state.mediaAbort = null;
  closeModal('modal-media');
  closeModal('modal-report');
  closeModal('modal-hot');

  cancelThreadLoad();

  abortController(state.storyAbort);
  state.storyAbort = null;
  state.storySeq += 1;

  abortController(state.reportAbort);
  state.reportAbort = null;
  state.reportSeq += 1;

  abortController(state.hotAbort);
  state.hotAbort = null;
  state.hotSeq += 1;
}
