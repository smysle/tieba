/* 贴吧工具箱 · 系统设置弹窗 */
import {
  $, $$, api, esc, toast, sharedContext, splitTokens,
  getAuthToken, setAuthToken, clearAuthToken,
  makeAbortController, abortController, isAbortError, withBusy,
  openModal, closeModal, registerModalCloseGuard, registerModalCloseHook, syncSegmented, confirmDialog
} from './core.js';

const SECRET_FIELDS = {
  llm: { input: '#cfg-llm-key', btn: '#btn-clear-llm-key', emptyHint: '留空 = 不修改' },
  embedding: { input: '#cfg-embed-key', btn: '#btn-clear-embed-key', emptyHint: '留空 = 不修改' },
  tieba: { input: '#cfg-cookie', btn: '#btn-clear-cookie', emptyHint: '留空 = 匿名抓取' },
  vision: { input: '#cfg-vision-key', btn: '#btn-clear-vision-key', emptyHint: '留空 = 走本地 OCR' },
  image: { input: '#cfg-img-key', btn: '#btn-clear-img-key', emptyHint: '留空 = 不生图' },
  email: { input: '#cfg-email-pass', btn: '#btn-clear-email-pass', emptyHint: '留空 = 暂不填写（邮箱未接入时可留空）' }
};

const SETTINGS_TABS = ['tieba', 'llm', 'media', 'monitor', 'notify'];
const SETTINGS_FIELDS = '#modal-settings .settings-body input, #modal-settings .settings-body select';
const CONFIG_CONFLICT = '服务端配置已更新，请重新打开设置刷新后再操作。';

const state = {
  config: null,
  savedConfig: null,
  initial: null,
  activeTab: 'tieba',
  clearSecrets: { llm: false, embedding: false, tieba: false, vision: false, image: false, email: false },
  onSaved: null,
  isOpen: false,
  loading: false,
  saving: false,
  saveError: '',
  conflict: false,
  tests: new Map(),
  openSeq: 0,
  fetchAbort: null,
  initialized: false
};

function abortFetch() {
  abortController(state.fetchAbort);
  state.fetchAbort = null;
}

function setSettingsTab(tab) {
  const valid = SETTINGS_TABS.includes(tab) ? tab : 'tieba';
  state.activeTab = valid;
  syncSegmented('#settings-tabs', '.stab', valid, 'stab', 'aria-selected');
  $$('#modal-settings .settings-sec').forEach((sec) => {
    sec.classList.toggle('hidden', sec.dataset.spanel !== valid);
  });
}

function updateClearButton(slot, hasSecret, hintText) {
  const spec = SECRET_FIELDS[slot];
  const btn = $(spec.btn);
  const inp = $(spec.input);
  if (!btn || !inp) { return; }
  const pending = !!state.clearSecrets[slot];
  btn.disabled = !hasSecret && !pending;
  btn.textContent = pending ? '取消' : '清除';
  btn.classList.toggle('accent', pending);
  if (pending) {
    inp.value = '';
    inp.placeholder = '保存时将清除已存密钥';
  } else {
    inp.placeholder = hasSecret ? `已配置 ${hintText}，留空不改` : spec.emptyHint;
  }
}

function syncTokenSection() {
  const token = getAuthToken();
  const inp = $('#cfg-auth-token');
  const st = $('#token-state');
  if (inp) { inp.value = token; }
  if (st) {
    st.className = 'hint';
    st.textContent = token
      ? '当前浏览器会话已设置访问令牌（所有 API 请求自动附带 X-Guatan-Token）。'
      : '当前未设置访问令牌；如果服务端未开启 GUATAN_TOKEN 可留空。';
  }
}

function readSecret(slot) {
  if (state.clearSecrets[slot]) { return '__clear__'; }
  const value = $(SECRET_FIELDS[slot].input).value;
  const trimmed = value.trim();
  return slot === 'email' && trimmed ? value : trimmed;
}

function readNumber(selector, fallback) {
  const field = $(selector);
  if (field.validity?.badInput) { return null; }
  const value = Number(field.value || fallback);
  return Number.isFinite(value) ? value : null;
}

// 以实际回填值为基准，避免把界面默认值、脱敏地址或未编辑的密钥写回服务端。
function readSettings() {
  return {
    llm: {
      enabled: $('#cfg-llm-enabled').checked,
      type: $('#cfg-llm-type').value,
      base_url: $('#cfg-llm-base').value.trim(),
      model: $('#cfg-llm-model').value.trim(),
      command: $('#cfg-llm-cmd').value.trim(),
      api_key: readSecret('llm')
    },
    embedding: {
      enabled: $('#cfg-embed-enabled').checked,
      type: $('#cfg-embed-type').value,
      base_url: $('#cfg-embed-base').value.trim(),
      model: $('#cfg-embed-model').value.trim(),
      api_key: readSecret('embedding'),
      rerank_url: $('#cfg-embed-rerank-url').value.trim(),
      rerank_model: $('#cfg-embed-rerank-model').value.trim()
    },
    tieba: {
      delay: readNumber('#cfg-delay', 0.35),
      cookie: readSecret('tieba')
    },
    monitor: {
      max_pages: readNumber('#cfg-max-pages', 40),
      keywords: splitTokens($('#cfg-keywords').value, { sep: /[,，、\s]+/ })
    },
    vision: {
      type: $('#cfg-vision-type').value,
      base_url: $('#cfg-vision-base').value.trim(),
      model: $('#cfg-vision-model').value.trim(),
      command: $('#cfg-vision-cmd').value.trim(),
      enabled: $('#cfg-vision-enabled').checked,
      api_key: readSecret('vision')
    },
    image: {
      enabled: $('#cfg-img-enabled').checked,
      base_url: $('#cfg-img-base').value.trim(),
      model: $('#cfg-img-model').value.trim(),
      size: $('#cfg-img-size').value.trim(),
      api_key: readSecret('image')
    },
    notify: {
      browser_notify: $('#cfg-notify-browser').checked,
      email: {
        enabled: $('#cfg-email-enabled').checked,
        smtp_host: $('#cfg-email-host').value.trim(),
        smtp_port: readSmtpPort(),
        security: $('#cfg-email-security').value,
        username: $('#cfg-email-user').value.trim(),
        password: readSecret('email'),
        from_addr: $('#cfg-email-from').value.trim(),
        to_addrs: splitTokens($('#cfg-email-to').value, { sep: /[,，;\s]+/ }),
        subject_prefix: $('#cfg-email-prefix').value.trim() || '[贴吧监控]'
      }
    }
  };
}

function changedFields(current, initial) {
  const result = {};
  for (const [name, value] of Object.entries(current)) {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      const changes = changedFields(value, initial[name]);
      if (Object.keys(changes).length) { result[name] = changes; }
    } else if (JSON.stringify(value) !== JSON.stringify(initial[name])) {
      result[name] = value;
    }
  }
  return result;
}

function pendingChanges() {
  return state.initial ? changedFields(readSettings(), state.initial) : {};
}

function modelTarget(model) {
  if (model.type === 'none') { return model.source || '未配置可用模型'; }
  const endpoint = model.type === 'cli' ? '本机 CLI' : model.base_url || '服务端默认地址';
  const source = String(model.source || '').replace(/^env:/, '环境变量 ');
  return [endpoint, model.model, source, model.configured === false ? '暂不可用' : '']
    .filter(Boolean).join(' · ');
}

function modelTestHint(cfg) {
  if (cfg?.enabled === false) { return '文本模型已停用，启用并保存后可测试'; }
  return cfg?.effective ? `测试目标 · ${modelTarget(cfg.effective)}` : '';
}

function embedTestHint(cfg) {
  return cfg?.enabled && cfg?.configured ? `当前已启用 · ${cfg.model || cfg.type}` : '';
}

function syncEmbedControls() {
  const kind = $('#cfg-embed-type')?.value || 'volcengine';
  const isLocal = kind === 'local';
  const presets = state.config?.embedding?.presets || {};
  const preset = presets[kind];
  const baseEl = $('#cfg-embed-base');
  const keyEl = $('#cfg-embed-key');
  const clearBtn = $('#btn-clear-embed-key');
  const modelEl = $('#cfg-embed-model');
  if (baseEl) {
    baseEl.disabled = isLocal;
    baseEl.placeholder = isLocal ? '本地 fastembed 无需地址' : (preset?.base_url || '');
  }
  if (keyEl) { keyEl.disabled = isLocal; }
  if (clearBtn && isLocal) { clearBtn.disabled = true; }
  if (modelEl && preset?.model) { modelEl.placeholder = preset.model; }
}

function renderSettingsState(changes = pendingChanges()) {
  const dirty = Object.keys(changes).length > 0;
  const testing = state.tests.size > 0;
  const save = $('#btn-save-config');
  const discard = $('#settings-discard');
  save.disabled = !dirty || state.conflict || state.loading || state.saving || testing;
  save.textContent = state.saving ? '正在保存…' : '保存设置';
  discard.classList.toggle('hidden', !dirty);
  discard.disabled = state.saving;
  $('#settings-close').disabled = state.saving;
  $('#modal-settings .settings-body').inert = state.saving;

  for (const [section, selector] of [['llm', '#btn-test-llm'], ['embedding', '#btn-test-embed'], ['notify', '#btn-test-email']]) {
    const button = $(selector);
    const disabledModel = section === 'llm' && state.config.llm?.enabled === false;
    const disabledEmbed = section === 'embedding' && !state.config.embedding?.enabled;
    button.disabled = disabledModel || disabledEmbed || state.conflict || state.saving || !state.savedConfig?.[section]
      || state.tests.has(section) || !!changes[section];
    button.title = state.conflict ? CONFIG_CONFLICT
      : changes[section] ? '请先保存本页更改，再测试已保存的设置' : '';
    if (disabledModel && !button.title) { button.title = modelTestHint(state.config.llm); }
    if (disabledEmbed && !button.title) { button.title = '记忆嵌入未启用，勾选启用并保存后可测试'; }
  }
  $('#btn-test-email').textContent = $('#cfg-email-enabled').checked ? '发送测试邮件' : '预览测试邮件';

  const status = $('#settings-save-status');
  let message = dirty ? '有未保存的更改' : '密钥和授权码留空可保留现有值';
  if (testing && dirty) { message = '测试结束后可保存更改'; }
  if (state.loading) { message = dirty ? '正在核对配置，已保留输入' : '正在读取设置…'; }
  if (state.saving) { message = '正在保存，请稍候…'; }
  status.classList.toggle('err-text', state.conflict || !!state.saveError);
  const text = state.conflict ? (dirty ? '已保留草稿。' : '') + CONFIG_CONFLICT : state.saveError || message;
  if (status.textContent !== text) { status.textContent = text; }
}

function settingsChanged(input) {
  if (!state.isOpen || input.id === 'cfg-auth-token') { return; }
  state.saveError = '';
  const changes = pendingChanges();
  const section = input.closest('[data-spanel]')?.dataset.spanel;
  if (!state.conflict && (section === 'llm' || section === 'notify')) {
    const sectionsToCheck = section === 'llm' ? ['llm', 'embedding'] : ['notify'];
    for (const key of sectionsToCheck) {
      const test = state.tests.get(key);
      if (test && changes[key]) { test.stale = true; }
      if (!test || test.stale) {
        const label = $(key === 'llm' ? '#llm-test' : key === 'embedding' ? '#embed-test' : '#email-test-result');
        const hint = key === 'llm' ? modelTestHint(state.config.llm)
          : key === 'embedding' ? embedTestHint(state.config.embedding) : '';
        label.textContent = changes[key] ? '请先保存更改，再进行测试' : hint;
        label.className = 'muted small';
      }
    }
  }
  renderSettingsState(changes);
}

function allowSettingsClose() {
  if (state.saving) { return false; }
  if (!Object.keys(pendingChanges()).length) { return true; }
  return confirmDialog({
    title: '放弃未保存的更改？',
    message: '关闭设置会丢弃本次修改。',
    confirmText: '放弃更改',
    cancelText: '继续编辑',
    danger: true
  });
}

function markConfigConflict() {
  state.conflict = true;
  for (const label of [$('#llm-test'), $('#embed-test'), $('#email-test-result')]) {
    if (label.textContent) {
      label.textContent = CONFIG_CONFLICT;
      label.className = 'small err-text';
    }
  }
}

// 版本只取自实际回填的配置，不能把后来读到的版本套在旧草稿上。
function configBody(config, changes = {}) {
  return typeof config.revision === 'string' ? { ...changes, revision: config.revision } : changes;
}

function checkSections(config, sections) {
  if (config && config.revision !== state.config.revision) {
    throw Object.assign(new Error(CONFIG_CONFLICT), { status: 409 });
  }
  if (typeof config?.revision === 'string') { return; }
  for (const section of sections) {
    if (!config || JSON.stringify(config[section]) !== JSON.stringify(state.config[section])) {
      throw new Error('服务端配置已更新，请重新打开设置核对目标');
    }
  }
}

// 兼容没有版本号的旧服务，提交凭据或测试前再次核对目标。
async function verifyTargets(sections, signal) {
  const data = await api('/api/config', { signal });
  checkSections(data.config, sections);
}

function syncProviderControls(changedKey = '') {
  const allowed = state.config.cli_config_allowed === true;
  for (const key of ['llm', 'vision']) {
    const presets = (key === 'vision' ? state.config.vision?.presets : state.config.llm?.presets)
      || state.config.llm?.presets || {};
    const type = $('#cfg-' + key + '-type');
    const previous = presets[type.dataset.previousType];
    const next = presets[type.value];
    // 切换服务时只替换原来的默认值，保留自定义网关和模型。
    for (const [field, suffix] of [['base_url', 'base'], ['model', 'model']]) {
      const input = $('#cfg-' + key + '-' + suffix);
      if (next && previous && changedKey === key && input.value === previous[field]) {
        input.value = next[field];
      }
      input.placeholder = next?.[field] || '';
    }
    type.dataset.previousType = type.value;
    const enabled = $('#cfg-' + key + '-enabled');
    const cfg = state.config[key] || {};
    const wasCli = String(cfg.type || '').trim().toLowerCase() === 'cli';
    const wasEnabled = key === 'llm' ? cfg.enabled !== false : !!cfg.enabled;
    type.querySelector('option[value="cli"]').disabled = !allowed && !wasCli;
    enabled.disabled = !allowed && type.value === 'cli' && !(wasCli && wasEnabled);
    if (enabled.disabled) { enabled.checked = false; }
    $('#cfg-' + key + '-cmd').disabled = !allowed;
    const hint = $(key === 'llm' ? '#cli-config-hint' : '#vision-cli-config-hint');
    hint.classList.toggle('hidden', allowed);
    hint.textContent = '服务端限制了 CLI 配置。可继续使用或停用已启用的本机命令，新启用或编辑需要 GUATAN_ALLOW_CLI_CONFIG=1。';
  }
}

function prepareChanges() {
  const payload = pendingChanges();
  // 新库中的模型类型为空，首次填写该段时需要保存界面选中的类型。
  if (payload.llm && !state.config.llm?.type && Object.keys(payload.llm).some(key => key !== 'enabled')) {
    payload.llm.type = $('#cfg-llm-type').value;
  }
  // 首次填写密钥或回环地址时，明确传递用户选择，避免服务端按密钥推断为开启。
  for (const section of ['vision', 'image']) {
    const changes = payload[section];
    if (changes && !state.initial[section].enabled && (changes.api_key || changes.type || changes.base_url)) {
      changes.enabled ??= false;
    }
  }
  if (state.config.cli_config_allowed !== true) {
    for (const key of ['llm', 'vision']) {
      const changes = payload[key];
      if (changes?.type === 'cli' || changes?.command !== undefined
        || (changes?.enabled && $('#cfg-' + key + '-type').value === 'cli')) {
        throw new Error('服务端禁止网页新启用或修改本机 CLI 命令');
      }
    }
  }
  for (const section of ['llm', 'embedding', 'vision', 'image']) {
    if (payload[section]?.base_url?.includes('?') || payload[section]?.rerank_url?.includes('?')) {
      setSettingsTab((section === 'llm' || section === 'embedding') ? 'llm' : 'media');
      const id = section === 'image' ? '#cfg-img-base'
        : section === 'embedding' ? (payload.embedding.rerank_url?.includes('?') ? '#cfg-embed-rerank-url' : '#cfg-embed-base')
        : '#cfg-' + section + '-base';
      $(id).focus();
      throw new Error('Base URL 请移除查询参数，密钥请填在 API Key 中');
    }
  }
  if (payload.tieba?.delay === null) {
    setSettingsTab('tieba');
    $('#cfg-delay').focus();
    throw new Error('请输入有效的请求间隔');
  }
  const pages = payload.monitor?.max_pages;
  if (pages !== undefined && !Number.isInteger(pages)) {
    setSettingsTab('monitor');
    $('#cfg-max-pages').focus();
    throw new Error('首次抓取页数必须是整数');
  }
  if (payload.notify?.email?.smtp_port === null) {
    setSettingsTab('notify');
    $('#cfg-email-port').focus();
    throw new Error('SMTP 端口必须为 1–65535 之间的整数');
  }
  return payload;
}

function readSmtpPort() {
  const field = $('#cfg-email-port');
  if (field.validity?.badInput) { return null; }
  const text = String(field.value).trim() || '465';
  const port = Number(text);
  return /^\d+$/.test(text) && port >= 1 && port <= 65535 ? port : null;
}

function updateEmailStatusText() {
  const el = $('#cfg-email-status');
  if (!el) { return; }
  const enabled = !!$('#cfg-email-enabled')?.checked;
  if (!enabled) {
    el.textContent = '邮箱暂未接入：命中规则仍会写入站内提醒收件箱并生成标准邮件预览；填好 SMTP 并勾选启用即可自动发信。';
    return;
  }
  const host = ($('#cfg-email-host')?.value || '').trim();
  const toList = splitTokens($('#cfg-email-to')?.value || '', { sep: /[,，;\s]+/, caseInsensitive: true });
  if (readSmtpPort() === null) {
    el.textContent = 'SMTP 端口无效：请填写 1–65535 之间的整数。';
    return;
  }
  el.textContent = (host && toList.length)
    ? '已启用 SMTP 自动发信：保存后命中规则将写入站内提醒并异步发送通知邮件。'
    : '已勾选启用邮件提醒，请补齐 SMTP 服务器与收件邮箱并保存。';
}

function populateForm(cfg) {
  state.config = { ...cfg };
  state.conflict = false;
  const llmCfg = state.config.llm || {};
  const embCfg = state.config.embedding || {};
  const imgCfg = state.config.image || {};
  const tiebaCfg = state.config.tieba || {};
  const monCfg = state.config.monitor || {};
  const vCfg = state.config.vision || {};
  const notifyCfg = state.config.notify || {};
  const emailCfg = notifyCfg.email || {};
  const cliAllowed = state.config.cli_config_allowed === true;

  state.clearSecrets = { llm: false, embedding: false, tieba: false, vision: false, image: false, email: false };

  const preset = $('#cfg-llm-preset');
  if (preset) {
    preset.innerHTML = '<option value="">— 手动填写 —</option>' +
      Object.keys(llmCfg.presets || {}).sort().map((name) => {
        const disabled = !cliAllowed && llmCfg.presets[name].type === 'cli';
        const label = name === 'volcengine' ? 'volcengine (火山方舟 DeepSeek V4.1 Flash)' : name;
        return `<option value="${esc(name)}"${disabled ? ' disabled' : ''}>${esc(label)}</option>`;
      }).join('');
  }

  $('#cfg-llm-enabled').checked = llmCfg.enabled !== false;
  $('#cfg-llm-type').value = String(llmCfg.type || 'openai').trim().toLowerCase();
  $('#cfg-llm-base').value = llmCfg.base_url || '';
  $('#cfg-llm-model').value = llmCfg.model || '';
  $('#cfg-llm-key').value = '';
  $('#cfg-llm-cmd').value = Array.isArray(llmCfg.command) ? llmCfg.command.join(' ') : llmCfg.command || '';
  $('#llm-test').textContent = modelTestHint(llmCfg);
  $('#llm-test').className = 'muted small';
  updateClearButton('llm', !!llmCfg.key_hint, llmCfg.key_hint || '');

  const ePreset = $('#cfg-embed-preset');
  if (ePreset) {
    ePreset.innerHTML = '<option value="">— 手动填写 —</option>' +
      Object.keys(embCfg.presets || {}).sort().map((name) => {
        const label = name === 'volcengine' ? 'volcengine (火山方舟 doubao-embedding-vision-251215)'
          : name === 'local' ? 'local (本机 fastembed bge-small-zh)' : name;
        return `<option value="${esc(name)}">${esc(label)}</option>`;
      }).join('');
  }
  $('#cfg-embed-enabled').checked = !!embCfg.enabled;
  $('#cfg-embed-type').value = embCfg.type || 'volcengine';
  $('#cfg-embed-base').value = embCfg.base_url || '';
  $('#cfg-embed-model').value = embCfg.model || '';
  $('#cfg-embed-key').value = '';
  $('#cfg-embed-rerank-url').value = embCfg.rerank_url || '';
  $('#cfg-embed-rerank-model').value = embCfg.rerank_model || '';
  $('#embed-test').textContent = embedTestHint(embCfg);
  $('#embed-test').className = 'muted small';
  updateClearButton('embedding', !!embCfg.key_hint, embCfg.key_hint || '');
  syncEmbedControls();

  $('#cfg-cookie').value = '';
  const savedDelay = Number(tiebaCfg.delay);
  $('#cfg-delay').value = Number.isFinite(savedDelay) ? savedDelay : 0.35;
  $('#cookie-state').textContent = tiebaCfg.has_cookie
    ? '当前带登录态抓取（更稳，能补回被截断的页与部分隐藏档案）'
    : '当前是匿名抓取（默认倒序通常够用）';
  updateClearButton('tieba', !!tiebaCfg.has_cookie, tiebaCfg.cookie_hint || '');

  $('#cfg-max-pages').value = Number.isFinite(Number(monCfg.max_pages)) ? monCfg.max_pages : 40;
  $('#cfg-keywords').value = Array.isArray(monCfg.keywords) ? monCfg.keywords.join(', ') : '';

  const vPreset = $('#cfg-vision-preset');
  if (vPreset) {
    vPreset.innerHTML = '<option value="">— 手动填写 —</option>' +
      Object.keys(vCfg.presets || {}).sort().map((name) => {
        const disabled = !cliAllowed && vCfg.presets[name].type === 'cli';
        const label = name === 'volcengine' ? 'volcengine (火山方舟 DeepSeek V4.1 Flash)'
          : name === 'deepseek' ? 'deepseek (deepseek-flash 识图)' : name;
        return `<option value="${esc(name)}"${disabled ? ' disabled' : ''}>${esc(label)}</option>`;
      }).join('');
  }
  $('#cfg-vision-type').value = vCfg.type || 'openai';
  $('#cfg-vision-base').value = vCfg.base_url || '';
  $('#cfg-vision-model').value = vCfg.model || '';
  $('#cfg-vision-key').value = '';
  $('#cfg-vision-cmd').value = Array.isArray(vCfg.command) ? vCfg.command.join(' ') : vCfg.command || '';
  $('#cfg-vision-enabled').checked = !!vCfg.enabled;
  syncProviderControls();
  updateClearButton('vision', !!vCfg.key_hint, vCfg.key_hint || '');

  $('#cfg-img-base').value = imgCfg.base_url || '';
  $('#cfg-img-model').value = imgCfg.model || '';
  $('#cfg-img-key').value = '';
  $('#cfg-img-size').value = imgCfg.size || '1024x1024';
  $('#cfg-img-enabled').checked = !!imgCfg.enabled;
  updateClearButton('image', !!imgCfg.key_hint, imgCfg.key_hint || '');

  const browserNotifyEl = $('#cfg-notify-browser');
  if (browserNotifyEl) { browserNotifyEl.checked = !!notifyCfg.browser_notify; }
  const emailEnabledEl = $('#cfg-email-enabled');
  if (emailEnabledEl) { emailEnabledEl.checked = !!emailCfg.enabled; }
  const emailHostEl = $('#cfg-email-host');
  if (emailHostEl) { emailHostEl.value = emailCfg.smtp_host || ''; }
  const emailPortEl = $('#cfg-email-port');
  if (emailPortEl) {
    const savedPort = Number(emailCfg.smtp_port);
    emailPortEl.value = (Number.isFinite(savedPort) && savedPort >= 1 && savedPort <= 65535) ? savedPort : 465;
  }
  const emailSecEl = $('#cfg-email-security');
  if (emailSecEl) {
    const sec = String(emailCfg.security || 'ssl').toLowerCase();
    emailSecEl.value = ['ssl', 'starttls', 'none'].includes(sec) ? sec : 'ssl';
  }
  const emailUserEl = $('#cfg-email-user');
  if (emailUserEl) { emailUserEl.value = emailCfg.username || ''; }
  const emailPassEl = $('#cfg-email-pass');
  if (emailPassEl) { emailPassEl.value = ''; }
  const emailFromEl = $('#cfg-email-from');
  if (emailFromEl) { emailFromEl.value = emailCfg.from_addr || ''; }
  const emailToEl = $('#cfg-email-to');
  if (emailToEl) {
    const toList = Array.isArray(emailCfg.to_addrs)
      ? emailCfg.to_addrs
      : (emailCfg.to_addrs ? [String(emailCfg.to_addrs)] : []);
    emailToEl.value = toList.join(', ');
  }
  const emailPrefixEl = $('#cfg-email-prefix');
  if (emailPrefixEl) { emailPrefixEl.value = emailCfg.subject_prefix || '[贴吧监控]'; }
  const emailTestEl = $('#email-test-result');
  if (emailTestEl) {
    emailTestEl.textContent = '';
    emailTestEl.className = 'muted small';
  }

  updateEmailStatusText();
  updateClearButton('email', !!emailCfg.has_password, emailCfg.password_hint || '');
  state.initial = readSettings();
}

function receiveConfig(config) {
  if (sharedContext.radarState) { sharedContext.radarState.config = config; }
  state.savedConfig = config;
  if (!state.isOpen || state.saving) { return; }
  if (Object.keys(pendingChanges()).length || state.tests.size) {
    if (config.revision !== state.config.revision) { markConfigConflict(); }
    return;
  }
  state.saveError = '';
  $$(SETTINGS_FIELDS).forEach((el) => { el.disabled = false; });
  populateForm(config);
}

// 提醒页可先于雷达页加载，切换桌面通知时单独读取版本，并同步已经打开的设置。
export async function saveBrowserNotify(enabled) {
  const { config } = await api('/api/config');
  if (!config) { throw new Error('服务端未返回设置'); }
  const body = configBody(config, { notify: { browser_notify: enabled } });
  let result;
  try {
    result = await api('/api/config', { method: 'POST', body });
  } catch (err) {
    if (err.status === 409 && state.isOpen && state.config.revision === config.revision) {
      markConfigConflict();
      renderSettingsState();
    }
    throw err;
  }
  if (!result?.config) { throw new Error('未收到保存后的配置'); }
  receiveConfig(result.config);
  if (state.isOpen) {
    abortFetch();
    state.loading = false;
    renderSettingsState();
  }
  return result;
}

export async function openSettings(tab = '') {
  if (tab) { setSettingsTab(tab); }
  if (state.isOpen && (state.loading || state.saving || state.savedConfig)) { return; }
  abortFetch();
  const ctrl = makeAbortController();
  state.fetchAbort = ctrl;
  const seq = ++state.openSeq;
  state.loading = true;
  state.saveError = '';
  const opening = !state.isOpen;
  state.isOpen = true;
  const cached = sharedContext.radarState?.config || state.savedConfig;
  state.savedConfig = null;

  const controls = $$(SETTINGS_FIELDS);
  if (opening) {
    controls.forEach((el) => { el.disabled = false; });
    populateForm(cached || {});
    syncTokenSection();
    if (!cached) {
      state.initial = null;
      controls.forEach((el) => { if (el.id !== 'cfg-auth-token') { el.disabled = true; } });
    }
    openModal('modal-settings', { focusEl: $('#settings-close') });
  }
  renderSettingsState();

  try {
    const data = await api('/api/config', { signal: ctrl ? ctrl.signal : undefined });
    if (seq !== state.openSeq || !state.isOpen || state.savedConfig) { return; }
    if (!data?.config) { throw new Error('服务端未返回设置'); }
    receiveConfig(data.config);
  } catch (err) {
    if (isAbortError(err) || seq !== state.openSeq || !state.isOpen || state.savedConfig) { return; }
    state.saveError = `读取配置失败：${err.message}`;
    if (!cached) { toast(state.saveError, true); }
  } finally {
    if (seq === state.openSeq) {
      state.fetchAbort = null;
      state.loading = false;
      renderSettingsState();
    }
  }
}

function showEmailResult(result, label) {
  if (result.preview_only) {
    const subject = result.subject ? `（预览主题：${result.subject}）` : '';
    label.textContent = `预览模式：${result.message || '已生成模拟邮件预览'}${subject}`;
    label.className = 'small muted';
    toast('邮箱暂未接入：已生成模拟邮件预览');
  } else if (result.delivery_status === 'email_partial') {
    label.textContent = `SMTP 部分接受：${result.message || result.error || '请核对收件地址'}`;
    label.className = 'small err-text';
    toast('SMTP 服务器仅接受了部分收件地址', true);
  } else if (result.delivery_status === 'email_unknown' || result.delivery_status === 'email_cancelled') {
    const unknown = result.delivery_status === 'email_unknown';
    const message = unknown ? '测试邮件结果未知，请先核对收件箱' : '测试邮件已取消';
    label.textContent = [message, result.message || result.error].filter(Boolean).join(' · ');
    label.className = 'small err-text';
    toast(message, true);
  } else if (result.ok) {
    label.textContent = result.message || 'SMTP 服务器已接受测试邮件';
    label.className = 'small ok-text';
    toast('测试邮件已发送');
  } else {
    const message = result.error || result.message || '发送失败';
    label.textContent = `发送失败：${message}`;
    label.className = 'small err-text';
    toast(`邮件测试失败：${message}`, true);
  }
  label.scrollIntoView?.({ block: 'nearest' });
}

async function testSettings(section) {
  if (!state.isOpen || state.conflict || state.saving || state.tests.has(section)
    || (section === 'llm' && state.config.llm?.enabled === false)
    || (section === 'embedding' && !state.config.embedding?.enabled)
    || !state.savedConfig?.[section] || pendingChanges()[section]) { return; }

  const isEmail = section === 'notify';
  const isEmbed = section === 'embedding';
  const label = $(isEmail ? '#email-test-result' : isEmbed ? '#embed-test' : '#llm-test');
  const test = { ctrl: makeAbortController(), stale: false };
  const current = () => state.tests.get(section) === test && !state.conflict
    && !test.stale && !pendingChanges()[section];
  const signal = test.ctrl?.signal;
  state.tests.set(section, test);
  renderSettingsState();
  try {
    checkSections(state.savedConfig, [section]);
    const cfg = state.config[section];
    const body = configBody(state.config);
    if (isEmail && cfg.email.enabled) {
      const email = cfg.email;
      const addresses = [...(email.to_addrs || [])];
      if (!addresses.length) { throw new Error('请先保存收件邮箱'); }
      const accepted = await confirmDialog({
        title: '发送测试邮件',
        message: `将通过已保存的 SMTP 服务器 ${email.smtp_host} 发送测试邮件，收件地址如下。\n${addresses.join('\n')}`,
        confirmText: '确认发送'
      });
      if (!accepted || !current()) { return; }
      body.confirmed_to = addresses;
    }
    label.className = 'muted small';
    if (body.revision === undefined) {
      label.textContent = '正在核对已保存的配置…';
      await verifyTargets([section], signal);
      if (!current()) { return; }
    }

    if (isEmail) {
      label.textContent = cfg.email.enabled ? '正在发送测试邮件…' : '正在生成预览…';
      label.scrollIntoView?.({ block: 'nearest' });
      const data = await api('/api/notify/test-email', { method: 'POST', body, signal });
      if (current()) { showEmailResult(data.result || data, label); }
    } else if (isEmbed) {
      label.textContent = '正在测试已保存的记忆嵌入模型…';
      const data = await api('/api/config/test-embedding', { method: 'POST', body, signal });
      if (!current()) { return; }
      const result = data.result || {};
      label.textContent = result.ok
        ? `连接成功：${result.model || ''}（${result.dim} 维，${result.ms} ms）`
        : `连接失败：${result.error || '测试失败'}`;
      label.className = `small ${result.ok ? 'ok-text' : 'err-text'}`;
    } else {
      const target = modelTarget(cfg.effective || cfg);
      label.textContent = `正在测试已保存的模型 · ${target}`;
      const data = await api('/api/config/test', { method: 'POST', body, signal });
      if (!current()) { return; }
      const result = data.result || {};
      const message = result.ok ? `连接成功：${result.reply || 'OK'}` : `连接失败：${result.error || '测试失败'}`;
      label.textContent = `${result.status ? modelTarget(result.status) : target} · ${message}`;
      label.className = `small ${result.ok ? 'ok-text' : 'err-text'}`;
    }
  } catch (err) {
    if (err.status === 409 && state.tests.get(section) === test) {
      markConfigConflict();
      return;
    }
    if (!current() || isAbortError(err)) { return; }
    label.textContent = `测试失败：${err.message}`;
    label.className = 'small err-text';
    if (isEmail) {
      label.scrollIntoView?.({ block: 'nearest' });
      toast(label.textContent, true);
    }
  } finally {
    if (state.tests.get(section) === test) {
      state.tests.delete(section);
      renderSettingsState();
    }
  }
}

async function saveSettings() {
  if (!state.isOpen || !state.initial || state.conflict || state.loading || state.saving || state.tests.size) { return; }
  const seq = state.openSeq;
  state.saveError = '';
  try {
    const payload = prepareChanges();
    const sections = Object.keys(payload);
    if (!sections.length) { return; }
    state.saving = true;
    renderSettingsState();

    // 保存期间表单暂时锁定。自动填充仍可能修改输入，只保留提交后新发生的编辑。
    const fields = $$(SETTINGS_FIELDS).filter((el) => el.id !== 'cfg-auth-token');
    const submitted = fields.map((el) => {
      const key = el.type === 'checkbox' ? 'checked' : 'value';
      return { el, key, value: el[key] };
    });
    if (state.savedConfig) { checkSections(state.savedConfig, sections); }
    const body = configBody(state.config, payload);
    if (body.revision === undefined) {
      const sensitive = sections.filter((key) => payload[key].api_key !== undefined
        || payload[key].email?.password !== undefined || payload[key].cookie !== undefined);
      if (!state.savedConfig || sensitive.length) {
        await verifyTargets(state.savedConfig ? sensitive : sections);
      }
    }
    const res = await api('/api/config', { method: 'POST', body });
    if (!res?.config) { throw new Error('未收到保存后的配置'); }
    if (seq !== state.openSeq) { return; }
    if (sharedContext.radarState) { sharedContext.radarState.config = res.config; }
    const edits = submitted.filter(({ el, key, value }) => el[key] !== value)
      .map(({ el, key }) => ({ el, key, value: el[key] }));
    state.savedConfig = res.config;
    populateForm(res.config);
    for (const { el, key, value } of edits) { el[key] = value; }
    if (edits.length) {
      syncProviderControls();
      updateEmailStatusText();
    }
  } catch (err) {
    if (seq === state.openSeq) {
      if (err.status === 409) { markConfigConflict(); }
      else { state.saveError = `保存失败，已保留输入：${err.message}`; }
      toast(state.conflict ? CONFIG_CONFLICT : state.saveError, true);
    }
    return;
  } finally {
    if (seq === state.openSeq) {
      state.saving = false;
      renderSettingsState();
    }
  }
  const dirty = Object.keys(pendingChanges()).length > 0;
  if (!dirty) { await closeModal('modal-settings'); }
  toast(dirty ? '已保存提交的设置，仍有新的更改' : '设置已保存');
  state.onSaved?.();
}

export function initSettings({ onSaved } = {}) {
  if (state.initialized) { return; }
  state.initialized = true;
  state.onSaved = onSaved || null;

  registerModalCloseGuard('modal-settings', allowSettingsClose);
  registerModalCloseHook('modal-settings', () => {
    state.isOpen = false;
    state.openSeq += 1;
    abortFetch();
    state.loading = false;
    state.initial = null;
    state.savedConfig = null;
    state.conflict = false;
    for (const test of state.tests.values()) { abortController(test.ctrl); }
    state.tests.clear();
    for (const spec of Object.values(SECRET_FIELDS)) { $(spec.input).value = ''; }
    $('#cfg-auth-token').value = '';
  });

  $('#btn-settings')?.addEventListener('click', () => openSettings());
  $('#settings-close')?.addEventListener('click', () => closeModal('modal-settings'));
  $('#settings-discard').addEventListener('click', () => {
    if (state.saving) { return; }
    populateForm(state.savedConfig || state.config);
    closeModal('modal-settings');
  });

  $('#settings-tabs')?.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-stab]');
    if (!btn) { return; }
    setSettingsTab(btn.dataset.stab);
  });

  // 按本次回填值比较，恢复原值、取消清密钥也能立即恢复按钮状态。
  const settingsBody = $('#modal-settings .settings-body');
  settingsBody.addEventListener('input', (event) => settingsChanged(event.target));
  settingsBody.addEventListener('change', (event) => settingsChanged(event.target));
  $('#cfg-llm-type')?.addEventListener('change', () => syncProviderControls('llm'));
  $('#cfg-vision-type')?.addEventListener('change', () => syncProviderControls('vision'));

  $('#cfg-llm-preset')?.addEventListener('change', function onPreset() {
    const name = this.value;
    const cfg = (state.config && state.config.llm) || {};
    const preset = (cfg.presets || {})[name];
    if (!preset) { return; }
    if (preset.type === 'cli' && state.config.cli_config_allowed !== true) {
      this.value = '';
      toast('服务端限制了 CLI 预设', true);
      return;
    }
    $('#cfg-llm-type').value = preset.type || 'openai';
    $('#cfg-llm-base').value = preset.base_url || '';
    $('#cfg-llm-model').value = preset.model || '';
    syncProviderControls();
  });

  $('#cfg-vision-preset')?.addEventListener('change', function onVisionPreset() {
    const name = this.value;
    const cfg = (state.config && state.config.vision) || {};
    const preset = (cfg.presets || {})[name];
    if (!preset) { return; }
    if (preset.type === 'cli' && state.config.cli_config_allowed !== true) {
      this.value = '';
      toast('服务端限制了 CLI 预设', true);
      return;
    }
    $('#cfg-vision-type').value = preset.type || 'openai';
    $('#cfg-vision-base').value = preset.base_url || '';
    $('#cfg-vision-model').value = preset.model || '';
    if (preset.type !== 'cli') {
      $('#cfg-vision-enabled').checked = true;
    }
    syncProviderControls();
  });

  // 清除密钥按钮与输入联动
  Object.keys(SECRET_FIELDS).forEach((slot) => {
    const spec = SECRET_FIELDS[slot];
    const btn = $(spec.btn);
    const inp = $(spec.input);
    const refreshSlot = () => {
      const cfg = state.config || {};
      let hint = '';
      let has = false;
      if (slot === 'tieba') {
        hint = (cfg.tieba || {}).cookie_hint || '';
        has = !!(cfg.tieba || {}).has_cookie;
      } else if (slot === 'email') {
        const emailCfg = (cfg.notify && cfg.notify.email) || {};
        hint = emailCfg.password_hint || '';
        has = !!emailCfg.has_password;
      } else {
        hint = (cfg[slot] || {}).key_hint || '';
        has = !!hint;
      }
      updateClearButton(slot, has, hint);
    };

    btn?.addEventListener('click', () => {
      state.clearSecrets[slot] = !state.clearSecrets[slot];
      refreshSlot();
      settingsChanged(inp);
    });

    inp?.addEventListener('input', function onSecretInput() {
      if (state.clearSecrets[slot] && this.value) {
        state.clearSecrets[slot] = false;
        refreshSlot();
      }
    });
  });

  // 访问令牌按钮
  async function updateToken(value) {
    const seq = state.openSeq;
    const input = $('#cfg-auth-token');
    const original = input.value;
    try {
      if (value) { await setAuthToken(value); }
      else { await clearAuthToken(); }
      if (seq !== state.openSeq || input.value !== original) { return; }
      syncTokenSection();
      toast(value ? '访问令牌已验证并保存' : '已清除当前会话访问令牌');
      if (value && !state.savedConfig && !state.loading) { await openSettings(); }
    } catch (err) {
      if (seq !== state.openSeq || input.value !== original) { return; }
      $('#token-state').textContent = err.message;
      $('#token-state').className = 'hint err-text';
      input.focus();
    }
  }
  $('#btn-apply-token')?.addEventListener('click', (event) => {
    withBusy(event.currentTarget, () => updateToken($('#cfg-auth-token').value.trim()));
  });

  $('#btn-clear-token')?.addEventListener('click', (event) => {
    withBusy(event.currentTarget, () => updateToken(''));
  });

  $('#cfg-embed-type')?.addEventListener('change', syncEmbedControls);
  $('#cfg-embed-preset')?.addEventListener('change', function onEmbedPreset() {
    const name = this.value;
    const cfg = (state.config && state.config.embedding) || {};
    const preset = (cfg.presets || {})[name];
    if (!preset) { return; }
    $('#cfg-embed-type').value = preset.type || 'volcengine';
    $('#cfg-embed-base').value = preset.base_url || '';
    $('#cfg-embed-model').value = preset.model || '';
    $('#cfg-embed-enabled').checked = true;
    syncEmbedControls();
  });

  $('#btn-test-llm').addEventListener('click', () => testSettings('llm'));
  $('#btn-test-embed').addEventListener('click', () => testSettings('embedding'));
  $('#btn-test-email').addEventListener('click', () => testSettings('notify'));
  $('#cfg-email-enabled')?.addEventListener('change', updateEmailStatusText);
  $('#cfg-email-host')?.addEventListener('input', updateEmailStatusText);
  $('#cfg-email-to')?.addEventListener('input', updateEmailStatusText);
  $('#cfg-email-port')?.addEventListener('input', updateEmailStatusText);

  $('#btn-save-config').addEventListener('click', saveSettings);
  document.addEventListener('keydown', (event) => {
    if (!state.isOpen || event.defaultPrevented || event.isComposing || event.altKey || event.shiftKey
      || !(event.ctrlKey || event.metaKey) || event.key?.toLowerCase() !== 's'
      || $('.modal:not(.hidden):not(#modal-settings)')) { return; }
    event.preventDefault();
    if (!event.repeat) { saveSettings(); }
  });
}
