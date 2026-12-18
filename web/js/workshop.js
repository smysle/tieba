/* 贴吧工具箱 · 生成工坊（纯浏览器 HTML5 Canvas 本地绘制） */
import {
  $, api, esc, safeMediaSrc, toast, copyText, copyCanvasImage,
  downloadCanvasPng, sharedContext, splitTokens,
  makeAbortController, abortController, isAbortError, confirmDialog,
  syncSegmented, openModal, closeModal, registerModalCloseHook, navigate, replaceRoute,
  withBusy, safeFilename, resolveVipBadge, resolveProfileQueryType, PROFILE_PLACEHOLDERS
} from './core.js';

const CARD_W = 1500;
const CARD_H = 1272;
const CARD_SEARCH_TYPES = ['username', 'uid', 'tieba_uid'];
const BLANK_MODES = ['fe00', 'zwj', 'wj', 'blank'];

const blurredBackdropCache = new WeakMap();

const state = {
  activeTab: 'card',
  card: {
    searchType: 'username',
    profile: null,
    defaultAvatarImg: null,
    customAvatarImg: null,
    picker: null,
    uploads: new Map(),
    exporting: false,
    crownStyle: 'auto', // 'auto' | 'none' | 'classic' | 'year5'
    locMode: 'classic', // 'classic' | 'ip'
    customName: '',
    customAge: '',
    customSig: '',
    inputTimer: null,
    request: null,
    queryKey: ''
  },
  modal: {
    profile: null,
    defaultAvatarImg: null,
    customAvatarImg: null,
    picker: null,
    uploads: new Map(),
    exporting: false,
    crownStyle: 'auto',
    locMode: 'classic',
    customSig: '',
    request: null
  },
  collage: {
    items: [],
    avatarImgs: [],
    picker: null,
    uploads: new Map(),
    exporting: false,
    namesKey: '',
    notice: '',
    style: 'plate', // 'plate' | 'classic'
    crownStyle: 'auto',
    request: null
  },
  blank: {
    mode: 'fe00',
    lastOutput: '',
    request: null
  },
  initialized: false
};

function profileIdentityKey(p) {
  if (!p) { return ''; }
  const field = ['uid', 'tieba_uid', 'username'].find((name) => p[name]);
  return field ? `${p.platform || 'tieba'}:${field}:${p[field]}` : '';
}

function cardQueryKey() {
  return JSON.stringify([$('#ws-card-query').value.trim(), state.card.searchType]);
}

function collageInputKey() {
  return JSON.stringify(parseCollageNames($('#ws-collage-input').value));
}

function setDisabled(ids, disabled) {
  for (const id of ids) {
    const button = $('#' + id);
    if (button) { button.disabled = disabled; }
  }
}

function syncActions(panel) {
  const loading = !!panel.request;
  if (panel === state.blank) {
    setDisabled(['ws-blank-run'], loading);
    return;
  }

  const busy = loading || panel.exporting || panel.uploads.size > 0;
  if (panel === state.modal) {
    setDisabled(['legacy-copy-btn', 'legacy-save-btn', 'legacy-go-workshop'], busy || !panel.profile);
    setDisabled(['legacy-avatar-btn', 'legacy-avatar-reset'], panel.exporting || !panel.profile);
    return;
  }
  if (panel === state.card) {
    const stale = panel.queryKey ? panel.queryKey !== cardQueryKey() : !!$('#ws-card-query').value.trim();
    setDisabled(['ws-card-fetch'], busy);
    setDisabled(['ws-card-copy', 'ws-card-save'], busy || stale);
    setDisabled(['ws-card-name', 'ws-card-age', 'ws-card-sig', 'ws-card-apply'], loading);
    setDisabled(['ws-card-avatar-btn', 'ws-card-avatar-reset'], loading || panel.exporting || stale);
    return;
  }

  const changed = !!panel.namesKey && panel.namesKey !== collageInputKey();
  const unavailable = changed || !panel.items.length;
  setDisabled(['ws-collage-slot', 'ws-collage-avatar-btn'], unavailable || loading || panel.exporting);
  setDisabled(['ws-collage-copy', 'ws-collage-save'], unavailable || busy);
  setDisabled(['ws-collage-run'], busy);
  const notice = $('#ws-collage-notice');
  let message = panel.notice;
  if (changed) { message = '名单已修改，请重新生成拼图。'; }
  if (loading) { message = '正在读取资料和头像…'; }
  notice.textContent = message;
  notice.classList.toggle('hidden', !message);
}

function flushCardRender() {
  if (state.card.inputTimer === null) { return; }
  clearTimeout(state.card.inputTimer);
  state.card.inputTimer = null;
  renderCardCanvas();
}

function cancelAvatarChanges(panel) {
  if (panel.picker) { panel.picker.cancelled = true; }
  for (const upload of panel.uploads.values()) { upload.cancel?.(); }
  panel.uploads.clear();
}

function replaceRequest(panel, request = null) {
  abortController(panel.request?.ctrl);
  panel.request = request;
  if (panel.uploads) { cancelAvatarChanges(panel); }
  if (panel === state.card) { flushCardRender(); }
  syncActions(panel);
}

function beginRequest(panel, key) {
  if (panel.request?.key === key) { return null; }
  const request = { key, ctrl: makeAbortController() };
  replaceRequest(panel, request);
  return request;
}

function finishRequest(panel, request) {
  if (panel.request !== request) { return; }
  panel.request = null;
  syncActions(panel);
}

// 切换账号、批次或离开页面时，连同尚在加载的图片一起取消。
function loadAvatar(src, signal, upload = null) {
  const url = safeMediaSrc(src);
  if (!url || signal?.aborted) { return Promise.resolve(null); }
  return new Promise((resolve) => {
    const image = new Image();
    const finish = (loaded) => {
      image.onload = null;
      image.onerror = null;
      signal?.removeEventListener('abort', cancel);
      if (upload) { upload.cancel = null; }
      if (!loaded) { image.removeAttribute('src'); }
      resolve(loaded ? image : null);
    };
    const cancel = () => finish(false);
    signal?.addEventListener('abort', cancel, { once: true });
    // 本地图片可直接中断，确保恢复默认或重新选图时立即释放临时地址。
    if (upload) { upload.cancel = cancel; }
    image.onload = () => finish(true);
    image.onerror = cancel;
    image.src = url;
  });
}

async function replaceAvatar(panel, file, index, apply) {
  if (!file || panel.exporting) { return; }
  panel.uploads.get(index)?.cancel?.();
  const upload = { cancel: null };
  panel.uploads.set(index, upload);
  syncActions(panel);
  let url;
  try {
    url = URL.createObjectURL(file);
    const image = await loadAvatar(url, null, upload);
    if (panel.uploads.get(index) !== upload) { return; }
    if (!image) { throw new Error('读取图片失败，请选择有效图片'); }
    apply(image, index);
  } catch (err) {
    if (panel.uploads.get(index) === upload) { toast(err.message, true); }
  } finally {
    if (url) { URL.revokeObjectURL(url); }
    if (panel.uploads.get(index) === upload) {
      panel.uploads.delete(index);
      syncActions(panel);
    }
  }
}

function bindAvatarPicker(panel, prefix, apply) {
  const button = $('#' + prefix + '-avatar-btn');
  let input = $('#' + prefix + '-avatar-file');
  if (!button || !input) { return; }

  const selectedIndex = () => panel === state.collage ? parseInt($('#ws-collage-slot').value, 10) : 0;

  function finishPicker(event) {
    const control = event.currentTarget;
    const file = control.files?.[0];
    control.value = '';
    if (control !== input) { return; }
    const picker = panel.picker;
    panel.picker = null;
    if (event.type === 'cancel' || picker?.cancelled || button.disabled) { return; }
    const index = picker?.index ?? selectedIndex();
    if (panel === state.collage && !panel.items[index]) { return; }
    replaceAvatar(panel, file, index, apply);
  }

  function bindInput() {
    input.addEventListener('click', () => {
      // 系统选图框返回前可能切换槽位，始终以打开时的目标为准。
      panel.picker = { index: selectedIndex() };
    });
    input.addEventListener('change', finishPicker);
    input.addEventListener('cancel', finishPicker);
  }

  bindInput();
  button.addEventListener('click', () => {
    if (panel.picker) {
      // 上一次选择还没返回，隔离旧控件迟到的 change 和 cancel 事件。
      const next = input.cloneNode(false);
      input.replaceWith(next);
      input = next;
      bindInput();
    }
    input.click();
  });
}

function resetAvatar(panel) {
  cancelAvatarChanges(panel);
  panel.customAvatarImg = null;
  syncActions(panel);
}

/* ---------------------------------------------------------------- Canvas 绘制辅助 */
function roundedRectPath(ctx, x, y, w, h, r) {
  const rad = Math.max(0, Math.min(r, w / 2, h / 2));
  ctx.beginPath();
  ctx.moveTo(x + rad, y);
  ctx.lineTo(x + w - rad, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + rad);
  ctx.lineTo(x + w, y + h - rad);
  ctx.quadraticCurveTo(x + w, y + h, x + w - rad, y + h);
  ctx.lineTo(x + rad, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - rad);
  ctx.lineTo(x, y + rad);
  ctx.quadraticCurveTo(x, y, x + rad, y);
  ctx.closePath();
}

function drawCoverImage(ctx, img, x, y, w, h) {
  const iw = img.naturalWidth || img.width || 1;
  const ih = img.naturalHeight || img.height || 1;
  const scale = Math.max(w / iw, h / ih);
  const dw = iw * scale;
  const dh = ih * scale;
  const dx = x + (w - dw) / 2;
  const dy = y + (h - dh) / 2;
  ctx.drawImage(img, dx, dy, dw, dh);
}

function truncateCanvasText(ctx, text, maxWidth) {
  const raw = String(text || '');
  if (!raw || maxWidth <= 0 || ctx.measureText(raw).width <= maxWidth) {
    return raw;
  }
  let out = raw;
  while (out.length > 1 && ctx.measureText(`${out}…`).width > maxWidth) {
    out = out.slice(0, -1);
  }
  return `${out}…`;
}

function wrapLines(ctx, text, maxWidth, maxLines) {
  const raw = String(text || '').replace(/\r/g, '').trim();
  if (!raw) { return []; }
  const lines = [];
  const paragraphs = raw.split('\n');
  for (const para of paragraphs) {
    let cur = '';
    for (const ch of para) {
      const candidate = cur + ch;
      if (ctx.measureText(candidate).width > maxWidth && cur) {
        lines.push(cur);
        cur = ch;
        if (lines.length >= maxLines) { break; }
      } else {
        cur = candidate;
      }
    }
    if (lines.length >= maxLines) { break; }
    if (cur) { lines.push(cur); }
    if (lines.length >= maxLines) { break; }
  }
  if (lines.length > maxLines) {
    lines.length = maxLines;
  }
  const joined = lines.join('');
  if (raw.replace(/\n/g, '').length > joined.length && lines.length) {
    lines[lines.length - 1] = truncateCanvasText(ctx, `${lines[lines.length - 1]}…`, maxWidth);
  }
  return lines;
}

function getBlurredBackdrop(avatarImg, refW, heroH) {
  if (!avatarImg) { return null; }
  const key = `${refW}x${heroH}`;
  const cached = blurredBackdropCache.get(avatarImg);
  if (cached && cached.key === key) {
    return cached.canvas;
  }
  try {
    const w = Math.max(120, Math.round(refW / 5));
    const h = Math.max(120, Math.round(heroH / 5));
    const blurRadius = Math.max(4, Math.round(52 / 5));
    const padX = Math.max(16, Math.round(100 * (w / refW)));
    const padY = Math.max(16, Math.round(100 * (h / heroH)));
    const off = document.createElement('canvas');
    off.width = w;
    off.height = h;
    const octx = off.getContext('2d');
    if (!octx) { return null; }
    octx.fillStyle = '#14161e';
    octx.fillRect(0, 0, w, h);
    octx.filter = `blur(${blurRadius}px) brightness(0.44) saturate(1.14)`;
    drawCoverImage(octx, avatarImg, -padX, -padY, w + padX * 2, h + padY * 2);
    octx.filter = 'none';
    blurredBackdropCache.set(avatarImg, { key, canvas: off });
    return off;
  } catch {
    return null;
  }
}

function normalizeCrownStyle(raw) {
  return ['auto', 'none', 'classic', 'year5'].includes(raw) ? raw : 'auto';
}

function resolveCrownInfo(crownStyle, vip) {
  const style = normalizeCrownStyle(crownStyle);
  if (style === 'none') {
    return { mode: 'none', level: 0 };
  }
  if (style === 'classic') {
    return { mode: 'classic', level: 1 };
  }
  if (style === 'year5') {
    return { mode: 'year5', level: 5 };
  }
  const badge = resolveVipBadge(vip);
  return { mode: badge.mode, level: badge.displayLevel };
}

function drawCrownBadge(ctx, cx, cy, size, crownStyle, vip) {
  const info = resolveCrownInfo(crownStyle, vip);
  const mode = info.mode;
  if (mode === 'none') { return 0; }

  ctx.save();
  const isYear = mode === 'year5';
  const w = size * 1.18;
  const h = size * 0.94;
  const x = cx - w / 2;
  const y = cy - h / 2;

  // 1. 贴吧原版风格立体金红三尖皇冠主体
  ctx.save();
  ctx.shadowColor = 'rgba(0,0,0,0.42)';
  ctx.shadowBlur = Math.max(4, size * 0.18);
  ctx.shadowOffsetY = Math.max(1.5, size * 0.06);

  const bodyTop = y + h * 0.14;
  const bandTop = y + h * 0.72;
  const bodyBottom = y + h * 0.90;

  ctx.beginPath();
  ctx.moveTo(x + w * 0.11, bandTop);
  ctx.lineTo(x + w * 0.05, y + h * 0.28);
  ctx.lineTo(x + w * 0.30, y + h * 0.50);
  ctx.lineTo(x + w * 0.50, bodyTop);
  ctx.lineTo(x + w * 0.70, y + h * 0.50);
  ctx.lineTo(x + w * 0.95, y + h * 0.28);
  ctx.lineTo(x + w * 0.89, bandTop);
  ctx.closePath();

  const crownGrad = ctx.createLinearGradient(x, bodyTop, x, bodyBottom);
  if (isYear) {
    crownGrad.addColorStop(0, '#fff4b8');
    crownGrad.addColorStop(0.35, '#ffc837');
    crownGrad.addColorStop(0.78, '#f08c14');
    crownGrad.addColorStop(1, '#c95c06');
  } else {
    crownGrad.addColorStop(0, '#fff7cf');
    crownGrad.addColorStop(0.4, '#ffd24c');
    crownGrad.addColorStop(0.85, '#eba01c');
    crownGrad.addColorStop(1, '#c5770a');
  }
  ctx.fillStyle = crownGrad;
  ctx.fill();
  ctx.lineWidth = Math.max(1.2, size * 0.036);
  ctx.strokeStyle = '#ffec9e';
  ctx.lineJoin = 'round';
  ctx.stroke();
  ctx.restore();

  // 2. 皇冠底部金边底座与红宝石点缀
  const bandH = h * 0.20;
  roundedRectPath(ctx, x + w * 0.10, bandTop - bandH * 0.18, w * 0.80, bandH, bandH * 0.42);
  const bandGrad = ctx.createLinearGradient(x + w * 0.10, bandTop, x + w * 0.90, bandTop);
  bandGrad.addColorStop(0, '#d97b0b');
  bandGrad.addColorStop(0.5, '#ffe88a');
  bandGrad.addColorStop(1, '#cf7008');
  ctx.fillStyle = bandGrad;
  ctx.fill();

  // 中央红宝石菱形/圆点
  ctx.beginPath();
  ctx.arc(cx, y + h * 0.54, Math.max(2, size * 0.075), 0, Math.PI * 2);
  ctx.fillStyle = isYear ? '#e62a2a' : '#ff7a1a';
  ctx.fill();
  ctx.lineWidth = Math.max(0.8, size * 0.024);
  ctx.strokeStyle = '#fff4c4';
  ctx.stroke();

  // 3. 三颗顶端亮珠
  const dotR = Math.max(2.2, size * 0.072);
  const tips = [
    [x + w * 0.06, y + h * 0.25, dotR * 0.92],
    [x + w * 0.50, y + h * 0.11, dotR * 1.12],
    [x + w * 0.94, y + h * 0.25, dotR * 0.92]
  ];
  tips.forEach(([tx, ty, r]) => {
    ctx.beginPath();
    ctx.arc(tx, ty, r, 0, Math.PI * 2);
    ctx.fillStyle = '#fff5bd';
    ctx.fill();
    ctx.lineWidth = Math.max(0.8, size * 0.022);
    ctx.strokeStyle = '#e58e12';
    ctx.stroke();
  });

  // 4. 年费/高等级右下角经典红底白字等级角标（与档案页共用 resolveVipBadge）
  if (isYear) {
    const lvNum = info.level;
    const tagS = size * 0.48;
    const tagX = x + w - tagS * 0.88;
    const tagY = y + h - tagS * 0.88;
    roundedRectPath(ctx, tagX, tagY, tagS, tagS, tagS * 0.24);
    const tagGrad = ctx.createLinearGradient(tagX, tagY, tagX, tagY + tagS);
    tagGrad.addColorStop(0, '#ff453a');
    tagGrad.addColorStop(1, '#c8101c');
    ctx.fillStyle = tagGrad;
    ctx.fill();
    ctx.lineWidth = Math.max(1.2, size * 0.036);
    ctx.strokeStyle = '#fff4c8';
    ctx.stroke();

    ctx.fillStyle = '#ffffff';
    ctx.font = `800 ${Math.round(tagS * 0.74)}px -apple-system,"PingFang SC",sans-serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(lvNum), tagX + tagS / 2, tagY + tagS / 2 + size * 0.02);
  }

  ctx.restore();
  return w;
}

function drawLocationPin(ctx, cx, cy) {
  const r = 13;
  const headY = cy - 5;
  const tipY = cy + 19;

  ctx.save();
  ctx.strokeStyle = 'rgba(255,255,255,0.88)';
  ctx.lineWidth = 3.8;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';

  ctx.beginPath();
  ctx.moveTo(cx, tipY);
  ctx.bezierCurveTo(cx - r * 0.94, cy + 8, cx - r, cy + 1, cx - r, headY);
  ctx.arc(cx, headY, r, Math.PI, 0, false);
  ctx.bezierCurveTo(cx + r, cy + 1, cx + r * 0.94, cy + 8, cx, tipY);
  ctx.closePath();
  ctx.stroke();

  ctx.beginPath();
  ctx.lineWidth = 3.4;
  ctx.arc(cx, headY, 4.5, 0, Math.PI * 2);
  ctx.stroke();
  ctx.restore();
}

function formatAgeLine(profile, customAge) {
  if (customAge && customAge.trim()) { return customAge.trim(); }
  if (profile && profile.tb_age !== undefined && profile.tb_age !== null && String(profile.tb_age) !== '') {
    const raw = String(profile.tb_age).trim();
    return raw.includes('年') ? `吧龄：${raw}` : `吧龄：${raw}年`;
  }
  return '吧龄：未知';
}

function drawLegacyProfileCard(ctx, rect, profile, opts = {}) {
  const {
    variant = 'classic', // 'classic' | 'plate'
    avatarImg = null,
    crownStyle = 'auto',
    locMode = 'classic', // 'classic' | 'ip'
    customName = '',
    customAge = '',
    customSig = '',
    cornerRadius = 0
  } = opts;

  const p = profile || {};
  const displayName = String(customName || p.nickname || p.username || p.tieba_uid || p.uid || '贴吧用户').trim() || '贴吧用户';
  const ageLine = formatAgeLine(p, customAge);
  const sigText = String(customSig !== undefined && customSig !== '' ? customSig : (p.intro || '这个人很懒，什么都没有留下')).trim();
  const ipLabel = (locMode === 'ip' && p.ip_address)
    ? `IP属地：${p.ip_address}`
    : '该用户未共享位置信息';
  const crownMode = resolveCrownInfo(crownStyle, p.vip).mode;

  ctx.save();
  if (cornerRadius > 0) {
    roundedRectPath(ctx, rect.x, rect.y, rect.w, rect.h, cornerRadius);
    ctx.clip();
  } else {
    ctx.beginPath();
    ctx.rect(rect.x, rect.y, rect.w, rect.h);
    ctx.clip();
  }

  const refW = variant === 'plate' ? 900 : CARD_W;
  const refH = variant === 'plate' ? 900 : CARD_H;
  ctx.translate(rect.x, rect.y);
  ctx.scale(rect.w / refW, rect.h / refH);

  const heroH = variant === 'plate' ? refH : 884;

  // 1. 顶部深邃丝滑模糊暗背景（复刻贴吧旧版主页质感）
  ctx.save();
  ctx.beginPath();
  ctx.rect(0, 0, refW, heroH);
  ctx.clip();
  const cachedBlur = getBlurredBackdrop(avatarImg, refW, heroH);
  if (cachedBlur) {
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(cachedBlur, 0, 0, refW, heroH);
  } else {
    const grad = ctx.createLinearGradient(0, 0, refW, heroH);
    grad.addColorStop(0, '#2a2b36');
    grad.addColorStop(0.55, '#1d1e27');
    grad.addColorStop(1, '#14151c');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, refW, heroH);
  }

  const vignette = ctx.createLinearGradient(0, 0, 0, heroH);
  vignette.addColorStop(0, 'rgba(14,15,21,0.24)');
  vignette.addColorStop(0.55, 'rgba(18,19,26,0.40)');
  vignette.addColorStop(1, 'rgba(20,22,30,0.78)');
  ctx.fillStyle = vignette;
  ctx.fillRect(0, 0, refW, heroH);
  ctx.restore();

  // 2. 居中俐落方形头像（极细半透微边，无花哨黄框）
  const avSize = variant === 'plate' ? 306 : 368;
  const avX = (refW - avSize) / 2;
  const avY = variant === 'plate' ? 148 : 136;
  const avR = variant === 'plate' ? 14 : 6;

  ctx.save();
  ctx.shadowColor = 'rgba(0,0,0,0.42)';
  ctx.shadowBlur = 32;
  ctx.shadowOffsetY = 12;
  roundedRectPath(ctx, avX, avY, avSize, avSize, avR);
  ctx.fillStyle = '#1f212b';
  ctx.fill();
  ctx.restore();

  ctx.save();
  roundedRectPath(ctx, avX, avY, avSize, avSize, avR);
  ctx.clip();
  if (avatarImg) {
    drawCoverImage(ctx, avatarImg, avX, avY, avSize, avSize);
  } else {
    const fg = ctx.createLinearGradient(avX, avY, avX + avSize, avY + avSize);
    fg.addColorStop(0, '#f4dce6');
    fg.addColorStop(1, '#d8b4c4');
    ctx.fillStyle = fg;
    ctx.fillRect(avX, avY, avSize, avSize);
    ctx.fillStyle = '#4e2839';
    ctx.font = `700 ${Math.round(avSize * 0.42)}px "Songti SC","Noto Serif SC",serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(displayName.slice(0, 1) || '贴', avX + avSize / 2, avY + avSize / 2 + 4);
  }
  ctx.restore();

  // 极细 2px 透明白描边，凸显头像边界
  ctx.save();
  roundedRectPath(ctx, avX, avY, avSize, avSize, avR);
  ctx.lineWidth = 2.5;
  ctx.strokeStyle = 'rgba(255,255,255,0.22)';
  ctx.stroke();
  ctx.restore();

  // 3. 左侧经典皇冠 + 右侧白色用户名（居中对齐）
  const nameY = variant === 'plate' ? 548 : 598;
  const nameFontSize = variant === 'plate' ? 54 : 66;
  ctx.font = `600 ${nameFontSize}px -apple-system,"PingFang SC","Microsoft YaHei",sans-serif`;
  const crownSize = variant === 'plate' ? 52 : 66;
  const crownW = crownMode === 'none' ? 0 : crownSize * 1.18;
  const gap = crownW > 0 ? (variant === 'plate' ? 14 : 20) : 0;
  const maxNameW = refW - (crownW > 0 ? (crownW + gap + 140) : 140);
  const shownName = truncateCanvasText(ctx, displayName, maxNameW);
  const nameW = ctx.measureText(shownName).width;
  const totalRowW = crownW + gap + nameW;
  const startX = (refW - totalRowW) / 2;

  if (crownMode !== 'none') {
    drawCrownBadge(ctx, startX + crownW / 2, nameY, crownSize, crownStyle, p.vip);
  }

  ctx.save();
  ctx.shadowColor = 'rgba(0,0,0,0.40)';
  ctx.shadowBlur = 10;
  ctx.fillStyle = '#ffffff';
  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  ctx.fillText(shownName, startX + crownW + gap, nameY + 2);
  ctx.restore();

  // 4. 吧龄副行（干净单行）
  const ageY = variant === 'plate' ? 632 : 700;
  ctx.save();
  ctx.font = `400 ${variant === 'plate' ? 32 : 40}px -apple-system,"PingFang SC",sans-serif`;
  ctx.fillStyle = 'rgba(255,255,255,0.78)';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  const shownAge = truncateCanvasText(ctx, ageLine, refW - 120);
  ctx.fillText(shownAge, refW / 2, ageY);
  ctx.restore();

  if (variant === 'plate') {
    const footText = p.tieba_uid
      ? `贴吧号 ${p.tieba_uid}${p.ip_address ? ` · ${p.ip_address}` : ''}`
      : (p.ip_address ? `IP 属地 · ${p.ip_address}` : '百度贴吧档案铭牌');
    ctx.save();
    roundedRectPath(ctx, 180, 718, 540, 74, 37);
    ctx.fillStyle = 'rgba(255,255,255,0.12)';
    ctx.fill();
    ctx.strokeStyle = 'rgba(255,255,255,0.20)';
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.font = '500 28px -apple-system,"PingFang SC",sans-serif';
    ctx.fillStyle = 'rgba(255,255,255,0.88)';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    const shownFoot = truncateCanvasText(ctx, footText, 476);
    ctx.fillText(shownFoot, refW / 2, 755);
    ctx.restore();
    ctx.restore();
    return;
  }

  // 5. 经典版：深色底栏（关注框按钮 | 位置信息）
  const barY = heroH;
  const barH = 188;
  ctx.fillStyle = '#21232d';
  ctx.fillRect(0, barY, refW, barH);

  ctx.fillStyle = 'rgba(255,255,255,0.06)';
  ctx.fillRect(0, barY, refW, 2);

  const midY = barY + barH / 2;
  const btnX = 64;
  const btnW = 248;
  const btnH = 100;
  const btnY = midY - btnH / 2;

  ctx.save();
  roundedRectPath(ctx, btnX, btnY, btnW, btnH, 16);
  ctx.fillStyle = 'rgba(255,255,255,0.08)';
  ctx.fill();
  ctx.lineWidth = 2.5;
  ctx.strokeStyle = 'rgba(255,255,255,0.34)';
  ctx.stroke();

  ctx.fillStyle = '#ffffff';
  ctx.font = '500 42px -apple-system,"PingFang SC",sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText('关注', btnX + btnW / 2, midY + 2);

  // 细竖分隔线
  const divX = btnX + btnW + 48;
  ctx.fillStyle = 'rgba(255,255,255,0.16)';
  ctx.fillRect(divX, midY - 34, 2, 68);

  // 定位图标 + 位置信息文案
  const pinCx = divX + 66;
  drawLocationPin(ctx, pinCx, midY);
  ctx.textAlign = 'left';
  ctx.fillStyle = 'rgba(255,255,255,0.88)';
  ctx.font = '400 40px -apple-system,"PingFang SC",sans-serif';
  const shownIp = truncateCanvasText(ctx, ipLabel, refW - (pinCx + 42) - 64);
  ctx.fillText(shownIp, pinCx + 36, midY + 2);
  ctx.restore();

  // 6. 经典版：底部纯白单行个性签名栏（无水印）
  const sigY = barY + barH;
  const sigH = refH - sigY;
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, sigY, refW, sigH);

  ctx.save();
  const sigMidY = sigY + sigH / 2;
  ctx.fillStyle = '#9ea2ad';
  ctx.font = '400 42px -apple-system,"PingFang SC",sans-serif';
  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  ctx.fillText('个性...', 66, sigMidY);

  ctx.fillStyle = '#1b1d24';
  ctx.font = '400 44px -apple-system,"PingFang SC",sans-serif';
  const sigStartX = 248;
  const sigMaxW = refW - sigStartX - 66;
  const sigLines = wrapLines(ctx, sigText, sigMaxW, 2);
  if (sigLines.length <= 1) {
    ctx.fillText(sigLines[0] || '', sigStartX, sigMidY);
  } else {
    ctx.fillText(sigLines[0], sigStartX, sigMidY - 28);
    ctx.fillText(sigLines[1], sigStartX, sigMidY + 30);
  }
  ctx.restore();

  ctx.restore();
}

/* ---------------------------------------------------------------- 1. 旧版截图逻辑 */
function getAvatarFetchUrl(profile) {
  if (!profile) { return ''; }
  if (profile.avatar_url && safeMediaSrc(profile.avatar_url)) {
    return profile.avatar_url;
  }
  if (profile.portrait) {
    return `/api/profile/avatar?portrait=${encodeURIComponent(profile.portrait)}`;
  }
  return '';
}

function renderCardCanvas() {
  const canvas = $('#ws-card-canvas');
  if (!canvas) { return; }
  if (canvas.width !== CARD_W || canvas.height !== CARD_H) {
    canvas.width = CARD_W;
    canvas.height = CARD_H;
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) { return; }

  const demoProfile = {
    username: '贴吧吧友',
    nickname: '热爱 ID 的你',
    tb_age: '10.0',
    ip_address: '北京',
    intro: '在上方输入贴吧用户名、内部数字 ID 或贴吧号，点击「读取并生成」即可复刻经典旧版名片。',
    stats: { posts: 1024 },
    vip: { level: 5, is_year: true }
  };

  const p = state.card.profile || demoProfile;
  const avatarImg = state.card.customAvatarImg || state.card.defaultAvatarImg || null;

  drawLegacyProfileCard(ctx, { x: 0, y: 0, w: CARD_W, h: CARD_H }, p, {
    variant: 'classic',
    avatarImg,
    crownStyle: state.card.crownStyle,
    locMode: state.card.locMode,
    customName: state.card.customName,
    customAge: state.card.customAge,
    customSig: state.card.customSig
  });
}

/* ---------------------------------------------------------------- 1B. 档案页旧版截图快捷弹窗 */
function renderLegacyModalCanvas() {
  const canvas = $('#legacy-modal-canvas');
  if (!canvas || !state.modal.profile) { return; }
  if (canvas.width !== CARD_W || canvas.height !== CARD_H) {
    canvas.width = CARD_W;
    canvas.height = CARD_H;
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) { return; }

  const p = state.modal.profile;
  const avatarImg = state.modal.customAvatarImg || state.modal.defaultAvatarImg || null;
  drawLegacyProfileCard(ctx, { x: 0, y: 0, w: CARD_W, h: CARD_H }, p, {
    variant: 'classic',
    avatarImg,
    crownStyle: state.modal.crownStyle,
    locMode: state.modal.locMode,
    customSig: state.modal.customSig
  });
}

function syncLegacyModalCrown(crown) {
  const valid = normalizeCrownStyle(crown);
  state.modal.crownStyle = valid;
  syncSegmented('#legacy-crown-seg', '[data-crown]', valid, 'crown', 'aria-pressed');
  return valid;
}

function syncLegacyModalLocLabel() {
  const btn = $('#legacy-loc-toggle');
  if (!btn) { return; }
  const hasIp = !!(state.modal.profile && state.modal.profile.ip_address);
  btn.classList.toggle('hidden', !hasIp);
  btn.textContent = state.modal.locMode === 'ip' ? '切回未共享位置' : `显示 IP 属地 (${state.modal.profile?.ip_address || ''})`;
}

export async function openLegacyCardModal(profile) {
  if (!profile) { return; }
  const modal = state.modal;
  modal.profile = profile;
  const request = beginRequest(modal, profile);
  if (!request) { return; }
  modal.defaultAvatarImg = null;
  modal.customAvatarImg = null;
  modal.locMode = 'classic';
  modal.customSig = '';

  syncLegacyModalCrown('auto');
  syncLegacyModalLocLabel();
  $('#legacy-sig-input').value = '';
  $('#legacy-avatar-reset').classList.add('hidden');
  const status = $('#legacy-status-text');
  status.textContent = '正在合成旧版主页截图…';
  renderLegacyModalCanvas();
  openModal('modal-legacy-card', { focusEl: $('#legacy-modal-close-x') });

  try {
    const image = await loadAvatar(getAvatarFetchUrl(profile), request.ctrl?.signal);
    if (modal.request !== request) { return; }
    modal.defaultAvatarImg = image;
    if (image && !modal.customAvatarImg) { renderLegacyModalCanvas(); }
    status.textContent = '已生成，可保存下载';
  } finally {
    finishRequest(modal, request);
  }
}

function applyProfileToCard(profile, image, prefs) {
  const card = state.card;
  const key = profileIdentityKey(profile);
  if (prefs || !key || key !== profileIdentityKey(card.profile)) {
    card.customAvatarImg = prefs?.customAvatarImg || null;
  }
  card.profile = profile;
  card.queryKey = cardQueryKey();
  card.defaultAvatarImg = image;
  card.customName = String(profile.nickname || profile.username || profile.tieba_uid || profile.uid || '').trim();
  card.customAge = formatAgeLine(profile, '');
  card.customSig = String(prefs?.customSig || profile.intro || '');
  if (prefs?.crownStyle) { syncCardCrownSeg(prefs.crownStyle); }
  if (prefs?.locMode) { syncCardLocSeg(prefs.locMode); }

  $('#ws-card-name').value = card.customName;
  $('#ws-card-age').value = card.customAge;
  $('#ws-card-sig').value = card.customSig;
  renderCardCanvas();
}

async function fetchCardProfile(query, type, pending = null) {
  const q = String(query || '').trim();
  if (!q && !pending) {
    toast('请先输入贴吧用户名、内部数字 ID 或贴吧号', true);
    return;
  }
  const reqType = type === 'auto' ? 'auto' : resolveProfileQueryType(q, type || 'username');
  const request = beginRequest(state.card, pending || JSON.stringify([q, reqType]));
  if (!request) { return; }
  const signal = request.ctrl?.signal;
  try {
    let profile = pending?.profile || pending;
    if (!profile) {
      const qs = new URLSearchParams({ q, type: reqType });
      const data = await api(`/api/profile/lookup?${qs}`, { signal });
      if (state.card.request !== request) { return; }
      profile = data.profile;
      if (!profile) { throw new Error('未获取到用户资料'); }
    }
    const image = pending?.prefs?.defaultAvatarImg !== undefined
      ? pending.prefs.defaultAvatarImg
      : await loadAvatar(getAvatarFetchUrl(profile), signal);
    if (state.card.request !== request) { return; }
    if (reqType === 'auto') { syncCardTypeSeg(profile.id_type); }
    applyProfileToCard(profile, image, pending?.prefs);
    if (!pending) { toast('旧版名片已生成'); }
  } catch (err) {
    if (!isAbortError(err) && state.card.request === request) { toast(err.message, true); }
  } finally {
    finishRequest(state.card, request);
  }
}

/* ---------------------------------------------------------------- 2. ID 拼图逻辑 */
function parseCollageNames(raw) {
  return splitTokens(raw, { sep: /[\n\r,，、\t ]+/, dedupe: true });
}

function updateCollageCount() {
  const names = parseCollageNames($('#ws-collage-input')?.value || '');
  const countEl = $('#ws-collage-count');
  if (countEl) {
    countEl.textContent = `${names.length} / 16`;
  }
}

function updateCollageSlotSelect() {
  const select = $('#ws-collage-slot');
  const btn = $('#ws-collage-avatar-btn');
  if (!select || !btn) { return; }
  const items = state.collage.items;
  if (!items.length) {
    select.innerHTML = '<option value="">请先生成拼图</option>';
    btn.disabled = true;
    return;
  }
  select.innerHTML = items.map((p, idx) => {
    const label = p.nickname || p.username || p.uid || `卡片 ${idx + 1}`;
    return `<option value="${idx}">#${idx + 1} ${esc(label)}</option>`;
  }).join('');
  btn.disabled = false;
}

function renderCollageCanvas() {
  const canvas = $('#ws-collage-canvas');
  if (!canvas) { return; }
  const ctx = canvas.getContext('2d');
  if (!ctx) { return; }

  const items = state.collage.items;
  if (!items.length) {
    if (canvas.width !== 1200 || canvas.height !== 520) {
      canvas.width = 1200;
      canvas.height = 520;
    }
    ctx.fillStyle = '#fbf6f4';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = 'rgba(130,82,100,0.18)';
    ctx.lineWidth = 2;
    roundedRectPath(ctx, 28, 28, canvas.width - 56, canvas.height - 56, 26);
    ctx.stroke();
    ctx.fillStyle = '#6b515b';
    ctx.font = '500 30px "Songti SC","Noto Serif SC",serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('在上方输入多名贴吧 ID，点击「批量拉取并生成拼图」', canvas.width / 2, canvas.height / 2);
    return;
  }

  const n = items.length;
  const cols = n === 1 ? 1 : (n === 2 || n === 4 ? 2 : (n <= 9 ? 3 : 4));
  const rows = Math.ceil(n / cols);
  const isClassic = state.collage.style === 'classic';
  const cardW = isClassic ? 520 : 420;
  const cardH = isClassic ? Math.round(cardW * (CARD_H / CARD_W)) : 420;
  const pad = 44;
  const gap = 26;
  const headerH = 74;
  const footerH = 44;

  const totalW = pad * 2 + cols * cardW + (cols - 1) * gap;
  const totalH = headerH + rows * cardH + (rows - 1) * gap + footerH;

  if (canvas.width !== totalW || canvas.height !== totalH) {
    canvas.width = totalW;
    canvas.height = totalH;
  }

  const bg = ctx.createLinearGradient(0, 0, totalW, totalH);
  bg.addColorStop(0, '#fdfaf8');
  bg.addColorStop(0.5, '#f9eff3');
  bg.addColorStop(1, '#f7f0eb');
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, totalW, totalH);

  ctx.save();
  ctx.fillStyle = '#211419';
  ctx.font = '600 30px "Songti SC","Noto Serif SC",serif';
  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  ctx.fillText(`贴吧 ID 拼图 · 共 ${n} 位`, pad, headerH / 2 + 4);

  ctx.fillStyle = '#8a747e';
  ctx.font = '500 20px -apple-system,"PingFang SC",sans-serif';
  ctx.textAlign = 'right';
  ctx.fillText(isClassic ? '经典全貌' : '纯净铭牌', totalW - pad, headerH / 2 + 4);
  ctx.restore();

  // 按网格绘制各用户卡片
  items.forEach((profile, idx) => {
    const col = idx % cols;
    const row = Math.floor(idx / cols);
    const x = pad + col * (cardW + gap);
    const y = headerH + row * (cardH + gap);

    ctx.save();
    ctx.shadowColor = 'rgba(58,32,44,0.14)';
    ctx.shadowBlur = 22;
    ctx.shadowOffsetY = 8;
    roundedRectPath(ctx, x, y, cardW, cardH, 24);
    ctx.fillStyle = '#ffffff';
    ctx.fill();
    ctx.restore();

    const avatarImg = state.collage.avatarImgs[idx] || null;
    drawLegacyProfileCard(ctx, { x, y, w: cardW, h: cardH }, profile, {
      variant: isClassic ? 'classic' : 'plate',
      avatarImg,
      crownStyle: state.collage.crownStyle,
      cornerRadius: 24
    });
  });

  ctx.save();
  ctx.fillStyle = '#a08c95';
  ctx.font = '400 18px -apple-system,"PingFang SC",sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText('Tieba Toolbox · 本地 Canvas 拼图合成', totalW / 2, totalH - footerH / 2);
  ctx.restore();
}

async function loadCollageAvatars(items, request) {
  // 同一批只加载一次相同头像，用固定数量的并发请求保留原始名片顺序。
  const urls = items.map(getAvatarFetchUrl);
  const queue = [...new Set(urls.filter(Boolean))];
  const images = new Map();
  async function worker() {
    while (queue.length && state.collage.request === request) {
      const url = queue.shift();
      const image = await loadAvatar(url, request.ctrl?.signal);
      images.set(url, image);
    }
  }
  await Promise.all(Array.from({ length: Math.min(4, queue.length) }, worker));
  return urls.map((url) => images.get(url) || null);
}

async function runCollage() {
  const names = parseCollageNames($('#ws-collage-input').value);
  if (!names.length) {
    toast('请先输入至少一个贴吧用户名', true);
    return;
  }

  const collage = state.collage;
  const request = beginRequest(collage, JSON.stringify(names));
  if (!request) { return; }
  try {
    const data = await api('/api/workshop/collage', {
      method: 'POST', body: { names }, signal: request.ctrl?.signal
    });
    if (collage.request !== request) { return; }
    const items = data.items || [];
    const images = await loadCollageAvatars(items, request);
    if (collage.request !== request) { return; }

    const notes = [];
    if (data.truncated) {
      notes.push(`已自动截断至前 16 位（共提交 ${data.total_requested || names.length} 位）`);
    }
    if (data.errors?.length) {
      const failedNames = data.errors.map((e) => `${e.name}(${e.error})`).join('、');
      notes.push(`以下账号查询失败：${failedNames}`);
    }
    collage.notice = notes.join('；');
    collage.items = items;
    collage.avatarImgs = images;
    collage.namesKey = request.key;
    sharedContext.collageQueue = names.slice(0, 16);
    updateCollageSlotSelect();
    renderCollageCanvas();
    if (items.length) { toast(`已生成 ${items.length} 人 ID 拼图`); }
    else { toast('未能拉取到任何有效用户资料', true); }
  } catch (err) {
    if (!isAbortError(err) && collage.request === request) { toast(err.message, true); }
  } finally {
    finishRequest(collage, request);
  }
}

/* ---------------------------------------------------------------- 3. 空白代码生成 */
function clearBlankResult() {
  replaceRequest(state.blank);
  state.blank.lastOutput = '';
  $('#ws-blank-result').classList.add('hidden');
}

function setBlankMode(mode) {
  const valid = BLANK_MODES.includes(mode) ? mode : 'fe00';
  if (state.blank.mode !== valid) { clearBlankResult(); }
  state.blank.mode = valid;
  syncSegmented('#ws-blank-modes', '[data-mode]', valid, 'mode', 'aria-pressed');
  return valid;
}

async function runBlankCode() {
  const text = $('#ws-blank-input')?.value || '';
  const request = beginRequest(state.blank, JSON.stringify([text, state.blank.mode]));
  if (!request) { return; }
  state.blank.lastOutput = '';
  $('#ws-blank-result').classList.add('hidden');
  try {
    const data = await api('/api/workshop/blank-code', {
      method: 'POST',
      body: { text, mode: state.blank.mode },
      signal: request.ctrl?.signal
    });
    if (state.blank.request !== request) { return; }
    state.blank.lastOutput = data.output || '';
    $('#ws-blank-width').textContent = String(data.display_width ?? 0);
    $('#ws-blank-chars').textContent = String(data.char_count ?? state.blank.lastOutput.length);
    $('#ws-blank-hint').textContent = data.hint || '已生成隐形占位文本，可直接粘贴使用。';
    $('#ws-blank-output').textContent = state.blank.lastOutput;
    const cps = data.codepoints || [];
    $('#ws-blank-codepoints').innerHTML = cps.slice(0, 64).map((cp) => {
      const label = typeof cp === 'string' ? cp : (cp.code || cp.hex || JSON.stringify(cp));
      return `<span class="cp-pill">${esc(label)}</span>`;
    }).join('');
    $('#ws-blank-result')?.classList.remove('hidden');
  } catch (err) {
    if (isAbortError(err) || state.blank.request !== request) { return; }
    toast(err.message, true);
  } finally {
    finishRequest(state.blank, request);
  }
}

/* ---------------------------------------------------------------- 切换标签与绑定 */
function syncCardTypeSeg(type) {
  const valid = CARD_SEARCH_TYPES.includes(type) ? type : 'username';
  state.card.searchType = valid;
  $('#ws-card-query').placeholder = PROFILE_PLACEHOLDERS[valid];
  syncSegmented('#ws-card-type-seg', '[data-type]', valid, 'type', 'aria-pressed');
  return valid;
}

function syncCardCrownSeg(crown) {
  const valid = normalizeCrownStyle(crown);
  state.card.crownStyle = valid;
  syncSegmented('#ws-card-crown-seg', '[data-crown]', valid, 'crown', 'aria-pressed');
  return valid;
}

function syncCardLocSeg(loc) {
  const valid = loc === 'ip' ? 'ip' : 'classic';
  state.card.locMode = valid;
  syncSegmented('#ws-card-loc-seg', '[data-loc]', valid, 'loc', 'aria-pressed');
  return valid;
}

function syncCollageStyleSeg(style) {
  const valid = style === 'classic' ? 'classic' : 'plate';
  state.collage.style = valid;
  syncSegmented('#ws-collage-style', '[data-style]', valid, 'style', 'aria-pressed');
  return valid;
}

function syncCollageCrownSeg(crown) {
  const valid = normalizeCrownStyle(crown);
  state.collage.crownStyle = valid;
  syncSegmented('#ws-collage-crown', '[data-crown]', valid, 'crown', 'aria-pressed');
  return valid;
}

function setWorkshopTab(tab) {
  const valid = ['card', 'collage', 'blank'].includes(tab) ? tab : 'card';
  if (valid !== state.activeTab) { replaceRequest(state[state.activeTab]); }
  state.activeTab = valid;
  syncSegmented('#ws-tabs', '.tab-pill', valid, 'tab', 'aria-selected');
  ['card', 'collage', 'blank'].forEach((name) => {
    $(`#ws-panel-${name}`)?.classList.toggle('hidden', name !== valid);
  });
  if (valid === 'card') { renderCardCanvas(); }
  if (valid === 'collage') { renderCollageCanvas(); }
  return valid;
}

function bindImageExport(panel, canvasId, copyId, saveId, filename) {
  async function exportImage(event) {
    const button = event.currentTarget;
    if (button.disabled || panel.exporting || event.detail > 1) { return; }
    const canvas = $('#' + canvasId);
    if (!canvas) { return; }
    if (panel === state.card) { flushCardRender(); }
    const save = button.id === saveId;
    const current = panel.profile || panel.items;
    panel.exporting = true;
    syncActions(panel);
    try {
      if (save) { await downloadCanvasPng(canvas, filename()); }
      else { await copyCanvasImage(canvas); }
      if (current !== (panel.profile || panel.items)) { return; }
      toast(save ? '已开始下载 PNG' : '已复制图片到剪贴板');
    } catch (err) {
      if (current === (panel.profile || panel.items)) { toast(err.message, true); }
    } finally {
      panel.exporting = false;
      syncActions(panel);
    }
  }
  $('#' + copyId)?.addEventListener('click', exportImage);
  $('#' + saveId)?.addEventListener('click', exportImage);
}

export function initWorkshop() {
  if (state.initialized) { return; }
  state.initialized = true;

  $('#ws-tabs')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-tab]');
    if (!btn) { return; }
    const tab = setWorkshopTab(btn.dataset.tab);
    replaceRoute('workshop', { tab });
  });

  // 旧版截图控件
  $('#ws-card-query')?.addEventListener('input', () => replaceRequest(state.card));
  $('#ws-card-type-seg')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-type]');
    if (!btn) { return; }
    const changed = state.card.searchType !== btn.dataset.type;
    syncCardTypeSeg(btn.dataset.type);
    if (changed) { replaceRequest(state.card); }
    $('#ws-card-query')?.focus();
  });

  $('#ws-card-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    if ($('#ws-card-fetch').disabled) { return; }
    fetchCardProfile($('#ws-card-query')?.value, state.card.searchType);
  });

  $('#ws-card-crown-seg')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-crown]');
    if (!btn) { return; }
    syncCardCrownSeg(btn.dataset.crown);
    renderCardCanvas();
  });

  $('#ws-card-loc-seg')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-loc]');
    if (!btn) { return; }
    syncCardLocSeg(btn.dataset.loc);
    renderCardCanvas();
  });

  // 档案页旧版主页截图快捷弹窗清理钩子与事件（遮罩点击由 core.js 统一处理）
  registerModalCloseHook('modal-legacy-card', () => {
    state.modal.profile = null;
    replaceRequest(state.modal);
    state.modal.defaultAvatarImg = null;
    state.modal.customAvatarImg = null;
    state.modal.crownStyle = 'auto';
    state.modal.locMode = 'classic';
    state.modal.customSig = '';
  });

  const closeLegacyModal = () => closeModal('modal-legacy-card');
  $('#legacy-modal-close-x')?.addEventListener('click', closeLegacyModal);
  $('#legacy-close-btn')?.addEventListener('click', closeLegacyModal);

  $('#legacy-crown-seg')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-crown]');
    if (!btn) { return; }
    syncLegacyModalCrown(btn.dataset.crown);
    renderLegacyModalCanvas();
  });

  $('#legacy-loc-toggle')?.addEventListener('click', () => {
    state.modal.locMode = state.modal.locMode === 'ip' ? 'classic' : 'ip';
    syncLegacyModalLocLabel();
    renderLegacyModalCanvas();
  });

  const applyLegacySig = () => {
    state.modal.customSig = ($('#legacy-sig-input')?.value || '').trim();
    renderLegacyModalCanvas();
    const statusEl = $('#legacy-status-text');
    if (statusEl) { statusEl.textContent = state.modal.customSig ? '已应用自定义签名' : '已恢复原签名'; }
  };
  $('#legacy-sig-apply')?.addEventListener('click', applyLegacySig);
  $('#legacy-sig-input')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      applyLegacySig();
    }
  });

  bindAvatarPicker(state.modal, 'legacy', (image) => {
    state.modal.customAvatarImg = image;
    $('#legacy-avatar-reset').classList.remove('hidden');
    renderLegacyModalCanvas();
    toast('已应用自定义头像');
  });

  $('#legacy-avatar-reset')?.addEventListener('click', () => {
    resetAvatar(state.modal);
    $('#legacy-avatar-reset').classList.add('hidden');
    renderLegacyModalCanvas();
    toast('已恢复原头像');
  });

  bindImageExport(state.modal, 'legacy-modal-canvas', 'legacy-copy-btn', 'legacy-save-btn', () => {
    const p = state.modal.profile;
    return `old-card-${safeFilename(p?.nickname || p?.username || p?.uid, 'tieba-card')}.png`;
  });

  $('#legacy-go-workshop')?.addEventListener('click', () => {
    const p = state.modal.profile;
    const prefs = p ? {
      crownStyle: state.modal.crownStyle,
      locMode: state.modal.locMode,
      customSig: state.modal.customSig,
      defaultAvatarImg: state.modal.defaultAvatarImg,
      customAvatarImg: state.modal.customAvatarImg
    } : null;
    closeLegacyModal();
    if (!p) { return; }
    sharedContext.pendingProfileForCard = { profile: p, prefs };
    const q = String(p.username || p.tieba_uid || p.uid || '');
    const type = p.username ? 'username' : (p.tieba_uid ? 'tieba_uid' : 'uid');
    navigate('workshop', { tab: 'card', q, type });
  });

  function updateCardText() {
    state.card.customName = $('#ws-card-name').value;
    state.card.customAge = $('#ws-card-age').value;
    state.card.customSig = $('#ws-card-sig').value;
    clearTimeout(state.card.inputTimer);
    state.card.inputTimer = null;
  }

  // 输入值立即生效，只推迟绘图，切页或马上导出也能拿到最后一次输入。
  for (const selector of ['#ws-card-name', '#ws-card-age', '#ws-card-sig']) {
    $(selector)?.addEventListener('input', () => {
      updateCardText();
      state.card.inputTimer = setTimeout(() => {
        state.card.inputTimer = null;
        renderCardCanvas();
      }, 80);
    });
  }

  $('#ws-card-apply')?.addEventListener('click', () => {
    updateCardText();
    renderCardCanvas();
    toast('已更新名片文字');
  });

  bindAvatarPicker(state.card, 'ws-card', (image) => {
    state.card.customAvatarImg = image;
    renderCardCanvas();
    toast('已应用本地自定义头像');
  });

  $('#ws-card-avatar-reset')?.addEventListener('click', () => {
    resetAvatar(state.card);
    renderCardCanvas();
    toast('已恢复默认头像');
  });

  bindImageExport(state.card, 'ws-card-canvas', 'ws-card-copy', 'ws-card-save', () => {
    const card = state.card;
    const name = safeFilename(card.customName || card.profile?.username || card.profile?.uid, 'tieba-card');
    return `old-card-${name}.png`;
  });

  // ID 拼图控件
  $('#ws-collage-input')?.addEventListener('input', () => {
    updateCollageCount();
    replaceRequest(state.collage);
  });
  $('#ws-collage-run')?.addEventListener('click', (event) => {
    if (event.currentTarget.disabled || event.detail > 1) { return; }
    runCollage();
  });
  $('#ws-collage-clear')?.addEventListener('click', async () => {
    const hasContent = !!($('#ws-collage-input')?.value || '').trim()
      || sharedContext.collageQueue.length > 0
      || state.collage.items.length > 0;
    if (hasContent) {
      const ok = await confirmDialog({
        title: '清空拼图列表',
        message: '确定清空当前待拼图用户名列表与画布预览？',
        confirmText: '确认清空',
        danger: true
      });
      if (!ok) { return; }
    }
    if ($('#ws-collage-input')) { $('#ws-collage-input').value = ''; }
    sharedContext.collageQueue = [];
    state.collage.namesKey = '';
    state.collage.notice = '';
    state.collage.items = [];
    state.collage.avatarImgs = [];
    replaceRequest(state.collage);
    updateCollageCount();
    updateCollageSlotSelect();
    renderCollageCanvas();
    if (hasContent) {
      toast('已清空拼图列表');
    }
  });

  $('#ws-collage-style')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-style]');
    if (!btn) { return; }
    syncCollageStyleSeg(btn.dataset.style);
    renderCollageCanvas();
  });

  $('#ws-collage-crown')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-crown]');
    if (!btn) { return; }
    syncCollageCrownSeg(btn.dataset.crown);
    renderCollageCanvas();
  });

  bindAvatarPicker(state.collage, 'ws-collage', (image, index) => {
    state.collage.avatarImgs[index] = image;
    renderCollageCanvas();
    toast(`已更换第 ${index + 1} 张卡片的头像`);
  });

  bindImageExport(state.collage, 'ws-collage-canvas', 'ws-collage-copy', 'ws-collage-save',
    () => `tieba-collage-${state.collage.items.length}.png`);

  // 空白代码生成控件
  $('#ws-blank-input')?.addEventListener('input', clearBlankResult);
  $('#ws-blank-modes')?.addEventListener('click', (event) => {
    const tile = event.target.closest('[data-mode]');
    if (!tile) { return; }
    setBlankMode(tile.dataset.mode);
  });

  $('#ws-blank-run')?.addEventListener('click', runBlankCode);

  $('#ws-blank-copy')?.addEventListener('click', (event) => {
    if (!state.blank.lastOutput) {
      toast('还没有可复制的结果', true);
      return;
    }
    withBusy(event.currentTarget, () => copyText(state.blank.lastOutput)
      .then(() => toast('空白代码已复制到剪贴板'))
      .catch(() => toast('复制失败', true)));
  });

  syncCardTypeSeg(state.card.searchType);
  syncCardCrownSeg(state.card.crownStyle);
  syncCardLocSeg(state.card.locMode);
  syncCollageStyleSeg(state.collage.style);
  syncCollageCrownSeg(state.collage.crownStyle);
  setBlankMode(state.blank.mode);
  [state.card, state.modal, state.collage, state.blank].forEach(syncActions);
}

export function activateWorkshop(params) {
  document.title = '生成工坊 · 贴吧工具箱';
  const tab = setWorkshopTab(params.get('tab') || state.activeTab || 'card');

  if (tab === 'card') {
    let pending = sharedContext.pendingProfileForCard;
    sharedContext.pendingProfileForCard = null;
    const q = params.get('q') || '';
    const rawType = params.get('type') || '';
    if (pending && q && CARD_SEARCH_TYPES.includes(rawType)) {
      const source = pending.profile || pending;
      if (String(source[rawType] || '') !== q) { pending = null; }
    }
    if (q && $('#ws-card-query')) { $('#ws-card-query').value = q; }
    if (CARD_SEARCH_TYPES.includes(rawType)) {
      syncCardTypeSeg(rawType);
    } else if (!rawType) {
      syncCardTypeSeg(state.card.searchType || 'username');
    }
    if (pending || q) {
      const reqType = rawType === 'auto' ? 'auto' : resolveProfileQueryType(q, state.card.searchType);
      fetchCardProfile(q, reqType, pending);
    } else {
      replaceRequest(state.card);
    }
  } else if (tab === 'collage') {
    const namesParam = params.get('names') || '';
    const input = $('#ws-collage-input');
    if (namesParam && input) {
      input.value = namesParam;
      updateCollageCount();
      runCollage();
    } else {
      if (sharedContext.collageQueue.length && input) {
        const existing = parseCollageNames(input.value);
        const merged = Array.from(new Set([...existing, ...sharedContext.collageQueue])).slice(0, 16);
        input.value = merged.join('\n');
        updateCollageCount();
      }
      replaceRequest(state.collage);
    }
  } else if (tab === 'blank') {
    const modeParam = params.get('mode');
    if (modeParam && BLANK_MODES.includes(modeParam)) {
      setBlankMode(modeParam);
    }
    const textParam = params.get('text');
    const autoParam = params.get('auto');
    if (textParam !== null && $('#ws-blank-input')) {
      $('#ws-blank-input').value = textParam;
      if (!textParam.trim() && !modeParam) {
        setBlankMode('blank');
      }
      runBlankCode();
    } else if (autoParam === '1') {
      if (state.blank.mode === 'blank' && $('#ws-blank-input')) {
        $('#ws-blank-input').value = '';
      }
      runBlankCode();
    } else {
      replaceRequest(state.blank);
    }
  }
}

export function deactivateWorkshop() {
  replaceRequest(state[state.activeTab]);
}
