/* 贴吧工具箱 · 用户查档结果页（极简珠光档案卡 + 引用回复流 + 导出筛选） */
import {
  $, $$, api, esc, safeHttpUrl, safeMediaSrc, formatNum, fmtTs,
  copyText, toast, navigate, makeAbortController, abortController, isAbortError,
  sharedContext, withBusy, syncSegmented, closeModal,
  downloadBlob, safeFilename, resolveVipBadge, hasVisibleVipInfo,
  resolveProfileQueryType, PROFILE_PLACEHOLDERS
} from './core.js';
import { openLegacyCardModal } from './workshop.js';

const PROFILE_SEARCH_TYPES = ['username', 'uid', 'tieba_uid', 'netease_id'];

const SEX_MALE_SVG =
  '<svg class="svg-icon sex-glyph" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<circle cx="10" cy="14" r="5"></circle>' +
    '<path d="M13.6 10.4L19 5"></path>' +
    '<path d="M15 5h4v4"></path>' +
  '</svg>';

const SEX_FEMALE_SVG =
  '<svg class="svg-icon sex-glyph" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<circle cx="12" cy="9.5" r="5"></circle>' +
    '<path d="M12 14.5V21"></path>' +
    '<path d="M9 18h6"></path>' +
  '</svg>';

const LOCK_ICON_SVG =
  '<svg class="svg-icon svg-icon-sm" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<rect x="4" y="11" width="16" height="10" rx="2.5"></rect>' +
    '<path d="M8 11V7.5a4 4 0 0 1 8 0V11"></path>' +
  '</svg>';

const SEARCH_ICON_SVG =
  '<svg class="svg-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<circle cx="11" cy="11" r="7"></circle>' +
    '<path d="M20 20l-3.6-3.6"></path>' +
  '</svg>';

const INFO_ICON_SVG =
  '<svg class="svg-icon svg-icon-sm" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
    '<circle cx="12" cy="12" r="9"></circle>' +
    '<path d="M12 16v-4M12 8h.01"></path>' +
  '</svg>';

let crownSvgSeq = 0;

function buildCrownSvg(badge) {
  const gradId = `tb-crown-gold-${++crownSvgSeq}`;
  const showLv = !!(badge && badge.showLevelTag);
  const level = badge ? badge.displayLevel : 1;
  const lvTag = showLv
    ? `<rect x="17" y="14.5" width="10" height="10" rx="2.4" fill="#dc1e26" stroke="#fff6d6" stroke-width="1.2"></rect>` +
      `<text x="22" y="21.6" text-anchor="middle" fill="#ffffff" font-size="7.8" font-weight="800" font-family="-apple-system,sans-serif">${esc(level)}</text>`
    : '';
  return (
    `<svg class="crown-badge-svg" viewBox="0 0 28 26" aria-hidden="true" focusable="false">` +
      `<defs>` +
        `<linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">` +
          `<stop offset="0%" stop-color="#fff4b8"></stop>` +
          `<stop offset="45%" stop-color="#ffc837"></stop>` +
          `<stop offset="100%" stop-color="#df7c0b"></stop>` +
        `</linearGradient>` +
      `</defs>` +
      `<path d="M3.6 18.2L2.2 7.8L8.4 13L13.5 4.2L18.6 13L24.8 7.8L23.4 18.2Z" fill="url(#${gradId})" stroke="#ffefae" stroke-width="1.1" stroke-linejoin="round"></path>` +
      `<rect x="3.4" y="17.2" width="20.2" height="4.2" rx="2" fill="#e89412" stroke="#fff2b8" stroke-width="0.9"></rect>` +
      `<circle cx="2.5" cy="7.2" r="1.7" fill="#fff5be" stroke="#df840d" stroke-width="0.8"></circle>` +
      `<circle cx="13.5" cy="3.6" r="2.0" fill="#fff5be" stroke="#df840d" stroke-width="0.8"></circle>` +
      `<circle cx="24.5" cy="7.2" r="1.7" fill="#fff5be" stroke="#df840d" stroke-width="0.8"></circle>` +
      `<circle cx="13.5" cy="13.8" r="1.8" fill="${showLv ? '#e62a2a' : '#ff8c1a'}" stroke="#fff4c4" stroke-width="0.7"></circle>` +
      lvTag +
    `</svg>`
  );
}

function fmtExact(val) {
  const n = Number(val);
  if (!Number.isFinite(n)) { return String(val || '0'); }
  return n.toLocaleString('zh-CN');
}

function splitMetricUnit(formatted) {
  const s = String(formatted || '—');
  const m = s.match(/^([0-9.,]+)(万|亿)$/);
  if (!m) { return esc(s); }
  return `${esc(m[1])}<span class="kpi-unit">${esc(m[2])}</span>`;
}

function downloadTextFile(filename, content, mime) {
  downloadBlob(new Blob([content], { type: mime }), filename);
}

function csvCell(val) {
  const raw = String(val === null || val === undefined ? '' : val);
  const safe = /^[=+\-@\t\r]/.test(raw) ? `'${raw}` : raw;
  return `"${safe.replace(/"/g, '""')}"`;
}

function emptyList() {
  return { uid: '', pn: 0, hasMore: false, loading: false, items: [], hidden: false, notice: '' };
}

function emptyPosts() {
  return {
    ...emptyList(),
    kind: 'thread',
    loadingKind: '',
    forumCounts: new Map(),
    partial: false,
    source: 'official',
    forumFilter: ''
  };
}

const state = {
  profile: null,
  searchType: 'username',
  activeTab: 'status',
  lookupAbort: null,
  lookupSeq: 0,
  pendingQuery: '',
  historyAbort: null,
  historySeq: 0,
  historyLoadedFor: '',
  postsAbort: null,
  postsSeq: 0,
  posts: emptyPosts(),
  forumsAbort: null,
  forumsSeq: 0,
  forums: emptyList(),
  initialized: false
};

function abortSubRequests() {
  abortController(state.historyAbort);
  state.historyAbort = null;
  state.historySeq += 1;

  abortController(state.postsAbort);
  state.postsAbort = null;
  state.postsSeq += 1;
  state.posts.loading = false;
  state.posts.loadingKind = '';
  const postsMoreBtn = $('#prof-posts-more');
  if (postsMoreBtn) { postsMoreBtn.disabled = false; }

  abortController(state.forumsAbort);
  state.forumsAbort = null;
  state.forumsSeq += 1;
  state.forums.loading = false;
  const forumsMoreBtn = $('#prof-forums-more');
  if (forumsMoreBtn) { forumsMoreBtn.disabled = false; }
}

function cancelLookup() {
  abortController(state.lookupAbort);
  state.lookupAbort = null;
  state.lookupSeq += 1;
  state.pendingQuery = '';
}

function cancelEditedLookup() {
  if (!state.pendingQuery) { return; }
  cancelLookup();
  document.title = '用户查档 · 贴吧工具箱';
  setProfileStatus('<p class="muted">查询条件已更改，请重新查询。</p>');
}

function resetProfileAvatar() {
  const img = $('#prof-avatar');
  const fallback = $('#prof-avatar-fallback');
  if (img) {
    img.onload = null;
    img.onerror = null;
    img.removeAttribute('src');
    img.classList.add('hidden');
  }
  if (fallback) {
    fallback.classList.remove('hidden');
  }
}

function showProfileAvatar(profile) {
  const img = $('#prof-avatar');
  const fallback = $('#prof-avatar-fallback');
  const src = safeMediaSrc(profile.avatar_url);
  if (!img || !fallback || !src) { return; }
  const update = () => {
    if (state.profile !== profile || img.getAttribute('src') !== src || !img.complete) { return; }
    const loaded = img.naturalWidth > 0;
    img.classList.toggle('hidden', !loaded);
    fallback.classList.toggle('hidden', loaded);
    img.onload = null;
    img.onerror = null;
  };
  img.onload = update;
  img.onerror = update;
  img.src = src;
  update();
}

function syncProfileTypeSeg(type) {
  const next = PROFILE_SEARCH_TYPES.includes(type) ? type : 'username';
  state.searchType = next;
  syncSegmented('#prof-type-seg', '.seg-mini-btn', next, 'type', 'aria-pressed');
  const input = $('#prof-search-input');
  if (input) {
    input.placeholder = PROFILE_PLACEHOLDERS[next];
  }
}

function syncPostKindSeg(kind) {
  const next = kind === 'reply' ? 'reply' : 'thread';
  state.posts.kind = next;
  syncSegmented('#prof-post-kind', '.seg-mini-btn', next, 'kind', 'aria-pressed');
}

function syncCollageQueueBadge() {
  const openBtn = $('#prof-btn-open-collage');
  if (!openBtn) { return; }
  const count = sharedContext.collageQueue.length;
  openBtn.classList.toggle('hidden', count === 0);
  openBtn.textContent = `打开拼图 (${count})`;
}

function setProfileStatus(html, showCard = false) {
  const statusEl = $('#prof-status');
  const cardEl = $('#prof-card');
  const analysisEl = $('#prof-analysis');
  if (statusEl) {
    statusEl.innerHTML = html;
    statusEl.classList.toggle('hidden', showCard);
  }
  if (cardEl) { cardEl.classList.toggle('hidden', !showCard); }
  if (analysisEl) { analysisEl.classList.toggle('hidden', !showCard); }
}

function syncKpiHighlight() {
  $$('#prof-kpis .kpi-item').forEach((item) => {
    const isPostsMetric = item.dataset.metric === 'posts';
    item.classList.toggle('active', isPostsMetric && state.activeTab === 'posts');
  });
}

function setActiveTab(tab) {
  state.activeTab = tab;
  syncSegmented('#prof-tabs', '.tab-pill', tab, 'tab', 'aria-selected');
  ['status', 'history', 'posts', 'forums'].forEach((name) => {
    $(`#prof-panel-${name}`)?.classList.toggle('hidden', name !== tab);
  });
  syncKpiHighlight();

  if (!state.profile) { return; }
  const curUid = String(state.profile.uid || '');
  if (!curUid && ['history', 'posts', 'forums'].includes(tab)) {
    $(`#prof-${tab}-body`).textContent = '当前资料缺少用户数字 ID，暂时无法读取该列表。';
    return;
  }
  if (tab === 'history') {
    loadHistory();
  } else if (tab === 'posts') {
    const isLoadingCurrent = state.posts.loading
      && state.posts.uid === curUid
      && state.posts.pn === 0
      && state.posts.loadingKind === state.posts.kind;
    if (!isLoadingCurrent && (state.posts.uid !== curUid || state.posts.pn === 0)) {
      loadPosts(true);
    }
  } else if (tab === 'forums') {
    const isLoadingCurrent = state.forums.loading
      && state.forums.uid === curUid
      && state.forums.pn === 0;
    if (!isLoadingCurrent && (state.forums.uid !== curUid || state.forums.pn === 0)) {
      loadForums(true);
    }
  }
}

/* ---------------------------------------------------------------- 渲染资料卡 */
function renderProfileCard(p) {
  const isNetease = p.platform === 'netease';
  const displayName = String(p.nickname || p.username || p.tieba_uid || p.uid || '未知用户');
  document.title = `${displayName} · 档案详情 · 贴吧工具箱`;

  const fallback = $('#prof-avatar-fallback');
  if (fallback) { fallback.textContent = displayName.slice(0, 1) || '贴'; }
  showProfileAvatar(p);

  // VIP 皇冠 SVG 角标（与工坊共用 resolveVipBadge）
  const crown = $('#prof-crown');
  const vip = p.vip || {};
  const vipBadge = resolveVipBadge(vip);
  if (crown) {
    const hasVip = !isNetease && vipBadge.active;
    crown.classList.toggle('hidden', !hasVip);
    if (hasVip) {
      crown.innerHTML = buildCrownSvg(vipBadge);
      crown.title = vipBadge.label;
    } else {
      crown.innerHTML = '';
      crown.removeAttribute('title');
    }
  }

  // 名称、圆点性别标、平台标、个性签名
  $('#prof-name').textContent = displayName;
  const subName = $('#prof-subname');
  if (subName) {
    if (p.username && p.nickname && p.username !== p.nickname) {
      subName.textContent = `用户名：${p.username}`;
      subName.classList.remove('hidden');
    } else {
      subName.classList.add('hidden');
    }
  }

  const sexEl = $('#prof-sex');
  if (sexEl) {
    const sexNum = Number(p.sex);
    const rawSex = String(p.sex_label || '').trim();
    const isMale = sexNum === 1 || rawSex === '男' || rawSex === '♂';
    const isFemale = sexNum === 2 || rawSex === '女' || rawSex === '♀';
    if (isMale || isFemale) {
      sexEl.className = `sex-dot ${isMale ? 'sex-male' : 'sex-female'}`;
      sexEl.innerHTML = isMale ? SEX_MALE_SVG : SEX_FEMALE_SVG;
      sexEl.title = isMale ? '男' : '女';
      sexEl.setAttribute('aria-label', isMale ? '性别：男' : '性别：女');
    } else {
      sexEl.className = 'sex-dot hidden';
      sexEl.innerHTML = '';
      sexEl.removeAttribute('title');
      sexEl.setAttribute('aria-label', '性别');
    }
  }

  const platBadge = $('#prof-platform-badge');
  if (platBadge) {
    platBadge.textContent = isNetease ? '网易云音乐' : '百度贴吧';
    platBadge.classList.toggle('hidden', !isNetease);
  }

  const statusBadge = $('#prof-status-badge');
  if (statusBadge) {
    const rawStatus = p.status || 'normal';
    let shortTag = '正常';
    if (rawStatus === 'banned') {
      shortTag = '封禁';
    } else if (rawStatus === 'blocked') {
      shortTag = '受限';
    } else if (rawStatus === 'private') {
      shortTag = '隐私';
    }
    const isBad = rawStatus === 'banned' || rawStatus === 'blocked';
    const isWarn = rawStatus === 'private';
    statusBadge.textContent = shortTag;
    statusBadge.className = `tab-status-tag ${isBad ? 'banned' : (isWarn ? 'warn' : 'ok')}`;
    statusBadge.title = p.status_label || shortTag;
  }

  const histBadge = $('#prof-history-badge');
  if (histBadge) {
    const hCount = Number(p.history_count) || 0;
    histBadge.textContent = String(hCount);
    histBadge.classList.toggle('hidden', hCount <= 1);
  }

  const introEl = $('#prof-intro');
  if (introEl) {
    introEl.textContent = p.intro || '这个人很懒，什么个性签名都没有留下。';
  }

  // 快捷按钮
  const cardBtn = $('#prof-btn-card');
  const collageBtn = $('#prof-btn-collage');
  const watchBtn = $('#prof-btn-watch');
  const watchIpBtn = $('#prof-btn-watch-ip');
  if (cardBtn) { cardBtn.classList.toggle('hidden', isNetease); }
  if (collageBtn) { collageBtn.classList.toggle('hidden', isNetease); }
  if (watchBtn) {
    watchBtn.classList.toggle('hidden', isNetease);
  }
  if (watchIpBtn) {
    const ip = String(p.ip_address || '').trim();
    const showIp = !isNetease && !!ip;
    watchIpBtn.classList.toggle('hidden', !showIp);
    const labelEl = watchIpBtn.querySelector('span');
    const labelText = showIp ? `监控 ${ip}` : '监控此 IP';
    if (labelEl) {
      labelEl.textContent = labelText;
    } else {
      watchIpBtn.textContent = labelText;
    }
  }
  syncCollageQueueBadge();

  // 极简 4 列细竖线统计栏
  const st = p.stats || {};
  const extra = p.extra || {};
  const postsFmt = formatNum(st.posts ?? st.threads);
  const kpis = isNetease
    ? [
        { key: 'listen', label: '听歌数', val: formatNum(extra.listen_songs ?? st.posts) },
        { key: 'playlist', label: '歌单', val: formatNum(extra.playlist_count ?? st.threads) },
        { key: 'follows', label: '关注', val: formatNum(st.follows) },
        { key: 'fans', label: '粉丝', val: formatNum(st.fans) }
      ]
    : [
        { key: 'posts', label: '发帖', val: postsFmt, clickable: true },
        { key: 'likes', label: '获赞', val: formatNum(st.likes) },
        { key: 'follows', label: '关注', val: formatNum(st.follows) },
        { key: 'fans', label: '粉丝', val: formatNum(st.fans) }
      ];
  $('#prof-kpis').innerHTML = kpis.map((k) => {
    const tag = k.clickable ? 'button' : 'div';
    const attrs = k.clickable ? ' type="button"' : '';
    return `<${tag} class="kpi-item${k.clickable ? ' is-clickable' : ''}" data-metric="${esc(k.key)}"${attrs}>` +
      `<span class="kpi-val">${splitMetricUnit(k.val)}</span>` +
      `<span class="kpi-label">${esc(k.label)}</span>` +
    `</${tag}>`;
  }).join('');

  // 更新发帖按钮括号计数（如「发帖 (4.4万)」）
  const threadLabel = $('#prof-post-kind-thread-label');
  if (threadLabel) {
    threadLabel.textContent = (!isNetease && postsFmt && postsFmt !== '—' && postsFmt !== '0')
      ? `发帖 (${postsFmt})`
      : '发帖';
  }

  // Row 1: 成长等级
  const growthWrap = $('#prof-growth-wrap');
  const growth = p.growth || {};
  const gLevel = Number(growth.level) || Number(extra.level) || 0;
  const gScore = Number(growth.score) || 0;
  const gTarget = Number(growth.target) || 0;
  const hasGrowth = !isNetease && (gLevel > 0 || gTarget > 0 || gScore > 0);
  if (growthWrap) {
    growthWrap.classList.toggle('hidden', !hasGrowth);
    if (hasGrowth) {
      $('#prof-growth-lv').textContent = `Lv.${gLevel}`;
      const growthTextEl = $('#prof-growth-text');
      if (growthTextEl) {
        if (gTarget > 0) {
          growthTextEl.textContent = `${fmtExact(gScore)} / ${fmtExact(gTarget)}`;
          growthTextEl.classList.remove('hidden');
        } else if (gScore > 0) {
          growthTextEl.textContent = fmtExact(gScore);
          growthTextEl.classList.remove('hidden');
        } else {
          growthTextEl.textContent = '';
          growthTextEl.classList.add('hidden');
        }
      }
      const prog = $('#prof-growth-progress');
      if (prog) {
        prog.max = gTarget > 0 ? gTarget : 100;
        prog.value = gTarget > 0 ? Math.min(gTarget, Math.max(0, gScore)) : Math.min(100, gLevel * 10);
      }
    }
  }

  // Row 2: 会员详情（如：VIP5 · 成长值 268,100 · 2027.09.28 16:14 · 剩 291 天）
  const vipRow = $('#prof-vip-row');
  const vipLine = $('#prof-vip-line');
  if (vipRow && vipLine) {
    const showVipRow = !isNetease && hasVisibleVipInfo(vip);
    vipRow.classList.toggle('hidden', !showVipRow);
    if (showVipRow) {
      const parts = [];
      if (vip.short_label) {
        parts.push(`<strong class="vip-tag-strong">${esc(vip.short_label)}</strong>`);
      } else if (vip.label && vip.label !== '非会员') {
        parts.push(`<span>${esc(vip.label)}</span>`);
      } else if (vipBadge.active) {
        parts.push(`<strong class="vip-tag-strong">${esc(vipBadge.label)}</strong>`);
      }
      if (Number(vip.ext_score) > 0) {
        parts.push(`<span>成长值 ${esc(fmtExact(vip.ext_score))}</span>`);
      }
      if (vip.expires_at_full) {
        parts.push(`<span class="tabular">${esc(vip.expires_at_full)}</span>`);
      } else if (vip.expires_at) {
        parts.push(`<span class="tabular">至 ${esc(vip.expires_at)}</span>`);
      }
      if (Number(vip.days_left) > 0) {
        parts.push(`<span>剩 ${esc(vip.days_left)} 天</span>`);
      }
      vipLine.innerHTML = parts.join('<span class="inline-sep" aria-hidden="true">·</span>');
    } else {
      vipLine.innerHTML = '';
    }
  }

  // 资料单行元信息与对应的复制按钮
  const metaParts = [];
  if (!isNetease && p.tb_age !== undefined && p.tb_age !== null && String(p.tb_age) !== '') {
    const ageStr = String(p.tb_age).includes('年') ? String(p.tb_age) : `${p.tb_age} 年`;
    metaParts.push(`<span>吧龄 ${esc(ageStr)}</span>`);
  } else if (isNetease && p.tb_age) {
    metaParts.push(`<span>村龄 ${esc(p.tb_age)}</span>`);
  }
  if (p.ip_address) {
    metaParts.push(`<span>${esc(p.ip_address)}</span>`);
  }
  if (p.uid) {
    const idLabel = isNetease ? '网易云 ID' : '内部数字 ID';
    metaParts.push(
      `<button class="inline-copy-btn" type="button" data-copy="${esc(p.uid)}" title="点按复制${idLabel}">` +
        `${idLabel} ${esc(p.uid)}</button>`
    );
  }
  if (p.tieba_uid) {
    metaParts.push(
      `<button class="inline-copy-btn" type="button" data-copy="${esc(p.tieba_uid)}" title="点按复制贴吧号">` +
        `贴吧号 ${esc(p.tieba_uid)}</button>`
    );
  }
  $('#prof-meta').innerHTML = metaParts.join('<span class="inline-sep" aria-hidden="true">·</span>');

  // 网易云隐藏贴吧专属子标签
  $$('#prof-tabs .tab-pill').forEach((btn) => {
    const isTiebaOnly = btn.dataset.tab === 'posts' || btn.dataset.tab === 'forums';
    btn.classList.toggle('hidden', isNetease && isTiebaOnly);
  });

  renderStatusTab(p);
}

/* ---------------------------------------------------------------- Tab 1: 昵称 / 档案概览 */
function renderStatusTab(p) {
  const priv = p.privacy || {};
  const extra = p.extra || {};
  const copyVal = (raw) => (raw === null || raw === undefined ? '' : String(raw).trim());
  const rows = [
    { k: '查询平台', v: p.platform === 'netease' ? '网易云音乐' : '百度贴吧' },
    { k: '用户名', v: copyVal(p.username) || '—', copy: copyVal(p.username) },
    { k: '当前昵称', v: copyVal(p.nickname) || '—', copy: copyVal(p.nickname) },
    { k: '账号状态', v: p.status_label || p.status || '正常' },
    { k: p.platform === 'netease' ? '网易云 ID' : '内部数字 ID', v: copyVal(p.uid) || '—', copy: copyVal(p.uid) },
    { k: '头像标识 (Portrait)', v: copyVal(p.portrait) || '—', copy: copyVal(p.portrait) },
    { k: '关注贴吧数', v: p.stats && p.stats.forums !== undefined ? formatNum(p.stats.forums) : '—' }
  ];

  if (p.platform !== 'netease') {
    rows.push(
      { k: '贴吧号', v: copyVal(p.tieba_uid) || '—', copy: copyVal(p.tieba_uid) },
      { k: '发言记录隐私', v: priv.posts_hidden ? '已隐藏（仅检索公开主题帖与本地雷达）' : '公开可见' },
      { k: '关注的吧隐私', v: priv.forums_hidden ? '已隐藏' : '公开可见' },
      { k: '关注列表隐私', v: priv.follows_hidden ? '已隐藏' : '公开可见' }
    );
  } else {
    Object.entries(extra).forEach(([k, v]) => {
      if (v !== null && v !== undefined && v !== '' && typeof v !== 'object') {
        rows.push({ k: `扩展 · ${k}`, v: String(v) });
      }
    });
  }

  const panel = $('#prof-panel-status');
  if (!panel) { return; }
  panel.innerHTML =
    `<div class="kv-grid">` +
    rows.map(({ k, v, copy }) => {
      const copyBtn = copy
        ? `<button class="kv-copy-btn" type="button" data-copy-kv="${esc(copy)}">复制</button>`
        : '';
      return `<div class="kv-item">` +
        `<div class="kv-k">${esc(k)}</div>` +
        `<div class="kv-row"><div class="kv-v">${esc(v)}</div>${copyBtn}</div>` +
      `</div>`;
    }).join('') +
    `</div>`;
}

/* ---------------------------------------------------------------- Tab 2: 历史昵称 / 快照 */
async function loadHistory() {
  const p = state.profile;
  if (!p || !p.uid) { return; }
  const key = `${p.platform || 'tieba'}:${p.uid}`;
  if (state.historyLoadedFor === key || state.historyAbort) { return; }
  const box = $('#prof-history-body');
  if (!box) { return; }

  const ctrl = makeAbortController();
  state.historyAbort = ctrl;
  const seq = ++state.historySeq;

  box.innerHTML = `<div class="empty small-empty"><span class="spinner"></span> 正在读取本地历史快照…</div>`;
  try {
    const qs = new URLSearchParams({
      platform: p.platform || 'tieba',
      uid: String(p.uid)
    });
    const data = await api(`/api/profile/history?${qs.toString()}`, {
      signal: ctrl ? ctrl.signal : undefined
    });
    if (seq !== state.historySeq || state.profile !== p) { return; }
    state.historyLoadedFor = key;
    const changes = data.nickname_changes || [];
    const snapshots = data.snapshots || [];

    if (!changes.length && !snapshots.length) {
      box.innerHTML = `<div class="privacy-notice">暂无更早的本地历史快照。每次查档都会在本地自动留档以便追踪昵称与属地变化。</div>`;
      return;
    }

    const blocks = [];
    if (changes.length) {
      blocks.push(
        `<div class="history-item"><strong>昵称 / 用户名观测轨迹（${changes.length} 条）</strong>` +
        `<div class="panel-list history-sublist">` +
        changes.map((c) => {
          const tsText = c.observed_text || fmtTs(c.observed_at) || '';
          return `<div class="post-foot">` +
            `<span class="meta-chip">昵称 <b>${esc(c.nickname || '—')}</b></span>` +
            `<span class="meta-chip">用户名 <b>${esc(c.username || '—')}</b></span>` +
            `<span class="muted small">${esc(tsText)}</span>` +
          `</div>`;
        }).join('') +
        `</div></div>`
      );
    }

    if (snapshots.length) {
      blocks.push(
        ...snapshots.slice(0, 20).map((s) => {
          const ts = s.observed_text || fmtTs(s.observed_at) || '';
          const showUser = s.username && s.username !== s.nickname;
          return `<div class="history-item">` +
            `<div class="history-head">` +
              `<span class="history-title">${esc(s.nickname || s.username || '档案快照')}</span>` +
              `<span class="muted small history-time">${esc(ts)}</span>` +
            `</div>` +
            `<div class="post-foot">` +
              (showUser ? `<span>用户名 ${esc(s.username)}</span>` : '') +
              (s.ip_address ? `<span>属地 ${esc(s.ip_address)}</span>` : '') +
              (s.intro ? `<span>签名：${esc(String(s.intro).slice(0, 60))}</span>` : '') +
            `</div></div>`;
        })
      );
    }

    box.innerHTML = blocks.join('');
  } catch (err) {
    if (isAbortError(err) || seq !== state.historySeq) { return; }
    box.innerHTML = `<div class="privacy-notice">历史快照读取失败：${esc(err.message)}</div>`;
  } finally {
    if (seq === state.historySeq) { state.historyAbort = null; }
  }
}

/* ---------------------------------------------------------------- Tab 3: 发言（含引用回复卡与贴吧分布筛选） */
function getVisiblePostItems() {
  const filterForum = state.posts.forumFilter || '';
  return filterForum
    ? state.posts.items.filter((it) => String(it.forum_name || '').trim() === filterForum)
    : state.posts.items;
}

function renderForumFilterBar() {
  const wrap = $('#prof-posts-forums');
  if (!wrap) { return; }
  const { items, forumCounts: counts } = state.posts;
  const cur = state.posts.forumFilter || '';
  if (cur && !counts.has(cur)) {
    state.posts.forumFilter = '';
  }
  const activeFilter = state.posts.forumFilter || '';
  const allSorted = Array.from(counts.entries()).sort((a, b) => b[1] - a[1]);
  if (allSorted.length < 2) {
    state.posts.forumFilter = '';
    wrap.classList.add('hidden');
    wrap.innerHTML = '';
    return;
  }
  const top = allSorted.slice(0, 8);
  if (activeFilter && !top.some(([fname]) => fname === activeFilter)) {
    top.push([activeFilter, counts.get(activeFilter)]);
  }
  const chips = [
    `<button class="forum-filter-chip${!activeFilter ? ' active' : ''}" type="button" data-forum="" aria-pressed="${!activeFilter ? 'true' : 'false'}">全部 (${items.length})</button>`,
    ...top.map(([fname, cnt]) => {
      const isActive = activeFilter === fname;
      return `<button class="forum-filter-chip${isActive ? ' active' : ''}" type="button" data-forum="${esc(fname)}" aria-pressed="${isActive ? 'true' : 'false'}">` +
        `${esc(fname)}吧 <span>${cnt}</span></button>`;
    })
  ];
  wrap.innerHTML = chips.join('');
  wrap.classList.remove('hidden');
}

function renderReplyCard(item, hidden) {
  const safeLink = safeHttpUrl(item.url || (item.thread_id ? `https://tieba.baidu.com/p/${encodeURIComponent(item.thread_id)}` : ''));
  const hasLink = safeLink !== '#';
  const timeText = item.create_time_text || fmtTs(item.create_time) || '';
  const tags = ['<span class="post-tag">回复</span>'];
  if (item.is_subpost) {
    tags.push('<span class="post-tag tone-sub">楼中楼</span>');
  }
  if (item.forum_name) {
    tags.push(`<span class="post-tag tone-forum">${esc(item.forum_name)}吧</span>`);
  }

  const opDisplay = String(item.thread_author || item.thread_author_name || item.thread_author_uid || '').trim();
  const opUid = String(item.thread_author_uid || '').trim();
  const opUserName = String(item.thread_author_name || '').trim();
  let opHtml = '';
  if (opDisplay) {
    let opAttrs = '';
    if (opUid) {
      opAttrs = `data-lookup-uid="${esc(opUid)}"`;
    } else if (opUserName) {
      opAttrs = `data-lookup-user="${esc(opUserName)}" data-lookup-type="username"`;
    } else {
      opAttrs = `data-lookup-user="${esc(opDisplay)}" data-lookup-type="auto"`;
    }
    opHtml = `<button class="quote-op-pill" type="button" ${opAttrs} title="查看楼主档案">` +
      `楼主：${esc(opDisplay)} ▸</button>`;
  }

  const hasQuote = !!(item.reply_to || item.title || item.thread_excerpt || opDisplay);
  const replyToLine = item.reply_to
    ? `<div class="post-quote-replyto">回复 <strong>${esc(item.reply_to)}</strong> 的评论</div>`
    : '';
  const titleHtml = item.title
    ? (hasLink
        ? `<a class="post-quote-title" href="${esc(safeLink)}" target="_blank" rel="noreferrer">原帖：${esc(item.title)}</a>`
        : `<div class="post-quote-title">原帖：${esc(item.title)}</div>`)
    : '';
  const excerptHtml = item.thread_excerpt
    ? `<p class="post-quote-excerpt">${esc(item.thread_excerpt)}</p>`
    : '';
  const origTimeHtml = item.thread_create_time_text
    ? `<span class="quote-orig-time">原帖于 ${esc(item.thread_create_time_text)}</span>`
    : '';
  const quoteFoot = (opHtml || origTimeHtml)
    ? `<div class="post-quote-foot">${opHtml}${origTimeHtml}</div>`
    : '';

  const quoteBox = hasQuote
    ? `<div class="post-quote-box">${replyToLine}${titleHtml}${excerptHtml}${quoteFoot}</div>`
    : '';

  return `<article class="post-card${hidden ? ' hidden' : ''}">` +
    `<div class="post-card-top">` +
      `<div class="post-tags">${tags.join('')}</div>` +
      (timeText ? `<span class="post-card-time">${esc(timeText)}</span>` : '') +
    `</div>` +
    quoteBox +
    `<p class="post-reply-body">${esc(item.excerpt || '（无正文或纯图片内容）')}</p>` +
    `<div class="post-card-actions">` +
      (hasLink ? `<a href="${esc(safeLink)}" target="_blank" rel="noreferrer">打开原帖 ↗</a>` : '') +
      (hasLink ? `<button class="link-btn" type="button" data-copy-url="${esc(safeLink)}">复制链接</button>` : '') +
    `</div>` +
  `</article>`;
}

function renderThreadCard(item, hidden) {
  const safeLink = safeHttpUrl(item.url || (item.thread_id ? `https://tieba.baidu.com/p/${encodeURIComponent(item.thread_id)}` : ''));
  const hasLink = safeLink !== '#';
  const timeText = item.create_time_text || fmtTs(item.create_time) || '';
  const tags = ['<span class="post-tag">发帖</span>'];
  if (item.forum_name) {
    tags.push(`<span class="post-tag tone-forum">${esc(item.forum_name)}吧</span>`);
  }
  const titleHtml = hasLink
    ? `<a class="post-thread-title" href="${esc(safeLink)}" target="_blank" rel="noreferrer">${esc(item.title || '无标题帖子')}</a>`
    : `<span class="post-thread-title">${esc(item.title || '无标题帖子')}</span>`;

  return `<article class="post-card${hidden ? ' hidden' : ''}">` +
    `<div class="post-card-top">` +
      `<div class="post-tags">${tags.join('')}</div>` +
      (timeText ? `<span class="post-card-time">${esc(timeText)}</span>` : '') +
    `</div>` +
    titleHtml +
    (item.excerpt ? `<p class="post-thread-excerpt">${esc(item.excerpt)}</p>` : '') +
    `<div class="post-foot">` +
      (item.reply_num !== undefined ? `<span>回复 ${esc(item.reply_num)}</span>` : '') +
      (item.agree_num !== undefined ? `<span>赞 ${esc(item.agree_num)}</span>` : '') +
      `<div class="post-foot-actions">` +
        (hasLink ? `<a href="${esc(safeLink)}" target="_blank" rel="noreferrer">打开原帖 ↗</a>` : '') +
        (hasLink ? `<button class="link-btn" type="button" data-copy-url="${esc(safeLink)}">复制链接</button>` : '') +
      `</div>` +
    `</div>` +
  `</article>`;
}

function updatePostsMeta() {
  const meta = $('#prof-posts-meta');
  if (!meta) { return; }
  const { items, forumFilter, forumCounts, hasMore } = state.posts;
  meta.textContent = forumFilter
    ? `筛选「${forumFilter}吧」：${forumCounts.get(forumFilter) || 0} / ${items.length} 条`
    : `已加载 ${items.length} 条${hasMore ? '（还有更多）' : ''}`;
}

function outsideForumFilter(item) {
  const filter = state.posts.forumFilter;
  return !!filter && String(item.forum_name || '').trim() !== filter;
}

function renderPage(box, html, append) {
  if (!append) {
    box.innerHTML = html;
    return;
  }
  if (!html) { return; }
  // 焦点位于「加载更多」时，浏览器可能把跟随按钮移动的距离计入滚动位置。
  const scroller = document.scrollingElement;
  const top = scroller?.scrollTop;
  box.insertAdjacentHTML('beforeend', html);
  if (scroller && scroller.scrollTop !== top) { scroller.scrollTop = top; }
}

function renderPostsList(incoming) {
  const box = $('#prof-posts-body');
  const metaEl = $('#prof-posts-meta');
  const bannerEl = $('#prof-posts-banner');
  const moreWrap = $('#prof-posts-more-wrap');
  const exportJsonBtn = $('#prof-posts-export-json');
  const exportCsvBtn = $('#prof-posts-export-csv');
  if (!box) { return; }

  const hasItems = state.posts.items.length > 0;
  exportJsonBtn?.classList.toggle('hidden', !hasItems);
  exportCsvBtn?.classList.toggle('hidden', !hasItems);

  if (bannerEl) {
    const showBanner = hasItems && state.posts.partial && !!state.posts.notice;
    bannerEl.classList.toggle('hidden', !showBanner);
    bannerEl.innerHTML = showBanner ? `${INFO_ICON_SVG}<span>${esc(state.posts.notice)}</span>` : '';
  }

  if (state.posts.hidden) {
    box.innerHTML = `<div class="privacy-notice">${LOCK_ICON_SVG}<span>${esc(state.posts.notice || '该用户已隐藏发言记录，无法公开查看。')}</span></div>`;
    if (metaEl) { metaEl.textContent = '已开启隐私保护'; }
    if (moreWrap) { moreWrap.classList.toggle('hidden', !state.posts.hasMore); }
    renderForumFilterBar();
    return;
  }

  if (!hasItems) {
    box.innerHTML = `<div class="privacy-notice">${esc(state.posts.notice || '暂无可展示的发言记录。')}</div>`;
    if (metaEl) { metaEl.textContent = '共 0 条'; }
    if (moreWrap) { moreWrap.classList.toggle('hidden', !state.posts.hasMore); }
    renderForumFilterBar();
    return;
  }

  renderForumFilterBar();
  updatePostsMeta();
  const render = state.posts.kind === 'reply' ? renderReplyCard : renderThreadCard;
  const html = incoming.map((item) => render(item, outsideForumFilter(item))).join('');
  renderPage(box, html, state.posts.items.length > incoming.length);

  if (moreWrap) {
    moreWrap.classList.toggle('hidden', !state.posts.hasMore);
  }
}

async function loadPosts(reset) {
  const p = state.profile;
  if (!p || !p.uid || p.platform === 'netease') { return; }
  if (!reset && (state.posts.loading || !state.posts.hasMore)) { return; }

  if (reset) {
    abortController(state.postsAbort);
  }
  const ctrl = makeAbortController();
  state.postsAbort = ctrl;
  const seq = ++state.postsSeq;
  const reqUid = String(p.uid);
  const reqKind = state.posts.kind;

  state.posts.loading = true;
  state.posts.loadingKind = reqKind;
  const moreBtn = $('#prof-posts-more');
  if (moreBtn) { moreBtn.disabled = true; }

  const nextPn = reset ? 1 : state.posts.pn + 1;
  if (reset) {
    state.posts.uid = reqUid;
    state.posts.items = [];
    state.posts.forumCounts.clear();
    state.posts.pn = 0;
    state.posts.hasMore = false;
    state.posts.hidden = false;
    state.posts.partial = false;
    state.posts.source = 'official';
    state.posts.notice = '';
    state.posts.forumFilter = '';
    const box = $('#prof-posts-body');
    if (box) { box.innerHTML = `<div class="empty small-empty"><span class="spinner"></span> 正在拉取发言记录…</div>`; }
    const metaEl = $('#prof-posts-meta');
    if (metaEl) { metaEl.textContent = ''; }
    $('#prof-posts-more-wrap')?.classList.add('hidden');
    $('#prof-posts-banner')?.classList.add('hidden');
    const forumsBar = $('#prof-posts-forums');
    if (forumsBar) {
      forumsBar.classList.add('hidden');
      forumsBar.innerHTML = '';
    }
    $('#prof-posts-export-json')?.classList.add('hidden');
    $('#prof-posts-export-csv')?.classList.add('hidden');
  }

  try {
    const qs = new URLSearchParams({
      uid: reqUid,
      kind: reqKind,
      pn: String(nextPn),
      rn: '15'
    });
    const data = await api(`/api/profile/posts?${qs.toString()}`, {
      signal: ctrl ? ctrl.signal : undefined
    });
    if (seq !== state.postsSeq || String(state.profile?.uid || '') !== reqUid || state.posts.kind !== reqKind) {
      return;
    }
    state.posts.pn = nextPn;
    state.posts.hidden = !!data.hidden;
    state.posts.partial = !!data.partial;
    state.posts.source = data.source || 'official';
    state.posts.notice = data.notice || '';
    state.posts.hasMore = !state.posts.hidden && !!data.has_more;
    if (state.posts.hidden) {
      state.posts.items = [];
      state.posts.forumCounts.clear();
    }
    const incoming = state.posts.hidden ? [] : data.items || [];
    for (const item of incoming) {
      const forum = String(item.forum_name || '').trim();
      const counts = state.posts.forumCounts;
      if (forum) { counts.set(forum, (counts.get(forum) || 0) + 1); }
      state.posts.items.push(item);
    }
    renderPostsList(incoming);
  } catch (err) {
    if (isAbortError(err) || seq !== state.postsSeq) { return; }
    const box = $('#prof-posts-body');
    if (box && reset) {
      box.innerHTML = `<div class="privacy-notice">发言记录加载失败：${esc(err.message)}</div>`;
    } else {
      toast(err.message, true);
    }
  } finally {
    if (seq === state.postsSeq) {
      state.postsAbort = null;
      state.posts.loading = false;
      state.posts.loadingKind = '';
      if (moreBtn) { moreBtn.disabled = false; }
    }
  }
}

/* ---------------------------------------------------------------- Tab 4: 关注的吧 */
function renderForumsList(incoming) {
  const box = $('#prof-forums-body');
  const moreWrap = $('#prof-forums-more-wrap');
  if (!box) { return; }

  if (state.forums.hidden) {
    box.innerHTML = `<div class="privacy-notice span-2">${LOCK_ICON_SVG}<span>${esc(state.forums.notice || '该用户已隐藏关注的吧列表。')}</span></div>`;
    if (moreWrap) { moreWrap.classList.add('hidden'); }
    return;
  }

  if (!state.forums.items.length) {
    box.innerHTML = `<div class="privacy-notice span-2">${esc(state.forums.notice || '暂无公开的关注贴吧记录。')}</div>`;
    if (moreWrap) { moreWrap.classList.toggle('hidden', !state.forums.hasMore); }
    return;
  }

  const html = incoming.map((f) => {
    const forumUrl = `https://tieba.baidu.com/f?kw=${encodeURIComponent(f.name || '')}`;
    return `<div class="forum-card">` +
      `<div class="forum-card-top">` +
        `<a class="forum-name" href="${esc(safeHttpUrl(forumUrl))}" target="_blank" rel="noreferrer">${esc(f.name || '未知贴吧')}吧</a>` +
        `<span class="badge">Lv.${esc(f.level ?? 0)}</span>` +
      `</div>` +
      (f.exp !== undefined ? `<div class="muted small">经验 ${esc(formatNum(f.exp))}</div>` : '') +
      (f.slogan ? `<div class="forum-slogan">${esc(f.slogan)}</div>` : '') +
    `</div>`;
  }).join('');
  renderPage(box, html, state.forums.items.length > incoming.length);

  if (moreWrap) {
    moreWrap.classList.toggle('hidden', !state.forums.hasMore);
  }
}

async function loadForums(reset) {
  const p = state.profile;
  if (!p || !p.uid || p.platform === 'netease') { return; }
  if (!reset && (state.forums.loading || !state.forums.hasMore)) { return; }

  if (reset) {
    abortController(state.forumsAbort);
  }
  const ctrl = makeAbortController();
  state.forumsAbort = ctrl;
  const seq = ++state.forumsSeq;
  const reqUid = String(p.uid);

  state.forums.loading = true;
  const moreBtn = $('#prof-forums-more');
  if (moreBtn) { moreBtn.disabled = true; }

  const nextPn = reset ? 1 : state.forums.pn + 1;
  if (reset) {
    state.forums.uid = reqUid;
    state.forums.items = [];
    state.forums.pn = 0;
    state.forums.hasMore = false;
    state.forums.hidden = false;
    state.forums.notice = '';
    const box = $('#prof-forums-body');
    if (box) { box.innerHTML = `<div class="empty small-empty span-2"><span class="spinner"></span> 正在拉取关注的吧…</div>`; }
    $('#prof-forums-more-wrap')?.classList.add('hidden');
  }

  try {
    const qs = new URLSearchParams({
      uid: reqUid,
      pn: String(nextPn),
      page_size: '30'
    });
    const data = await api(`/api/profile/forums?${qs.toString()}`, {
      signal: ctrl ? ctrl.signal : undefined
    });
    if (seq !== state.forumsSeq || String(state.profile?.uid || '') !== reqUid) {
      return;
    }
    state.forums.pn = nextPn;
    state.forums.hidden = !!data.hidden;
    state.forums.notice = data.notice || '';
    state.forums.hasMore = !state.forums.hidden && !!data.has_more;
    const incoming = state.forums.hidden ? [] : data.items || [];
    if (state.forums.hidden) { state.forums.items = []; }
    state.forums.items.push(...incoming);
    renderForumsList(incoming);
  } catch (err) {
    if (isAbortError(err) || seq !== state.forumsSeq) { return; }
    const box = $('#prof-forums-body');
    if (box && reset) {
      box.innerHTML = `<div class="privacy-notice span-2">关注的吧加载失败：${esc(err.message)}</div>`;
    } else {
      toast(err.message, true);
    }
  } finally {
    if (seq === state.forumsSeq) {
      state.forumsAbort = null;
      state.forums.loading = false;
      if (moreBtn) { moreBtn.disabled = false; }
    }
  }
}

/* ---------------------------------------------------------------- 查询入口 */
async function lookupProfile(q, type = 'username') {
  const query = String(q || '').trim();
  const qType = type === 'auto'
    ? 'auto'
    : resolveProfileQueryType(query, PROFILE_SEARCH_TYPES.includes(type) ? type : (state.searchType || 'username'));
  const queryKey = JSON.stringify([query, qType]);
  if (state.pendingQuery === queryKey) { return; }
  closeModal('modal-legacy-card');
  if ($('#prof-search-input')) { $('#prof-search-input').value = query; }
  if (PROFILE_SEARCH_TYPES.includes(qType)) {
    syncProfileTypeSeg(qType);
  }

  cancelLookup();
  abortSubRequests();
  state.profile = null;
  state.historyLoadedFor = '';
  state.posts = emptyPosts();
  state.forums = emptyList();
  resetProfileAvatar();
  $('#prof-history-body').textContent = '';
  $('#prof-posts-body').textContent = '';
  $('#prof-forums-body').textContent = '';
  $('#prof-posts-meta').textContent = '';
  for (const id of ['posts-forums', 'posts-more-wrap', 'posts-export-json', 'posts-export-csv', 'posts-banner', 'forums-more-wrap']) {
    $('#prof-' + id)?.classList.add('hidden');
  }

  if (!query) {
    document.title = '用户查档 · 贴吧工具箱';
    setProfileStatus('<p class="muted">请输入贴吧用户名、内部数字 ID、贴吧号或网易云 ID 开始查档。</p>', false);
    return;
  }

  const ctrl = makeAbortController();
  state.lookupAbort = ctrl;
  state.pendingQuery = queryKey;
  const seq = state.lookupSeq;

  document.title = '用户查档 · 贴吧工具箱';
  setProfileStatus(`<div class="empty small-empty"><span class="spinner"></span> 正在检索「${esc(query)}」的档案…</div>`, false);

  try {
    const qs = new URLSearchParams({ q: query, type: qType });
    const data = await api(`/api/profile/lookup?${qs.toString()}`, { signal: ctrl ? ctrl.signal : undefined });
    if (seq !== state.lookupSeq) { return; }
    const profile = data.profile;
    if (!profile) {
      throw new Error('未返回有效用户资料');
    }
    state.profile = profile;
    syncPostKindSeg('thread');

    if (qType === 'auto') {
      if (profile.platform === 'netease') {
        syncProfileTypeSeg('netease_id');
      } else if (PROFILE_SEARCH_TYPES.includes(profile.id_type)) {
        syncProfileTypeSeg(profile.id_type);
      } else if (profile.tieba_uid && query.includes(String(profile.tieba_uid))) {
        syncProfileTypeSeg('tieba_uid');
      } else if (profile.uid && query === String(profile.uid)) {
        syncProfileTypeSeg('uid');
      } else {
        syncProfileTypeSeg('username');
      }
    }

    renderProfileCard(profile);
    setProfileStatus('', true);
    setActiveTab('status');
  } catch (err) {
    if (isAbortError(err) || seq !== state.lookupSeq) { return; }
    setProfileStatus(
      `<div class="empty small-empty">` +
        `<div class="empty-emblem small-emblem" aria-hidden="true">${SEARCH_ICON_SVG}</div>` +
        `<p>未能查到「${esc(query)}」：${esc(err.message)}</p>` +
        `<p class="hint">请检查账号拼写或切换「用户名 / 内部数字 ID / 贴吧号 / 网易云 ID」重试。</p>` +
      `</div>`,
      false
    );
  } finally {
    if (seq === state.lookupSeq) {
      state.lookupAbort = null;
      state.pendingQuery = '';
    }
  }
}

/* ---------------------------------------------------------------- 初始化与生命周期 */
function bindPostsExport(selector, save) {
  $(selector)?.addEventListener('click', (event) => {
    if (event.detail > 1 || !state.profile || state.posts.hidden || !state.posts.items.length) { return; }
    withBusy(event.currentTarget, () => {
      try { save(); }
      catch (err) { toast(`导出失败：${err.message}`, true); }
    });
  });
}

export function initProfile() {
  if (state.initialized) { return; }
  state.initialized = true;

  $('#prof-search-input')?.addEventListener('input', cancelEditedLookup);

  $('#prof-back-home')?.addEventListener('click', () => navigate('home'));

  $('#prof-type-seg')?.addEventListener('click', (event) => {
    const btn = event.target.closest('.seg-mini-btn[data-type]');
    if (!btn) { return; }
    if (btn.dataset.type !== state.searchType) { cancelEditedLookup(); }
    syncProfileTypeSeg(btn.dataset.type);
    $('#prof-search-input')?.focus();
  });

  $('#prof-search-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    const input = $('#prof-search-input');
    const q = (input?.value || '').trim();
    if (!q) {
      toast('请输入查询内容', true);
      input?.focus();
      return;
    }
    navigate('profile', { q, type: resolveProfileQueryType(q, state.searchType || 'username') });
  });

  $('#prof-kpis')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-metric="posts"]');
    if (!btn || !state.profile || state.profile.platform === 'netease') { return; }
    const needSwitchToThread = state.posts.kind !== 'thread';
    if (needSwitchToThread) {
      syncPostKindSeg('thread');
    }
    setActiveTab('posts');
    if (needSwitchToThread && state.posts.uid === String(state.profile.uid || '') && state.posts.pn > 0) {
      loadPosts(true);
    }
  });

  $('#prof-panel-status')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-copy-kv]');
    if (!btn) { return; }
    const val = btn.dataset.copyKv || '';
    if (!val) { return; }
    copyText(val)
      .then(() => toast(`已复制：${val}`))
      .catch(() => toast('复制失败', true));
  });

  $('#prof-meta')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-copy]');
    if (!btn) { return; }
    copyText(btn.dataset.copy || '')
      .then(() => toast(`已复制：${btn.dataset.copy}`))
      .catch(() => toast('复制失败', true));
  });

  $('#prof-btn-card')?.addEventListener('click', () => {
    const p = state.profile;
    if (!p) { return; }
    openLegacyCardModal(p);
  });

  $('#prof-btn-collage')?.addEventListener('click', () => {
    const p = state.profile;
    if (!p) { return; }
    const name = String(p.username || '').trim();
    if (!name) {
      toast('该账号缺少贴吧用户名，暂不支持加入 ID 拼图', true);
      return;
    }
    if (!sharedContext.collageQueue.includes(name)) {
      if (sharedContext.collageQueue.length >= 16) {
        toast('拼图队列已满（最多 16 位）', true);
        return;
      }
      sharedContext.collageQueue.push(name);
      toast(`已加入 ID 拼图队列（共 ${sharedContext.collageQueue.length} 位）`);
    } else {
      toast('该用户已在拼图队列中');
    }
    syncCollageQueueBadge();
  });

  $('#prof-btn-open-collage')?.addEventListener('click', () => {
    navigate('workshop', { tab: 'collage' });
  });

  $('#prof-btn-watch')?.addEventListener('click', (event) => {
    const p = state.profile;
    const seq = state.lookupSeq;
    if (!p || p.platform === 'netease') { return; }
    const idType = ['uid', 'tieba_uid', 'username'].find((key) => String(p[key] || '').trim());
    const scopeKey = idType ? String(p[idType]).trim() : '';
    if (!scopeKey) {
      toast('缺少用户标识，无法添加盯人监控', true);
      return;
    }
    const displayName = p.nickname || p.username || String(p.tieba_uid || p.uid || '未知用户');
    const payload = {
      name: `盯人提醒：${displayName}`,
      scope_kind: 'user',
      scope_key: scopeKey,
      id_type: idType,
      target_events: ['post', 'reply', 'ip_change'],
      notify_channels: ['in_app', 'email'],
      cooldown_sec: 60,
      auto_add_source: true
    };
    withBusy(event.currentTarget, async () => {
      try {
        await api('/api/rules', { method: 'POST', body: payload });
        if (seq !== state.lookupSeq) { return; }
        toast('已添加盯人监控与发帖提醒');
        navigate('alerts');
      } catch (err) {
        if (seq === state.lookupSeq) { toast(err.message || '添加盯人监控失败', true); }
      }
    });
  });

  $('#prof-btn-watch-ip')?.addEventListener('click', () => {
    const p = state.profile;
    const ip = String((p && p.ip_address) || '').trim();
    if (!p || p.platform === 'netease' || !ip) { return; }
    sharedContext.pendingAlertDraft = {
      preset: 'ip',
      ip,
      name: `${ip} IP 发帖提醒`
    };
    navigate('alerts');
  });

  $('#prof-tabs')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-tab]');
    if (!btn) { return; }
    setActiveTab(btn.dataset.tab);
  });

  $('#prof-post-kind')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-kind]');
    if (!btn || btn.dataset.kind === state.posts.kind) { return; }
    syncPostKindSeg(btn.dataset.kind);
    loadPosts(true);
  });

  $('#prof-posts-forums')?.addEventListener('click', (event) => {
    const chip = event.target.closest('[data-forum]');
    if (!chip) { return; }
    const forum = chip.dataset.forum || '';
    if (forum === state.posts.forumFilter) { return; }
    state.posts.forumFilter = forum;
    syncSegmented('#prof-posts-forums', '.forum-filter-chip', forum, 'forum');
    const cards = $('#prof-posts-body').children;
    state.posts.items.forEach((item, index) => {
      cards[index].classList.toggle('hidden', outsideForumFilter(item));
    });
    updatePostsMeta();
  });

  bindPostsExport('#prof-posts-export-json', () => {
    const exportItems = getVisiblePostItems();
    if (!exportItems.length) { return; }
    const filterForum = state.posts.forumFilter || '';
    const name = safeFilename(state.profile?.nickname || state.profile?.username || state.posts.uid, 'user');
    const suffix = filterForum ? `-${safeFilename(filterForum, 'forum')}` : '';
    const payload = {
      uid: state.posts.uid,
      kind: state.posts.kind,
      source: state.posts.source,
      forum_filter: filterForum || null,
      exported_at: new Date().toISOString(),
      items: exportItems
    };
    downloadTextFile(`${name}-${state.posts.kind}${suffix}.json`, JSON.stringify(payload, null, 2), 'application/json;charset=utf-8');
    toast(filterForum
      ? `已导出「${filterForum}吧」JSON 文件（${exportItems.length} 条）`
      : `已导出 JSON 文件（${exportItems.length} 条）`);
  });

  bindPostsExport('#prof-posts-export-csv', () => {
    const exportItems = getVisiblePostItems();
    if (!exportItems.length) { return; }
    const filterForum = state.posts.forumFilter || '';
    const name = safeFilename(state.profile?.nickname || state.profile?.username || state.posts.uid, 'user');
    const suffix = filterForum ? `-${safeFilename(filterForum, 'forum')}` : '';
    const header = ['时间', '类型', '贴吧', '回复对象', '原帖标题', '楼主', '内容', '链接'];
    const lines = [
      header.map(csvCell).join(','),
      ...exportItems.map((it) => {
        const timeText = it.create_time_text || fmtTs(it.create_time) || '';
        const rawUrl = it.url || (it.thread_id ? `https://tieba.baidu.com/p/${encodeURIComponent(it.thread_id)}` : '');
        const safeLink = safeHttpUrl(rawUrl);
        return [
          timeText,
          state.posts.kind === 'reply' ? (it.is_subpost ? '楼中楼' : '回复') : '发帖',
          it.forum_name || '',
          it.reply_to || '',
          it.title || '',
          it.thread_author || '',
          it.excerpt || '',
          safeLink === '#' ? '' : safeLink
        ].map(csvCell).join(',');
      })
    ];
    downloadTextFile(`${name}-${state.posts.kind}${suffix}.csv`, `\uFEFF${lines.join('\r\n')}`, 'text/csv;charset=utf-8');
    toast(filterForum
      ? `已导出「${filterForum}吧」CSV 文件（${exportItems.length} 条）`
      : `已导出 CSV 文件（${exportItems.length} 条）`);
  });

  $('#prof-posts-more')?.addEventListener('click', () => loadPosts(false));
  $('#prof-forums-more')?.addEventListener('click', () => loadForums(false));

  $('#prof-posts-body')?.addEventListener('click', (event) => {
    const copyBtn = event.target.closest('[data-copy-url]');
    if (copyBtn) {
      copyText(copyBtn.dataset.copyUrl || '')
        .then(() => toast('原帖链接已复制'))
        .catch(() => toast('复制失败', true));
      return;
    }
    const opBtn = event.target.closest('[data-lookup-uid], [data-lookup-user]');
    if (opBtn) {
      const targetUid = (opBtn.dataset.lookupUid || '').trim();
      if (targetUid) {
        navigate('profile', { q: targetUid, type: 'uid' });
        return;
      }
      const targetUser = (opBtn.dataset.lookupUser || '').trim();
      if (targetUser) {
        const targetType = opBtn.dataset.lookupType || 'auto';
        navigate('profile', { q: targetUser, type: targetType });
      }
    }
  });

  syncProfileTypeSeg(state.searchType);
  syncPostKindSeg(state.posts.kind);
}

export function activateProfile(params) {
  syncCollageQueueBadge();
  const q = params.get('q') || '';
  const rawType = params.get('type') || '';
  if (PROFILE_SEARCH_TYPES.includes(rawType)) {
    syncProfileTypeSeg(rawType);
  }
  const type = rawType === 'auto'
    ? 'auto'
    : resolveProfileQueryType(q, PROFILE_SEARCH_TYPES.includes(rawType) ? rawType : 'username');
  if (q || !state.profile) {
    lookupProfile(q, type);
  } else {
    const p = state.profile;
    showProfileAvatar(p);
    setActiveTab(state.activeTab);
    const displayName = String(p.nickname || p.username || p.tieba_uid || p.uid || '未知用户');
    document.title = `${displayName} · 档案详情 · 贴吧工具箱`;
  }
}

export function deactivateProfile() {
  closeModal('modal-legacy-card');
  cancelLookup();
  resetProfileAvatar();
  abortSubRequests();
}
