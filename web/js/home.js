/* 贴吧工具箱 · 查档首页 */
import {
  $, $$, api, esc, safeMediaSrc, fmtIso, navigate, toast,
  bindKeyboardActivate, makeAbortController, abortController, isAbortError,
  openModal, closeModal, syncSegmented, resolveProfileQueryType, PROFILE_PLACEHOLDERS
} from './core.js';

const ZODIAC_STORAGE_KEY = 'tb_zodiac';

const WORKSHOP_MODES = {
  card: {
    banner: '旧版截图模式 · 输入贴吧账号即可一键生成 1500×1272 经典名片',
    placeholder: '输入贴吧用户名 / 内部数字 ID / 贴吧号，回车生成旧版截图',
    cta: '生成旧版截图'
  },
  collage: {
    banner: 'ID 拼图模式 · 多个用户名请用空格分隔（最多 16 个）',
    placeholder: '输入多个贴吧用户名，用空格分隔，例如：张三 李四 王五',
    cta: '生成 ID 拼图'
  },
  blank: {
    banner: '空白代码模式 · 输入想做隐形处理的文本，留空则生成纯空白代码',
    placeholder: '输入要处理的文本（也可留空直接生成纯空白占位）',
    cta: '生成空白代码'
  }
};

const state = {
  searchType: 'username',
  workshopMode: null, // null | 'card' | 'collage' | 'blank'
  countdownKind: 'new_year', // 'new_year' | 'spring_festival'
  daily: null,
  zodiac: '',
  dailySeq: 0,
  dailyAbort: null,
  recentAbort: null,
  lotteryAbort: null,
  cdTimer: null,
  cdRefreshCooldownTimer: null,
  cdRefreshing: false,
  active: false,
  initialized: false
};

const compactLayout = window.matchMedia('(max-width: 620px)');
const compactHints = {
  username: '用户名、主页链接或口令',
  uid: '内部数字 ID',
  tieba_uid: '贴吧号',
  netease_id: '网易云用户 ID',
  card: '要制作名片的账号',
  collage: '用户名之间用空格隔开',
  blank: '输入文字或直接生成'
};

function getSavedZodiac() {
  try {
    return localStorage.getItem(ZODIAC_STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

function saveZodiac(sign) {
  try {
    if (sign) { localStorage.setItem(ZODIAC_STORAGE_KEY, sign); }
  } catch {
    /* ignore storage errors */
  }
}

function syncSearchUi() {
  const input = $('#home-search-input');
  const btn = $('#home-search-btn');
  const banner = $('#home-mode-banner');
  const bannerText = $('#home-mode-text');
  const typeSeg = $('#home-type-seg');

  syncSegmented('#home-type-seg', '.seg-pill', state.searchType, 'type', 'aria-pressed');

  $$('#home-quick-grid .quick-card').forEach((card) => {
    const active = card.dataset.workshop === state.workshopMode;
    card.classList.toggle('active', active);
    card.querySelector('.quick-card-top').setAttribute('aria-pressed', String(active));
  });

  if (state.workshopMode && WORKSHOP_MODES[state.workshopMode]) {
    const spec = WORKSHOP_MODES[state.workshopMode];
    if (banner) { banner.classList.remove('hidden'); }
    if (bannerText) { bannerText.textContent = spec.banner; }
    if (input) { input.placeholder = spec.placeholder; }
    if (btn) { btn.textContent = spec.cta; }
    if (typeSeg) {
      typeSeg.classList.toggle('hidden', state.workshopMode !== 'card');
    }
  } else {
    if (banner) { banner.classList.add('hidden'); }
    if (typeSeg) { typeSeg.classList.remove('hidden'); }
    if (input) { input.placeholder = PROFILE_PLACEHOLDERS[state.searchType] || PROFILE_PLACEHOLDERS.username; }
    if (btn) { btn.textContent = '立即查询'; }
  }
  if (input && compactLayout.matches) {
    input.placeholder = compactHints[state.workshopMode || state.searchType];
  }
  if (input) {
    input.inputMode = ['uid', 'tieba_uid', 'netease_id'].includes(state.searchType)
      && (!state.workshopMode || state.workshopMode === 'card') ? 'numeric' : 'text';
  }
}

function openWorkshopFromHome(mode, rawQuery) {
  const tab = ['card', 'collage', 'blank'].includes(mode) ? mode : 'card';
  const q = String(rawQuery || '').trim();
  if (tab === 'blank') {
    if (!q) {
      navigate('workshop', { tab: 'blank', mode: 'blank', auto: '1' });
    } else {
      navigate('workshop', { tab: 'blank', text: q });
    }
    return;
  }
  if (tab === 'collage') {
    navigate('workshop', q ? { tab: 'collage', names: q } : { tab: 'collage' });
    return;
  }
  if (!q) {
    navigate('workshop', { tab: 'card' });
    return;
  }
  const baseType = state.searchType === 'netease_id' ? 'username' : state.searchType;
  const cardType = resolveProfileQueryType(q, baseType);
  navigate('workshop', { tab: 'card', q, type: cardType });
}

function submitHomeSearch() {
  const input = $('#home-search-input');
  const q = (input ? input.value : '').trim();

  if (state.workshopMode) {
    openWorkshopFromHome(state.workshopMode, q);
    return;
  }

  if (!q) {
    toast('请先输入要查询的账号或 ID', true);
    input?.focus();
    return;
  }
  navigate('profile', { q, type: resolveProfileQueryType(q, state.searchType) });
}

/* ---------------------------------------------------------------- 最近查档 */
function syncRecentLookups(expanded = false) {
  const list = $('#home-recent-list');
  const toggle = $('#home-recent-toggle');
  const limit = compactLayout.matches ? 2 : 4;
  const more = list.childElementCount > limit;
  const open = more && expanded;
  list.classList.toggle('expanded', open);
  Array.from(list.children).forEach((chip, index) => {
    chip.classList.toggle('hidden', !open && index >= limit);
  });
  toggle.classList.toggle('hidden', !more);
  toggle.setAttribute('aria-expanded', String(open));
  toggle.textContent = open ? '收起' : '更多';
}

async function loadRecentLookups() {
  const wrap = $('#home-recent-wrap');
  const list = $('#home-recent-list');
  if (!wrap || !list) { return; }

  abortController(state.recentAbort);
  const ctrl = makeAbortController();
  state.recentAbort = ctrl;

  try {
    const data = await api('/api/profile/recent', {
      silent401: true,
      signal: ctrl ? ctrl.signal : undefined
    });
    if (!state.active || state.recentAbort !== ctrl) { return; }
    const items = (data && data.items) || [];
    if (!items.length) {
      wrap.classList.add('hidden');
      list.innerHTML = '';
      return;
    }
    wrap.classList.remove('hidden');
    list.innerHTML = items.slice(0, 10).map((item) => {
      const display = item.nickname || item.username || item.tieba_uid || item.uid || '未知用户';
      const isNetease = item.platform === 'netease';
      const qVal = isNetease
        ? String(item.uid || '')
        : String(item.username || item.tieba_uid || item.uid || '');
      const qType = isNetease
        ? 'netease_id'
        : (item.username ? 'username' : (item.tieba_uid ? 'tieba_uid' : 'uid'));
      const avatarSrc = safeMediaSrc(item.avatar_url);
      const initial = esc(display.slice(0, 1));
      const media = avatarSrc
        ? `<img src="${esc(avatarSrc)}" alt="" loading="lazy">`
        : `<span class="recent-chip-dot">${initial}</span>`;
      return `<button class="recent-chip" type="button" title="${esc(display)}" data-q="${esc(qVal)}" data-type="${esc(qType)}">` +
        `${media}<span>${esc(display)}</span></button>`;
    }).join('');
    syncRecentLookups();

    $$('img', list).forEach((img) => {
      img.addEventListener('error', () => {
        const dot = document.createElement('span');
        dot.className = 'recent-chip-dot';
        dot.textContent = (img.parentElement?.textContent || '贴').trim().slice(0, 1) || '贴';
        img.replaceWith(dot);
      }, { once: true });
    });
  } catch (err) {
    if (isAbortError(err) || state.recentAbort !== ctrl) { return; }
    wrap.classList.add('hidden');
  }
}

/* ---------------------------------------------------------------- 每日倒数与星语 */
function computeCountdownDisplay(target) {
  if (!target) { return { text: '— 天 — 时', expired: false }; }
  if (target.target_iso) {
    const ms = Date.parse(target.target_iso) - Date.now();
    if (Number.isFinite(ms)) {
      if (ms <= 0) {
        return { text: '0 天 0 时 0 分', expired: true };
      }
      const totalMin = Math.floor(ms / 60000);
      const days = Math.floor(totalMin / 1440);
      const hours = Math.floor((totalMin % 1440) / 60);
      const minutes = totalMin % 60;
      return { text: `${days} 天 ${hours} 时 ${minutes} 分`, expired: false };
    }
  }
  const days = Number(target.days) || 0;
  const hours = Number(target.hours) || 0;
  const minutes = Number(target.minutes) || 0;
  return { text: `${days} 天 ${hours} 时 ${minutes} 分`, expired: false };
}

function renderCountdown() {
  const daily = state.daily;
  if (!daily) { return; }
  const isSpring = state.countdownKind === 'spring_festival';
  const entry = isSpring ? (daily.spring_festival || daily.new_year) : (daily.new_year || daily.spring_festival);
  if (!entry) { return; }

  const labelEl = $('#daily-cd-label');
  const toggleBtn = $('#daily-cd-toggle');
  const mainEl = $('#daily-cd-main');
  const tagEl = $('#daily-cd-tagline');

  const computed = computeCountdownDisplay(entry);
  if (labelEl) { labelEl.textContent = entry.label || (isSpring ? '春节倒数' : '跨年倒数'); }
  if (toggleBtn) { toggleBtn.textContent = isSpring ? '⇄ 切跨年' : '⇄ 切春节'; }
  if (mainEl) { mainEl.textContent = computed.text; }
  if (tagEl) {
    const targetDate = String(entry.target_iso || '').slice(0, 10).trim();
    const wish = isSpring ? '迎新春团圆，岁岁欢愉' : '赴新岁烟火，万事胜意';
    tagEl.textContent = targetDate ? `${targetDate} · ${wish}` : wish;
  }

  if (computed.expired && state.active && !state.cdRefreshing) {
    state.cdRefreshing = true;
    loadDaily().finally(() => {
      clearTimeout(state.cdRefreshCooldownTimer);
      state.cdRefreshCooldownTimer = setTimeout(() => {
        state.cdRefreshing = false;
      }, 15000);
    });
  }
}

function renderHoroscopeCard() {
  const h = state.daily && state.daily.horoscope;
  if (!h) { return; }
  const nameEl = $('#daily-star-name');
  if (nameEl) { nameEl.textContent = h.name || '今日星座'; }
  const dateEl = $('#daily-star-date');
  if (dateEl) { dateEl.textContent = h.date_range || ''; }
  const scoreEl = $('#daily-star-score');
  if (scoreEl) { scoreEl.textContent = `星运 ${Number(h.score) || 85}%`; }
  const yiEl = $('#daily-star-yi');
  if (yiEl) { yiEl.textContent = h.yi ? `宜：${h.yi}` : (h.summary || ''); }
}

function renderZodiacModal() {
  const h = state.daily && state.daily.horoscope;
  if (!h) { return; }
  const titleEl = $('#zodiac-title');
  if (titleEl) { titleEl.textContent = h.name ? `${h.name} · 今日星语` : '今日星语'; }
  const subEl = $('#zodiac-sub');
  if (subEl) { subEl.textContent = [h.date_range, h.date, `综合星运 ${Number(h.score) || 85}%`].filter(Boolean).join(' · '); }

  const detailEl = $('#zodiac-detail');
  if (detailEl) {
    detailEl.innerHTML =
      `<div class="chip-row">` +
        `<span class="badge">星运 ${esc(h.score ?? 85)}%</span>` +
        (h.lucky_color ? `<span class="meta-chip">幸运色 <b>${esc(h.lucky_color)}</b></span>` : '') +
        (h.lucky_number !== undefined && h.lucky_number !== '' ? `<span class="meta-chip">幸运数 <b>${esc(h.lucky_number)}</b></span>` : '') +
      `</div>` +
      `<p class="zodiac-summary">${esc(h.summary || '今日诸事顺遂，保持好心情。')}</p>` +
      `<div class="zodiac-meta-grid">` +
        `<div class="zodiac-meta-item"><span>宜</span><strong>${esc(h.yi || '静心阅读、与友闲聊')}</strong></div>` +
        `<div class="zodiac-meta-item"><span>忌</span><strong>${esc(h.ji || '急躁争执、熬夜透支')}</strong></div>` +
      `</div>`;
  }

  const signs = h.all_signs || [];
  const grid = $('#zodiac-grid');
  if (grid) {
    grid.innerHTML = signs.map((item) => {
      const signKey = typeof item === 'string' ? item : (item.sign || item.key || item.name || '');
      const signName = typeof item === 'string' ? item : (item.name || signKey);
      const signRange = typeof item === 'string' ? '' : (item.date_range || '');
      const isActive = signKey === h.sign || signName === h.name;
      return `<button class="zodiac-btn${isActive ? ' active' : ''}" type="button" data-sign="${esc(signKey)}" aria-pressed="${isActive ? 'true' : 'false'}">` +
        `<strong>${esc(signName)}</strong>` +
        (signRange ? `<span>${esc(signRange)}</span>` : '') +
      `</button>`;
    }).join('');
  }
}

async function loadDaily(zodiacOverride) {
  abortController(state.dailyAbort);
  const ctrl = makeAbortController();
  state.dailyAbort = ctrl;
  const seq = ++state.dailySeq;

  const chosen = zodiacOverride !== undefined ? zodiacOverride : (state.zodiac || getSavedZodiac());
  const qs = chosen ? `?zodiac=${encodeURIComponent(chosen)}` : '';
  try {
    const data = await api(`/api/workshop/daily${qs}`, {
      silent401: true,
      signal: ctrl ? ctrl.signal : undefined
    });
    if (seq !== state.dailySeq) { return 'aborted'; }
    state.daily = data;
    if (data.horoscope && data.horoscope.sign) {
      state.zodiac = data.horoscope.sign;
      saveZodiac(state.zodiac);
    }
    renderCountdown();
    renderHoroscopeCard();
    if (!$('#modal-zodiac')?.classList.contains('hidden')) {
      renderZodiacModal();
    }
    return true;
  } catch (err) {
    if (isAbortError(err) || seq !== state.dailySeq) { return 'aborted'; }
    const tagEl = $('#daily-cd-tagline');
    if (tagEl) { tagEl.textContent = err.message || '每日信息加载失败'; }
    return false;
  }
}

/* ---------------------------------------------------------------- 底部抽奖核验卡片 */
async function loadLotterySummary() {
  const titleEl = $('#home-lottery-title');
  const countEl = $('#home-lottery-count');
  const bodyEl = $('#home-lottery-body');
  if (!bodyEl) { return; }

  abortController(state.lotteryAbort);
  const ctrl = makeAbortController();
  state.lotteryAbort = ctrl;

  try {
    const data = await api('/api/lottery/summary', {
      silent401: true,
      signal: ctrl ? ctrl.signal : undefined
    });
    if (!state.active) { return; }
    const total = Number(data.total_draws) || 0;
    const campaigns = Number(data.campaign_count) || 0;
    if (countEl) {
      countEl.textContent = campaigns > 0
        ? `${total} 场开奖 · ${campaigns} 个分轮活动`
        : `${total} 条开奖记录`;
    }

    const latest = data.latest;
    if (!data.has_records || !latest) {
      if (titleEl) { titleEl.classList.add('hidden'); }
      bodyEl.innerHTML =
        `<div class="teaser-empty">` +
          `<strong>还没有开奖记录</strong>` +
          `<span class="muted">用帖子回复抽取中奖者，也可以导入已有凭证核验名单。</span>` +
          `<div class="btn-row">` +
            `<a class="btn primary" href="#/lottery?tab=run">发起抽奖</a>` +
            `<a class="btn ghost small" href="#/lottery?tab=verify">离线凭证核验</a>` +
          `</div>` +
        `</div>`;
      return;
    }

    if (titleEl) {
      titleEl.classList.remove('hidden');
      titleEl.textContent = latest.title || `第 ${latest.round || 1} 轮开奖公示`;
    }
    const winners = latest.sample_winners || [];
    const metaChips = [
      latest.tid ? `<span class="meta-chip">原帖 <b>${esc(latest.tid)}</b></span>` : '',
      latest.round ? `<span class="meta-chip">轮次 <b>第 ${esc(latest.round)} 轮</b></span>` : '',
      `<span class="meta-chip">中奖 <b>${esc(latest.winner_count || 0)} 人</b></span>`,
      latest.unique_users ? `<span class="meta-chip">去重参与 <b>${esc(latest.unique_users)} 人</b></span>` : '',
      latest.created_at ? `<span class="meta-chip">开奖时间 <b>${esc(fmtIso(latest.created_at))}</b></span>` : '',
      latest.result_sha256 ? `<span class="meta-chip">结果指纹 <b>${esc(String(latest.result_sha256).slice(0, 12))}…</b></span>` : ''
    ].filter(Boolean).join('');

    const winnerRows = winners.length
      ? `<div class="teaser-winners">` + winners.map((w) => {
          const name = w.display || w.nickname || w.user_name || '匿名吧友';
          const code = w.masked_code || 'TL-••••-••••';
          return `<div class="teaser-winner-row">` +
            `<div class="tw-left"><span class="tw-floor">#${esc(w.floor || '?')}</span>` +
            `<span class="tw-name" title="${esc(name)}">${esc(name)}</span></div>` +
            `<div class="tw-right"><span class="tw-code">${esc(code)}</span>` +
            `<button class="chip-btn" type="button" data-verify-draw="${esc(latest.draw_id)}">核验 ▸</button></div>` +
          `</div>`;
        }).join('') + `</div>`
      : `<div class="teaser-empty"><span class="muted small">本场开奖凭证已归档，可前往核验中心验证完整结果。</span>` +
        `<button class="btn accent small" type="button" data-verify-draw="${esc(latest.draw_id)}">立即核验 ▸</button></div>`;

    bodyEl.innerHTML = `<div class="teaser-meta">${metaChips}</div>${winnerRows}` +
      `<div class="teaser-next"><a href="#/lottery?tab=run">发起抽奖</a>` +
      `<a href="#/lottery?tab=verify">凭码核验</a></div>`;
  } catch (err) {
    if (isAbortError(err)) { return; }
    titleEl?.classList.add('hidden');
    if (countEl) { countEl.textContent = ''; }
    bodyEl.innerHTML = `<div class="teaser-empty"><span class="muted">暂时无法读取抽奖记录</span>` +
      `<button class="btn small" type="button" data-retry-lottery>重新读取</button></div>`;
  }
}

/* ---------------------------------------------------------------- 生命周期与绑定 */
function startCountdownTimer() {
  clearInterval(state.cdTimer);
  state.cdTimer = setInterval(() => {
    if (state.active && !document.hidden) {
      renderCountdown();
    }
  }, 30000);
}

function stopCountdownTimer() {
  clearInterval(state.cdTimer);
  state.cdTimer = null;
  clearTimeout(state.cdRefreshCooldownTimer);
  state.cdRefreshCooldownTimer = null;
  state.cdRefreshing = false;
}

export function initHome() {
  if (state.initialized) { return; }
  state.initialized = true;
  compactLayout.addEventListener('change', syncSearchUi);
  compactLayout.addEventListener('change', () => syncRecentLookups());

  $('#home-type-seg')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-type]');
    if (!btn) { return; }
    state.searchType = btn.dataset.type;
    syncSearchUi();
    $('#home-search-input')?.focus();
  });

  $('#home-search-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    submitHomeSearch();
  });

  const handleQuickSelect = (card) => {
    const mode = card.dataset.workshop;
    if (!mode) { return; }
    const currentInput = ($('#home-search-input')?.value || '').trim();
    if (currentInput && state.workshopMode === mode) {
      submitHomeSearch();
      return;
    }
    state.workshopMode = state.workshopMode === mode ? null : mode;
    syncSearchUi();
    $('#home-search-input')?.focus();
  };

  $('#home-quick-grid')?.addEventListener('click', (event) => {
    const jumpEl = event.target.closest('.quick-jump, [data-jump]');
    if (jumpEl) {
      if (jumpEl.tagName === 'A' && jumpEl.getAttribute('href')) { return; }
      const jumpTab = jumpEl.dataset.jump || jumpEl.closest('.quick-card')?.dataset.workshop;
      if (jumpTab) {
        navigate('workshop', { tab: jumpTab });
        return;
      }
    }
    const card = event.target.closest('.quick-card-top')?.closest('.quick-card');
    if (card) { handleQuickSelect(card); }
  });

  $('#home-mode-reset')?.addEventListener('click', () => {
    state.workshopMode = null;
    syncSearchUi();
    $('#home-search-input')?.focus();
  });

  $('#home-mode-open')?.addEventListener('click', () => {
    const q = ($('#home-search-input')?.value || '').trim();
    openWorkshopFromHome(state.workshopMode || 'card', q);
  });

  $('#home-recent-list')?.addEventListener('click', (event) => {
    const chip = event.target.closest('.recent-chip');
    if (!chip) { return; }
    navigate('profile', { q: chip.dataset.q || '', type: chip.dataset.type || 'username' });
  });
  $('#home-recent-toggle').addEventListener('click', (event) => {
    syncRecentLookups(event.currentTarget.getAttribute('aria-expanded') !== 'true');
  });

  $('#daily-cd-toggle')?.addEventListener('click', () => {
    state.countdownKind = state.countdownKind === 'new_year' ? 'spring_festival' : 'new_year';
    renderCountdown();
  });

  const openZodiac = async () => {
    if (!state.daily || !state.daily.horoscope) {
      const res = await loadDaily();
      if (res === 'aborted') { return; }
      if (res !== true || !state.daily || !state.daily.horoscope) {
        toast('今日星语暂不可用，请稍后重试', true);
        return;
      }
    }
    renderZodiacModal();
    openModal('modal-zodiac', { focusEl: $('#zodiac-close') });
  };

  $('#daily-horoscope-card')?.addEventListener('click', openZodiac);
  bindKeyboardActivate($('#daily-horoscope-card')?.parentElement, '#daily-horoscope-card', openZodiac);

  $('#zodiac-close')?.addEventListener('click', () => {
    closeModal('modal-zodiac');
  });

  $('#zodiac-grid')?.addEventListener('click', async (event) => {
    const btn = event.target.closest('[data-sign]');
    if (!btn) { return; }
    const sign = btn.dataset.sign;
    if (!sign) { return; }
    const res = await loadDaily(sign);
    if (res === true) {
      toast('已切换今日星语');
    } else if (res === false) {
      toast('切换星座失败，请稍后重试', true);
    }
  });

  $('#home-lottery-body')?.addEventListener('click', (event) => {
    if (event.target.closest('[data-retry-lottery]')) { loadLotterySummary(); return; }
    const btn = event.target.closest('[data-verify-draw]');
    if (!btn) { return; }
    navigate('lottery', { tab: 'verify', draw: btn.dataset.verifyDraw || '' });
  });

  syncSearchUi();
}

export function activateHome() {
  state.active = true;
  document.title = '贴吧工具箱 · 查档 · 工坊 · 抽奖 · 瓜田雷达 · 监控提醒';
  loadRecentLookups();
  loadDaily();
  loadLotterySummary();
  startCountdownTimer();
}

export function deactivateHome() {
  state.active = false;
  closeModal('modal-zodiac');
  closeModal('modal-hot');
  stopCountdownTimer();
  state.dailySeq += 1;
  [state.dailyAbort, state.recentAbort, state.lotteryAbort].forEach(abortController);
  state.dailyAbort = null;
  state.recentAbort = null;
  state.lotteryAbort = null;
}
