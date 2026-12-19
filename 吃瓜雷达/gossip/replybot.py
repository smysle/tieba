"""锐评 Bot。收件箱落库后才生成，写请求只能从已认领的来评发出。"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Optional

from . import claw, llm, repartee, tieba, util


class Conflict(ValueError):
    """窗口版本或后台处理状态有变化。"""


class Throttled(Conflict):
    """尚未到达允许下一次发送的时间。"""


def _account(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def _public_item(row: dict) -> dict:
    result = {k: str(v) if k in ("tid", "parent_id", "post_id", "receipt") else v
              for k, v in row.items() if k not in ("account", "auto_epoch")}
    result["automatic"] = bool(row["auto_epoch"])
    return result


def _next_send(conn, account: str, now: float) -> float:
    # 按滚动窗口保守计入所有已发起的请求，含失败和回执不明的请求。
    rows = conn.execute(
        "SELECT started FROM bot_attempts WHERE account=? AND started>? ORDER BY started DESC LIMIT 200",
        (account, now - 86400),
    ).fetchall()
    return max((rows[count - 1][0] + span for count, span in ((1, 10), (30, 3600), (200, 86400))
                if len(rows) >= count), default=0)


class ReplyBot:
    def __init__(self, app, client_factory=claw.ClawClient):
        self.app = app
        self.db = app.db
        self.client_factory = client_factory
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._syncing = threading.Lock()
        self._publishing = threading.Lock()
        self._thread = None
        self._log = app.log.getChild("bot")
        with self.db.atomic() as conn:
            conn.execute("UPDATE bot_inbox SET status='unknown',revision=revision+1,"
                         " note='发送时服务中断，请到原帖核对' WHERE status='sending'")
            conn.execute("UPDATE bot_inbox SET status='pending',auto_epoch=0,revision=revision+1,"
                         " note='生成时服务中断，可重新生成' WHERE status='writing'")

    def _settings(self) -> dict:
        saved = self.db.get_config("replybot", {}) or {}
        token = saved.get("token") or os.environ.get("TB_TOKEN", "").strip()
        account = _account(token)
        bound = account == saved.get("bound", "")
        return {
            "revision": saved.get("revision", 0),
            "mode": saved.get("mode", "off") if bound and token else "off",
            "tone": saved.get("tone", "sharp"), "engine": saved.get("engine", "local"),
            "token": token, "account": account, "bound": bound,
            "token_source": "页面" if saved.get("token") else ("环境变量" if token else ""),
        }

    def _model(self) -> dict:
        cfg = llm.resolve(self.db)
        if cfg["type"] == "none" or (cfg["type"] == "cli"
                                    and not self.app.cli_available_cached(cfg.get("command"))):
            raise ValueError("请先在系统设置里启用并配置文本模型，或选用本地句库")
        return cfg

    def _text(self, context: dict, cfg: dict, *, auto: bool = False) -> str:
        model = self._model() if cfg["engine"] == "model" else None
        if model:
            # 只将对话字段交给模型，永远不传业务记录中的标识与连接配置。
            context = {key: context[key] for key in ("content", "quote", "title", "parent", "history")
                       if key in context}
            token = cfg["token"]
            if token and token in util.json_dumps(context):
                raise repartee.DraftError("对话包含 Bot 令牌，已拦截")
        reply = repartee.write(context, cfg["tone"], model, auto=auto)
        if reply and cfg["token"] and cfg["token"] in reply:
            raise repartee.DraftError("回复含有 Bot 令牌，已拦截")
        return reply

    def settings(self) -> dict:
        cfg = self._settings()
        try:
            model = self._model()
            label = model.get("model") or model["type"]
        except ValueError:
            label = ""
        return {
            "mode": cfg["mode"], "engine": cfg["engine"], "tone": cfg["tone"],
            "revision": cfg["revision"], "token_source": cfg["token_source"],
            "model": label, "monitor": bool(self.app.enable_monitor),
        }

    def configure(self, body: dict) -> dict:
        mode, engine, tone = body.get("mode"), body.get("engine"), body.get("tone")
        if mode not in ("off", "draft", "auto") or engine not in ("local", "model"):
            raise ValueError("请选择有效的运行模式和回复引擎")
        if not isinstance(tone, str) or tone not in repartee.TONES:
            raise ValueError("请选择已有的语气")
        incoming = body.get("token", "")
        if not isinstance(incoming, str) or type(body.get("clear_token", False)) is not bool:
            raise ValueError("令牌设置无效")
        with self.db.atomic() as conn:
            cfg = self._settings()
            if type(body.get("revision")) is not int or body["revision"] != cfg["revision"]:
                raise Conflict("Bot 设置已变动，请重新加载后核对")
            token = cfg["token"] if cfg["token_source"] == "页面" else ""
            if body.get("clear_token"):
                token = ""
            elif incoming.strip():
                token = incoming.strip()
            effective = token or os.environ.get("TB_TOKEN", "").strip()
            if effective:
                claw.ClawClient(effective)
            account = _account(effective)
            if mode != "off" and not account:
                raise ValueError("请先填写贴吧 Bot 令牌或设置 TB_TOKEN")
            if mode == "auto":
                if not self.app.enable_monitor:
                    raise ValueError("自动发送需要开启后台监控，请去掉 --no-monitor 后启动")
                if body.get("confirm_auto") is not True:
                    raise ValueError("开启自动回复前请确认发送范围")
            if mode != "off" and engine == "model":
                self._model()
            changed_account = account != cfg["account"] or not cfg["bound"]
            revision = cfg["revision"] + 1
            self.db.set_config("replybot", {"token": token, "mode": mode, "tone": tone,
                                            "engine": engine, "revision": revision, "bound": account})
            # 此前的待审稿不因模式变更成为待发消息。
            conn.execute("UPDATE bot_inbox SET auto_epoch=0,revision=revision+1"
                         " WHERE account=? AND auto_epoch>0 AND status IN ('pending','ready','writing')",
                         (cfg["account"],))
            conn.execute("UPDATE bot_inbox SET status='pending',note='配置已变更，可重新生成',"
                         " revision=revision+1 WHERE account=? AND status='writing'", (cfg["account"],))
            if changed_account or mode != cfg["mode"]:
                conn.execute("UPDATE bot_sync SET baseline=0,last_poll=0,latest_post=0 WHERE account=?",
                             (account,))
        self._wake.set()
        return self.settings()

    def view(self, before: int = 0) -> dict:
        with self.db._lock:
            cfg = self._settings()
            account = cfg["account"]
            sync = self.db._one("SELECT * FROM bot_sync WHERE account=?", (account,)) or {}
            rows = self.db._all(
                "SELECT * FROM bot_inbox WHERE account=? AND id<? ORDER BY id DESC LIMIT 31",
                (account, before or util.SQLITE_INT_MAX),
            )
            next_send = _next_send(self.db.conn, account, time.time())
            settings = self.settings()
        return {"settings": settings, "items": [_public_item(row) for row in rows[:30]],
                "more": len(rows) > 30, "baseline": bool(sync.get("baseline")),
                "last_poll": sync.get("last_poll", 0), "message": sync.get("message", ""),
                "next_send": max(next_send, sync.get("retry_at", 0)),
                "retry_at": sync.get("retry_at", 0), "syncing": self._syncing.locked()}

    def preview(self, body: dict) -> dict:
        tone = body.get("tone", "sharp")
        engine = body.get("engine", "local")
        if not isinstance(tone, str) or engine not in ("local", "model"):
            raise ValueError("请选择有效的语气和回复引擎")
        if "tid" in body:
            context = self.context(body)
        else:
            context = {}
            for key in ("content", "quote", "parent", "title"):
                value = body.get(key, "")
                if not isinstance(value, str) or len(value) > 1000:
                    raise ValueError("每段输入最多 1000 字")
                context[key] = value.strip()
        if not context["content"]:
            raise ValueError("请填写要回应的原话")
        reply = self._text(context, dict(self._settings(), tone=tone, engine=engine))
        return {"reply": reply, "context": context}

    def context(self, body: dict) -> dict:
        tid = claw.identifier(body.get("tid"))
        floor = claw.identifier(body.get("floor"))
        sub_id = body.get("sub_id")
        if not tid or not floor or type(sub_id) is bool or (
                str(sub_id) != "0" and not claw.identifier(sub_id)):
            raise ValueError("请明确指定帖子、楼层和楼中楼编号")
        return self.db.reply_context(tid, floor, int(sub_id))

    def _same_config(self, cfg: dict) -> bool:
        latest = self._settings()
        return (not self._stop.is_set() and latest["revision"] == cfg["revision"]
                and latest["account"] == cfg["account"])

    def _remember(self, cfg: dict, message: str = "", *, retry: int = 0) -> None:
        now = time.time()
        self.db._exec(
            "INSERT INTO bot_sync(account,last_poll,retry_at,message) VALUES(?,?,?,?)"
            " ON CONFLICT(account) DO UPDATE SET last_poll=excluded.last_poll,"
            " retry_at=max(bot_sync.retry_at,excluded.retry_at),message=excluded.message",
            (cfg["account"], now, now + retry if retry else 0, message),
        )

    def _store(self, cfg: dict, items: list, *, allow_auto: bool) -> None:
        with self.db.atomic() as conn:
            if not self._same_config(cfg):
                raise Conflict("Bot 已暂停或设置已更新")
            for item, unread, recent in reversed(items):
                if unread and item["content"]:
                    conn.execute(
                        "INSERT OR IGNORE INTO bot_inbox"
                        " (account,tid,post_id,parent_id,title,author,content,quote,received,status,auto_epoch)"
                        " SELECT ?,?,?,?,?,?,?,?,?,'pending',? WHERE NOT EXISTS"
                        " (SELECT 1 FROM bot_inbox WHERE account=? AND receipt>0 AND receipt=?)",
                        (cfg["account"], item["tid"], item["post_id"], item["parent_id"], item["title"],
                         item["author"], item["content"], item["quote"], time.time(),
                         cfg["revision"] if allow_auto and recent else 0, cfg["account"], item["post_id"]),
                    )
                # 同编号的来评被编辑或父楼改变后，旧草稿不能自动发布。
                conn.execute(
                    "UPDATE bot_inbox SET status='blocked',revision=revision+1,auto_epoch=0,draft='',"
                    " note='原文或父楼已变化，请前往原帖核对' WHERE account=? AND tid=? AND post_id=?"
                    " AND (content<>? OR quote<>? OR parent_id<>?)"
                    " AND status IN ('pending','writing','ready','skipped','failed')",
                    (cfg["account"], item["tid"], item["post_id"], item["content"], item["quote"], item["parent_id"]),
                )

    def sync(self) -> None:
        if not self._syncing.acquire(blocking=False):
            raise Conflict("正在同步回复，请稍后刷新")
        try:
            cfg = self._settings()
            if cfg["mode"] == "off":
                raise Conflict("请先选择草稿或自动模式并保存")
            state = self.db._one("SELECT * FROM bot_sync WHERE account=?", (cfg["account"],)) or {}
            if state.get("retry_at", 0) > time.time():
                raise Throttled("贴吧限频中，请等待下次同步")
            client = self.client_factory(cfg["token"])
            try:
                self._collect(cfg, client, state)
            except claw.ClawError as exc:
                self._remember(cfg, str(exc), retry=exc.retry_after)
                raise
        finally:
            self._syncing.release()

    def _collect(self, cfg: dict, client, state: dict) -> None:
        # 从新到旧拉取，倒序落库，使多页的最新一条仍在收件箱最前面。
        allow_auto = self.app.enable_monitor and cfg["mode"] == "auto" and bool(state.get("baseline"))
        newest = state.get("latest_post", 0)
        seen = set()
        invalid = 0
        items = []
        reached = False
        try:
            for page in range(1, 51):
                if not self._same_config(cfg):
                    raise Conflict("Bot 已暂停或设置已更新")
                data = client.inbox(page)
                rows = data["reply_list"]
                signature = []
                any_unread = False
                for position, row in enumerate(rows):
                    if not isinstance(row, dict):
                        invalid += 1
                        continue
                    try:
                        item = claw.incoming(row, include_read=True)
                    except claw.ClawError:
                        invalid += 1
                        continue
                    pid = item["post_id"] if item else claw.identifier(row.get("post_id"))
                    if page == 1 and position == 0 and pid:
                        newest = pid
                    if pid and pid == state.get("latest_post"):
                        reached = True
                    if item:
                        unread = str(row.get("unread")) == "1"
                        any_unread |= unread
                        signature.append((item["tid"], pid))
                        items.append((item, unread, not reached))
                if not rows or reached or str(data.get("has_more")).lower() in ("false", "0"):
                    break
                if not any_unread and "has_more" not in data:
                    break
                if tuple(signature) in seen:
                    raise claw.ClawError("收件箱重复返回同一页，已暂停翻页")
                seen.add(tuple(signature))
            else:
                raise claw.ClawError("未读消息超过单次同步范围，已保留收到的消息")
        except claw.ClawError:
            # 后续页失败时保留已收到的消息为手动草稿，不前移同步位置。
            self._store(cfg, items, allow_auto=False)
            raise
        with self.db.atomic() as conn:
            self._store(cfg, items, allow_auto=allow_auto)
            self._remember(cfg, ("有 %d 条消息缺少可靠的目标编号" % invalid) if invalid else "")
            conn.execute("UPDATE bot_sync SET baseline=1,latest_post=? WHERE account=?",
                         (newest, cfg["account"]))
        self._wake.set()

    def _item(self, item_id: int, revision: int, cfg: dict, statuses: tuple) -> dict:
        row = self.db._one("SELECT * FROM bot_inbox WHERE id=? AND account=?", (item_id, cfg["account"]))
        if not row or row["revision"] != revision or row["status"] not in statuses:
            raise Conflict("该回复已被处理或更新，请刷新后核对")
        return row

    def dismiss(self, item_id: int, revision: int) -> None:
        with self.db.atomic() as conn:
            self._item(item_id, revision, self._settings(),
                       ("ready", "writing", "skipped", "failed", "pending", "blocked"))
            conn.execute("UPDATE bot_inbox SET status='dismissed',note='',revision=revision+1,"
                         " auto_epoch=0 WHERE id=?", (item_id,))

    def _dialogue(self, row: dict) -> dict:
        """按同一账号、帖子和精确引用串起相邻轮次，同句多次出现时不猜测。"""
        history = []
        before = row["received"]
        quote = row["quote"]
        for _ in range(3):
            if not quote:
                break
            matches = self.db._all(
                "SELECT content,quote,received FROM bot_inbox WHERE account=? AND tid=?"
                " AND status='sent' AND draft=? AND attempted<=? AND received<? LIMIT 2",
                (row["account"], row["tid"], quote, before, before),
            )
            if len(matches) != 1:
                break
            earlier = matches[0]
            _, content = tieba.split_reply_prefix(earlier["content"])
            history.append({"当时来评": content[:300], "当时回复": quote})
            quote = earlier["quote"]
            before = earlier["received"]
        return dict(row, history=list(reversed(history)))

    def write(self, item_id: int, revision: int, *, manual: bool) -> None:
        with self.db.atomic() as conn:
            cfg = self._settings()
            row = self._item(item_id, revision, cfg,
                             ("ready", "pending", "skipped", "failed") if manual else ("pending",))
            if not manual and (cfg["mode"] == "off" or self._stop.is_set()):
                return
            auto = not manual and cfg["mode"] == "auto" and row["auto_epoch"] == cfg["revision"]
            conn.execute("UPDATE bot_inbox SET status='writing',revision=revision+1,auto_epoch=? WHERE id=?",
                         (cfg["revision"] if auto else 0, item_id))
        note, status, draft = "", "ready", ""
        try:
            dialogue = self._dialogue(row) if cfg["engine"] == "model" else row
            draft = self._text(dialogue, cfg, auto=auto)
            if not draft:
                status, note = "skipped", "语境不足或没有适合反驳的观点"
        except repartee.DraftError as exc:
            status, note = "failed", str(exc)
        except Exception:
            status, note = "failed", "生成失败，请检查模型后重新生成"
        with self.db.atomic() as conn:
            self._item(item_id, revision + 1, cfg, ("writing",))
            if not self._same_config(cfg):
                status, note, draft = "pending", "设置已变更，可重新生成", ""
                auto = False
            if status != "ready" and row["draft"]:
                draft = row["draft"]
                status, auto = "ready", False
                note += "，保留上次草稿"
            conn.execute("UPDATE bot_inbox SET draft=?,status=?,note=?,revision=revision+1,"
                         " auto_epoch=? WHERE id=?",
                         (draft, status, note, cfg["revision"] if auto and status == "ready" else 0, item_id))

    def _check_send(self, row: dict, cfg: dict, auto: bool) -> None:
        if not self._same_config(cfg) or cfg["mode"] == "off":
            raise Conflict("Bot 已暂停或设置已更新")
        if auto and (not self.app.enable_monitor or cfg["mode"] != "auto"
                     or row["auto_epoch"] != cfg["revision"]):
            raise Conflict("这条草稿需要手动确认")
        sync = self.db._one("SELECT retry_at FROM bot_sync WHERE account=?", (cfg["account"],))
        now = time.time()
        if (sync and sync["retry_at"] > now) or _next_send(self.db.conn, cfg["account"], now) > now:
            raise Throttled("发送间隔未到，请稍后再试")

    def send(self, item_id: int, revision: int, *, text: Optional[str] = None, auto=False) -> None:
        if not self._publishing.acquire(blocking=False):
            raise Conflict("正在发送另一条回复")
        try:
            self._publish(item_id, revision, text, auto)
        finally:
            self._publishing.release()

    def _publish(self, item_id: int, revision: int, text: Optional[str], auto: bool) -> None:
        with self.db.atomic():
            cfg = self._settings()
            row = self._item(item_id, revision, cfg, ("ready",) if auto else ("ready", "failed", "skipped"))
            self._check_send(row, cfg, auto)
            reply = repartee.validate(row["draft"] if auto else text, row["content"])
            if cfg["token"] in reply:
                raise repartee.DraftError("回复含有 Bot 令牌，已拦截")
        client = self.client_factory(cfg["token"])
        try:
            client.check_nested(row)
        except claw.ClawError as exc:
            if exc.retry_after:
                self._remember(cfg, str(exc), retry=exc.retry_after)
            self.db._exec("UPDATE bot_inbox SET note=?,draft=?,auto_epoch=0,revision=revision+1"
                          " WHERE id=? AND revision=?", (str(exc), reply, item_id, revision))
            raise

        with self.db.atomic() as conn:
            row = self._item(item_id, revision, cfg, ("ready", "failed", "skipped"))
            self._check_send(row, cfg, auto)
            now = time.time()
            if auto:
                duplicate = conn.execute(
                    "SELECT tid,attempted FROM bot_inbox WHERE account=? AND attempted>? AND"
                    " ((tid=? AND attempted>?) OR draft=?) ORDER BY attempted DESC LIMIT 1",
                    (cfg["account"], now - 86400, row["tid"], now - 180, reply),
                ).fetchone()
                if duplicate or now - row["received"] > 3600:
                    if now - row["received"] > 3600:
                        reason = "收件已超过一小时"
                    elif duplicate["tid"] == row["tid"] and duplicate["attempted"] > now - 180:
                        reason = "三分钟内已在同帖尝试回复"
                    else:
                        reason = "过去 24 小时内已尝试发送相同内容"
                    conn.execute("UPDATE bot_inbox SET auto_epoch=0,note=?,revision=revision+1 WHERE id=?",
                                 (reason + "，请手动确认", item_id))
                    return
            conn.execute("DELETE FROM bot_attempts WHERE account=? AND started<=?", (cfg["account"], now - 86400))
            conn.execute("INSERT INTO bot_attempts(account,started) VALUES(?,?)", (cfg["account"], now))
            conn.execute("UPDATE bot_inbox SET status='sending',draft=?,attempted=?,auto_epoch=0,"
                         " note='',revision=revision+1 WHERE id=?", (reply, now, item_id))

        receipt, note, status = 0, "", "sent"
        try:
            receipt = client.send(row, reply)
        except claw.ClawError as exc:
            note = str(exc)
            status = "unknown" if exc.uncertain else "failed"
            if exc.retry_after:
                self._remember(cfg, note, retry=exc.retry_after)
        except Exception:
            status, note = "unknown", "发送连接异常，需到原帖核对"
        self.db._exec("UPDATE bot_inbox SET status=?,receipt=?,note=?,revision=revision+1"
                      " WHERE id=? AND status='sending' AND revision=?",
                      (status, receipt, note, item_id, revision + 1))

    def start(self) -> None:
        if self._thread or self._stop.is_set():
            return
        self._thread = threading.Thread(target=self._run, name="replybot", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=1.0)

    def _step(self) -> float:
        cfg = self._settings()
        if cfg["mode"] == "off":
            return 300
        account = cfg["account"]
        sync = self.db._one("SELECT * FROM bot_sync WHERE account=?", (account,)) or {}
        now = time.time()
        poll_at = max(sync.get("last_poll", 0) + 90, sync.get("retry_at", 0))
        if now >= poll_at:
            self.sync()
            return 0.1
        if cfg["mode"] == "auto" and sync.get("baseline") and not sync["message"]:
            ready = self.db._one("SELECT id,revision FROM bot_inbox WHERE account=?"
                                 " AND status='ready' AND auto_epoch=? ORDER BY id LIMIT 1",
                                 (account, cfg["revision"]))
            if ready:
                try:
                    self.send(ready["id"], ready["revision"], auto=True)
                    return 0.1
                except Throttled:
                    pass
        pending = self.db._one("SELECT id,revision FROM bot_inbox WHERE account=?"
                               " AND status='pending' ORDER BY id LIMIT 1", (account,))
        if pending:
            self.write(pending["id"], pending["revision"], manual=False)
            return 0.25
        return min(10, max(0.1, poll_at - time.time()))

    def _run(self) -> None:
        if not self.app.begin_activity():
            return
        try:
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    delay = self._step()
                except (Conflict, claw.ClawError):
                    delay = 5
                except Exception as exc:
                    self._log.warning("锐评 Bot 暂停本轮处理（%s）", type(exc).__name__)
                    delay = 30
                self._wake.wait(delay)
        finally:
            self.app.end_activity()
