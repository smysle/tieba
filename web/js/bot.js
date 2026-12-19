/* 试写区与真实收件箱分开。只有收到的消息可以发回贴吧。 */
import {
  $, $$, api, esc, fmtTs, toast, copyText, confirmDialog, replaceRoute,
  syncSegmented, withBusy, makeAbortController, abortController, isAbortError
} from './core.js';
import { openSettings } from './settings.js';

const MODES = { off: '已暂停', draft: '仅草稿', auto: '自动发送中' };
const TONES = { dry: '冷讽', sharp: '一针见血', cutting: '不留情面' };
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

let active = false;
let initialized = false;
let generation = 0;
let refreshId = 0;
let previewId = 0;
let contextId = 0;
let previewAbort = null;
let refreshTimer = null;
let saved = null;
let current = null;
let tone = 'sharp';
let clearToken = false;
let submitting = false;
let example = 0;
let contextTitle = '';
let importedContext = null;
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

function isDirty() {
  return saved && (tone !== saved.tone || $('#bot-mode').value !== saved.mode
    || $('#bot-engine').value !== saved.engine || clearToken || Boolean($('#bot-token').value));
}

function renderSettings() {
  const mode = $('#bot-mode').value;
  const model = $('#bot-engine').value === 'model';
  const dirty = isDirty();
  const info = current?.settings;
  const conflict = saved && info && saved.revision !== info.revision;
  $('#bot-dirty').textContent = conflict ? '设置有更新' : (dirty ? '未保存' : '');
  $('#bot-save').disabled = !dirty || submitting || conflict;
  $('#bot-save').textContent = submitting ? '保存中…' : '保存设置';
  $('#bot-saved-tone').textContent = '回复语气 · ' + TONES[tone];
  $('#bot-mode-hint').textContent = {
    off: '暂停期间仍可试写和复制草稿。',
    draft: info?.monitor ? '每 90 秒同步一次，生成后由你确认发送。' : '后台监控已关，请手动同步并生成草稿。',
    auto: '每 90 秒同步一次。首次同步仅起草，之后自动回复发给 Bot 的新来评。'
  }[mode];
  $('#bot-engine-hint').textContent = model
    ? (info?.model ? '使用 ' + info.model + ' 读取对话，自动发送前再校对一次。' : '请先在系统设置启用文本模型。')
    : '离线匹配常见话术，没找到合适的切入点就跳过。';
  $('#bot-clear-token').classList.toggle('hidden', info?.token_source !== '页面');
  $('#bot-clear-token').textContent = clearToken ? '撤销清除' : '清除';
  $('#bot-token').placeholder = clearToken ? '保存后清除本机令牌' : (info?.token_source ? '留空保留已配置的令牌' : 'TB_TOKEN');
  $('#bot-token-hint').textContent = clearToken ? '清除后将回退到环境变量。' : (info?.token_source
    ? (info.token_source === '页面' ? '已保存到本机数据库。' : '已从环境变量读取。')
    : '填写的 TB_TOKEN 会保存到本机数据库。');
  syncSegmented('#bot-tones', 'button', tone, 'tone');
}

function populate(settings) {
  if (saved && (tone !== settings.tone || $('#bot-engine').value !== settings.engine)) {
    cancelPreview();
  }
  saved = settings;
  tone = settings.tone;
  $('#bot-mode').value = settings.mode;
  $('#bot-engine').value = settings.engine;
  $('#bot-token').value = '';
  clearToken = false;
  showMessage('#bot-save-error', '');
}

function renderPreview(text, note = '') {
  $('#bot-reply').textContent = text || note || '试写只生成草稿。';
  $('#bot-reply').classList.toggle('has-text', Boolean(text));
  $('#bot-copy').classList.toggle('hidden', !text);
  $('#bot-output-label').textContent = text ? '试写 · ' + TONES[tone] : '回复预览';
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
  contextTitle = context.title || '';
  importedContext = context.quote || context.parent || source ? { ...context } : null;
  $('#bot-content').value = context.content || '';
  $('#bot-quote').value = context.quote || '';
  $('#bot-parent').value = context.parent || '';
  $('#bot-background').open = Boolean(context.quote || context.parent);
  showMessage('#bot-source', source);
}

async function preview() {
  const text = $('#bot-content').value.trim();
  if (!text) { $('#bot-content').focus(); return; }
  cancelPreview();
  const seq = previewId;
  previewAbort = makeAbortController();
  $('#bot-write').disabled = true;
  $('#bot-write').textContent = '生成中…';
  renderPreview('', '正在读这段对话…');
  try {
    const data = await post('preview', {
      content: text, quote: $('#bot-quote').value, parent: $('#bot-parent').value,
      title: contextTitle, tone, engine: $('#bot-engine').value
    }, previewAbort?.signal);
    if (!active || seq !== previewId) { return; }
    renderPreview(data.reply, $('#bot-engine').value === 'local'
      ? '本地句库没有匹配的反驳。可以换个例子，或切到文本模型。'
      : '这段对话暂时没有适合反驳的观点。');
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
  const auto = item.automatic && item.status === 'ready';
  const label = auto ? '等待自动发送' : STATUS[item.status];
  const parent = item.parent_id !== '0' ? '父楼 ' + item.parent_id + ' · 楼中楼 ' : '评论 ';
  const url = 'https://tieba.baidu.com/p/' + item.tid + '?pid=' + item.post_id + '#' + item.post_id;
  const editable = !auto && ['ready', 'failed', 'skipped'].includes(item.status);
  const canWrite = !auto && ['ready', 'failed', 'skipped', 'pending'].includes(item.status);
  const canDismiss = canWrite || auto || ['blocked', 'writing'].includes(item.status);
  const allowSend = current.settings.mode !== 'off' && current.next_send <= Date.now() / 1000;
  const edit = edits.get(id);
  const text = edit?.revision === item.revision ? edit.text : item.draft;
  const note = item.status === 'unknown' ? '请到原帖核对结果，这条消息已停止重发。' : item.note;
  const buttons = [];
  if (canWrite) { buttons.push('<button type="button" class="btn small" data-action="write">' + (item.draft ? '重写' : '生成') + '</button>'); }
  if (editable || item.draft) { buttons.push('<button type="button" class="btn small" data-action="copy">复制</button>'); }
  if (canDismiss) { buttons.push('<button type="button" class="btn small" data-action="dismiss">忽略</button>'); }
  if (editable) {
    buttons.push(`<button type="button" class="btn small primary" data-action="send" ${allowSend ? '' : 'disabled'}>确认发送</button>`);
  }
  return `<article data-id="${id}" data-revision="${item.revision}">
    <div>
      <h3><a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(title)} ↗</a></h3>
      <p class="hint">${esc(item.author ? item.author + ' · ' : '')}${esc(parent + item.post_id)} · 收于 ${esc(fmtTs(item.received))}</p>
      <div class="bot-original">
        ${item.quote ? `<blockquote>${esc(item.quote)}</blockquote>` : ''}
        <p>${esc(item.content || '（无文字）')}</p>
      </div>
    </div>
    <div>
      <div class="bot-heading"><span class="bot-state" data-state="${esc(item.status)}">${esc(label)}</span>
      ${item.status === 'sent' ? `<span class="hint">回执 ${esc(item.receipt)}</span>` : ''}</div>
      ${editable ? `<textarea class="input" rows="2" maxlength="80" aria-label="给评论 ${esc(item.post_id)} 的回复" placeholder="填写回复，最多 80 字">${esc(text)}</textarea>`
        : (text ? `<p>${esc(text)}</p>` : '')}
      ${note ? `<p class="hint">${esc(note)}</p>` : ''}
      ${buttons.length ? `<div class="bot-actions">${buttons.join('')}</div>` : ''}
    </div>
  </article>`;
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
  $('#bot-status').textContent = info.monitor || info.mode === 'off' ? MODES[info.mode] : '后台已暂停';
  $('#bot-status').dataset.mode = info.monitor ? info.mode : 'off';
  $('#bot-pause').classList.toggle('hidden', info.mode === 'off');
  $('#bot-sync').disabled = info.mode === 'off' || data.syncing || data.retry_at > Date.now() / 1000;
  $('#bot-sync').textContent = data.syncing ? '同步中…' : '同步来评';
  const conflict = saved.revision !== info.revision;
  const limit = data.next_send > Date.now() / 1000;
  const status = [];
  if (data.last_poll) { status.push('上次同步 ' + fmtTs(data.last_poll)); }
  if (limit) {
    const seconds = new Date(data.next_send * 1000).getSeconds();
    status.push('下次可发 ' + fmtTs(data.next_send) + ':' + String(seconds).padStart(2, '0'));
  }
  if (!data.baseline && info.mode !== 'off') { status.push('首次同步仅生成草稿'); }
  $('#bot-last-poll').textContent = status.join(' · ');
  showMessage('#bot-warning', conflict ? '另一窗口已更新设置。点「刷新」可重新载入，当前输入将被替换。' : data.message);
  const list = $('#bot-list');
  const changed = reset || !previous || info.mode !== previous.settings.mode
    || JSON.stringify(previous.items) !== JSON.stringify(data.items);
  if (changed) {
    const focused = document.activeElement;
    const editing = focused?.matches('#bot-list textarea') ? focused.closest('article') : null;
    const start = focused?.selectionStart;
    const end = focused?.selectionEnd;
    const emptyHint = info.mode === 'off'
      ? '填写令牌并选择「仅生成草稿」，即可同步发给 Bot 的未读回复。'
      : '收到发给 Bot 的新回复后，会显示在这里。';
    list.innerHTML = data.items.length ? data.items.map(renderItem).join('') :
      `<div class="empty">还没有来评<p>${emptyHint}</p></div>`;
    if (editing) {
      const field = $(`article[data-id="${editing.dataset.id}"][data-revision="${editing.dataset.revision}"] textarea`, list);
      field?.focus({ preventScroll: true });
      field?.setSelectionRange(start, end);
    }
  }
  $$('[data-action="send"]', list).forEach((btn) => {
    btn.disabled = info.mode === 'off' || limit || btn.dataset.busy === '1';
  });
  $('#bot-pager').classList.toggle('hidden', pageStarts.length === 1 && !data.more);
  $('#bot-newer').disabled = pageStarts.length === 1;
  $('#bot-older').disabled = !data.more;
}

// 刷新时只替换同一页的最新响应，后台刷新不覆盖未保存的设置和正在编辑的草稿。
export async function refreshBot({ reset = false, silent = false, starts = pageStarts } = {}) {
  const seq = ++refreshId;
  try {
    const cursor = starts[starts.length - 1];
    const data = await api('/api/bot?before=' + cursor, { silent401: silent });
    if (!active || seq !== refreshId) { return; }
    pageStarts = starts;
    paint(data, reset);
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
  const body = {
    mode, revision: base.revision,
    tone: pause ? base.tone : tone,
    engine: pause ? base.engine : $('#bot-engine').value,
    token: pause ? '' : $('#bot-token').value.trim(),
    clear_token: !pause && clearToken
  };
  if (mode === 'auto') {
    body.confirm_auto = await confirmDialog({
      title: '开启自动发送？',
      message: '启用后，Bot 会向贴吧公开发送「' + TONES[tone] + '」风格的回复。首次同步只生成草稿，之后仅处理回复给 Bot 的新来评。',
      confirmText: '开启自动发送'
    });
    if (!body.confirm_auto || seq !== generation) { return; }
  }
  submitting = true;
  ++refreshId;
  const fields = $$('#bot-settings input, #bot-settings select, #bot-tones button, #bot-clear-token');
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
      paint(data);
    } else {
      paint(data, true);
    }
    toast(pause ? '自动回复已暂停' : 'Bot 设置已保存');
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
  const body = { revision: row.revision };
  const field = $('textarea', article);
  const text = field?.value ?? row.draft;
  if (action === 'copy') { return copyReply(text); }
  const seq = generation;
  if (action === 'send') {
    if (!text.trim()) { field?.focus(); toast('请先填写回复', true); return; }
    body.text = text.trim();
    body.confirm = await confirmDialog({
      title: '公开回复评论 ' + row.post_id + '？',
      message: '对方说「' + row.content.slice(0, 80) + '」\n你将回复「' + body.text + '」',
      confirmText: '确认发送'
    });
    if (!body.confirm || seq !== generation) { return; }
  }
  if (action === 'write' && edits.has(row.id)) {
    const accepted = await confirmDialog({
      title: '重新生成？', message: '将用已保存的语气和引擎替换这条草稿。', confirmText: '重新生成'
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
        toast(sent ? '已回复评论 ' + row.post_id : (updated.note || STATUS[updated.status]), !sent);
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
  $('#bot-settings').addEventListener('submit', event => {
    event.preventDefault();
    saveSettings();
  });
  $('#bot-clear-token').addEventListener('click', () => {
    clearToken = !clearToken;
    $('#bot-token').value = '';
    if (clearToken) { $('#bot-mode').value = 'off'; }
    renderSettings();
  });
  $('#bot-pause').addEventListener('click', () => saveSettings(true));
  $('#bot-model-settings').addEventListener('click', () => openSettings('llm'));
  $('#bot-preview-form').addEventListener('input', event => {
    ++contextId;
    cancelPreview();
    if (!importedContext) { return; }
    if (event.target.id === 'bot-quote') { delete importedContext.quote; }
    if (event.target.id === 'bot-parent') { delete importedContext.parent; }
    if (event.target.id === 'bot-content') {
      const target = event.target.value.trim();
      const original = importedContext.content?.trim() || '';
      if (target && original && (target.includes(original) || original.includes(target))) { return; }
      if (importedContext.quote) { $('#bot-quote').value = ''; }
      if (importedContext.parent) { $('#bot-parent').value = ''; }
      $('#bot-background').open = Boolean($('#bot-quote').value || $('#bot-parent').value);
      importedContext = null;
      contextTitle = '';
      showMessage('#bot-source', '');
      replaceRoute('bot');
    }
  });
  $('#bot-preview-form').addEventListener('submit', event => {
    event.preventDefault();
    preview();
  });
  $('#bot-sample').addEventListener('click', nextExample);
  $('#bot-copy').addEventListener('click', () => copyReply($('#bot-reply').textContent));
  $('#bot-tones').addEventListener('click', event => {
    const btn = event.target.closest('[data-tone]');
    if (!btn || btn.dataset.tone === tone) { return; }
    tone = btn.dataset.tone;
    renderSettings();
    cancelPreview();
    if ($('#bot-engine').value === 'local' && $('#bot-content').value.trim()) { preview(); }
  });
  $('#bot-list').addEventListener('input', event => {
    const article = event.target.closest('article');
    if (article) {
      edits.set(Number(article.dataset.id), { text: event.target.value, revision: Number(article.dataset.revision) });
    }
  });
  $('#bot-list').addEventListener('click', event => {
    const btn = event.target.closest('button[data-action]');
    if (btn) { withBusy(btn, () => runAction(btn)); }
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
  $('#bot-newer').addEventListener('click', () => refreshBot({ starts: pageStarts.slice(0, -1) }));
  $('#bot-older').addEventListener('click', () => {
    const last = current?.items[current.items.length - 1];
    if (last && current.more) { refreshBot({ starts: [...pageStarts, last.id] }); }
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
      fillContext(context, [context.title, location, context.author].filter(Boolean).join(' · '));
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
  cancelPreview();
  clearInterval(refreshTimer);
}
