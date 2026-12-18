# 安全审计与加固报告

## 审计概况

- 范围包括 HTTP 服务、报告渲染、出站请求、CLI 调用、前端页面和部署脚本。前端现位于仓库根目录的 `web/`，旧版位于 `static/`。
- **结论摘要**：历史版本仅审查了部分前端 `innerHTML`，遗漏了报告页存储型 XSS、Web 配置接口命令注入（RCE）、SSRF / `file://` 本地文件读取、CSRF / DNS Rebinding、`/api/import` 任意文件读取、符号链接目录穿越以及默认 `root` + `0.0.0.0` 部署暴露等高危问题。现已按纵深防御原则完成全链路修复与回归测试覆盖。

---

## 已发现缺陷与对应修复措施

### 1. 报告页存储型 XSS 与非沙箱 `<iframe>`（高危）

- **历史缺陷**：
  - `gossip/render.py` 的 `_inline()` 使用 `html.escape(text, quote=False)`，未转义双引号 `"`；恶意 Markdown 链接（如 `[x](https://a.com"onclick="alert(1))`）可闭合 `href` 属性注入事件处理器。
  - 报告页内联 `<script>` 无 CSP 保护，且前端 `<iframe id="report-frame">` 未加 `sandbox`，报告内脚本与主控台同源，可直接调用 `/api/config` 窃取或篡改配置。
- **已实施修复**：
  - `app.py` 在 `/api/reports/<id>/html` 每次响应生成随机 `nonce`（`secrets.token_urlsafe(16)`），透传给 `render.report_page(..., nonce=nonce)`，并下发严格 CSP：
    `Content-Security-Policy: default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'nonce-<nonce>'; base-uri 'none'; form-action 'none'; object-src 'none'`。
  - 本地 `/covers/<name>` 封面在服务端内联为 `data:<mime>;base64,...` URI，确保在无 `allow-same-origin` 沙箱下仍可渲染且不污染长图导出 Canvas。
  - `static/index.html` 为 `#report-frame` 添加 `sandbox="allow-scripts allow-downloads allow-modals allow-popups"`（不含 `allow-same-origin`），并在 `static/app.js` 中通过 `window.addEventListener('message', ...)` 严格校验 `ev.source === frame.contentWindow` 承接 `guatan-copy-md` 剪贴板复制消息。
  - `gossip/render.py` 全面转义引号并限制链接协议与脚本非内联事件绑定。

### 2. 通过 Web 接口修改 CLI 命令导致远程代码执行（RCE，严重）

- **历史缺陷**：
  - `POST /api/config` 允许任意修改 `llm.command` 和 `vision.command`，触发 `config/test`、切瓜或识图即以服务进程身份（此前 `guatan.service` 为 `root`）执行任意命令。
- **已实施修复**：
  - 默认禁止通过网页新启用、重新启用或编辑文本和识图 CLI。设置 `GUATAN_ALLOW_CLI_CONFIG=1` 后允许配置。停用文本模型时同时停止环境变量回退。
  - 即便放开，所有传入命令均强制经 `util.validate_cli_command()` 解析（`shlex.split` + 固定可执行白名单 `claude` / `codex` / `gemini` / `ollama` + 禁止 `{{prompt}}` 与危险跳过权限参数 + 校验绝对路径）。
  - `web/js/settings.js` 只提交变更字段。测试前展示实际模型目标，保存及测试请求均携带配置版本。

### 3. SSRF、`file://` 本地文件读取与 API Key 外泄（高危）

- **历史缺陷**：
  - 出站请求直接使用 `urllib.request.urlopen()`，默认启用 `FileHandler`/`FTPHandler`，可被 `file:///etc/passwd` 或云元数据地址 `169.254.169.254` 利用。
  - 修改 `llm`/`vision`/`image` 的 `base_url` 但不传 `api_key` 时，服务端保留旧密钥并将其发送至新 `base_url`，导致密钥被窃取。
  - `llm.api_key` 传入 `"__clear__"` 时因 `current` 未移除旧值导致无法清除。
- **已实施修复**：
  - `gossip/util.py` 提供 `validate_http_url()` 与 `safe_urlopen()`（仅保留 HTTP/HTTPS 处理器、禁用凭据内嵌、拦截云元数据与未授权私网 IP、重定向重校验并跨源剥离敏感请求头）。
  - `app.py` 对 `llm`/`vision`/`image` 的 `base_url` 统一执行 `validate_http_url(..., allow_private=util.allow_private_base_urls())`（非法返回 `400`）。
  - 修复 `"__clear__"` 同时清除 `incoming` 与 `current` 中的密钥；若 `base_url` 变更且同次请求未显式提供新 `api_key`，自动清除已存密钥。
  - 错误日志与任务错误回传经 `util.scrub_secrets()` 脱敏。

### 4. CSRF、DNS Rebinding 与未鉴权公网暴露（高危）

- **历史缺陷**：
  - 服务端未校验 `Host`、`Origin`、`Sec-Fetch-Site` 与 `Content-Type`，允许跨站页面或 DNS Rebinding 驱动所有写操作。
  - `guatan.service` 默认以 `root` 监听 `0.0.0.0:8788` 且 `install.sh` 自动执行 `ufw allow 8788/tcp`。
- **已实施修复**：
  - 校验 `Host` 仅允许本机回环、绑定地址或 `GUATAN_ALLOWED_HOSTS`（不匹配返回 `403`）。
  - 写请求（`POST`/`DELETE`）拦截 `Sec-Fetch-Site: cross-site` 与不匹配的 `Origin`（返回 `403`），`POST` 强制要求 `Content-Type: application/json`（否则返回 `415`）。
  - 支持 `--token` / `GUATAN_TOKEN` 令牌鉴权（`Authorization: Bearer` 或 `X-Guatan-Token`，常量时间比对 `hmac.compare_digest`，保护除 `/api/health` 外的全部 `/api/*`）。
  - `app.py` 在监听非回环地址且未设置令牌、未显式传入 `--insecure-no-auth` 时拒绝启动。
  - `deploy/guatan.service` 改为 `User=guatan` / `Group=guatan`、绑定 `127.0.0.1:8788`，启用 `NoNewPrivileges`、`ProtectSystem=strict`、`ProtectHome=true`、`PrivateTmp=true`、`ReadWritePaths=/opt/guatan/data`、`MemoryMax=512M`；`install.sh` 移除自动公网开端口并对 `data/` 设置 `chmod 700`。

### 5. `POST /api/import` 任意文件读取与元数据覆盖（高危）

- **历史缺陷**：
  - 接受任意绝对路径 `body["path"]` 读取本地文件，且会覆盖库中已有帖子的标题/作者/吧名。
- **已实施修复**：
  - 仅接受内联 `body["jsonl"]`（受 4 MB 请求体上限约束）或严格限制在 `<data_dir>/imports/` 内的文件（经 `os.path.realpath` + `os.path.commonpath` 校验，越界返回 `403`，单文件上限 16 MB）。
  - 校验行类型、整数范围和布尔值。逐行报告坏数据。重复楼层跳过，保留原帖元信息、正文、作者和删除状态。

### 6. 静态/媒体/封面文件服务的符号链接穿越与内容嗅探（中危）

- **历史缺陷**：
  - `_file()` 仅用 `os.path.abspath` 检查前缀，目录内符号链接可指向任意系统文件；且整文件 `read()` 易占内存，缺少安全响应头。
- **已实施修复**：
  - 资源只接受 `GET` 和 `HEAD`。公开静态文件支持带版本的缓存校验。图片和封面按实际目录、有效数据库引用校验，以 64 KiB 为单位流式输出。删帖提交后按剩余引用回收文件。
  - 全站响应附加 `X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`、`Referrer-Policy: same-origin`；`/media/*` 与 `/covers/*` 附加 `Content-Security-Policy: default-src 'none'; sandbox`。

### 7. 前端 DOM 注入与高亮破坏转义（中危）

- **历史缺陷**：
  - `static/app.js` 中 `src.kind`、`story.id`、`thread.tid`、`report.id`、`event.tid`、`mode.key`、`mode.icon`、`preset.name` 与热榜链接未完整转义或校验协议。
  - `highlight()` 在 `esc()` 之后做正则替换，关键词命中实体名（如 `lt`/`amp`）会生成 `&<mark>lt</mark>;` 破坏 HTML。
- **已实施修复**：
  - 全量转义动态属性与文本，校验外部链接仅允许 `http(s)://`。
  - 重写 `highlight()`，改为先对原文预编译正则分段匹配，再对每一段分别执行 `esc()`。

### 8. 可用性与部署脚本加固（中危）

- **后端 DoS 防护**：请求体超 4 MB 返回 `413`、非法 `Content-Length` / 非对象 JSON 返回 `400`、`?limit=` 严格下限为 `1`（修复 `?limit=-1` 导出全表）、`Handler.timeout = 30`、后台任务使用有界线程池（上限 4 并发 / 12 排队超限返回 `429`）、历史裁剪仅淘汰已完成任务、统一兜底 `500` 不泄露内部异常栈与路径、`SIGTERM` 优雅停机。
- **部署脚本**：`deploy/deploy.sh` 移除硬编码真实服务器 IP，改为 `SSHPASS` + `sshpass -e` 避免命令行泄露密码，使用 `mktemp` + `trap` 清理本地与远程临时包并设置 `COPYFILE_DISABLE=1`。

---

## 安全检查与回归验证

运行以下测试验证各项安全约束持续有效：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```

核心回归用例覆盖：
- CLI 命令默认禁止通过 HTTP 修改（403）及白名单校验（400）
- `api_key` `"__clear__"` 与变更 `base_url` 自动清除旧密钥
- `file://` 与云元数据 `169.254.169.254` 拦截（400）
- 非 JSON `Content-Type`（415）、跨站 `Origin` / `Sec-Fetch-Site` / 非法 `Host` 拦截（403）
- Token 鉴权拒绝未授权请求（401）、豁免 `/api/health`、接受有效 `Bearer` / `X-Guatan-Token`
- `/api/import` 目录越界拦截（403）与内联 JSONL 不覆盖已有帖子元信息
- `/static/`、`/covers/`、`/media/` 路径穿越与符号链接拦截（404）
- `/api/reports/<id>/html` 返回带 `nonce` 的严格 CSP 且转义恶意 Markdown 链接
