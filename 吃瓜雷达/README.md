# 瓜田雷达 🍉

瓜田雷达是贴吧工具箱中的监控频道。输入帖子链接即可订阅，按间隔巡检新楼层、楼中楼、删楼与关键词命中。已有存档可直接浏览、标星、识图和生成报告。

- 桌面端同时展示来源、楼层和报告，窄屏可在三个面板间切换。
- 核心纯 Python 标准库；缩略图用 Pillow（可选），本地 OCR 用 macOS Vision（可选）
- 贴吧 JSON 接口直连：`page_pc`（15/页）、`pb/page`（30/页）、`floor`（楼中楼全量）、
  `frs/page`（吧列表）、`mo/q/search/thread`（吧内搜索），签名已逆向，匿名链路可跑
- 四套提示词模板：吃瓜日报 / 结构化吃瓜 / 热点复盘 / 极简速吃
- 点击「识图」后优先使用已启用的多模态模型，未配置或调用失败时尝试 macOS Vision OCR。
- **多贴合并**：同一吧 + 参与者 + 时间 + 词 + 互链打分，自动聚成「主贴 / 回应 / 跟风」事件
- **按吧批量**：翻吧列表 + 吧内搜索，按回复数挑帖抓详情，再自动聚类
- 报告页可截图、可存长图、可复制 Markdown；封面可接生图 API，不接就用本地 SVG

<details>
<summary>旧版界面与报告示例</summary>

![监控台](docs/screenshot-ui.png)

![报告页](docs/screenshot-report.png)

![热榜](docs/screenshot-hot.png)

![多贴合并](docs/screenshot-story.png)

![事件报告](docs/screenshot-story-report.png)

![图片识别](docs/screenshot-media.png)

</details>

---

## 启动雷达

从仓库根目录执行 `python3 server.py` 后，打开 `http://127.0.0.1:8788/#/radar`。下方演示与接口示例使用子目录入口，默认端口为 8765。

```bash
cd "吃瓜雷达"

# 写入示例监控源并启动服务
python3 app.py --port 8765 --seed
```

在浏览器打开 `http://127.0.0.1:8765/#/radar`。首次采集完成后，选择来源即可查看楼层、参与人数和事件。

```bash
# 不想自动轮询，只看网页：
python3 app.py --no-monitor

# 换端口 / 换库：
python3 app.py --port 9000 --db data/other.db

# 启用 API 访问令牌（绑定非回环地址时必须设置 --token 或 GUATAN_TOKEN）：
GUATAN_TOKEN="replace-with-strong-token" python3 app.py --host 0.0.0.0 --port 8765
```

---

## 界面

桌面端从左到右依次为监控源、楼层流和报告面板。窄屏通过「监控与存档」「楼层」「报告与事件」直接切换。左栏的本地存档也收录通过 JSONL 导入、批量抓取和停止订阅后保留的帖子。

| 区域 | 干什么 |
| --- | --- |
| **监控源** | 加帖 / 加吧 / 加盯人 / 加热榜；每个源有状态灯、新楼数、近 24 次抓取的热度条；悬停或聚焦出现「抓 / 停 / 删」 |
| **楼层流** | 全部 / 只看楼主 / 高能 / 我标的瓜点；关键词高亮；★ 标记瓜点；楼中楼及楼中楼图片内联；**图片缩略图点开看 OCR**；「识图」一键跑图片理解 |
| **锐评** | 点主楼或子评论旁的「锐评」，在试写区核对原话、前文和父楼。自动回复通过独立的贴吧 Claw 收件箱运行，详见[工具箱使用说明](../README.md#锐评-bot)。 |
| **切瓜工坊** | 四个模板 + 中立模式 + 额外要求；生成过程有日志；历史报告一点就开 |
| **瓜事件** | 自动聚类出的多贴事件，点开看 T1/T2 时间线，一键「生成合并报告」 |
| **事件流** | 新楼层、楼主更新、关键词命中、删楼、标题变动、抓取失败、识图完成 |
| **批量扒吧** | 吧名 + 页数 + 关键词 + 最少回复，自动抓详情并聚类 |

报告页是新窗口级排版：封面 + 数据 chips + Markdown 正文，右下角三个按钮：
**保存长图**（前端 canvas 导出 PNG）、**复制 Markdown**、**打印 / PDF**。

---

## 监控是怎么工作的

### 盯帖

1. **首次采集**使用正序分页获取楼层，记录已抓页数、覆盖楼层和完整性。缺少总页数、重复页、截断或请求失败时保留已有楼层并记录补抓进度。
2. **增量抓取**从最新一页往回接续。每轮最多处理 6 页，突增超过一轮的部分会记录缺口，下轮或重启后继续补齐。
3. **定时对账**在取得完整主楼快照后才更新 `full_scanned`。每 6 小时重新尝试全量扫描。确实消失的楼层标记为 `deleted` 并写入一次事件。
4. **重新添加同一来源**保留现有备注、暂停状态和已见进度。只合并明确提交的字段。关闭调度或暂停来源时，手动轮询返回 HTTP 409。
5. **删除存档**同时移除关联的帖子监控源、报告与待分发候选。共享原图、缩略图和封面在最后一个引用删除后回收。帖子尚未入库时删除返回 404，原订阅仍可取消或继续抓取。

### 盯吧 / 盯人 / 热榜

- **盯吧**每轮读取吧内帖子。启用 `auto_watch` 后，达到回复门槛且标题匹配的帖子会自动添加到监控，每轮最多 3 个。暂未达标的候选会继续复评。
- **盯人**按贴吧内部数字 ID 追踪。自动识别遵循查档流程，纯数字用户名和贴吧号要先解析。只有明确选择内部数字 ID 才支持离线回退。隐藏的动态恢复可见时会先确认历史基线。
- **热榜**把新上榜的条目写进事件流。
- **通知**按来源、IP 属地、用户、关键词或事件类型组合匹配。新动态与待发记录共同提交，分发失败可恢复。桌面通知需要页面保持打开且浏览器允许通知，页面休眠会推迟刷新。收件箱支持关键字、规则、动态类型和未读状态组合筛选。
- **邮件**记录 SMTP 接受、部分接受和失败等状态。尚未发出的任务在收发配置一致时可安全重试。服务关停时已经开始发送但最终结果未知的邮件标为 `email_unknown`，请核对收件情况。历史预览优先展示当时保存的脱敏收发信息。

### 事件类型

`new_floors` 新楼层 / `op` 楼主更新 / `keyword` 关键词命中 / `title` 改标题 / `deleted` 删楼对账 /
`import` 首次入库 / `watch` 开始监控 / `forum` 吧里新帖 / `auto_watch` 自动转盯 /
`user_post` 盯人发帖 / `user_reply` 盯人回复 / `user_ip` 盯人 IP 属地变更 / `alert` 规则提醒 /
`hot` 热榜上新 / `vision` 识图完成 / `error` 抓取失败。

关键词默认是「反转、实锤、打脸、破防、删帖、道歉、证据、截图、律师函、报警、网暴…」，
在设置页清空并保存关键词即可关闭关键词事件。配置缺省或为 `null` 时使用默认词。

---

## v2 接口层：主楼 / 楼中楼 / 搜索

| 用途 | 接口 | 关键点 |
| --- | --- | --- |
| 主楼 15/页 | `/c/f/pb/page_pc` | `r=1` 倒序可匿名翻到底；`r=2` 第 1 页带 `first_floor` |
| 主楼 30/页 | `/c/f/pb/page` | 实测 `r=1` 是**正序**，第 1 页含 1 楼，分页更省请求 |
| 楼中楼全量 | `/c/f/pb/floor` | `kz + pid + pn + rn`；返回 `subpost_list` / `subpost_num`，列表页只内嵌 4–5 条，必须单独补 |
| 吧列表 | `/c/f/frs/page` | `kw + pn + rn + sort_type` |
| 吧内搜索 | `/mo/q/search/thread` | `word + fname + pn`，20/页，匿名可用，`media` 直接带图 |
| 热榜 | `/hottopic/browse/topicList` | HTML 正则解析 |

完整性对账：`reply_num ≈ 主楼层 + 楼中楼`；主楼用 `total_page × 页大小` 交叉核对，
缺页用另一条分页接口回补，楼中楼按 `subpost_num` 对账。
匿名链路的边界：`r=2` 深分页、折叠楼、部分用户主页是服务端登录门槛，不是加密；
遇到就降级到 `pb/page` + `floor` 补齐，并在报告里标注缺口。

---

## 图片识别

楼层页只加载当前页缩略图，点开后读取单图识别详情。点击「浏览图片」可前后翻图或按序号跳转。原图依内容散列共享存储，Pillow 可生成缩略图。

识图按待处理状态分批领取，失败后普通识图等待至少一分钟再重试。强制识图可指定 `offset`。远程模型需返回结构化内容，解析失败时可回退到本机 macOS Vision。请求、解析和 OCR 来源分别记录，报告只选择具备有效内容的图片。图片内的错误提示文字也可作为原文证据。

---

## 多贴合并

```text
score = 0.30×参与者重合 + 0.25×时间邻近 + 0.20×共同词
      + 0.15×互链 + 0.10×文本相似
同吧 +0.05；同吧且共享特征词 +0.18；阈值 0.55，0.45–0.55 进「待确认」
```

- 事件模型：`stories` + `story_threads`，角色分「主贴 / 相关帖」
- 时间线以楼层为原子，跨贴排序；每贴插「开贴」节点
- UI「瓜事件」点开看 T1/T2 合并时间线；「生成合并报告」走多贴提示词
- 误合并可在 API/DB 里手动拆，后续再加 UI

---

## 按吧批量

```bash
# 抓 nba 吧前 2 页、标题含「伦纳德」、回复≥20 的帖，取前 3 个抓详情并聚类
curl -X POST http://127.0.0.1:8765/api/forum/crawl \
  -H 'Content-Type: application/json' \
  -d '{"kw":"nba","pages":2,"keyword":"伦纳德","min_replies":20,"limit":3}'
```

也可以在网页左栏点「📚 批量扒一个吧」。任务日志实时回传，抓完自动重聚类。

---

## 四种切瓜模板

| key | 名称 | 适合 | 输出 |
| --- | --- | --- | --- |
| `daily` | 吃瓜日报 | 通用 | 一句话吃瓜 + 时间轴表 + 争议焦点 + 神回复 + 阵营分布 + 证据强弱 + 锐评 |
| `structured` | 结构化吃瓜 | 想快速核对 | 【一句话总结】【时间线】【关键人物与立场】【核心争议点】【网友阵营分布】【证据强弱与待核实】【一句话锐评】 |
| `review` | 热点复盘 | 还在发酵的长线瓜 | 时间线全景 + 多维信息 + 事实核查 + 当前状态 / 待观察点 |
| `quick` | 极简速吃 | 30 秒看完 | 五条：概括 / 简版时间线 / 谁对谁 / 站队 / 反转 |

两种引擎：

- **本地规则**（默认，零配置）：按楼层长度、情绪词、点赞、楼中楼数打分，抽时间轴代表楼层、
  统计阵营词频、把「听说 / 据说 / 可能」标成待核实。它只做**结构归纳**，报告开头会写明。
- **大模型**：同一批材料 + 模板 + 硬性规则（必须有出处、单方说法要标注、不造谣、不人身攻击），
  输出更像人写的日报。模型挂了会自动退回本地报告，并在文末注明原因。

两种模式都支持「中立模式」：只陈述事实和各方说法，不下谁对谁错的判决。

---

## 接多模态 / 大模型（可选）

三种接法，任选其一：

### 1. 网页设置（推荐）

进入「设置 → AI 切瓜」，选择预设、填入相应参数并保存。更改 `base_url` 时，若未同时提供新密钥，服务会清除旧密钥。测试按钮会显示保存后生效的目标和配置来源。关闭文本模型后，即使配置了环境变量，也使用本地报告模板。

### 2. 环境变量

| 变量 | 作用 |
| --- | --- |
| `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `MOONSHOT_API_KEY` / `DASHSCOPE_API_KEY` / `ZHIPUAI_API_KEY` / `ANTHROPIC_API_KEY` | 任一存在就会被自动识别 |
| `OPENAI_BASE_URL` | 覆盖 OpenAI 兼容端点 |
| `GUA_MODEL` | 覆盖模型名 |

### 3. 本机 CLI

本机已有的显式可信命令可继续使用。通过网页新启用、重新启用或修改文本和识图 CLI，需要服务端显式授权。
如需在本机通过设置页启用或修改 CLI 命令（仅白名单：`claude` / `codex` / `gemini` / `ollama`），启动服务时设置：

```bash
GUATAN_ALLOW_CLI_CONFIG=1 python3 app.py --port 8765
```

> 没配任何模型时，报告页会明确写「本地规则切瓜（未调用大模型）」，不会假装是 AI 写的。

### 识图配置（与文本模型分开）

设置页「多模态识图」单独一组配置，存在 `vision` key：

| 类型 | 说明 |
| --- | --- |
| `openai` | 任意 OpenAI 兼容 `/chat/completions`，图片走 `image_url` base64 |
| `anthropic` | `/v1/messages`，图片走 base64 image block |
| `cli` | 本机命令（默认 `claude -p`），把图片绝对路径交给它用 Read 读，再解析 JSON |

本机 OCR 需要 macOS Vision 和 Swift 编译器。首次运行会在数据库所在目录的 `bin/` 下编译辅助程序。模型失败后，若本机识别成功，结果会保留模型错误和实际 OCR 来源。两种方式都失败时，该图片进入等待重试状态。

---

## 封面生图（可选）

`provider=local` 或 `offline` 时，正文和封面全程在本地生成。使用模型时可传 `remote_cover=false` 单独关闭远程封面。中立本地报告使用原文摘录，模型专用的额外要求会标记其适用条件。

在「设置 → 识图与封面」填写支持 `/images/generations` 的服务地址、模型、图片尺寸与密钥，并勾选启用。选择远程封面时，生成请求会携带标题与统计。接口失败时使用本地 SVG 封面。

---

## 目录

```
吃瓜雷达/
├── app.py                 # HTTP 服务 + JSON API + 任务队列 + 安全边界
├── gossip/
│   ├── tieba.py           # page_pc / pb/page / floor / frs / search / userpost / hottopic 客户端
│   ├── monitor.py         # 调度、增量、盯人、直播加速、退避、事件
│   ├── notifier.py        # 提醒规则匹配、冷却去重、站内收件箱与 SMTP 邮件分发
│   ├── db.py              # SQLite：源 / 楼层 / 媒体 / 事件 / 报告 / 快照 / 规则 / 提醒 / 配置
│   ├── media.py           # 图片下载、SHA-1 去重、缩略图
│   ├── vision.py          # 多模态识图 + macOS Vision OCR 兜底
│   ├── linker.py          # 多贴事件聚类与跨贴时间线
│   ├── prompts.py         # 四套模板 + 材料裁剪与拼装
│   ├── llm.py             # OpenAI 兼容 / Anthropic / CLI 适配
│   ├── summarize.py       # 打分、时间线、阵营、证据 + 本地报告
│   ├── render.py          # Markdown → HTML、封面 SVG、报告页（含存长图与 CSP nonce）
│   ├── image.py           # 生图 API
│   └── util.py            # 时间、文本、安全 URL/CLI 校验、Cookie 规范化与脱敏
├── tools/
│   └── vision_ocr.swift   # macOS Vision 本地 OCR 辅助工具
├── deploy/                # systemd（非 root 沙箱 + guatan.env）+ 一键部署脚本
├── tests/                 # 单元测试、提醒引擎与 API 安全回归测试
├── SECURITY_AUDIT.md      # 安全审计与加固说明
└── data/                  # guatan.db / 日志 / 封面 / 媒体 / imports（自动生成）
```

> 前端静态资源已统一整合到仓库根目录的 `../web/`（含 `index.html`、`style.css` 与原生 ES 模块 `js/`），`app.py` 会自动优先加载该目录。

---

## API 速查

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查（即使启用 `GUATAN_TOKEN` 也免鉴权） |
| POST | `/api/auth/session`、`/api/auth/logout` | 使用令牌换取/清除同源 `HttpOnly; SameSite=Strict` 只读会话 Cookie（供浏览器加载受保护图片/报告/下载） |
| GET | `/api/state` | 源、帖、事件与统计。轮询可用 `compact=1`，继续传入上次的 `snapshot` 作为 `if_snapshot` 可跳过重复明细。 |
| POST | `/api/sources` | `{kind: thread/forum/hot/user, key, interval, keyword?, auto_watch?, id_type?}` |
| POST | `/api/sources/<id>/poll` `/toggle` | 立即抓 / 暂停启用 |
| DELETE | `/api/sources/<id>` | 移除监控（楼层保留） |
| GET | `/api/threads/<tid>?mode=all/op/hot/starred&q=&limit=&offset=` | 楼层流 |
| DELETE | `/api/threads/<tid>` | 删除帖子及其楼层/报告/媒体 |
| POST | `/api/floors/<tid>/<floor>/star` | 标瓜点 |
| POST | `/api/summarize` | 提交 `tid`、`mode`、`provider`、`neutral` 和 `remote_cover`，返回 `job_id`。 |
| GET | `/api/jobs/<id>` | 任务进度与结果 |
| GET | `/api/reports/<id>/html`、`/api/reports/<id>/md` | 报告页 / Markdown（`?download=1` 触发附件下载） |
| GET | `/api/threads/<tid>/media` | 支持 `limit`、`offset` 分页或按 `id` 定位图片。楼层接口可加 `with_media=1` 获取当前页缩略图。 |
| POST | `/api/threads/<tid>/vision` | `{limit, force, offset}` 下载并识图，返回 `job_id` |
| GET/POST | `/api/stories`、`/api/stories/build` | 省略 `tids` 代表全库聚类，空数组为空操作，非法项返回 400。 |
| GET | `/api/stories/<id>` | 事件详情 + 多贴时间线 |
| POST | `/api/stories/<id>/summarize` | 多贴合并报告 |
| POST | `/api/forum/crawl` | 按吧批量抓取并聚类 |
| GET/POST | `/api/rules`、`/api/rules/<id>` | 规则与 `auto_add_source` 联动来源在同一事务提交。创建请求重试时复用原 `request_id`。 |
| POST/DELETE | `/api/rules/<id>/toggle`、`/api/rules/<id>` | 启停 / 删除监控规则 |
| GET | `/api/alerts/summary`、`/api/alerts` | 摘要支持 `after_id`。收件箱支持 `limit`、`offset`、`unread`、`rule_id`、`kind` 和 `q`，返回 `inbox_revision`。同一筛选条件的轮询可使用 `compact=1` 和 `if_snapshot`。 |
| POST/DELETE | `/api/alerts/<id>/read`、`/api/alerts/read-all`、`/api/alerts/clear`、`/api/alerts/test`、`/api/alerts/<id>` | 标已读 / 全部已读 / 清空 / 模拟测试提醒 / 删除单条 |
| POST | `/api/notify/test-email` | 停用时只预览。发送时传入与已保存配置匹配的收件人数组 `confirmed_to`。 |
| GET/POST | `/api/config` | 仅读取脱敏配置，按字段原子更新。保存、模型测试和邮件测试可携带读取到的 `revision`，过期返回 409。 |
| POST | `/api/import` | 导入内联 `jsonl` 或 `data/imports/` 下的文件。按帖子、楼层与楼中楼 ID 跳过冲突。返回新增、跳过、失败数量和最多 50 条错误行号及原因。 |

> 所有 `POST` 请求需携带 `Content-Type: application/json`；服务端启用了 `Host` / `Origin` / `Sec-Fetch-Site` 防护。启用 `GUATAN_TOKEN` 时，`/api/*`（除 `/api/health` 与 `/api/auth/logout`）、`/covers/*` 与 `/media/*` 均受鉴权保护。

---

## 测试

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```

覆盖：签名算法、tid 解析、楼层增删改、楼中楼挂载、筛选、统计、四种报告的必备章节、
Markdown 渲染（含表格 / XSS 转义）、报告页 CSP、多贴聚类与跨贴时间线、多贴报告、
OCR JSON 解析、监控源 CRUD、任务与报告接口、媒体接口、安全回归与并发测试。

---

## 部署到 VPS

### 安装与回退

目标机使用 Linux 和 Python 3.9+。在项目的 `吃瓜雷达` 子目录中执行部署命令。正式程序与安装脚本由部署账号持有，默认服务账号为 `guatan`，仅对数据目录有写入权限。

```bash
bash deploy/deploy.sh <server-ip> root ~/.ssh/id_ed25519 22
ssh -L 8788:127.0.0.1:8788 root@<server-ip>
```

默认监听目标机 `127.0.0.1:8788`。可在 `/opt/guatan/data/guatan.env` 配置 `GUATAN_ALLOWED_HOSTS` 和 `GUATAN_TOKEN`。部署先对独立版本和数据库副本做检查，再切换 `current`，验证进程身份、实际监听端口及健康响应。部署中断后可重试，安装器优先处理 `releases/.pending.json` 的恢复记录。

老版本只有纯 PID 且进程仍在运行时，先人工核对并停服。非 systemd 的已登记进程由 pidfd 核实和终止。若首次启动迁移或后续写入已经改变数据库，恢复流程会停下并保留现库与 `.previous.db`，需核实业务写入后再决定恢复方式。

**国外服务器能不能用？** 能。实测从海外节点访问：
`/c/s/pc/sync` 返回 200、`page_pc` 返回 15 楼；只有 HTML 页面会 403。本项目只走 JSON 接口，
所以海外 VPS 不影响采集，只是 HTML 兜底不可用。

---

## 参考站点怎么用

- `eztb.org`：目录式「吧 / 帖 / 用户」结构，参考信息架构与搜索入口
- `tieba.live`：实时帖子流，参考「事件流 / 热帖」的呈现方式
- `tieba.in`：索引与标签，参考筛选维度

这三个站点只做**产品形态参考**，不作为数据源（接口随时会变，且拿不到楼中楼/图片原图）。
本项目的所有数据都来自贴吧自己的 JSON 接口。

---

## 注意

- 只读取公开页面数据；默认 2 分钟一轮，别把间隔调到 30 秒以下去压贴吧。
- 匿名链路覆盖：主楼（`page_pc` / `pb/page`）、楼中楼（`floor`）、吧列表、吧内搜索、图片。
  `r=2` 深分页、折叠楼、部分用户主页是**服务端登录门槛**，不是加密；遇到就用另一条分页接口 + 楼中楼接口补齐，
  极端帖子（几千楼、大量折叠）才需要 BDUSS。
- 报告是**文本结构归纳**，不是事实认定；贴吧会吞楼，缺失楼层可能永远补不回来。
- 别拿它做开盒、网暴、挂人。模板里的硬性规则已经禁止人身攻击和道德定性，你自己也别加。
- 抓不全 / 403 百度安全验证：设置里填 `BDUSS`（只存在本地），或换网络。

---

## 常见问题

**Q：没有 API Key 能用吗？**
能。默认本地规则引擎，四种模板都能出；只是文风没有大模型自然。

**Q：第一次为什么慢？**
首次采集需要正序翻页，耗时取决于页数、请求间隔和楼中楼数量。后续按增量检查，遇到突增会分批补抓，定期重新对账。

**Q：为什么楼层号不连续？**
贴吧服务端本来就不返回被删 / 审核中 / 折叠的楼层，正序接口同样跳过。

**Q：能监控多个帖吗？**
可以，加多少个源都行，线程池 4 并发，各自按自己的间隔跑。

**Q：报告能直接发贴吗？**
报告页可用「保存长图」导出 PNG，或用「复制 Markdown」粘贴到支持 Markdown 的编辑器。抽奖公示可在工具箱的「福利抽奖」频道查看。
