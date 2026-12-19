/* 试写区、自动回复、自主刷吧与持久记忆。支持贴吧登录态限定单吧或 Claw 令牌，雷达帖仅支持复制。 */
import {
  $, $$, api, esc, fmtTs, toast, copyText, confirmDialog, replaceRoute,
  syncSegmented, withBusy, makeAbortController, abortController, isAbortError
} from './core.js';
import { openSettings } from './settings.js';

const MODES = { off: '已暂停', draft: '仅草稿', auto: '自动发送中' };
const TONES = { sharp: '冷笑拆穿', dry: '阴阳捧杀', cutting: '降维看乐子' };
const SOURCE_BADGES = { inbox: '回复我的', browse: '自主刷吧', radar: '雷达草稿 · 仅复制' };
const STATUS = {
  pending: '等待生成', writing: '正在生成', ready: '待确认', skipped: '已跳过',
  failed: '需处理', sending: '发送中', sent: '已发送', unknown: '结果未知',
  blocked: '原文有变', dismissed: '已忽略'
};
const EXAMPLES = [
  { content: '大家都这么做，凭什么说我错？' },
  { content: '我就开个玩笑，你至于这么认真吗？' },
  { content: '回复 @阿元：可一共才退了五台啊。', quote: '总共卖了十台，退了五台。', parent: '这次新品卖得怎么样？' },
  { content: '你连一千小时都没玩到，也配评价这游戏？' },
  { content: '销量第一，质量肯定最好啊。' }
];
const MAX_UPLOAD_BYTES = 8 * 1024 * 1024;

let active = false;
let initialized = false;
let generation = 0;
let refreshId = 0;
let previewId = 0;
let contextId = 0;
let memoryId = 0;
let previewAbort = null;
let refreshTimer = null;
let saved = null;
let current = null;
let memoryData = null;
let tone = 'sharp';
let listFilter = 'all';
let memoryTab = 'threads';
let clearToken = false;
let submitting = false;
let example = 0;
let contextTitle = '';
let importedContext = null;
let attachedImageDataUrl = '';
let attachedImageName = '';
let pageStarts = [0];
const edits = new Map();

function post(path, body, signal) {
  return api('/api/bot/' + path, { method: 'POST', body, signal });
}

function showMessage(id, message) {
  const el = $(id);
  el.textContent = message;
  el.classList.toggle('hidden', !message);
}

function readInterval() {
  const raw = Number($('#bot-browse-interval').value);
  return Number.isInteger(raw) ? raw : NaN;
}

function normForum(val) {
  const text = String(val || '').trim();
  return text.length > 1 && text.endsWith('吧') ? text.slice(0, -1).trim() : text;
}

function isDirty() {
  return saved && (
    tone !== saved.tone
    || $('#bot-account-mode').value !== (saved.account_mode || 'claw')
    || normForum($('#bot-target-forum').value) !== String(saved.target_forum || '')
    || $('#bot-mode').value !== saved.mode
    || $('#bot-engine').value !== saved.engine
    || $('#bot-browse-mode').value !== (saved.browse_mode || 'off')
    || $('#bot-browse-source').value !== (saved.browse_source || 'claw')
    || $('#bot-browse-sort').value !== (saved.browse_sort || 'hot')
    || Number($('#bot-browse-interval').value) !== Number(saved.browse_interval || 15)
    || $('#bot-browse-like').checked !== Boolean(saved.browse_like)
    || $('#bot-persona').value.trim() !== String(saved.persona_note || '')
    || clearToken
    || Boolean($('#bot-token').value)
  );
}

function renderSettings() {
  const accountMode = $('#bot-account-mode').value;
  const isTieba = accountMode === 'tieba';
  const forum = normForum($('#bot-target-forum').value);
  const forumLabel = forum ? ('「' + forum + '吧」') : '限定贴吧';
  const mode = $('#bot-mode').value;
  const browseMode = $('#bot-browse-mode').value;
  const browseSource = $('#bot-browse-source').value;
  const model = $('#bot-engine').value === 'model';
  const dirty = isDirty();
  const info = current?.settings;
  const conflict = saved && info && saved.revision !== info.revision;
  $('#bot-dirty').textContent = conflict ? '设置有更新' : (dirty ? '未保存' : '');
  $('#bot-save').disabled = !dirty || submitting || conflict;
  $('#bot-save').textContent = submitting ? '保存中…' : '保存设置';
  $('#bot-saved-tone').textContent = '默认路数 · ' + (TONES[tone] || tone);

  $('#bot-tieba-box').classList.toggle('hidden', !isTieba);
  $('#bot-claw-box').classList.toggle('hidden', isTieba);
  $('#bot-browse-source-main').textContent = isTieba ? ('仅逛' + forumLabel) : 'Claw 授权社区';
  $('#bot-browse-source-both').textContent = isTieba ? (forumLabel + ' + 雷达都逛') : 'Claw + 雷达都逛';
  $('#bot-browse-like-label').textContent = isTieba ? ('逛到乐子帖顺手点赞（仅' + forumLabel + '）') : '逛到乐子帖顺手点赞（仅 Claw）';

  if (isTieba) {
    $('#bot-tieba-hint').textContent = info?.has_tieba_cookie
      ? (forum
        ? '已复用「系统设置 → 贴吧账号与令牌」的 BDUSS / Cookie，严格限定仅在' + forumLabel + '活动。'
        : '已检测到贴吧登录态，请填写要限定的贴吧名（如：憨批）。')
      : '尚未检测到包含 BDUSS 的贴吧登录态，请先点右上角「配置登录态」。';
  }

  $('#bot-mode-hint').textContent = {
    off: '暂停期间仍可试写和复制草稿。',
    draft: info?.monitor
      ? (isTieba ? '每 90 秒拉取' + forumLabel + '内回复我的新消息，生成后由你确认发送。' : '每 90 秒同步一次来评，生成后由你确认发送。')
      : '后台监控已关，请手动点「同步来评」。',
    auto: isTieba
      ? '每 90 秒同步一次。首次同步仅起草，之后自动回复' + forumLabel + '里发给你的新来评。'
      : '每 90 秒同步一次。首次同步仅起草，之后自动回复发给 Bot 的新来评。'
  }[mode];

  if (model) {
    const parts = [];
    parts.push(info?.model ? '文本 ' + info.model : '未配置文本模型');
    parts.push(info?.vision_model ? '识图 ' + info.vision_model : '未启用识图');
    parts.push(info?.embed_model ? '记忆 FTS5 + ' + info.embed_model : '记忆 FTS5');
    $('#bot-engine-hint').textContent = parts.join(' · ');
  } else {
    $('#bot-engine-hint').textContent = '离线匹配常见话术，没找到合适的切入点就跳过。';
  }

  $('#bot-browse-hint').textContent = {
    off: '开启后 Bot 会按设定间隔自己刷帖、看图、结合记忆挑槽点写草稿或发评。',
    draft: browseSource === 'radar'
      ? '定时逛本地瓜田雷达里的活跃帖子，写好三条路数草稿等你复制（不会公开发送）。'
      : (isTieba
        ? '定时逛' + forumLabel + '、看图、结合记忆挑槽点写好草稿，确认后再公开回复。'
        : '定时逛吧、看图、结合记忆挑槽点写好草稿，确认后再公开回复。'),
    auto: isTieba
      ? '定时逛' + forumLabel + '，读帖看图并自动复核后发评（受发帖频率限制，遇验证码立即停止）。'
      : '定时逛 Claw 授权社区，读帖看图并自动复核后发评（受发帖频率限制，雷达帖仍只写草稿）。'
  }[browseMode];

  $('#bot-clear-token').classList.toggle('hidden', info?.token_source !== '页面');
  $('#bot-clear-token').textContent = clearToken ? '撤销清除' : '清除';
  $('#bot-token').placeholder = clearToken ? '保存后清除本机令牌' : (info?.token_source ? '留空保留已配置的令牌' : 'TB_TOKEN');
  $('#bot-token-hint').textContent = clearToken ? '清除后将回退到环境变量。' : (info?.token_source
    ? (info.token_source === '页面' ? '已保存到本机数据库。' : '已从环境变量读取。')
    : '填写贴吧 Claw 令牌；若只逛「本地雷达帖」可留空。');
  syncSegmented('#bot-tones', 'button', tone, 'tone');
}

function populate(settings) {
  if (saved && (tone !== settings.tone || $('#bot-engine').value !== settings.engine)) {
    cancelPreview();
  }
  saved = settings;
  tone = settings.tone || 'sharp';
  $('#bot-account-mode').value = settings.account_mode || 'claw';
  $('#bot-target-forum').value = settings.target_forum || '';
  $('#bot-mode').value = settings.mode || 'off';
  $('#bot-engine').value = settings.engine || 'local';
  $('#bot-browse-mode').value = settings.browse_mode || 'off';
  $('#bot-browse-source').value = settings.browse_source || 'claw';
  $('#bot-browse-sort').value = settings.browse_sort || 'hot';
  $('#bot-browse-interval').value = String(settings.browse_interval || 15);
  $('#bot-browse-like').checked = Boolean(settings.browse_like);
  $('#bot-persona').value = settings.persona_note || '';
  $('#bot-browse-advanced').open = (settings.browse_mode || 'off') !== 'off' || Boolean(settings.persona_note);
  $('#bot-token').value = '';
  clearToken = false;
  showMessage('#bot-save-error', '');
}

function updateImageAttachUI() {
  const hasImg = Boolean(attachedImageDataUrl);
  const status = $('#bot-image-status');
  const clearBtn = $('#bot-image-clear');
  const radarImgs = importedContext?.images?.length || 0;
  if (hasImg) {
    status.textContent = '已附带图片：' + (attachedImageName || '剪贴板截图') + '（点击生成将调用识图）';
  } else if (radarImgs) {
    status.textContent = '已带入雷达识图线索 ' + radarImgs + ' 条，也可再附带截图';
  } else {
    status.textContent = '可配合 DeepSeek deepseek-flash 看图拆台（支持直接粘贴截图）';
  }
  clearBtn.classList.toggle('hidden', !hasImg);
}

function clearAttachedImage() {
  attachedImageDataUrl = '';
  attachedImageName = '';
  const input = $('#bot-image-file');
  if (input) { input.value = ''; }
  updateImageAttachUI();
}

function attachImageFile(file) {
  if (!file) { return; }
  if (!/^image\/(jpeg|jpg|png|webp|gif)$/i.test(file.type || '')) {
    toast('仅支持 JPEG / PNG / WebP / GIF 图片', true);
    return;
  }
  if (file.size > MAX_UPLOAD_BYTES) {
    toast('图片不能超过 8 MB', true);
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    attachedImageDataUrl = String(reader.result || '');
    attachedImageName = file.name || '剪贴板截图';
    updateImageAttachUI();
    toast('已附带图片，生成时将自动识图');
  };
  reader.onerror = () => toast('读取图片失败', true);
  reader.readAsDataURL(file);
}

function renderPreview(text, note = '', choices = [], imageSummary = '') {
  const imgEl = $('#bot-image-summary');
  imgEl.textContent = imageSummary ? '识图结果：' + imageSummary : '';
  imgEl.classList.toggle('hidden', !imageSummary);

  const choicesEl = $('#bot-choices');
  const replyEl = $('#bot-reply');
  const copyBtn = $('#bot-copy');

  if (Array.isArray(choices) && choices.length > 0) {
    replyEl.classList.add('hidden');
    copyBtn.classList.add('hidden');
    choicesEl.classList.remove('hidden');
    $('#bot-output-label').textContent = '三条不同路数（点复制选用）';
    choicesEl.innerHTML = choices.map((item) => {
      const isPrimary = item.tone === tone;
      return `<div class="bot-choice-card${isPrimary ? ' is-primary' : ''}" data-choice-tone="${esc(item.tone)}">
        <div class="bot-choice-head">
          <span class="bot-choice-tag">【${esc(item.label || TONES[item.tone] || item.tone)}】</span>
          <button type="button" class="link-btn" data-copy-choice="1">复制</button>
        </div>
        <p>${esc(item.reply)}</p>
      </div>`;
    }).join('');
    return;
  }

  choicesEl.classList.add('hidden');
  choicesEl.innerHTML = '';
  replyEl.classList.remove('hidden');
  replyEl.textContent = text || note || '试写只生成草稿。';
  replyEl.classList.toggle('has-text', Boolean(text));
  copyBtn.classList.toggle('hidden', !text);
  $('#bot-output-label').textContent = text ? '试写 · ' + (TONES[tone] || tone) : '回复预览';
}

function cancelPreview() {
  ++previewId;
  abortController(previewAbort);
  previewAbort = null;
  $('#bot-write').disabled = false;
  $('#bot-write').textContent = '生成锐评';
  renderPreview('');
}

function fillContext(context, source = '') {
  cancelPreview();
  clearAttachedImage();
  contextTitle = context.title || '';
  importedContext = (context.quote || context.parent || context.op_content || context.images?.length || source)
    ? { ...context }
    : null;
  $('#bot-content').value = context.content || '';
  $('#bot-op-content').value = context.op_content || '';
  $('#bot-quote').value = context.quote || '';
  $('#bot-parent').value = context.parent || '';
  $('#bot-background').open = Boolean(context.quote || context.parent || context.op_content);
  showMessage('#bot-source', source);
  updateImageAttachUI();
}

async function preview() {
  const text = $('#bot-content').value.trim();
  if (!text && !attachedImageDataUrl) { $('#bot-content').focus(); return; }
  cancelPreview();
  const seq = previewId;
  previewAbort = makeAbortController();
  const multi = $('#bot-multi').checked;
  const engine = $('#bot-engine').value;
  $('#bot-write').disabled = true;
  $('#bot-write').textContent = attachedImageDataUrl ? '识图生成中…' : '生成中…';
  renderPreview('', attachedImageDataUrl ? '正在看图并读这段对话…' : '正在读这段对话…');
  try {
    const payload = {
      content: text,
      op_content: $('#bot-op-content').value,
      quote: $('#bot-quote').value,
      parent: $('#bot-parent').value,
      title: contextTitle,
      tone,
      engine,
      multi
    };
    if (importedContext?.images?.length) {
      payload.images = importedContext.images;
    }
    if (importedContext?.thread_context?.length) {
      payload.thread_context = importedContext.thread_context;
    }
    if (importedContext?.author) {
      payload.author = importedContext.author;
    }
    if (importedContext?.tid) {
      payload.memory_tid = importedContext.tid;
    }
    if (attachedImageDataUrl) {
      payload.image_data_url = attachedImageDataUrl;
    }
    const data = await post('preview', payload, previewAbort?.signal);
    if (!active || seq !== previewId) { return; }
    const emptyMsg = engine === 'local'
      ? '本地句库没有匹配的反驳。可以换个例子，或切到文本模型。'
      : '这段对话暂时没有适合反驳的观点（已自动跳过）。';
    renderPreview(data.reply, emptyMsg, multi ? (data.choices || []) : [], data.image_summary || '');
  } catch (err) {
    if (seq === previewId && !isAbortError(err)) { renderPreview('', err.message); }
  } finally {
    if (seq === previewId) {
      previewAbort = null;
      $('#bot-write').disabled = false;
      $('#bot-write').textContent = '生成锐评';
    }
  }
}

function renderItem(item) {
  const id = item.id;
  const title = item.title || ('帖子 ' + item.tid);
  const src = item.source || 'inbox';
  const isRadar = src === 'radar';
  const isThreadComment = item.target_kind === 'thread' && item.post_id === '0';
  const auto = item.automatic && item.status === 'ready';
  const label = auto ? '等待自动发送' : (STATUS[item.status] || item.status);
  const targetDesc = isThreadComment
    ? '评论主帖'
    : (item.parent_id !== '0' ? '父楼 ' + item.parent_id + ' · 楼中楼 ' + item.post_id : '评论 ' + item.post_id);
  const url = isThreadComment
    ? 'https://tieba.baidu.com/p/' + item.tid
    : 'https://tieba.baidu.com/p/' + item.tid + '?pid=' + item.post_id + '#' + item.post_id;
  const editable = !auto && ['ready', 'failed', 'skipped'].includes(item.status);
  const canWrite = !auto && !isRadar && ['ready', 'failed', 'skipped', 'pending'].includes(item.status);
  const canDismiss = canWrite || auto || isRadar || ['blocked', 'writing'].includes(item.status);
  const canSend = editable && !isRadar;
  const allowSend = !isRadar && (current.settings.mode !== 'off' || current.settings.browse_mode !== 'off')
    && current.next_send <= Date.now() / 1000;
  const edit = edits.get(id);
  const text = edit?.revision === item.revision ? edit.text : item.draft;
  const note = item.status === 'unknown' ? '请到原帖核对结果，这条消息已停止重发。' : item.note;
  const buttons = [];
  if (canWrite) { buttons.push('<button type="button" class="btn small" data-action="write">' + (item.draft ? '重写' : '生成') + '</button>'); }
  if (editable || item.draft) { buttons.push('<button type="button" class="btn small" data-action="copy">复制</button>'); }
  if (canDismiss && !['sent', 'dismissed'].includes(item.status)) {
    buttons.push('<button type="button" class="btn small" data-action="dismiss">忽略</button>');
  }
  if (canSend) {
    buttons.push(`<button type="button" class="btn small primary" data-action="send" ${allowSend ? '' : 'disabled'}>确认发送</button>`);
  }
  const cands = editable && Array.isArray(item.candidates) && item.candidates.length > 1
    ? `<div class="bot-cands">${item.candidates.map((c, idx) =>
      `<button type="button" class="bot-cand-btn" data-action="pick-cand" data-cand-idx="${idx}" title="${esc(c.reply)}">换用「${esc(c.label)}」</button>`
    ).join('')}</div>`
    : '';
  const imgsHtml = Array.isArray(item.images) && item.images.length
    ? item.images.map((img) => `<p class="bot-img-note">${esc(img)}</p>`).join('')
    : '';
  return `<article data-id="${id}" data-revision="${item.revision}">
    <div>
      <h3><span class="bot-badge" data-src="${esc(src)}">${esc(SOURCE_BADGES[src] || src)}</span><a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(title)} ↗</a></h3>
      <p class="hint">${esc(item.author ? item.author + ' · ' : '')}${esc(targetDesc)} · ${esc(fmtTs(item.received))}</p>
      ${item.reason ? `<p class="bot-reason">挑中理由：${esc(item.reason)}</p>` : ''}
      <div class="bot-original">
        ${item.quote ? `<blockquote>${esc(item.quote)}</blockquote>` : ''}
        <p>${esc(item.content || '（无文字）')}</p>
        ${imgsHtml}
      </div>
    </div>
    <div>
      <div class="bot-heading"><span class="bot-state" data-state="${esc(item.status)}">${esc(label)}</span>
      ${item.status === 'sent' ? `<span class="hint">回执 ${esc(item.receipt)}</span>` : ''}</div>
      ${editable ? `<textarea class="input" rows="2" maxlength="80" aria-label="给 ${esc(targetDesc)} 的回复" placeholder="填写回复，最多 80 字">${esc(text)}</textarea>`
        : (text ? `<p>${esc(text)}</p>` : '')}
      ${cands}
      ${note ? `<p class="hint">${esc(note)}</p>` : ''}
      ${buttons.length ? `<div class="bot-actions">${buttons.join('')}</div>` : ''}
    </div>
  </article>`;
}

function filteredItems(items) {
  if (listFilter === 'inbox') { return items.filter((it) => (it.source || 'inbox') === 'inbox'); }
  if (listFilter === 'browse') { return items.filter((it) => (it.source || 'inbox') !== 'inbox'); }
  return items;
}

function paintList(data) {
  const list = $('#bot-list');
  const info = data.settings;
  const focused = document.activeElement;
  const editing = focused?.matches('#bot-list textarea') ? focused.closest('article') : null;
  const start = focused?.selectionStart;
  const end = focused?.selectionEnd;
  const visible = filteredItems(data.items || []);
  const emptyHint = info.mode === 'off' && info.browse_mode === 'off'
    ? '开启「回复我的消息」或「自主刷吧」并保存后，草稿和来评会显示在这里。'
    : '当前筛选下还没有记录。';
  list.innerHTML = visible.length ? visible.map(renderItem).join('') :
    `<div class="empty">还没有记录<p>${emptyHint}</p></div>`;
  if (editing) {
    const field = $(`article[data-id="${editing.dataset.id}"][data-revision="${editing.dataset.revision}"] textarea`, list);
    field?.focus({ preventScroll: true });
    field?.setSelectionRange(start, end);
  }
}

function paint(data, reset = false) {
  const previous = current;
  const dirty = isDirty();
  current = data;
  const info = data.settings;
  if (!saved || reset || (!dirty && saved.revision !== info.revision)) {
    populate(info);
  }
  renderSettings();

  const anyRunning = info.mode !== 'off' || info.browse_mode !== 'off';
  const anyAuto = info.mode === 'auto' || info.browse_mode === 'auto';
  const badgeMode = anyAuto ? 'auto' : (anyRunning ? 'draft' : 'off');
  let badgeText = MODES[badgeMode];
  if (info.mode === 'off' && info.browse_mode !== 'off') {
    badgeText = info.browse_mode === 'auto' ? '自主刷吧中' : '刷吧草稿中';
  } else if (info.mode !== 'off' && info.browse_mode !== 'off') {
    badgeText = anyAuto ? '自动回复 + 刷吧' : '草稿 + 刷吧';
  }
  $('#bot-status').textContent = info.monitor || !anyRunning ? badgeText : '后台已暂停';
  $('#bot-status').dataset.mode = info.monitor ? badgeMode : 'off';
  $('#bot-pause').classList.toggle('hidden', !anyRunning);
  $('#bot-sync').disabled = info.mode === 'off' || data.syncing || data.retry_at > Date.now() / 1000;
  $('#bot-sync').textContent = data.syncing ? '同步中…' : '同步来评';
  $('#bot-browse-now').disabled = info.browse_mode === 'off' || data.browsing || data.retry_at > Date.now() / 1000;
  $('#bot-browse-now').textContent = data.browsing ? '逛吧中…' : '逛一圈';

  const conflict = saved.revision !== info.revision;
  const limit = data.next_send > Date.now() / 1000;
  const status = [];
  if (info.account_mode === 'tieba' && info.target_forum) { status.push('仅限「' + info.target_forum + '吧」'); }
  if (data.last_poll) { status.push('同步 ' + fmtTs(data.last_poll)); }
  if (data.last_browse) { status.push('逛吧 ' + fmtTs(data.last_browse)); }
  if (data.browse_note) { status.push(data.browse_note); }
  if (limit) {
    const seconds = new Date(data.next_send * 1000).getSeconds();
    status.push('下次可发 ' + fmtTs(data.next_send) + ':' + String(seconds).padStart(2, '0'));
  }
  if (!data.baseline && info.mode !== 'off') { status.push('首次同步仅生成草稿'); }
  $('#bot-last-poll').textContent = status.join(' · ');
  showMessage('#bot-warning', conflict ? '另一窗口已更新设置。点「刷新」可重新载入，当前输入将被替换。' : data.message);

  const mc = data.memory_counts || { threads: 0, users: 0, memes: 0, episodes: 0 };
  $('#bot-memory-summary').textContent =
    `Bot 持久记忆（帖子 ${mc.threads || 0} · 吧友 ${mc.users || 0} · 热梗 ${mc.memes || 0} · 发言 ${mc.episodes || 0}）`;

  const changed = reset || !previous || info.mode !== previous.settings.mode
    || info.browse_mode !== previous.settings.browse_mode
    || JSON.stringify(previous.items) !== JSON.stringify(data.items);
  if (changed) { paintList(data); }
  $$('[data-action="send"]', $('#bot-list')).forEach((btn) => {
    btn.disabled = !anyRunning || limit || btn.dataset.busy === '1';
  });

  $('#bot-pager').classList.toggle('hidden', pageStarts.length === 1 && !data.more);
  $('#bot-newer').disabled = pageStarts.length === 1;
  $('#bot-older').disabled = !data.more;
}

function renderMemory() {
  const list = $('#bot-memory-list');
  syncSegmented('#bot-memory-tabs', '[role="tab"]', memoryTab, 'mtab', 'aria-selected');
  if (!memoryData) {
    list.innerHTML = '<p class="hint">展开后加载持久记忆。</p>';
    return;
  }
  const rows = memoryData[memoryTab] || [];
  if (!rows.length) {
    list.innerHTML = '<p class="hint">这一类还没有记忆记录。</p>';
    return;
  }
  if (memoryTab === 'threads') {
    list.innerHTML = rows.map((r) => `<div class="bot-mem-row">
      <div>
        <strong>${esc(r.title || ('帖子 ' + r.tid))}</strong>
        ${r.summary ? `<div class="bot-mem-meta">前情：${esc(r.summary)}</div>` : ''}
        ${r.my_stance ? `<div class="bot-mem-meta">我说过：${esc(r.my_stance)}</div>` : ''}
        <div class="bot-mem-meta">tid ${esc(r.tid)} · 已回 ${esc(r.reply_count)} 次 · ${esc(fmtTs(r.updated_at))}</div>
      </div>
      <button type="button" class="link-btn" data-mem-del="thread" data-mem-key="${esc(r.tid)}">删除</button>
    </div>`).join('');
  } else if (memoryTab === 'users') {
    list.innerHTML = rows.map((r) => `<div class="bot-mem-row">
      <div>
        <strong>${esc(r.display_name || r.user_key)}</strong>${r.persona ? ` <span class="bot-badge">${esc(r.persona)}</span>` : ''}
        ${r.notes ? `<div class="bot-mem-meta">${esc(r.notes)}</div>` : ''}
        <div class="bot-mem-meta">交手 ${esc(r.interactions)} 次${r.vectorized ? ' · 已向量化' : ''} · ${esc(fmtTs(r.updated_at))}</div>
      </div>
      <button type="button" class="link-btn" data-mem-del="user" data-mem-key="${esc(r.user_key)}">删除</button>
    </div>`).join('');
  } else if (memoryTab === 'memes') {
    list.innerHTML = rows.map((r) => `<div class="bot-mem-row">
      <div>
        <strong>${esc(r.term)}</strong>
        <div class="bot-mem-meta">${esc(r.meaning || '')}</div>
        <div class="bot-mem-meta">出现 ${esc(r.usage_count)} 次${r.vectorized ? ' · 已向量化' : ''} · ${esc(fmtTs(r.updated_at))}</div>
      </div>
      <button type="button" class="link-btn" data-mem-del="meme" data-mem-key="${esc(r.term)}">删除</button>
    </div>`).join('');
  } else if (memoryTab === 'episodes') {
    list.innerHTML = rows.map((r) => `<div class="bot-mem-row">
      <div>
        <strong>「${esc(r.my_reply)}」</strong>
        <div class="bot-mem-meta">回 ${esc(r.target_author || '吧友')}：${esc(r.target_text || '')}</div>
        <div class="bot-mem-meta">${esc(SOURCE_BADGES[r.source] || r.source)} · ${esc(TONES[r.tone] || r.tone || '默认')} · ${esc(fmtTs(r.created_at))}</div>
      </div>
      <button type="button" class="link-btn" data-mem-del="episode" data-mem-key="${esc(r.id)}">删除</button>
    </div>`).join('');
  } else {
    list.innerHTML = rows.map((r) => `<div class="bot-mem-row">
      <div>
        <strong>帖子 ${esc(r.tid)}${r.post_id && r.post_id !== '0' ? ' · 评论 ' + esc(r.post_id) : ''}</strong>
        <div class="bot-mem-meta">动作：${esc(r.action)}${r.reason ? ' · ' + esc(r.reason) : ''} · ${esc(fmtTs(r.seen_at))}</div>
      </div>
    </div>`).join('');
  }
}

async function refreshMemory() {
  const seq = ++memoryId;
  try {
    const data = await api('/api/bot/memory?limit=30');
    if (!active || seq !== memoryId) { return; }
    memoryData = data;
    renderMemory();
  } catch (err) {
    if (active && seq === memoryId && !isAbortError(err)) {
      toast('读取记忆失败：' + err.message, true);
    }
  }
}

export async function refreshBot({ reset = false, silent = false, starts = pageStarts } = {}) {
  const seq = ++refreshId;
  try {
    const cursor = starts[starts.length - 1];
    const data = await api('/api/bot?before=' + cursor, { silent401: silent });
    if (!active || seq !== refreshId) { return; }
    pageStarts = starts;
    paint(data, reset);
    if ($('#bot-memory-panel')?.open && !silent) { refreshMemory(); }
  } catch (err) {
    if (active && seq === refreshId && !isAbortError(err)) {
      showMessage('#bot-warning', err.message);
    }
  }
}

async function saveSettings(pause = false) {
  if (submitting || !current) { return; }
  const seq = generation;
  const base = pause ? current.settings : saved;
  const mode = pause ? 'off' : $('#bot-mode').value;
  const browseMode = pause ? 'off' : $('#bot-browse-mode').value;
  const interval = pause ? (base.browse_interval || 15) : readInterval();
  if (!pause && (!Number.isInteger(interval) || interval < 5 || interval > 240)) {
    showMessage('#bot-save-error', '刷吧间隔须为 5 到 240 分钟的整数');
    return;
  }
  const accountMode = pause ? (base.account_mode || 'claw') : $('#bot-account-mode').value;
  const targetForum = pause ? (base.target_forum || '') : $('#bot-target-forum').value.trim();
  const browseSource = pause ? (base.browse_source || 'claw') : $('#bot-browse-source').value;
  if (!pause && accountMode === 'tieba'
    && (mode !== 'off' || (browseMode !== 'off' && browseSource !== 'radar'))
    && !normForum(targetForum)) {
    showMessage('#bot-save-error', '请先填写要限定的贴吧名称（如：憨批）');
    $('#bot-target-forum').focus();
    return;
  }
  const body = {
    account_mode: accountMode,
    target_forum: targetForum,
    mode,
    revision: base.revision,
    tone: pause ? base.tone : tone,
    engine: pause ? base.engine : $('#bot-engine').value,
    token: pause ? '' : $('#bot-token').value.trim(),
    clear_token: !pause && clearToken,
    browse_mode: browseMode,
    browse_source: browseSource,
    browse_sort: pause ? (base.browse_sort || 'hot') : $('#bot-browse-sort').value,
    browse_interval: interval,
    browse_like: pause ? Boolean(base.browse_like) : $('#bot-browse-like').checked,
    persona_note: pause ? (base.persona_note || '') : $('#bot-persona').value.trim()
  };
  if (mode === 'auto' || browseMode === 'auto') {
    const forumClean = normForum(targetForum);
    const targetSpace = accountMode === 'tieba'
      ? ('贴吧「' + (forumClean || '未填写') + '吧」（使用系统设置中的 BDUSS 登录态）')
      : '贴吧 Claw 社区';
    const scope = mode === 'auto' && browseMode === 'auto'
      ? '自动回复来评并定时自主刷吧发评'
      : (mode === 'auto' ? '自动回复发给你的新来评' : '定时自主逛吧并自动发评');
    body.confirm_auto = await confirmDialog({
      title: '开启自动发送？',
      message: '启用后，Bot 将以「' + TONES[tone] + '」路数在' + targetSpace + '公开发言（' + scope + '）。所有发评均经过敏感词与二次复核并受严格频率限制。',
      confirmText: '确认开启'
    });
    if (!body.confirm_auto || seq !== generation) { return; }
  }
  submitting = true;
  ++refreshId;
  const fields = $$('#bot-settings input, #bot-settings select, #bot-settings textarea, #bot-tones button, #bot-clear-token');
  fields.forEach(el => { el.disabled = true; });
  renderSettings();
  try {
    const data = await post('configure', body);
    if (!active || seq !== generation) { return; }
    ++refreshId;
    pageStarts = [0];
    if (pause && isDirty()) {
      saved = data.settings;
      $('#bot-mode').value = 'off';
      $('#bot-browse-mode').value = 'off';
      paint(data);
    } else {
      paint(data, true);
    }
    toast(pause ? 'Bot 自动回复与刷吧已暂停' : 'Bot 设置已保存');
  } catch (err) {
    if (seq === generation) {
      showMessage('#bot-save-error', err.message);
      if (err.status === 409) { await refreshBot(); }
    }
  } finally {
    submitting = false;
    fields.forEach(el => { el.disabled = false; });
    renderSettings();
  }
}

async function copyReply(text) {
  if (!text.trim()) { toast('请先生成或填写回复', true); return; }
  try {
    await copyText(text);
    toast('回复已复制');
  } catch {
    toast('请选中回复后手动复制', true);
  }
}

async function runAction(btn) {
  const article = btn.closest('article');
  const row = current?.items.find(it => it.id === Number(article.dataset.id));
  if (!row || row.revision !== Number(article.dataset.revision)) { return; }
  const action = btn.dataset.action;
  const field = $('textarea', article);
  if (action === 'pick-cand') {
    const idx = Number(btn.dataset.candIdx);
    const cand = Number.isInteger(idx) ? (row.candidates?.[idx]?.reply || '') : '';
    if (field && cand) {
      field.value = cand;
      edits.set(row.id, { text: cand, revision: row.revision });
      field.focus();
    }
    return;
  }
  const body = { revision: row.revision };
  const text = field?.value ?? row.draft;
  if (action === 'copy') { return copyReply(text); }
  const seq = generation;
  if (action === 'send') {
    if (!text.trim()) { field?.focus(); toast('请先填写回复', true); return; }
    body.text = text.trim();
    const targetTitle = (row.target_kind === 'thread' && row.post_id === '0')
      ? ('公开评论帖子 ' + row.tid + '？')
      : ('公开回复评论 ' + row.post_id + '？');
    body.confirm = await confirmDialog({
      title: targetTitle,
      message: '原文「' + (row.content || '').slice(0, 80) + '」\n你将发送「' + body.text + '」',
      confirmText: '确认发送'
    });
    if (!body.confirm || seq !== generation) { return; }
  }
  if (action === 'write' && edits.has(row.id)) {
    const accepted = await confirmDialog({
      title: '重新生成？', message: '将用已保存的路数和引擎替换这条草稿。', confirmText: '重新生成'
    });
    if (!accepted || seq !== generation) { return; }
  }
  if (field) { field.readOnly = true; }
  try {
    const result = await post(row.id + '/' + action, body);
    edits.delete(row.id);
    if (action === 'send' && seq === generation) {
      const updated = result.items.find(item => item.id === row.id);
      if (updated) {
        const sent = updated.status === 'sent';
        toast(sent ? '发送成功并已记入记忆' : (updated.note || STATUS[updated.status]), !sent);
      }
    }
  } catch (err) {
    if (seq === generation) { toast(err.message, true); }
  } finally {
    if (field) { field.readOnly = false; }
    if (active && seq === generation) { await refreshBot(); }
  }
}

function nextExample() {
  ++contextId;
  replaceRoute('bot');
  example = (example + 1) % EXAMPLES.length;
  fillContext(EXAMPLES[example]);
  if ($('#bot-engine').value === 'local') { preview(); }
}

export function initBot() {
  if (initialized) { return; }
  initialized = true;
  $('#bot-settings').addEventListener('input', event => {
    if (event.target.id === 'bot-engine') { cancelPreview(); }
    if (event.target.id === 'bot-token') { clearToken = false; }
    showMessage('#bot-save-error', '');
    renderSettings();
  });
  $('#bot-settings').addEventListener('change', event => {
    if (event.target.id === 'bot-browse-mode' && event.target.value !== 'off') {
      $('#bot-browse-advanced').open = true;
    }
    showMessage('#bot-save-error', '');
    renderSettings();
  });
  $('#bot-settings').addEventListener('submit', event => {
    event.preventDefault();
    saveSettings();
  });
  $('#bot-clear-token').addEventListener('click', () => {
    clearToken = !clearToken;
    $('#bot-token').value = '';
    if (clearToken) {
      $('#bot-mode').value = 'off';
      if ($('#bot-browse-source').value !== 'radar') { $('#bot-browse-mode').value = 'off'; }
    }
    renderSettings();
  });
  $('#bot-pause').addEventListener('click', () => saveSettings(true));
  $('#bot-model-settings').addEventListener('click', () => openSettings('llm'));
  $('#bot-vision-settings').addEventListener('click', () => openSettings('media'));
  $('#bot-tieba-settings').addEventListener('click', () => openSettings('tieba'));

  $('#bot-image-file').addEventListener('change', event => {
    const file = event.target.files?.[0];
    if (file) { attachImageFile(file); }
  });
  $('#bot-image-clear').addEventListener('click', clearAttachedImage);
  $('#bot-preview-form').addEventListener('paste', event => {
    const items = event.clipboardData?.items;
    if (!items) { return; }
    for (const item of items) {
      if (item.type && item.type.startsWith('image/')) {
        const file = item.getAsFile();
        if (file) {
          event.preventDefault();
          attachImageFile(file);
        }
        break;
      }
    }
  });

  $('#bot-preview-form').addEventListener('input', event => {
    if (event.target.id === 'bot-multi' || event.target.id === 'bot-image-file') { return; }
    ++contextId;
    cancelPreview();
    if (!importedContext) { return; }
    if (event.target.id === 'bot-quote') { delete importedContext.quote; }
    if (event.target.id === 'bot-parent') { delete importedContext.parent; }
    if (event.target.id === 'bot-op-content') { delete importedContext.op_content; }
    if (event.target.id === 'bot-content') {
      const target = event.target.value.trim();
      const original = importedContext.content?.trim() || '';
      if (target && original && (target.includes(original) || original.includes(target))) { return; }
      if (importedContext.quote) { $('#bot-quote').value = ''; }
      if (importedContext.parent) { $('#bot-parent').value = ''; }
      if (importedContext.op_content) { $('#bot-op-content').value = ''; }
      $('#bot-background').open = Boolean($('#bot-quote').value || $('#bot-parent').value || $('#bot-op-content').value);
      importedContext = null;
      contextTitle = '';
      showMessage('#bot-source', '');
      updateImageAttachUI();
      replaceRoute('bot');
    }
  });
  $('#bot-preview-form').addEventListener('submit', event => {
    event.preventDefault();
    preview();
  });
  $('#bot-sample').addEventListener('click', nextExample);
  $('#bot-copy').addEventListener('click', () => copyReply($('#bot-reply').textContent));
  $('#bot-choices').addEventListener('click', event => {
    const btn = event.target.closest('[data-copy-choice]');
    if (!btn) { return; }
    const text = $('p', btn.closest('.bot-choice-card'))?.textContent || '';
    copyReply(text);
  });
  $('#bot-tones').addEventListener('click', event => {
    const btn = event.target.closest('[data-tone]');
    if (!btn || btn.dataset.tone === tone) { return; }
    tone = btn.dataset.tone;
    renderSettings();
    $$('.bot-choice-card', $('#bot-choices')).forEach((card) => {
      card.classList.toggle('is-primary', card.dataset.choiceTone === tone);
    });
    if (!$('#bot-multi').checked) {
      cancelPreview();
      if ($('#bot-engine').value === 'local' && $('#bot-content').value.trim()) { preview(); }
    }
  });
  $('#bot-filter').addEventListener('click', event => {
    const btn = event.target.closest('[data-filter]');
    if (!btn || btn.dataset.filter === listFilter) { return; }
    listFilter = btn.dataset.filter;
    syncSegmented('#bot-filter', 'button', listFilter, 'filter');
    if (current) { paintList(current); }
  });
  $('#bot-list').addEventListener('input', event => {
    const article = event.target.closest('article');
    if (article) {
      edits.set(Number(article.dataset.id), { text: event.target.value, revision: Number(article.dataset.revision) });
    }
  });
  $('#bot-list').addEventListener('click', event => {
    const btn = event.target.closest('button[data-action]');
    if (!btn) { return; }
    if (btn.dataset.action === 'pick-cand') {
      runAction(btn);
    } else {
      withBusy(btn, () => runAction(btn));
    }
  });
  $('#bot-refresh').addEventListener('click', async () => {
    if (isDirty() && !await confirmDialog({
      title: '重新载入设置？', message: '将替换未保存的 Bot 设置。', confirmText: '重新载入'
    })) { return; }
    await refreshBot({ reset: true, starts: [0] });
  });
  $('#bot-sync').addEventListener('click', async () => {
    const seq = generation;
    $('#bot-sync').disabled = true;
    $('#bot-sync').textContent = '同步中…';
    try {
      await post('sync', {});
      if (seq === generation) { toast('来评已同步'); }
    } catch (err) {
      if (seq === generation) { toast(err.message, true); }
    } finally {
      if (seq === generation) { await refreshBot({ starts: [0] }); }
    }
  });
  $('#bot-browse-now').addEventListener('click', async () => {
    const seq = generation;
    $('#bot-browse-now').disabled = true;
    $('#bot-browse-now').textContent = '逛吧中…';
    try {
      const data = await post('browse', {});
      if (seq === generation) {
        toast(data.summary?.note || '逛完一圈了');
      }
    } catch (err) {
      if (seq === generation) { toast(err.message, true); }
    } finally {
      if (seq === generation) { await refreshBot({ starts: [0] }); }
    }
  });
  $('#bot-newer').addEventListener('click', () => refreshBot({ starts: pageStarts.slice(0, -1) }));
  $('#bot-older').addEventListener('click', () => {
    const last = current?.items[current.items.length - 1];
    if (last && current.more) { refreshBot({ starts: [...pageStarts, last.id] }); }
  });

  $('#bot-memory-panel').addEventListener('toggle', event => {
    if (event.target.open) { refreshMemory(); }
  });
  $('#bot-memory-tabs').addEventListener('click', event => {
    const btn = event.target.closest('[data-mtab]');
    if (!btn || btn.dataset.mtab === memoryTab) { return; }
    memoryTab = btn.dataset.mtab;
    renderMemory();
  });
  $('#bot-memory-refresh').addEventListener('click', refreshMemory);
  $('#bot-memory-clear').addEventListener('click', async () => {
    const labels = { threads: '帖子记忆', users: '吧友印象', memes: '吧内热梗', episodes: '近期发言', browse: '刷吧足迹' };
    const ok = await confirmDialog({
      title: '清空' + (labels[memoryTab] || '记忆') + '？',
      message: '清空后无法恢复，Bot 将重新积累这一类记忆。',
      confirmText: '确认清空',
      danger: true
    });
    if (!ok) { return; }
    try {
      const data = await post('memory/clear', { scope: memoryTab });
      memoryData = data.memory;
      paint(data);
      renderMemory();
      toast('已清空' + (labels[memoryTab] || '记忆'));
    } catch (err) {
      toast(err.message, true);
    }
  });
  $('#bot-memory-list').addEventListener('click', async event => {
    const btn = event.target.closest('[data-mem-del]');
    if (!btn) { return; }
    try {
      const data = await post('memory/delete', { kind: btn.dataset.memDel, key: btn.dataset.memKey });
      memoryData = data.memory;
      paint(data);
      renderMemory();
      toast('已删除记忆');
    } catch (err) {
      toast(err.message, true);
    }
  });
}

export async function activateBot(params) {
  active = true;
  const seq = ++generation;
  const request = ++contextId;
  document.title = '锐评 Bot · 贴吧工具箱';
  clearInterval(refreshTimer);
  refreshTimer = setInterval(() => {
    if (active && !document.hidden && !submitting) { refreshBot({ silent: true }); }
  }, 6000);
  const targeted = params.has('tid') || params.has('floor') || params.has('sub_id');
  if (targeted) { fillContext({}, '正在读取所选楼层…'); }
  await refreshBot({ starts: [0] });
  if (!active || seq !== generation || request !== contextId) { return; }
  if (targeted) {
    const ids = { tid: params.get('tid'), floor: params.get('floor'), sub_id: params.get('sub_id') };
    try {
      const { context } = await post('context', ids);
      if (!active || request !== contextId) { return; }
      const location = ids.floor + ' 楼' + (ids.sub_id !== '0' ? ' · 楼中楼 ' + ids.sub_id : '');
      const imgHint = context.images?.length ? ' · 含 ' + context.images.length + ' 条识图线索' : '';
      fillContext(context, [context.title, location, context.author].filter(Boolean).join(' · ') + imgHint);
    } catch (err) {
      if (request === contextId) { showMessage('#bot-source', err.message); }
      return;
    }
  } else if (!$('#bot-content').value) {
    fillContext(EXAMPLES[example]);
  }
  if ($('#bot-engine').value === 'local' && $('#bot-content').value.trim()) { await preview(); }
}

export function deactivateBot() {
  active = false;
  ++generation;
  ++contextId;
  ++refreshId;
  ++memoryId;
  memoryData = null;
  clearAttachedImage();
  cancelPreview();
  clearInterval(refreshTimer);
}
