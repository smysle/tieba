/* 贴吧工具箱 · 福利抽奖与公证核验中心 */
import {
  $, api, esc, safeHttpUrl, fmtIso, copyText, toast,
  trackJob, openReportModal, closeModal, bindActivate, splitTokens,
  makeAbortController, abortController, isAbortError, withBusy, syncSegmented, sharedContext, replaceRoute
} from './core.js';

const RECORD_BATCH = 24;
const RECORD_PAGE = 200;
const ROUND_BATCH = 12;
const searchText = new WeakMap();

const state = {
  active: false,
  activeTab: 'records', // 'records' | 'run' | 'verify'
  runMode: 'draw', // 'draw' | 'round'
  pageChoices: {
    draw: { mode: 'prefix', count: '0', range: '' },
    round: { mode: 'prefix', count: '0', range: '' }
  },
  verifyMode: 'saved', // 'saved' | 'offline'
  verifySeq: 0,
  verifyAbort: null,
  verifyButton: null,
  campaigns: [],
  loadedCampaignId: '',
  campaignSeq: 0,
  pendingRuns: new Map(),
  draws: [],
  recordLimit: RECORD_BATCH,
  recordIds: new Set(),
  recordOffset: 0,
  recordPage: false,
  verifyOptionsDirty: true,
  totalRecords: 0,
  totalCampaigns: 0,
  totalDraws: 0,
  roundLimits: new Map(),
  detailMatches: true,
  detailPending: false,
  selectedDrawId: '',
  selectedDraw: null,
  recordsAbort: null,
  recordsSeq: 0,
  detailAbort: null,
  detailSeq: 0,
  activateSeq: 0,
  initialized: false
};

function formatDrawTitle(d) {
  if (!d) { return '贴吧抽奖'; }
  if (d.title) { return d.title; }
  const prizesText = (d.prizes || []).map((p) => `${p.name}×${p.count}`).join(' / ');
  return prizesText || d.prize_name || d.draw_id || d.id || '贴吧抽奖';
}

/* ---------------------------------------------------------------- 标签切换 */
function setLotteryTab(tab, { fromRoute = false, draw = '' } = {}) {
  const valid = ['records', 'run', 'verify'].includes(tab) ? tab : 'records';
  if (!fromRoute) {
    state.activateSeq += 1;
    state.campaignSeq += 1;
    replaceRoute('lottery', { tab: valid, draw });
  }
  if (state.activeTab === 'verify' && valid !== 'verify') { clearVerifyResult(); }
  state.activeTab = valid;
  syncSegmented('#lot-tabs', '.tab-pill', valid, 'tab', 'aria-selected');
  ['records', 'run', 'verify'].forEach((name) => {
    $(`#lot-panel-${name}`)?.classList.toggle('hidden', name !== valid);
  });
  return valid;
}

function pageChoice() {
  const saved = state.pageChoices[state.runMode];
  return {
    mode: $('#lot-pages-mode')?.value || saved.mode,
    count: $('#lot-pages').value || '0',
    range: $('#lot-page-range')?.value ?? saved.range
  };
}

function syncPageFields() {
  const useRange = pageChoice().mode === 'range';
  const count = $('#lot-pages');
  const range = $('#lot-page-range');
  count.disabled = useRange;
  count.closest?.('label')?.classList.toggle('hidden', useRange && !!range);
  if (range) {
    range.disabled = !useRange;
    range.required = useRange;
    range.closest?.('label')?.classList.toggle('hidden', !useRange);
  }
}

function restorePageChoice() {
  const saved = state.pageChoices[state.runMode];
  if ($('#lot-pages-mode')) { $('#lot-pages-mode').value = saved.mode; }
  $('#lot-pages').value = saved.count;
  if ($('#lot-page-range')) { $('#lot-page-range').value = saved.range; }
  syncPageFields();
}

function setRunMode(mode) {
  const next = mode === 'round' ? 'round' : 'draw';
  if (next === 'draw') { state.campaignSeq += 1; }
  if (next !== state.runMode) {
    state.pageChoices[state.runMode] = pageChoice();
    state.runMode = next;
    restorePageChoice();
  } else {
    syncPageFields();
  }
  syncSegmented('#lot-run-mode', '.seg-mini-btn', state.runMode, 'mode', 'aria-pressed');
  $('#lot-fields-draw')?.classList.toggle('hidden', state.runMode !== 'draw');
  $('#lot-fields-round')?.classList.toggle('hidden', state.runMode !== 'round');
  $('#lot-allow-repeat').disabled = state.runMode === 'round';
}

function setVerifyMode(mode) {
  if (mode !== state.verifyMode) { clearVerifyResult(); }
  state.verifyMode = mode === 'offline' ? 'offline' : 'saved';
  syncSegmented('#lot-verify-mode', '.seg-mini-btn', state.verifyMode, 'mode', 'aria-pressed');
  $('#lot-verify-saved-form')?.classList.toggle('hidden', state.verifyMode !== 'saved');
  $('#lot-verify-offline-form')?.classList.toggle('hidden', state.verifyMode !== 'offline');
}

/* ---------------------------------------------------------------- 记录列表与分轮活动 */
function recordQuery() {
  const value = ($('#lot-record-search')?.value || '').normalize('NFKC').trim().toLowerCase();
  const post = value.match(/^(?:(?:https?:\/\/)?(?:\w+\.)?tieba\.baidu\.com\/p\/|#)(\d+)(?:[/?#].*)?$/);
  return post ? post[1] : value;
}

function recordMatches(record, terms) {
  let text = searchText.get(record);
  if (text === undefined) {
    text = [
      record.tid, record.title, record.name, record.prize, record.prize_name,
      record.id, record.campaign_id, ...(record.prize_names || []),
      ...(record.prizes || []).map((p) => typeof p === 'string' ? p : p.name)
    ].join(' ').normalize('NFKC').toLowerCase();
    searchText.set(record, text);
  }
  return terms.every((term) => text.includes(term));
}

function moreRecordsAvailable() {
  return state.recordOffset < Math.max(state.totalCampaigns, state.totalDraws);
}

function includesRound(campaigns, drawId) {
  if (!drawId.startsWith('campaign:')) { return false; }
  const campaignId = drawId.split('/')[0];
  const camp = campaigns.find((item) => (item.campaign_id || item.id) === campaignId);
  return !!camp?.rounds?.some((r) => (typeof r === 'string' ? r : r.draw_id || r.id) === drawId);
}

function restoreSelectedDetail() {
  if (state.activeTab === 'records' && state.detailMatches && !state.selectedDraw && !state.detailPending) {
    return openDrawDetail(state.selectedDrawId);
  }
}

function renderRecords() {
  const query = recordQuery();
  const terms = query.split(/\s+/);
  const filter = (items) => query ? items.filter((item) => recordMatches(item, terms)) : items;
  const campaigns = filter(state.campaigns);
  const draws = filter(state.draws);
  const total = state.totalCampaigns + state.totalDraws;
  const found = query || !moreRecordsAvailable() ? campaigns.length + draws.length : total;
  const shownCamps = campaigns.slice(0, state.recordLimit);
  const shownDraws = draws.slice(0, state.recordLimit);
  const shown = shownCamps.length + shownDraws.length;
  const pending = moreRecordsAvailable() && (!!query || state.recordLimit > state.recordOffset);
  const more = $('#lot-record-more');
  const clear = $('#lot-record-clear');
  const count = $('#lot-record-count');
  const badge = $('#lot-total-badge');
  if (badge) { badge.textContent = String(state.totalRecords) + ' 条'; }
  if (clear) { clear.classList.toggle('hidden', !query); }
  if (more) {
    more.classList.toggle('hidden', shown >= found && !pending);
    more.disabled = !!state.recordPage;
  }
  if (count) {
    if (pending && state.recordPage) {
      count.textContent = query ? '正在搜索全部历史记录…' : '正在加载更多记录…';
    } else if (pending) {
      count.textContent = '历史记录尚未加载完，点击加载更多继续';
    } else if (query && !found) {
      count.textContent = '未找到匹配的活动或开奖记录';
    } else {
      count.textContent = total ? '已显示 ' + shown + ' / ' + found + ' 项' : '';
    }
  }
  $('#lot-records-empty')?.classList.toggle('hidden', total > 0);
  $('#lot-campaigns-card')?.classList.toggle('hidden', !shownCamps.length);
  $('#lot-draws-card')?.classList.toggle('hidden', !shownDraws.length);
  state.detailMatches = !query || draws.some((d) => (d.draw_id || d.id) === state.selectedDrawId) ||
    includesRound(campaigns, state.selectedDrawId);
  $('#lot-detail')?.classList.toggle('hidden', !state.detailMatches || !state.selectedDraw);
  renderCampaigns(shownCamps);
  renderDrawsList(shownDraws);
}

function renderCampaigns(list = state.campaigns) {
  const box = $('#lot-campaigns');
  const empty = $('#lot-campaigns-empty');
  if (!box || !empty) { return; }

  empty.classList.toggle('hidden', list.length > 0);
  if (!list.length) {
    box.innerHTML = '';
    return;
  }

  box.innerHTML = list.map((camp) => {
    const cid = camp.campaign_id || camp.id || '';
    const title = camp.title || camp.prize || cid || '分轮活动';
    const total = Number(camp.total) || 0;
    const drawn = Number(camp.drawn ?? camp.drawn_total) || 0;
    const hasTarget = total > 0;
    const remaining = hasTarget ? Math.max(0, Number(camp.remaining ?? (total - drawn))) : 0;
    const rounds = camp.rounds || [];
    const roundLimit = state.roundLimits.get(cid) || ROUND_BATCH;
    const earlier = rounds.length > roundLimit
      ? `<button class="round-chip" type="button" data-earlier-rounds="${esc(cid)}">更早轮次</button>` : '';
    const roundBtns = earlier + rounds.slice(-roundLimit).map((r) => {
      const rid = typeof r === 'string' ? r : (r.draw_id || r.id || '');
      const rno = typeof r === 'object' ? (r.round || '?') : '?';
      return `<button class="round-chip" type="button" data-open-draw="${esc(rid)}" aria-current="${rid === state.selectedDrawId}">第 ${esc(rno)} 轮</button>`;
    }).join('');
    const finished = !!(camp.finished || (hasTarget && remaining <= 0));
    const maxVal = hasTarget ? total : Math.max(1, drawn);
    const safeDrawn = Math.min(maxVal, Math.max(0, drawn)) || 0;

    return `<div class="campaign-card">` +
      `<div class="campaign-top">` +
        `<div>` +
          `<div class="campaign-title">${esc(title)}</div>` +
          `<div class="campaign-meta">${camp.tid ? `原帖 #${esc(camp.tid)} · ` : ''}已抽 ${esc(drawn)}${hasTarget ? ` / 目标 ${esc(total)}` : ' 人'}${camp.per_round ? ` · 每轮 ${esc(camp.per_round)} 人` : ''}</div>` +
        `</div>` +
        `<span class="badge ${finished ? 'tone-mint' : ''}">${finished ? '已抽满' : (hasTarget ? `余 ${esc(remaining)}` : `${rounds.length} 轮`)}</span>` +
      `</div>` +
      (hasTarget ? `<progress class="campaign-progress" value="${safeDrawn}" max="${maxVal}"></progress>` : '') +
      (roundBtns ? `<div class="campaign-rounds">${roundBtns}</div>` : '') +
      `<div class="campaign-foot">` +
        `<button class="btn ${finished ? 'ghost' : 'accent'} small" type="button" data-continue-camp="${esc(cid)}">` +
          `${finished ? '查看/加抽一轮' : '继续下一轮 ▸'}</button>` +
      `</div>` +
    `</div>`;
  }).join('');
}

function renderDrawsList(list = state.draws) {
  const box = $('#lot-draws');
  const empty = $('#lot-draws-empty');
  if (!box || !empty) { return; }

  empty.classList.toggle('hidden', list.length > 0);
  if (!list.length) {
    box.innerHTML = '';
    return;
  }

  box.innerHTML = list.map((d) => {
    const id = d.draw_id || d.id || '';
    const isActive = id && id === state.selectedDrawId;
    const title = formatDrawTitle(d);
    const subParts = [
      d.round ? `第 ${d.round} 轮` : '单次开奖',
      d.tid ? `原帖 ${d.tid}` : '',
      d.created_at ? fmtIso(d.created_at) : '',
      d.seed ? `seed ${String(d.seed).slice(0, 10)}…` : ''
    ].filter(Boolean);
    return `<div class="draw-row${isActive ? ' active' : ''}" role="button" tabindex="0" data-draw-id="${esc(id)}">` +
      `<div class="draw-row-main">` +
        `<div class="draw-row-title">${esc(title)}</div>` +
        `<div class="draw-row-sub">${esc(subParts.join(' · '))}</div>` +
      `</div>` +
      `<div class="draw-row-right">` +
        `<span class="badge">${esc(d.winner_count ?? 0)} 人中奖</span>` +
      `</div>` +
    `</div>`;
  }).join('');
}

function getAllVerifiableDraws() {
  const out = [];
  const seen = new Set();
  (state.campaigns || []).forEach((camp) => {
    const labelBase = camp.title || camp.prize || camp.slug || camp.id || '分轮活动';
    const rounds = (camp.rounds || []).slice().reverse();
    rounds.forEach((r) => {
      const id = r.draw_id || r.id || '';
      if (!id || seen.has(id)) { return; }
      seen.add(id);
      out.push({
        id,
        title: labelBase,
        round: r.round || 0,
        winner_count: r.drawn ?? r.winner_count ?? 0,
        created_at: r.created_at || ''
      });
    });
  });
  (state.draws || []).forEach((d) => {
    const id = d.draw_id || d.id || '';
    if (!id || seen.has(id)) { return; }
    seen.add(id);
    out.push({
      id,
      title: formatDrawTitle(d),
      round: d.round || 0,
      winner_count: d.winner_count ?? 0,
      created_at: d.created_at || ''
    });
  });
  return out;
}

function populateVerifyDrawSelect() {
  const sel = $('#lot-verify-draw');
  if (!sel || !state.verifyOptionsDirty) { return; }
  const prev = sel.value;
  const draws = getAllVerifiableDraws();
  sel.innerHTML = '<option value="">— 请选择开奖记录 —</option>' +
    draws.map((d) => {
      const label = `${d.title}${d.round ? ` · 第 ${d.round} 轮` : ''} (${d.winner_count}人)`;
      return `<option value="${esc(d.id)}">${esc(label)}</option>`;
    }).join('');
  if (prev) {
    if (!draws.some((d) => d.id === prev) && moreRecordsAvailable()) {
      sel.appendChild(new Option(prev, prev));
    }
    sel.value = prev;
    if (sel.value !== prev && state.verifyMode === 'saved') { clearVerifyResult(); }
  }
  state.verifyOptionsDirty = false;
}

function mergeRecordPage(data, offset) {
  // 接口对活动和单次开奖分别应用同一 offset，跨页遇到并发新增时按 ID 去重。
  if (!offset) {
    state.recordIds.clear();
    state.campaigns = [];
    state.draws = [];
  }
  for (const kind of ['campaigns', 'draws']) {
    for (const item of data[kind] || []) {
      const id = item.id || item.draw_id || item.campaign_id;
      if (id && !state.recordIds.has(id)) {
        state.recordIds.add(id);
        state[kind].push(item);
      }
    }
  }
  state.totalCampaigns = data.total_campaigns ?? state.campaigns.length;
  state.totalDraws = data.total_draws ?? state.draws.length;
  state.totalRecords = data.total_records ?? getAllVerifiableDraws().length;
  state.recordOffset = offset + (Number(data.limit) || RECORD_PAGE);
  state.verifyOptionsDirty = true;
}

function fetchRecordPage(offset) {
  const path = '/api/lottery/records?limit=' + RECORD_PAGE + '&offset=' + offset;
  return api(path, { signal: state.recordsAbort?.signal });
}

async function loadNeededPages() {
  if (state.recordPage) { return; }
  const seq = state.recordsSeq;
  const needMore = () => moreRecordsAvailable() && (
    recordQuery() || state.activeTab === 'verify' || state.recordLimit > state.recordOffset
  );
  if (!needMore()) { return; }
  state.recordPage = true;
  renderRecords();
  try {
    while (needMore()) {
      const offset = state.recordOffset;
      const data = await fetchRecordPage(offset);
      if (seq !== state.recordsSeq) { return; }
      mergeRecordPage(data, offset);
    }
  } catch (err) {
    if (!isAbortError(err) && seq === state.recordsSeq) {
      toast('加载历史记录失败：' + err.message, true);
    }
  } finally {
    if (seq === state.recordsSeq) {
      state.recordPage = false;
      renderRecords();
      restoreSelectedDetail();
      if (state.activeTab === 'verify') { populateVerifyDrawSelect(); }
    }
  }
}

function changeRecordSearch() {
  state.recordLimit = RECORD_BATCH;
  renderRecords();
  restoreSelectedDetail();
  loadNeededPages();
}

async function loadRecords(selectDrawId = '') {
  abortController(state.recordsAbort);
  abortController(state.detailAbort);
  state.detailSeq += 1;
  state.detailPending = false;
  state.recordsAbort = makeAbortController();
  const seq = ++state.recordsSeq;
  state.recordPage = true;
  try {
    const data = await fetchRecordPage(0);
    if (seq !== state.recordsSeq) { return false; }
    mergeRecordPage(data, 0);
    state.recordPage = false;
    state.roundLimits.clear();
    if (selectDrawId && $('#lot-record-search')) {
      $('#lot-record-search').value = '';
      state.recordLimit = RECORD_BATCH;
    }
    const lastRound = state.campaigns[0]?.rounds?.slice(-1)[0];
    const firstId = data.latest_draw_id || lastRound?.draw_id || lastRound?.id || state.draws[0]?.id || '';
    const previous = state.selectedDrawId;
    const stillAvailable = moreRecordsAvailable() || state.recordIds.has(previous) ||
      includesRound(state.campaigns, previous);
    state.selectedDrawId = selectDrawId || (stillAvailable && previous) || firstId;
    state.selectedDraw = null;
    renderRecords();
    if (state.activeTab === 'verify') { populateVerifyDrawSelect(); }
    loadNeededPages();

    await restoreSelectedDetail();
    return seq === state.recordsSeq;
  } catch (err) {
    if (isAbortError(err) || seq !== state.recordsSeq) { return false; }
    state.recordPage = false;
    toast('读取抽奖记录失败：' + err.message, true);
    return false;
  }
}

/* ---------------------------------------------------------------- 抽奖详情 */
function renderDrawDetail(draw) {
  const panel = $('#lot-detail');
  if (!panel || !draw) { return; }
  panel.classList.toggle('hidden', !state.detailMatches);

  const drawId = draw.draw_id || '';
  const encId = encodeURIComponent(drawId);
  $('#lot-detail-title').textContent = formatDrawTitle(draw);

  const roundEl = $('#lot-detail-round');
  if (roundEl) {
    roundEl.classList.toggle('hidden', !draw.round);
    if (draw.round) { roundEl.textContent = `第 ${draw.round} 轮`; }
  }

  const tidUrl = draw.tid ? safeHttpUrl(`https://tieba.baidu.com/p/${encodeURIComponent(String(draw.tid))}`) : '#';
  const successful = draw.collection?.successful_pages;
  const effective = draw.effective_pages || (Array.isArray(successful) ? successful.join(',') : '未知');
  const subParts = [
    drawId ? `记录 ID：${drawId}` : '',
    draw.tid ? `原帖：${draw.tid}` : '',
    draw.collection?.mode === 'full' ? `全量 ${draw.collection.total_pages} 页` : '',
    draw.collection?.mode === 'range'
      ? `指定范围 ${draw.collection.pages}，实际页码 ${effective}（共 ${draw.collection.total_pages} 页）`
      : '',
    draw.verify_unavailable_reason || '',
    draw.created_at ? `开奖时间：${fmtIso(draw.created_at)}` : ''
  ].filter(Boolean);
  $('#lot-detail-sub').innerHTML = esc(subParts.join(' · ')) +
    (tidUrl !== '#' ? ` · <a href="${esc(tidUrl)}" target="_blank" rel="noreferrer">打开原帖 ↗</a>` : '');

  // 统计 chips
  const st = draw.stats || {};
  const winners = draw.winners || [];
  const backup = draw.backup || [];
  const chips = [
    ['中奖', `${winners.length} 人`],
    ['候补', `${backup.length} 人`],
    st.unique_users !== undefined ? ['去重参与', `${st.unique_users} 人`] : null,
    st.total_replies !== undefined ? ['抓到回复', `${st.total_replies} 条`] : null,
    draw.shortfall ? ['名额缺口', `${draw.shortfall} 人`] : null
  ].filter(Boolean);
  $('#lot-detail-stats').innerHTML = chips.map(([k, v]) =>
    `<span class="meta-chip">${esc(k)} <b>${esc(v)}</b></span>`
  ).join('');

  // 公示页与 CSV 链接
  const reportUrl = `/api/lottery/draw/report?id=${encId}`;
  const viewReportBtn = $('#lot-btn-view-report');
  const verifyBtn = $('#lot-btn-go-verify');
  if (verifyBtn) {
    verifyBtn.disabled = draw.can_verify === false;
    verifyBtn.title = draw.verify_unavailable_reason || '';
  }
  const openReportLink = $('#lot-btn-open-report');
  if (viewReportBtn) { viewReportBtn.disabled = draw.has_report_html === false; }
  if (openReportLink) {
    openReportLink.href = reportUrl;
    openReportLink.classList.toggle('hidden', draw.has_report_html === false);
  }

  const csvKinds = ['winners', 'backup', 'participants', 'all'];
  csvKinds.forEach((kind) => {
    const link = $(`#lot-csv-${kind}`);
    if (link) {
      if (kind === 'all') {
        link.classList.toggle('hidden', !draw.campaign_id);
      }
      link.href = `/api/lottery/draw/csv?id=${encId}&kind=${encodeURIComponent(kind)}`;
      link.download = `${drawId.replace(/[^A-Za-z0-9._-]/g, '_')}-${kind}.csv`;
    }
  });

  // 公证指纹区
  const proofs = [
    ['算法版本', draw.algorithm],
    ['随机种子 (seed)', draw.seed],
    ['输入指纹 (input_sha256)', draw.input_sha256],
    ['名单指纹 (pool_sha256)', draw.pool_sha256],
    ['结果指纹 (result_sha256)', draw.result_sha256]
  ].filter(([, v]) => v);
  $('#lot-detail-proof').innerHTML = proofs.map(([k, v]) =>
    `<div class="proof-cell" role="button" tabindex="0" data-copy-proof="${esc(v)}" title="点按复制 ${esc(k)}">` +
      `<span>${esc(k)}</span><code>${esc(v)}</code>` +
    `</div>`
  ).join('');

  // 中奖名单表
  const tbody = $('#lot-winners-tbody');
  if (tbody) {
    if (!winners.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="muted">本场暂无中奖者。</td></tr>';
    } else {
      tbody.innerHTML = winners.map((w, idx) => {
        const username = String(w.user_name || '').trim();
        const nickname = String(w.nickname || '').trim();
        const display = String(w.display || '').trim() || nickname || username || '匿名吧友';
        const hasUsername = display === username || display.endsWith(`（${username}）`) || display.endsWith(`(${username})`);
        const subName = username && nickname && nickname !== username && !hasUsername
          ? `<span class="muted small"> (${esc(username)})</span>` : '';
        const code = w.verify_code || w.masked_code || '—';
        const copyCode = w.verify_code || '';
        return `<tr>` +
          `<td class="num">${esc(w.seq ?? (idx + 1))}</td>` +
          `<td>${esc(w.prize || '奖品')}</td>` +
          `<td class="num">#${esc(w.floor ?? '?')}</td>` +
          `<td><strong>${esc(display)}</strong>${subName}</td>` +
          `<td class="code-cell">${esc(code)}</td>` +
          `<td>` +
            (draw.can_verify === false ? '请离线核验' : copyCode
              ? `<button class="chip-btn" type="button" data-verify-row-code="${esc(copyCode)}">核验 ▸</button>`
              : `<button class="chip-btn" type="button" data-verify-row-code="">复核本场</button>`) +
          `</td>` +
        `</tr>`;
      }).join('');
    }
  }

  // 候补名单（候补无个人核验码，保持 4 列表头对齐）
  const backupSec = $('#lot-backup-section');
  const backupBody = $('#lot-backup-tbody');
  if (backupSec && backupBody) {
    backupSec.classList.toggle('hidden', !backup.length);
    backupBody.innerHTML = backup.map((b, idx) => {
      const display = b.display || b.nickname || b.user_name || '匿名吧友';
      return `<tr>` +
        `<td class="num">${idx + 1}</td>` +
        `<td class="num">#${esc(b.floor ?? '?')}</td>` +
        `<td>${esc(display)}</td>` +
        `<td class="code-cell">—</td>` +
      `</tr>`;
    }).join('');
  }

  if ($('#lot-tieba-post')) {
    $('#lot-tieba-post').value = draw.tieba_post || '';
  }
}

async function openDrawDetail(drawId, selected = false) {
  if (!drawId) { return; }
  abortController(state.detailAbort);
  const ctrl = makeAbortController();
  state.detailAbort = ctrl;
  const seq = ++state.detailSeq;
  state.detailPending = true;

  if (state.selectedDrawId !== drawId) {
    state.selectedDraw = null;
    $('#lot-detail')?.classList.add('hidden');
    state.detailMatches = true;
  }
  state.selectedDrawId = drawId;
  for (const button of $('#lot-campaigns')?.querySelectorAll('[data-open-draw]') || []) {
    button.setAttribute('aria-current', String(button.dataset.openDraw === drawId));
  }
  for (const row of $('#lot-draws')?.querySelectorAll('.draw-row') || []) {
    row.classList.toggle('active', row.dataset.drawId === drawId);
  }
  try {
    const data = await api(`/api/lottery/draw?id=${encodeURIComponent(drawId)}`, {
      signal: ctrl ? ctrl.signal : undefined
    });
    if (seq !== state.detailSeq) { return; }
    if (data.draw) {
      state.selectedDraw = data.draw;
      renderDrawDetail(data.draw);
      if (selected && state.activeTab === 'records' && state.detailMatches) {
        replaceRoute('lottery', { tab: 'records', draw: drawId });
      }
    }
  } catch (err) {
    if (isAbortError(err) || seq !== state.detailSeq) { return; }
    toast(`读取开奖详情失败：${err.message}`, true);
  } finally {
    if (seq === state.detailSeq) { state.detailPending = false; }
  }
}

async function prefillContinueCampaign(campaignId) {
  const seq = ++state.campaignSeq;
  state.loadedCampaignId = '';
  if (!campaignId) { return; }
  try {
    const { campaign: camp } = await api('/api/lottery/campaign?id=' + encodeURIComponent(campaignId));
    if (seq !== state.campaignSeq) { return; }
    if (!camp?.options || camp.settings_error) {
      toast(camp?.settings_error || '无法获取活动筛选条件，请刷新后重试', true);
      return;
    }
    setLotteryTab('run');
    setRunMode('round');
    $('#lot-campaign-id').value = campaignId;
    $('#lot-tid').value = camp.tid || '';
    $('#lot-prize-name').value = camp.prize || '';
    $('#lot-total').value = camp.total ?? 0;
    $('#lot-per-round').value = camp.per_round ?? 20;
    $('#lot-backup').value = camp.backup ?? 5;
    $('#lot-seed').value = '';
    const opts = camp.options;
    $('#lot-floor-range').value = opts.floor_range?.join('-') || '';
    $('#lot-keyword').value = opts.require_keyword ?? '';
    $('#lot-min-length').value = opts.min_length ?? 0;
    $('#lot-blacklist').value = (opts.blacklist || []).join('\n');
    $('#lot-exclude-op').checked = opts.exclude_op ?? true;
    $('#lot-weight-replies').checked = !!opts.weight_by_replies;
    $('#lot-delay').step = 'any';
    $('#lot-delay').value = Math.max(0.3, Math.min(5, camp.delay ?? 0.5));

    // 数字框始终表示前 N 页，单一指定页也保留在独立的页段框中。
    const pages = camp.pages || '';
    const prefix = /^1-(\d+)$/.exec(pages);
    state.pageChoices.round = {
      mode: pages && !prefix ? 'range' : 'prefix',
      count: prefix ? prefix[1] : '0',
      range: prefix ? '' : pages
    };
    restorePageChoice();
    state.loadedCampaignId = campaignId;
    toast('已载入活动配置，确认参数后即可续抽下一轮');
    $('#lot-run-btn')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  } catch (err) {
    if (seq === state.campaignSeq) { toast('读取活动配置失败：' + err.message, true); }
  }
}

function pendingRequest(payload) {
  // 只有收到任务成功回执才释放请求 ID，网络错误、轮询超时及刷新后仍能原样重试。
  const key = 'lottery:pending:' + JSON.stringify(payload);
  let id = state.pendingRuns.get(key);
  try { id = id || sessionStorage.getItem(key); } catch { /* 当前页仍可重试 */ }
  if (!id) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    id = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  }
  state.pendingRuns.set(key, id);
  try { sessionStorage.setItem(key, id); } catch { /* 当前页仍可重试 */ }
  return { id, complete() {
    state.pendingRuns.delete(key);
    try { sessionStorage.removeItem(key); } catch { /* 当前页已清除 */ }
  } };
}

/* ---------------------------------------------------------------- 新建 / 续抽提交 */
async function submitLotteryRun() {
  const tid = ($('#lot-tid')?.value || '').trim();
  if (!tid) {
    toast('请先填写贴吧帖子链接或 TID', true);
    return;
  }

  const choice = pageChoice();
  const pages = choice.mode === 'range' ? choice.range.trim() : Number(choice.count);
  if (choice.mode === 'range' && (!pages || pages === '0')) {
    toast('请填写指定页段，例如 2,4-6', true);
    return;
  }
  if (choice.mode === 'prefix' && (!Number.isInteger(pages) || pages < 0 || pages > 200)) {
    toast('前 N 页须为 0 至 200 的整数，0 表示自动全量', true);
    return;
  }
  const payload = {
    mode: state.runMode,
    tid,
    backup: Number($('#lot-backup').value),
    exclude_op: $('#lot-exclude-op').checked,
    weight_by_replies: $('#lot-weight-replies').checked,
    floor_range: $('#lot-floor-range').value.trim(),
    require_keyword: $('#lot-keyword').value.trim(),
    min_length: Number($('#lot-min-length').value),
    pages,
    blacklist: splitTokens($('#lot-blacklist').value, { sep: /[\n\r,，]+/, dedupe: true })
  };

  if (state.runMode === 'draw') {
    const prizes = splitTokens($('#lot-prizes')?.value || '', { sep: /[\n\r,，]+/, dedupe: false });
    if (!prizes.length) {
      toast('请至少填写一个奖项（格式：名称=数量）', true);
      return;
    }
    payload.prizes = prizes;
    payload.allow_repeat = $('#lot-allow-repeat').checked;
  } else {
    const campId = $('#lot-campaign-id').value.trim();
    if (campId && state.loadedCampaignId !== campId) {
      await prefillContinueCampaign(campId);
      return;
    }
    payload.prize_name = $('#lot-prize-name').value.trim() || '福利奖品';
    payload.total = Number($('#lot-total').value);
    payload.per_round = Number($('#lot-per-round').value);
    if (campId) { payload.campaign_id = campId; }
    else { payload.create_new = true; }
  }

  const delay = parseFloat($('#lot-delay')?.value || '');
  if (Number.isFinite(delay) && delay >= 0) { payload.delay = delay; }
  const seed = ($('#lot-seed')?.value || '').trim();
  if (seed) { payload.seed = seed; }
  const request = pendingRequest(payload);
  payload.request_id = request.id;

  const btn = $('#lot-run-btn');
  const submitView = state.activateSeq;
  if (btn) { btn.disabled = true; }
  try {
    const data = await api('/api/lottery/run', { method: 'POST', body: payload });
    trackJob({
      id: data.job_id,
      kind: 'lottery',
      button: btn,
      boxEl: $('#lot-job-box'),
      statusEl: $('#lot-job-status'),
      logsEl: $('#lot-job-logs'),
      tailLimit: 12,
      onDone: async (job) => {
        request.complete();
        const res = job.result || {};
        toast('公证开奖已完成');
        if (!state.active) { return; }
        const follow = state.activeTab === 'run' && state.activateSeq === submitView;
        if (follow) { setLotteryTab('records', { draw: res.draw_id }); }
        const loaded = await loadRecords(follow ? res.draw_id : '');
        if (loaded && follow && state.activeTab === 'records' && state.selectedDrawId === res.draw_id) {
          $('#lot-detail')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
      }
    });
  } catch (err) {
    if (btn) { btn.disabled = false; }
    toast(err.message, true);
  }
}

/* ---------------------------------------------------------------- 凭码 / 凭证核验 */
function renderVerifyResult(data) {
  const box = $('#lot-verify-result');
  if (!box) { return; }
  box.classList.remove('hidden');

  const passed = !!data.passed;
  const checks = data.checks || [];
  const metaParts = [
    data.algorithm ? `算法：${data.algorithm}` : '',
    data.seed ? `种子：${data.seed}` : '',
    data.winner_count !== undefined ? `中奖人数：${data.winner_count}` : '',
    data.result_sha256 ? `结果指纹：${String(data.result_sha256).slice(0, 16)}…` : ''
  ].filter(Boolean);

  let codeBanner = '';
  if (data.code_match !== undefined && data.code_match !== null) {
    const cm = data.code_match;
    const matched = passed && (typeof cm === 'object' ? cm.matched !== false && cm.found !== false : !!cm);
    if (matched) {
      const winner = (typeof cm === 'object' && (cm.winner || cm)) || {};
      const name = winner.display || winner.nickname || winner.user_name || '';
      const detail = [
        winner.prize ? `奖项：${winner.prize}` : '',
        winner.floor ? `楼层：#${winner.floor}` : '',
        name ? `用户：${name}` : '',
        winner.seq ? `序号：#${winner.seq}` : ''
      ].filter(Boolean).join(' · ');
      codeBanner = `<div class="code-match-box">` +
        `<strong><svg class="svg-icon verify-hit-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><circle cx="12" cy="12" r="9"></circle><path d="M8.5 12.5l2.4 2.4 4.8-5.2"></path></svg>核验码命中有效中奖记录</strong>` +
        (detail ? `<div class="small">${esc(detail)}</div>` : '') +
      `</div>`;
    } else {
      const msg = (typeof cm === 'object' && (cm.message || cm.detail || cm.error)) || '未在该场中奖名单中匹配到此核验码。';
      codeBanner = `<div class="code-match-box miss"><strong>未匹配到核验码</strong> · ${esc(msg)}</div>`;
    }
  }

  const checkHtml = checks.map((c) => {
    if (c.passed === null) {
      return `<div class="check-row-item"><span class="check-icon">—</span>` +
        `<span class="check-name">${esc(c.name)}</span><span class="check-detail">${esc(c.detail)}</span></div>`;
    }
    const ok = !!c.passed;
    return `<div class="check-row-item">` +
      `<span class="check-icon ${ok ? 'pass' : 'fail'}">${ok ? '✓' : '✕'}</span>` +
      `<span class="check-name">${esc(c.name || '校验项')}</span>` +
      `<span class="check-detail">${esc(c.detail || (ok ? '通过' : '不一致'))}</span>` +
    `</div>`;
  }).join('');

  box.innerHTML =
    `<div class="verify-banner ${passed ? 'pass' : 'fail'}">` +
      `<span>${passed ? '✓ 抽奖重放与指纹校验通过' : '✕ 复核未通过：存在校验项不一致'}</span>` +
      `<span class="small">${esc(metaParts.join(' · '))}</span>` +
    `</div>` +
    codeBanner +
    `<div class="check-list">${checkHtml}</div>`;
}

function clearVerifyResult() {
  state.verifySeq += 1;
  abortController(state.verifyAbort);
  state.verifyAbort = null;
  if (state.verifyButton) { state.verifyButton.disabled = false; }
  state.verifyButton = null;
  const box = $('#lot-verify-result');
  if (box) {
    box.innerHTML = '';
    box.classList.add('hidden');
  }
}

async function runVerify(mode) {
  clearVerifyResult();
  const seq = state.verifySeq;
  const saved = mode === 'saved';
  const fields = saved
    ? [$('#lot-verify-draw'), $('#lot-verify-code')]
    : [$('#lot-verify-proof'), $('#lot-verify-offline-code'), $('#lot-verify-jsonl')];
  const inputs = fields.map((field) => field.value);
  const [source, code, jsonl] = inputs.map((value) => value.trim());
  if (!source) {
    toast(saved ? '请先选择要核验的开奖记录' : '请先粘贴 proof.json 内容', true);
    fields[0].focus();
    return;
  }
  const payload = {};
  if (saved) {
    payload.draw_id = source;
  } else {
    if (!jsonl) {
      toast('请粘贴原始 replies.jsonl 内容（离线复核必填）', true);
      fields[2].focus();
      return;
    }
    try {
      payload.proof = JSON.parse(source);
    } catch {
      toast('proof.json 不是合法的 JSON 格式', true);
      fields[0].focus();
      return;
    }
    payload.replies_jsonl = jsonl;
  }
  if (code) { payload.code = code; }

  const current = () => seq === state.verifySeq && mode === state.verifyMode &&
    fields.every((field, index) => field.value === inputs[index]);
  const ctrl = makeAbortController();
  const button = $(saved ? '#lot-verify-saved-btn' : '#lot-verify-offline-btn');
  state.verifyAbort = ctrl;
  state.verifyButton = button;
  button.disabled = true;
  try {
    const data = await api('/api/lottery/verify', { method: 'POST', body: payload, signal: ctrl?.signal });
    if (current()) { renderVerifyResult(data); }
  } catch (err) {
    if (current() && !isAbortError(err)) { toast(err.message, true); }
  } finally {
    if (seq === state.verifySeq) {
      button.disabled = false;
      state.verifyButton = null;
      state.verifyAbort = null;
    }
  }
}

function runSavedVerify() {
  return runVerify('saved');
}

function runOfflineVerify() {
  return runVerify('offline');
}

function jumpToVerify(drawId, { code = '', fromRoute = false } = {}) {
  clearVerifyResult();
  setLotteryTab('verify', { draw: drawId, fromRoute });
  setVerifyMode('saved');
  populateVerifyDrawSelect();
  loadNeededPages();
  const sel = $('#lot-verify-draw');
  if (drawId && sel) {
    sel.value = drawId;
    if (sel.value !== drawId) {
      const opt = document.createElement('option');
      opt.value = drawId;
      opt.textContent = drawId;
      sel.appendChild(opt);
    }
    sel.value = drawId;
  }
  if ($('#lot-verify-code')) {
    $('#lot-verify-code').value = code || '';
  }
  if (drawId) { runSavedVerify(); }
}

/* ---------------------------------------------------------------- 初始化与生命周期 */
export function initLottery() {
  if (state.initialized) { return; }
  state.initialized = true;

  $('#lot-tabs')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-tab]');
    if (!btn) { return; }
    const tab = setLotteryTab(btn.dataset.tab);
    if (tab === 'verify') {
      populateVerifyDrawSelect();
      loadNeededPages();
    } else if (tab === 'records') {
      restoreSelectedDetail();
    }
  });

  $('#lot-run-mode')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-mode]');
    if (!btn) { return; }
    setRunMode(btn.dataset.mode);
  });
  $('#lot-pages-mode')?.addEventListener('change', syncPageFields);

  $('#lot-verify-mode')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-mode]');
    if (!btn) { return; }
    setVerifyMode(btn.dataset.mode);
    replaceRoute('lottery', { tab: 'verify', mode: state.verifyMode });
  });

  $('#lot-refresh-btn')?.addEventListener('click', (event) => {
    withBusy(event.currentTarget, async () => {
      const ok = await loadRecords();
      if (ok) { toast('已刷新开奖记录'); }
    });
  });

  $('#lot-record-search')?.addEventListener('input', changeRecordSearch);
  $('#lot-record-clear')?.addEventListener('click', () => {
    const search = $('#lot-record-search');
    if (search) {
      search.value = '';
      changeRecordSearch();
      search.focus();
    }
  });
  $('#lot-record-more')?.addEventListener('click', () => {
    state.recordLimit += RECORD_BATCH;
    renderRecords();
    loadNeededPages();
  });

  $('#lot-empty-go-run')?.addEventListener('click', () => {
    setLotteryTab('run');
  });

  $('#lot-empty-go-verify')?.addEventListener('click', () => {
    setLotteryTab('verify');
    setVerifyMode('offline');
  });

  $('#lot-campaigns')?.addEventListener('click', (event) => {
    const earlier = event.target.closest('[data-earlier-rounds]');
    if (earlier) {
      const id = earlier.dataset.earlierRounds;
      state.roundLimits.set(id, (state.roundLimits.get(id) || ROUND_BATCH) + ROUND_BATCH);
      renderRecords();
      return;
    }
    const roundBtn = event.target.closest('[data-open-draw]');
    if (roundBtn) {
      openDrawDetail(roundBtn.dataset.openDraw || '', true);
      return;
    }
    const contBtn = event.target.closest('[data-continue-camp]');
    if (contBtn) {
      withBusy(contBtn, () => prefillContinueCampaign(contBtn.dataset.continueCamp || ''));
    }
  });

  bindActivate($('#lot-draws'), '.draw-row', (row) => {
    openDrawDetail(row.dataset.drawId || '', true);
  });

  $('#lot-btn-copy-post')?.addEventListener('click', () => {
    const text = $('#lot-tieba-post')?.value || '';
    if (!text) {
      toast('当前记录暂无贴吧文案', true);
      return;
    }
    copyText(text)
      .then(() => toast('贴吧开奖文案已复制'))
      .catch(() => toast('复制失败', true));
  });

  $('#lot-btn-view-report')?.addEventListener('click', () => {
    const d = state.selectedDraw;
    if (!d || !d.draw_id) { return; }
    openReportModal({
      url: `/api/lottery/draw/report?id=${encodeURIComponent(d.draw_id)}`,
      title: `开奖公示页 · ${formatDrawTitle(d)}`,
      sub: d.seed ? `seed ${d.seed}` : ''
    });
  });

  $('#lot-btn-go-verify')?.addEventListener('click', () => {
    if (state.selectedDrawId) {
      jumpToVerify(state.selectedDrawId);
    }
  });

  bindActivate($('#lot-detail-proof'), '[data-copy-proof]', (cell) => {
    copyText(cell.dataset.copyProof || '')
      .then(() => toast('指纹已复制'))
      .catch(() => toast('复制失败', true));
  });

  $('#lot-winners-tbody')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-verify-row-code]');
    if (!btn || !state.selectedDrawId) { return; }
    jumpToVerify(state.selectedDrawId, { code: btn.dataset.verifyRowCode });
  });

  $('#lot-campaign-id')?.addEventListener('input', () => {
    state.loadedCampaignId = '';
    state.campaignSeq += 1;
  });
  $('#lot-campaign-id')?.addEventListener('change', (event) => {
    prefillContinueCampaign(event.target.value.trim());
  });

  $('#lot-run-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    submitLotteryRun();
  });

  $('#lot-verify-draw')?.addEventListener('change', (event) => {
    clearVerifyResult();
    replaceRoute('lottery', { tab: 'verify', draw: event.currentTarget.value });
  });
  for (const id of ['#lot-verify-code', '#lot-verify-proof', '#lot-verify-jsonl', '#lot-verify-offline-code']) {
    $(id)?.addEventListener('input', clearVerifyResult);
  }
  $('#lot-verify-saved-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    runSavedVerify();
  });

  $('#lot-verify-offline-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    runOfflineVerify();
  });

  setRunMode(state.runMode);
  setVerifyMode(state.verifyMode);
}

export async function activateLottery(params) {
  state.active = true;
  const actSeq = ++state.activateSeq;
  document.title = '福利抽奖与公证核验 · 贴吧工具箱';
  const tab = setLotteryTab(params.get('tab') || 'records', { fromRoute: true });
  const drawParam = params.get('draw') || '';
  const codeParam = params.get('code') || '';
  if (tab === 'verify') { setVerifyMode(drawParam ? 'saved' : params.get('mode') || state.verifyMode); }

  await loadRecords(drawParam);
  if (!state.active || actSeq !== state.activateSeq || sharedContext.activeRoute !== 'lottery') {
    return;
  }

  if (tab === 'verify' && drawParam) {
    jumpToVerify(drawParam, { code: codeParam, fromRoute: true });
  } else if (tab === 'records' && drawParam && state.selectedDraw?.draw_id === drawParam) {
    $('#lot-detail')?.scrollIntoView({ block: 'start' });
  }
}

export function deactivateLottery() {
  state.active = false;
  clearVerifyResult();
  state.campaignSeq += 1;
  closeModal('modal-report');
  state.activateSeq += 1;
  abortController(state.recordsAbort);
  state.recordsAbort = null;
  state.recordPage = false;
  state.recordsSeq += 1;
  abortController(state.detailAbort);
  state.detailAbort = null;
  state.detailPending = false;
  state.detailSeq += 1;
}
