/* 贴吧工具箱 · 入口与 Hash 路由调度 */
import {
  $, $$, parseHash, navigate, initCoreBindings, sharedContext,
  syncAuthSession, toast
} from './core.js';
import { initHome, activateHome, deactivateHome } from './home.js';
import { initAlerts, activateAlerts, deactivateAlerts, refreshAlertsSummary } from './alerts.js';
import { initSettings, openSettings } from './settings.js';

const VIEWS = {
  home: { elId: 'view-home', navKey: 'home', activate: activateHome, deactivate: deactivateHome },
  profile: {
    elId: 'view-profile', navKey: 'home',
    async load() {
      const [profile, workshop] = await Promise.all([import('./profile.js'), import('./workshop.js')]);
      workshop.initWorkshop();
      profile.initProfile();
      this.activate = profile.activateProfile;
      this.deactivate = profile.deactivateProfile;
    }
  },
  workshop: {
    elId: 'view-workshop', navKey: 'workshop',
    async load() {
      const workshop = await import('./workshop.js');
      workshop.initWorkshop();
      this.activate = workshop.activateWorkshop;
      this.deactivate = workshop.deactivateWorkshop;
    }
  },
  lottery: {
    elId: 'view-lottery', navKey: 'lottery',
    async load() {
      const lottery = await import('./lottery.js');
      lottery.initLottery();
      this.activate = lottery.activateLottery;
      this.deactivate = lottery.deactivateLottery;
    }
  },
  radar: {
    elId: 'view-radar', navKey: 'radar',
    async load() {
      const radar = await import('./radar.js');
      radar.initRadar();
      this.activate = radar.activateRadar;
      this.deactivate = radar.deactivateRadar;
      this.refresh = radar.refreshRadarState;
    }
  },
  alerts: { elId: 'view-alerts', navKey: 'alerts', activate: activateAlerts, deactivate: deactivateAlerts },
  bot: {
    elId: 'view-bot', navKey: 'bot',
    async load() {
      const bot = await import('./bot.js');
      bot.initBot();
      this.activate = bot.activateBot;
      this.deactivate = bot.deactivateBot;
      this.refresh = bot.refreshBot;
    }
  }
};

let currentRoute = null;
let routeVersion = 0;

async function applyRoute() {
  const version = ++routeVersion;
  const { route, params } = parseHash();
  const next = VIEWS[route] ? route : 'home';
  const view = VIEWS[next];
  const stage = $('#app-stage');
  stage.setAttribute('aria-busy', 'true');
  try {
    if (!view.activate) { await view.load(); }
  } catch {
    if (version === routeVersion) {
      toast('当前功能加载失败，请刷新页面重试', true);
    }
    return;
  } finally {
    if (version === routeVersion) { stage.removeAttribute('aria-busy'); }
  }
  if (version !== routeVersion) { return; }

  if (currentRoute && currentRoute !== next && VIEWS[currentRoute]) {
    VIEWS[currentRoute].deactivate();
  }

  currentRoute = next;
  sharedContext.activeRoute = next;

  Object.entries(VIEWS).forEach(([key, cfg]) => {
    const section = document.getElementById(cfg.elId);
    if (section) {
      section.classList.toggle('hidden', key !== next);
    }
  });

  const activeNav = VIEWS[next].navKey;
  $$('#main-nav .nav-pill').forEach((pill) => {
    const isCurrent = pill.dataset.route === activeNav;
    pill.classList.toggle('active', isCurrent);
    if (isCurrent) {
      pill.setAttribute('aria-current', 'page');
    } else {
      pill.removeAttribute('aria-current');
    }
  });

  const activeEl = document.activeElement;
  if (
    activeEl
    && activeEl.classList
    && activeEl.classList.contains('nav-pill')
    && activeEl.dataset.route !== activeNav
    && typeof activeEl.blur === 'function'
  ) {
    activeEl.blur();
  }

  window.scrollTo({ top: 0, behavior: 'instant' });
  try {
    await view.activate(params);
  } catch (err) {
    if (version === routeVersion && err.name !== 'AbortError') {
      toast(err.message || '读取当前页面失败', true);
    }
  }
}

function handleLegacySearchParams() {
  const sp = new URLSearchParams(location.search);
  if (!sp.toString()) { return null; }

  if (sp.has('hot') || sp.has('story') || sp.has('media')) {
    const targetParams = {};
    if (sp.has('hot')) { targetParams.hot = '1'; }
    if (sp.has('story')) { targetParams.story = sp.get('story') || ''; }
    if (sp.has('media')) { targetParams.media = sp.get('media') || ''; }
    if (!location.hash) {
      navigate('radar', targetParams);
      if (sp.has('settings')) { openSettings(); }
      return 'radar';
    }
  }
  if (sp.has('settings')) {
    setTimeout(() => openSettings(), 60);
  }
  return null;
}

function focusViewSearchInput() {
  const route = sharedContext.activeRoute;
  let target = null;
  if (route === 'home') {
    target = $('#home-search-input');
  } else if (route === 'profile') {
    target = $('#prof-search-input');
  } else if (route === 'workshop') {
    if (!$('#ws-panel-card')?.classList.contains('hidden')) {
      target = $('#ws-card-query');
    } else if (!$('#ws-panel-collage')?.classList.contains('hidden')) {
      target = $('#ws-collage-input');
    } else if (!$('#ws-panel-blank')?.classList.contains('hidden')) {
      target = $('#ws-blank-input');
    }
  } else if (route === 'radar') {
    target = $('#search')?.getClientRects().length ? $('#search') : $('#source-filter');
    if (!target?.getClientRects().length) {
      $('#radar-panes [data-pane="sources"]')?.click();
    }
  } else if (route === 'alerts') {
    target = $('#alerts-builder-card')?.classList.contains('hidden') ? $('#alerts-search') : $('#rule-ip-filters');
    if (!target?.getClientRects().length) { target = $('#alerts-qsrc-key'); }
  } else if (route === 'bot') {
    target = $('#bot-content')?.getClientRects().length ? $('#bot-content') : $('#bot-sync');
  } else if (route === 'lottery') {
    target = ['#lot-record-search', '#lot-tid', '#lot-verify-code', '#lot-verify-proof']
      .map((id) => $(id)).find((el) => el?.getClientRects().length);
  }
  if (target && typeof target.focus === 'function') {
    target.focus();
  }
}

async function boot() {
  initCoreBindings();
  $('#skip-main').addEventListener('click', (event) => {
    event.preventDefault();
    $('#app-stage').focus();
  });
  initHome();
  initSettings({
    onSaved: () => {
      if (currentRoute === 'radar') { VIEWS.radar.refresh({ silent401: true }); }
      if (currentRoute === 'bot') { VIEWS.bot.refresh(); }
      refreshAlertsSummary({ silent401: true });
    }
  });

  $('#global-radar-pill')?.addEventListener('click', () => {
    navigate('radar');
  });

  // 全局 `/` 快捷键聚焦当前视图主输入框
  document.addEventListener('keydown', (event) => {
    if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey) { return; }
    const tag = (document.activeElement?.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || document.activeElement?.isContentEditable) { return; }
    if ($$('.modal').some((m) => !m.classList.contains('hidden'))) { return; }
    event.preventDefault();
    focusViewSearchInput();
  });

  sharedContext.onAuthUpdated = (token, { forRetry = false } = {}) => {
    if (token) {
      if (currentRoute !== 'alerts') {
        refreshAlertsSummary({ silent401: true });
      }
      if (!forRetry) { applyRoute(); }
    }
  };

  await syncAuthSession();
  initAlerts();
  window.addEventListener('hashchange', applyRoute);

  const redirectedRoute = handleLegacySearchParams();
  if (!redirectedRoute) {
    applyRoute();
  }

  const activeInitial = redirectedRoute || parseHash().route;
  // 摘要同时带有雷达状态，其余页面无需下载楼层统计、监控进度或事件列表。
  if (activeInitial !== 'alerts') {
    refreshAlertsSummary({ silent401: true });
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot);
} else {
  boot();
}
