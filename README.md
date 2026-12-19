# 贴吧工具箱 · 查档 / 工坊 / 福利抽奖 / 瓜田雷达 / 提醒监控 / 锐评 Bot

一个本地 Web 服务集成查档、生成工坊、抽奖、雷达、提醒和锐评 Bot。主服务使用 Python 3.9+ 标准库，前端使用原生 ES 模块。安装 Pillow 可生成图片缩略图。macOS 本机 OCR 需要 Vision 和 Swift 编译器。

---

## 快速启动

在包含 `server.py` 的目录中执行启动命令。运行包可以先解压到独立目录，再从该目录启动。

```bash
# 启动一体化 Web 工作台（默认监听 127.0.0.1:8788）
python3 server.py
```

浏览器打开 `http://127.0.0.1:8788`。只查看存档时可以用 `python3 server.py --no-monitor`。网页支持键盘 `/` 聚焦输入框、左右键切换标签、`Esc` 关闭弹窗。手机端从底部导航切换频道。

| 频道 | 常用操作 |
| --- | --- |
| 查档首页 `#/` | 按用户名、内部数字 ID、贴吧号或网易云 ID 查询。支持贴吧主页链接与分享口令。资料页可查看昵称历史、主题、回复和关注的吧，或直接转到监控规则。 |
| 生成工坊 `#/workshop` | 本地生成 1500 × 1272 旧版名片、最多 16 人的 ID 拼图和空白代码。头像替换与 PNG 导出在浏览器完成。 |
| 福利抽奖 `#/lottery` | 按帖子、活动或奖品搜索存档，发起单次或分轮活动，复制开奖文案、导出 CSV、凭码核验或用快照重放。 |
| 瓜田雷达 `#/radar` | 支持盯帖、盯吧、盯人和热榜。订阅列表和本地存档可以分别筛选。导入的帖子也可查看、标星、识图和出报告。 |
| 监控提醒 `#/alerts` | 按关键字、规则、事件类型、已读状态筛选收件箱。支持浏览器桌面通知和 SMTP 邮件，规则可联动建源。 |
| 锐评 Bot `#/bot` | 试写短评，管理回复给 Bot 的消息。可以只生成草稿，也能自动回复新来评。 |

## 锐评 Bot

打开 `http://127.0.0.1:8788/#/bot` 就能试写。点「换个例子」、粘贴原话或直接粘贴/上传帖子截图，勾选「三条全出」可一次生成「会接梗捧场」「松弛看乐子」「体面点破」三种高情商路数供挑选（日常分享顺势捧场接梗不扫兴，遇真双标杠精再体面点破）。例如对方说「急了？」，体面点破会回「我的情绪你答得挺快，原题怎么空着？」

1. **选择上下文与识图。** 从瓜田雷达点一条主楼或楼中楼旁的「锐评」，会自动带入主楼正文、父楼、邻近楼层与已识别的图片线索。接入官方 DeepSeek API 时，文本模型选 `deepseek`（`deepseek-chat`），识图选 `deepseek`（`deepseek-flash`）；接入火山方舟时，文本与识图均可选 `volcengine` 预设（`deepseek-v4-1-flash-261214`），记忆嵌入选 `volcengine`（`doubao-embedding-vision-251215`）。
2. **选择回复引擎与人设。** 本地句库能离线匹配常见话术并一次出三条路数。对话较复杂时切换「文本模型」，可在设置里补充个人关注点与口癖偏好。模型会结合主楼、前文、图片线索与持久记忆生成短评，自动发送前还会再调用一次模型复核。
3. **接收来评与自主刷吧。** 默认全部暂停。账号来源支持两种模式：一是复用「系统设置 → 贴吧账号与令牌」已保存的 **BDUSS / Cookie** 并**严格限定在单一贴吧**（如「憨批」）内收回复、逛帖与回帖（服务端硬校验贴吧归属，遇验证码立即停止）；二是填入贴吧 Claw 签发的 `TB_TOKEN`（或设置环境变量）。若暂未配置账号，也可将刷吧来源设为「仅本地雷达帖」，定时逛已归档的雷达帖子并生成草稿供复制（普通雷达帖硬性禁止公开发送）。
4. **混合持久记忆与安全护栏。** Bot 按账号在本地 SQLite 持久记录**帖子记忆**（含反转覆盖）、**吧友画像**、**吧内热梗**与**近期发言**，默认内置 **SQLite FTS5** 中文跨帖检索；在「系统设置 → AI 切瓜」开启记忆嵌入（如火山方舟 `doubao-embedding-vision-251215` 或本机 `fastembed`）后自动升级为 **FTS5 + 语义向量 RRF 混合检索**（支持可选 Rerank）。页面底部「Bot 持久记忆」支持随时查看、逐条删除、清空及一键导出 Markdown。

回复以 80 字为上限，脏话与常见变体、重复原文、链接等会被拦截。涉及求助、哀伤或缺少适合反驳的内容时会自动跳过。自动模式遇到同帖 3 分钟内已尝试回复、24 小时内相同文案或收件超过 1 小时，改为手动确认。账号限频按每次至少间隔 10 秒、滚动每小时 30 条、每天 200 条计算，收到 429 后等待服务指定的时间。发布中断且回执不确定的记录标为「结果未知」，请在原帖核对。

官方资料见 [贴吧 Claw 使用说明](https://tieba.baidu.com/skill.md) 和 [接口参考](https://tieba.baidu.com/skill/api-reference.md)。

## 抽奖和复核

- Web 留空活动 ID 会创建独立活动。续抽从活动卡进入，页面恢复页段、楼层、关键词、长度、候补、黑名单、权重和名额。总名额填 `0` 表示不限。CLI 沿用按帖子 ID 续抽的约定，可用 `--campaign-dir` 指向具体场次。
- Web 自动全量最多采集 200 页。超过上限时需明确选择前 N 页或指定页段。API 的 `pages` 传数字 `3` 表示前 3 页，传字符串 `"3"` 表示只取第 3 页，`"2,4-6"` 表示多个页段。采集缺页、异常空页或来源不一致时暂停开奖。
- 直接调用 `POST /api/lottery/run` 请为每次操作提供独立的 `request_id`，同一请求重试时复用它。CLI 分轮可用 `--request-id`。已有请求可取回原回执。若有未提交的轮次，使用原请求恢复后再发起下一轮。旧 API 省略 `campaign_id` 仍按同帖续抽，显式传空值表示新建。
- 单次和分轮都在结果目录内保存原始回复、`proof.json`、名单和公示页。复核按显式输入、凭证同目录快照、历史路径的顺序寻找材料。历史快照缺少原帖或分页证据时会显示核验边界。缺少稳定用户标识时，跨轮去重受已有资料限制。
- Web 快照上限为 16 MiB 和 20 万行，粘贴核验时完整 JSON 请求也受 16 MiB 限制。新分轮状态上限为 16 MiB，旧状态可兼容读取至 32 MiB。CLI 可通过 `--max-input-mib` 和 `--max-input-lines` 调整历史快照的读取上限。

```bash
# 在同一帖子上进行分轮抽奖。下一轮改用新的请求标识
python3 lottery.py round --tid 11256017820 --prize "瑞幸" --total 150 --per-round 20 --backup 5 --exclude-op --request-id gift-round-01
python3 lottery.py round --tid 11256017820 --status

# 单次开奖。复核时将路径替换为命令输出的目录
python3 lottery.py collect --tid 11256017820 --out data/replies.jsonl
python3 lottery.py stats --input data/replies.jsonl --exclude-op
python3 lottery.py draw --input data/replies.jsonl --prize "奖品=10" --backup 2 --exclude-op
python3 lottery.py verify --proof results/场次目录/proof.json
```

## 设置与数据

- 设置按变更字段提交。按 `Ctrl+S` 或 `⌘S` 保存。另一个窗口先保存时，旧窗口会保留草稿并提示重新核对。测试模型前会显示当前生效的服务目标和来源。SMTP 关闭时只预览，启用后发送测试邮件需要确认收件人。
- 选择本地报告时正文和封面都在本地生成。模型模式也可以按次关闭远程封面。中立模式支持本地摘录，自由文本要求交给模型处理。识图单独配置，默认启用或修改本机 CLI 需要 `GUATAN_ALLOW_CLI_CONFIG=1`。
- 开发目录默认数据库为 `吃瓜雷达/data/guatan.db`，抽奖结果在根目录 `results/`。扁平部署默认使用 `data/guatan.db` 与 `data/results/`。可用 `--db` 和 `--results-dir` 指定路径。
- 浏览器桌面通知需要开启通知权限，并保持至少一个工具箱页面打开。浏览器暂停后台计时器时，会在页面恢复后补查新增未读。邮件的「部分接受」表示 SMTP 仅接受了部分收件人，「结果未知」表示发送已开始但缺少确定回执。

## 开发目录结构

```text
tieba/
├── server.py               # 统一 Web 启动入口（自动识别开发仓库与扁平部署目录）
├── lottery.py              # 贴吧抽奖 CLI + SplitMix64/Fisher-Yates v1/v2 公证引擎
├── tieba_parse.py          # 贴吧 page_pc 签名接口与离线 HTML/文本/CSV 解析
├── report.py               # 单文件抽奖公示 HTML 渲染（支持 CSP nonce 与离线双击）
├── toolbox/                # 统一后端模块（零第三方依赖）
│   ├── __init__.py         # 统一异常类型与路径沙箱 confined helper
│   ├── profile.py          # 贴吧/网易云查档、发帖/关注吧、本地历史快照、SSRF 安全头像代理
│   ├── workshop.py         # 空白代码生成、岁时倒数与每日星语、ID 拼图批量拉取
│   └── lottery_service.py  # Web 抽奖与 TL-XXXX-YYYY 核验服务（严格限制在 results_dir）
├── web/                    # 一体化前端（零构建、原生 ES 模块、严格 CSP）
│   ├── index.html
│   ├── style.css
│   ├── lookup.webp         # 首页插图
│   └── js/                 # core / main / home / profile / workshop / lottery / radar / alerts / settings / bot
├── 吃瓜雷达/
│   ├── app.py              # 统一 HTTP 服务核心（含 Host/Origin/CSRF/Token+会话Cookie/CSP/SSRF 防护）
│   ├── gossip/             # 雷达、提醒与锐评 Bot（claw 接口、replybot 收件和投递、repartee 生成和校验）
│   ├── deploy/             # 一键部署脚本与 systemd 沙箱配置（打包完整统一工具箱）
│   └── tests/              # 瓜田雷达与提醒引擎单元测试及安全回归测试
├── docs/tieba-api.md       # 贴吧接口签名与参数逆向笔记
└── tests/                  # 抽奖引擎、提醒 API 与统一工具箱完整测试套件
```

---

## 服务器部署与安全

- 服务默认仅监听本机回环 `127.0.0.1:8788`；监听非回环地址时必须通过 `--token` 或环境变量 `GUATAN_TOKEN` 启用鉴权（保护 `/api/*`、`/covers/*` 与 `/media/*`，仅豁免 `/api/health` 与 `/api/auth/logout`）。写接口强制要求 `Authorization: Bearer` 或 `X-Guatan-Token` 请求头；浏览器前端在填入令牌后通过 `POST /api/auth/session` 换取同源 `HttpOnly; SameSite=Strict` 只读会话 Cookie，使头像、媒体、报告预览与导出下载在鉴权模式下正常可用。

### Linux 安装与升级

从源码运行下面的命令时，脚本位于 `吃瓜雷达/deploy/`。扁平运行包内直接使用 `deploy/`。运行包只包含服务所需文件和本说明，开发测试在源码目录执行。

```bash
# 从开发目录制作只含运行文件的归档
mkdir -p outputs
bash 吃瓜雷达/deploy/install.sh --pack > outputs/guatan.tar.gz

# 使用部署账号上传并激活
bash 吃瓜雷达/deploy/deploy.sh <server-ip> root ~/.ssh/id_ed25519 22
```

默认根目录为 `/opt/guatan`。上传脚本可通过 `APP_DIR`、`APP_PORT`、`SERVICE_USER`、`SERVICE_GROUP` 自定义目标，直接执行安装脚本时使用 `PORT` 指定服务端口。安装器由 root 执行，程序归部署账号，服务使用独立非 root 账号。配置可写入 `data/guatan.env`。每次升级先在 `releases/` 中校验新版本，用数据库副本试迁移，再切换 `current` 并检查进程与健康接口。

旧平铺安装继续使用原 `data/`。使用非 systemd 的历史裸 PID 记录时，需要先核实并停止旧进程，再用原解释器和端口启动安装。后续自动停服依赖 Linux 和 Python 的 pidfd 支持。中断后重试会优先读取 `releases/.pending.json`。若启动后数据库已变化，恢复流程会保留现库和候选目录中的 `.previous.db` 并暂停，需停写核对后再恢复。

---

## 运行测试

```bash
# 抽奖 + 统一工具箱测试
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v

# 瓜田雷达测试
(cd 吃瓜雷达 && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v)
```
