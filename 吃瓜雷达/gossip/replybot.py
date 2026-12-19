"""锐评 Bot。收件箱落库或自主刷吧发现槽点后生成草稿，公开发送遵守账号隔离、限频与核对。"""

from __future__ import annotations

import base64
import hashlib
import os
import threading
import time
from typing import Dict, List, Optional

from . import bot_memory, claw, embed, llm, repartee, tieba, tieba_account, util, vision


_ALLOWED_DATA_HEADERS = frozenset({
    "data:image/jpeg;base64",
    "data:image/jpg;base64",
    "data:image/png;base64",
    "data:image/webp;base64",
    "data:image/gif;base64",
})
_LOCAL_RADAR_ACCOUNT = "radar-local"


class Conflict(ValueError):
    """窗口版本或后台处理状态有变化。"""


class Throttled(Conflict):
    """尚未到达允许下一次发送的时间。"""


def _account(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def _tieba_account(bduss: str, forum: str) -> str:
    return hashlib.sha256(("tieba:%s:%s" % (bduss, forum)).encode()).hexdigest() if (bduss and forum) else ""


def _secrets_of(cfg: dict) -> List[str]:
    out: List[str] = []
    token = cfg.get("token") or ""
    if token:
        out.append(token)
    for key in ("bduss", "stoken", "tieba_cookie"):
        val = cfg.get(key) or ""
        if val and len(val) >= 8 and val not in out:
            out.append(val)
    return out


def _has_secret(text: str, cfg: dict) -> bool:
    if not text:
        return False
    return any(sec in text for sec in _secrets_of(cfg))


def _decode_candidates(raw) -> List[dict]:
    parsed = util.json_loads(raw, []) if isinstance(raw, str) else raw
    out: List[dict] = []
    if isinstance(parsed, dict):
        for t in repartee.TONE_ORDER:
            txt = str(parsed.get(t) or "").strip()
            if txt:
                out.append({"tone": t, "label": repartee.TONE_LABELS[t], "reply": txt})
        return out
    if isinstance(parsed, list):
        for entry in parsed:
            if isinstance(entry, dict) and entry.get("reply"):
                t = str(entry.get("tone") or "sharp")
                out.append({
                    "tone": t,
                    "label": str(entry.get("label") or repartee.TONE_LABELS.get(t, t)),
                    "reply": str(entry["reply"]),
                })
    return out


def _public_item(row: dict) -> dict:
    hidden = {"account", "auto_epoch", "images_json", "context_json", "candidates_json"}
    result = {k: str(v) if k in ("tid", "parent_id", "post_id", "receipt") else v
              for k, v in row.items() if k not in hidden}
    result["automatic"] = bool(row["auto_epoch"])
    result["source"] = row.get("source") or "inbox"
    result["target_kind"] = row.get("target_kind") or "post"
    result["op_content"] = row.get("op_content") or ""
    result["reason"] = row.get("reason") or ""
    result["images"] = util.json_loads(row.get("images_json"), []) or []
    result["candidates"] = _decode_candidates(row.get("candidates_json"))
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
    def __init__(self, app, client_factory=claw.ClawClient,
                 tieba_client_factory=tieba_account.CookieTiebaClient):
        self.app = app
        self.db = app.db
        self.memory = bot_memory.BotMemory(self.db)
        self.client_factory = client_factory
        self.tieba_client_factory = tieba_client_factory
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._syncing = threading.Lock()
        self._browsing = threading.Lock()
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
        account_mode = str(saved.get("account_mode") or "claw")
        if account_mode not in ("claw", "tieba"):
            account_mode = "claw"
        target_forum = tieba_account.normalize_forum(saved.get("target_forum") or "")
        tieba_cookie = util.normalize_cookie((self.db.get_config("tieba", {}) or {}).get("cookie", ""))
        bduss = tieba.extract_bduss(tieba_cookie)
        stoken = tieba_account.extract_stoken(tieba_cookie)
        token = saved.get("token") or os.environ.get("TB_TOKEN", "").strip()

        if account_mode == "tieba":
            token_account = _tieba_account(bduss, target_forum)
            has_cred = bool(bduss and target_forum)
        else:
            token_account = _account(token)
            has_cred = bool(token)

        bound = token_account == saved.get("bound", "")
        mode = saved.get("mode", "off") if bound and has_cred else "off"
        browse_source = str(saved.get("browse_source") or "claw")
        if browse_source not in ("claw", "radar", "both"):
            browse_source = "claw"
        browse_sort = str(saved.get("browse_sort") or "hot")
        if browse_sort not in ("hot", "new"):
            browse_sort = "hot"
        browse_interval = max(5, min(240, util.safe_int(saved.get("browse_interval"), 15)))
        browse_like = bool(saved.get("browse_like", False))
        persona_note = str(saved.get("persona_note") or "").strip()[:repartee.MAX_PERSONA_LEN]

        raw_browse_mode = str(saved.get("browse_mode") or "off")
        if raw_browse_mode not in ("off", "draft", "auto"):
            raw_browse_mode = "off"
        if raw_browse_mode == "auto" and (not (bound and has_cred) or browse_source == "radar"):
            raw_browse_mode = "off"
        elif raw_browse_mode == "draft" and browse_source != "radar" and not (bound and has_cred):
            raw_browse_mode = "off"

        storage_account = token_account or (_LOCAL_RADAR_ACCOUNT if raw_browse_mode != "off" and browse_source == "radar" else "")
        return {
            "revision": saved.get("revision", 0),
            "account_mode": account_mode,
            "target_forum": target_forum,
            "tieba_cookie": tieba_cookie,
            "bduss": bduss,
            "stoken": stoken,
            "has_tieba_cookie": bool(bduss),
            "has_cred": has_cred,
            "mode": mode,
            "tone": saved.get("tone", "sharp"),
            "engine": saved.get("engine", "local"),
            "token": token,
            "account": storage_account,
            "token_account": token_account,
            "bound": bound,
            "token_source": "页面" if saved.get("token") else ("环境变量" if token else ""),
            "browse_mode": raw_browse_mode,
            "browse_source": browse_source,
            "browse_sort": browse_sort,
            "browse_interval": browse_interval,
            "browse_like": browse_like,
            "persona_note": persona_note,
        }

    def _client(self, cfg: dict):
        if cfg.get("account_mode") == "tieba":
            if not cfg.get("bduss") or not cfg.get("target_forum"):
                return None
            return self.tieba_client_factory(cfg["tieba_cookie"], cfg["target_forum"])
        if not cfg.get("token"):
            return None
        return self.client_factory(cfg["token"])

    def _model(self) -> dict:
        cfg = llm.resolve(self.db)
        if cfg["type"] == "none" or (cfg["type"] == "cli"
                                    and not self.app.cli_available_cached(cfg.get("command"))):
            raise ValueError("请先在系统设置里启用并配置文本模型，或选用本地句库")
        return cfg

    def _vision_label(self) -> str:
        vcfg = vision.effective_for_bot(self.db)
        if not vcfg:
            return ""
        return str(vcfg.get("model") or vcfg.get("type") or "")

    def _safe_context_for_model(self, context: dict, cfg: dict) -> dict:
        allowed = (
            "content", "quote", "title", "parent", "op_content",
            "images", "thread_context", "history",
            "thread_memory", "user_memory", "related_memories", "recent_replies",
        )
        clean = {key: context[key] for key in allowed if key in context and context[key]}
        clean.setdefault("content", context.get("content", ""))
        if _has_secret(util.json_dumps(clean), cfg):
            raise repartee.DraftError("对话包含 Bot 凭据，已拦截")
        return clean

    def _text(self, context: dict, cfg: dict, *, auto: bool = False,
              memo_out: Optional[dict] = None) -> str:
        model = self._model() if cfg["engine"] == "model" else None
        if model:
            context = self._safe_context_for_model(context, cfg)
        reply = repartee.write(
            context, cfg["tone"], model, auto=auto,
            persona_note=cfg.get("persona_note", "") if model else "",
            memo_out=memo_out,
        )
        if _has_secret(reply, cfg):
            raise repartee.DraftError("回复含有 Bot 凭据，已拦截")
        return reply

    def _choices(self, context: dict, cfg: dict) -> Dict[str, str]:
        model = self._model() if cfg["engine"] == "model" else None
        if model:
            context = self._safe_context_for_model(context, cfg)
        choices = repartee.write_choices(
            context, model, persona_note=cfg.get("persona_note", "") if model else "",
        )
        if any(_has_secret(val, cfg) for val in choices.values()):
            raise repartee.DraftError("回复含有 Bot 凭据，已拦截")
        return choices

    def _describe_images(self, urls: List[str], context_text: str = "", limit: int = 2) -> List[str]:
        vcfg = vision.effective_for_bot(self.db)
        if not vcfg or not urls:
            return []
        out: List[str] = []
        for idx, url in enumerate(urls[:limit], 1):
            try:
                cached = self.memory.get_cached_image(url)
                if cached:
                    analysis = cached
                else:
                    analysis = vision.analyze_remote_url(url, context=context_text[:400], cfg=vcfg)
                    self.memory.put_cached_image(url, analysis)
                snippet = vision.summarize_for_prompt(analysis, label="[图%d]" % idx)
                if snippet:
                    out.append(snippet)
            except vision.VisionError as exc:
                self._log.warning("Bot 识图失败：%s", exc)
            except Exception as exc:
                self._log.warning("Bot 识图异常（%s）", type(exc).__name__)
        return out

    def settings(self) -> dict:
        cfg = self._settings()
        try:
            model = self._model()
            label = model.get("model") or model["type"]
        except ValueError:
            label = ""
        return {
            "account_mode": cfg["account_mode"],
            "target_forum": cfg["target_forum"],
            "has_tieba_cookie": cfg["has_tieba_cookie"],
            "mode": cfg["mode"],
            "engine": cfg["engine"],
            "tone": cfg["tone"],
            "revision": cfg["revision"],
            "token_source": cfg["token_source"],
            "model": label,
            "vision_model": self._vision_label(),
            "embed_model": embed.label_of(embed.effective_for_bot(self.db)),
            "monitor": bool(self.app.enable_monitor),
            "browse_mode": cfg["browse_mode"],
            "browse_source": cfg["browse_source"],
            "browse_sort": cfg["browse_sort"],
            "browse_interval": cfg["browse_interval"],
            "browse_like": cfg["browse_like"],
            "persona_note": cfg["persona_note"],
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

            account_mode = body.get("account_mode", cfg["account_mode"])
            raw_forum = body.get("target_forum", cfg["target_forum"])
            browse_mode = body.get("browse_mode", cfg["browse_mode"])
            browse_source = body.get("browse_source", cfg["browse_source"])
            browse_sort = body.get("browse_sort", cfg["browse_sort"])
            browse_interval = body.get("browse_interval", cfg["browse_interval"])
            browse_like = body.get("browse_like", cfg["browse_like"])
            persona_note = body.get("persona_note", cfg["persona_note"])

            if account_mode not in ("claw", "tieba"):
                raise ValueError("请选择有效的账号模式")
            if not isinstance(raw_forum, str):
                raise ValueError("限定贴吧名称无效")
            target_forum = tieba_account.normalize_forum(raw_forum) if raw_forum.strip() else ""
            if raw_forum.strip() and not target_forum:
                raise ValueError("限定贴吧名称无效")

            if browse_mode not in ("off", "draft", "auto"):
                raise ValueError("请选择有效的自主刷吧模式")
            if browse_source not in ("claw", "radar", "both"):
                raise ValueError("请选择有效的刷吧来源")
            if browse_sort not in ("hot", "new"):
                raise ValueError("请选择有效的刷吧排序")
            if type(browse_interval) is bool or not isinstance(browse_interval, int) or not 5 <= browse_interval <= 240:
                raise ValueError("刷吧间隔须为 5 到 240 分钟的整数")
            if type(browse_like) is not bool:
                raise ValueError("顺手点赞设置无效")
            if not isinstance(persona_note, str) or len(persona_note.strip()) > repartee.MAX_PERSONA_LEN:
                raise ValueError("人设补充最多 %d 字" % repartee.MAX_PERSONA_LEN)
            persona_note = persona_note.strip()

            token = cfg["token"] if cfg["token_source"] == "页面" else ""
            if body.get("clear_token"):
                token = ""
            elif incoming.strip():
                token = incoming.strip()
            effective = token or os.environ.get("TB_TOKEN", "").strip()
            if effective:
                claw.ClawClient(effective)

            secret_probe = dict(cfg, token=effective)
            if persona_note and _has_secret(persona_note, secret_probe):
                raise ValueError("人设补充不能包含账号凭据")

            if account_mode == "tieba":
                need_tieba = mode != "off" or (browse_mode != "off" and browse_source in ("claw", "both"))
                if need_tieba:
                    if not cfg["bduss"]:
                        raise ValueError("请先在系统设置「贴吧账号与令牌」填入包含 BDUSS 的登录态")
                    if not target_forum:
                        raise ValueError("请填写要限定的贴吧名称（如：憨批）")
                if cfg["bduss"] and target_forum:
                    tieba_account.CookieTiebaClient(cfg["tieba_cookie"], target_forum)
                token_account = _tieba_account(cfg["bduss"], target_forum)
            else:
                token_account = _account(effective)
                if mode != "off" and not token_account:
                    raise ValueError("请先填写贴吧 Bot 令牌或设置 TB_TOKEN")
                if browse_mode != "off" and browse_source in ("claw", "both") and not token_account:
                    raise ValueError("刷 Claw 社区需要填写贴吧 Bot 令牌，或把刷吧来源切为「仅雷达帖子」")

            if browse_mode == "auto" and browse_source == "radar":
                raise ValueError("雷达普通帖子仅支持生成草稿，不能开启自动发送")
            if mode == "auto" or browse_mode == "auto":
                if not self.app.enable_monitor:
                    raise ValueError("自动发送需要开启后台监控，请去掉 --no-monitor 后启动")
                if body.get("confirm_auto") is not True:
                    raise ValueError("开启自动回复前请确认发送范围")
            if (mode != "off" or browse_mode != "off") and engine == "model":
                self._model()

            new_account = token_account or (_LOCAL_RADAR_ACCOUNT if browse_mode != "off" and browse_source == "radar" else "")
            changed_account = (
                token_account != cfg["token_account"]
                or account_mode != cfg["account_mode"]
                or target_forum != cfg["target_forum"]
                or not cfg["bound"]
            )
            revision = cfg["revision"] + 1
            self.db.set_config("replybot", {
                "account_mode": account_mode,
                "target_forum": target_forum,
                "token": token,
                "mode": mode,
                "tone": tone,
                "engine": engine,
                "revision": revision,
                "bound": token_account,
                "browse_mode": browse_mode,
                "browse_source": browse_source,
                "browse_sort": browse_sort,
                "browse_interval": browse_interval,
                "browse_like": browse_like,
                "persona_note": persona_note,
            })
            # 此前的待审稿不因模式变更成为待发消息。
            if cfg["account"]:
                conn.execute("UPDATE bot_inbox SET auto_epoch=0,revision=revision+1"
                             " WHERE account=? AND auto_epoch>0 AND status IN ('pending','ready','writing')",
                             (cfg["account"],))
                conn.execute("UPDATE bot_inbox SET status='pending',note='配置已变更，可重新生成',"
                             " revision=revision+1 WHERE account=? AND status='writing'", (cfg["account"],))
            if changed_account or mode != cfg["mode"]:
                conn.execute("UPDATE bot_sync SET baseline=0,last_poll=0,latest_post=0 WHERE account=?",
                             (new_account,))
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
            mem_counts = self.memory.counts(account)
        return {
            "settings": settings,
            "items": [_public_item(row) for row in rows[:30]],
            "more": len(rows) > 30,
            "baseline": bool(sync.get("baseline")),
            "last_poll": sync.get("last_poll", 0),
            "last_browse": sync.get("last_browse", 0),
            "browse_note": sync.get("browse_note", ""),
            "message": sync.get("message", ""),
            "next_send": max(next_send, sync.get("retry_at", 0)),
            "retry_at": sync.get("retry_at", 0),
            "syncing": self._syncing.locked(),
            "browsing": self._browsing.locked(),
            "memory_counts": mem_counts,
        }

    def memory_view(self, limit: int = 25) -> dict:
        cfg = self._settings()
        snap = self.memory.snapshot(cfg["account"], limit=limit)
        snap["embed_model"] = embed.label_of(embed.effective_for_bot(self.db))
        return snap

    def memory_export(self) -> str:
        cfg = self._settings()
        return self.memory.export_markdown(cfg["account"])

    def delete_memory(self, kind: str, key: str) -> dict:
        cfg = self._settings()
        self.memory.delete_item(cfg["account"], kind, key)
        return self.memory.snapshot(cfg["account"])

    def clear_memory(self, scope: str = "all") -> dict:
        cfg = self._settings()
        self.memory.clear(cfg["account"], scope)
        return self.memory.snapshot(cfg["account"])

    def _decode_preview_image(self, data_url, context_text: str) -> str:
        if not isinstance(data_url, str):
            raise ValueError("图片参数无效")
        raw_str = data_url.strip()
        if not raw_str:
            return ""
        header, sep, b64_body = raw_str.partition(",")
        if not sep or header.strip().lower() not in _ALLOWED_DATA_HEADERS:
            raise ValueError("图片格式仅支持 JPEG / PNG / WebP / GIF")
        if len(b64_body) > int(vision.MAX_VISION_IMAGE_BYTES * 1.4):
            raise ValueError("上传图片过大，请控制在 12 MB 以内")
        try:
            img_bytes = base64.b64decode("".join(b64_body.split()), validate=True)
        except ValueError as exc:
            raise ValueError("图片编码无效") from exc
        vcfg = vision.effective_for_bot(self.db)
        try:
            analysis = vision.analyze_bytes(img_bytes, context=context_text[:400], cfg=vcfg)
        except vision.VisionError as exc:
            raise repartee.DraftError(str(exc)) from exc
        summary = vision.summarize_for_prompt(analysis, label="[附带图片]")
        if not summary:
            raise repartee.DraftError("图片未能识别出有效文字或画面内容")
        return summary

    def preview(self, body: dict) -> dict:
        tone = body.get("tone", "sharp")
        engine = body.get("engine", "local")
        multi = bool(body.get("multi", False))
        if not isinstance(tone, str) or tone not in repartee.TONES or engine not in ("local", "model"):
            raise ValueError("请选择有效的语气和回复引擎")
        if "tid" in body and body.get("tid"):
            context = self.context(body)
        else:
            context = {}
            for key in ("content", "quote", "parent", "title", "op_content"):
                value = body.get(key, "")
                if not isinstance(value, str) or len(value) > 1000:
                    raise ValueError("每段输入最多 1000 字")
                context[key] = value.strip()
            author = body.get("author", "")
            if author:
                if not isinstance(author, str) or len(author) > 64:
                    raise ValueError("作者名过长")
                context["author"] = author.strip()
            mem_tid = body.get("memory_tid")
            if mem_tid:
                context["tid"] = str(claw.identifier(mem_tid))
            raw_images = body.get("images")
            if raw_images is not None:
                if not isinstance(raw_images, list) or len(raw_images) > 4:
                    raise ValueError("图片线索最多 4 条")
                context["images"] = [str(x).strip()[:480] for x in raw_images if isinstance(x, str) and x.strip()]
            raw_tc = body.get("thread_context")
            if raw_tc is not None:
                if not isinstance(raw_tc, list) or len(raw_tc) > 8:
                    raise ValueError("楼层上下文最多 8 条")
                context["thread_context"] = [str(x).strip()[:200] for x in raw_tc if isinstance(x, str) and x.strip()]

        image_summary = ""
        if body.get("image_data_url"):
            if engine != "model":
                raise ValueError("带图试写请先切换到「文本模型」引擎")
            hint = " ".join(filter(None, [context.get("title", ""), context.get("content", "")]))
            image_summary = self._decode_preview_image(body["image_data_url"], hint)
            imgs = list(context.get("images") or [])
            imgs.insert(0, image_summary)
            context["images"] = imgs[:4]

        if not context.get("content") and not image_summary:
            raise ValueError("请填写要回应的原话或附带一张截图")
        if not context.get("content") and image_summary:
            context["content"] = "[图片]"

        cfg = dict(self._settings(), tone=tone, engine=engine)
        if engine == "model" and cfg.get("account"):
            tid_val = util.safe_int(context.get("tid"), 0)
            q_text = " ".join(filter(None, [context.get("title", ""), context.get("content", "")]))
            recalled = self.memory.recall_for_reply(
                cfg["account"], tid_val, context.get("author", ""),
                query_text=q_text, embed_cfg=embed.effective_for_bot(self.db),
            )
            for k, v in recalled.items():
                if v:
                    context[k] = v

        if multi:
            choices_map = self._choices(context, cfg)
            choices = [
                {"tone": t, "label": repartee.TONE_LABELS[t], "reply": choices_map[t]}
                for t in repartee.TONE_ORDER if t in choices_map
            ]
            reply = choices_map.get(tone) or (choices[0]["reply"] if choices else "")
            res = {"reply": reply, "choices": choices, "context": context}
            if image_summary:
                res["image_summary"] = image_summary
            return res

        reply = self._text(context, cfg)
        res = {"reply": reply, "context": context}
        if image_summary:
            res["image_summary"] = image_summary
        return res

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

    def _remember_browse(self, cfg: dict, note: str, *, retry: int = 0) -> None:
        now = time.time()
        self.db._exec(
            "INSERT INTO bot_sync(account,last_browse,browse_note,retry_at) VALUES(?,?,?,?)"
            " ON CONFLICT(account) DO UPDATE SET last_browse=excluded.last_browse,"
            " browse_note=excluded.browse_note,retry_at=max(bot_sync.retry_at,excluded.retry_at)",
            (cfg["account"], now, str(note or "")[:160], now + retry if retry else 0),
        )

    def _store(self, cfg: dict, items: list, *, allow_auto: bool) -> None:
        with self.db.atomic() as conn:
            if not self._same_config(cfg):
                raise Conflict("Bot 已暂停或设置已更新")
            for item, unread, recent in reversed(items):
                if unread and item["content"]:
                    conn.execute(
                        "INSERT OR IGNORE INTO bot_inbox"
                        " (account,tid,post_id,parent_id,title,author,content,quote,received,status,auto_epoch,source,target_kind)"
                        " SELECT ?,?,?,?,?,?,?,?,?,'pending',?,'inbox','post' WHERE NOT EXISTS"
                        " (SELECT 1 FROM bot_inbox WHERE account=? AND receipt>0 AND receipt=?)",
                        (cfg["account"], item["tid"], item["post_id"], item["parent_id"], item["title"],
                         item["author"], item["content"], item["quote"], time.time(),
                         cfg["revision"] if allow_auto and recent else 0, cfg["account"], item["post_id"]),
                    )
                # 同编号的来评被编辑或父楼改变后，旧草稿不能自动发布。
                conn.execute(
                    "UPDATE bot_inbox SET status='blocked',revision=revision+1,auto_epoch=0,draft='',"
                    " note='原文或父楼已变化，请前往原帖核对' WHERE account=? AND tid=? AND post_id=?"
                    " AND source='inbox' AND (content<>? OR quote<>? OR parent_id<>?)"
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
            client = self._client(cfg)
            if not client:
                raise Conflict("Bot 账号尚未配置完整")
            try:
                self._collect(cfg, client, state)
            except claw.ClawError as exc:
                self._log.warning("Bot 同步收件箱失败：%s", exc)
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

    def _enrich_for_model(self, row: dict, cfg: dict) -> dict:
        ctx = self._dialogue(row)
        op_content = str(row.get("op_content") or "").strip()
        images = util.json_loads(row.get("images_json"), []) or []
        extra = util.json_loads(row.get("context_json"), {}) or {}
        thread_context = list(extra.get("thread_context") or []) if isinstance(extra, dict) else []

        # 若本地雷达已归档该帖，零开销补充主楼正文与已识图结果。
        tid = int(row.get("tid") or 0)
        if tid and (not op_content or not images):
            if not op_content:
                op = self.db._one(
                    "SELECT content FROM floors WHERE tid=? AND floor=1 AND sub_id=0 AND deleted=0",
                    (tid,),
                )
                if op and op.get("content"):
                    op_content = str(op["content"])[:600]
            if not images:
                mrows = self.db._all(
                    "SELECT floor, analysis FROM media WHERE tid=? AND status='done'"
                    " AND floor=1 AND sub_id=0 ORDER BY id ASC LIMIT 2",
                    (tid,),
                )
                for mrow in mrows:
                    analysis = util.json_loads(mrow.get("analysis"), {}) or {}
                    snippet = vision.summarize_for_prompt(analysis, label="[主楼图]")
                    if snippet:
                        images.append(snippet)

        if op_content:
            ctx["op_content"] = op_content
        if images:
            ctx["images"] = images
        if thread_context:
            ctx["thread_context"] = thread_context

        q_text = " ".join(filter(None, [row.get("title", ""), row.get("content", "")]))
        recalled = self.memory.recall_for_reply(
            cfg["account"], tid, row.get("author", ""),
            query_text=q_text, embed_cfg=embed.effective_for_bot(self.db),
        )
        for k, v in recalled.items():
            if v:
                ctx[k] = v
        return ctx

    def write(self, item_id: int, revision: int, *, manual: bool) -> None:
        with self.db.atomic() as conn:
            cfg = self._settings()
            row = self._item(item_id, revision, cfg,
                             ("ready", "pending", "skipped", "failed") if manual else ("pending",))
            if not manual and (cfg["mode"] == "off" and cfg["browse_mode"] == "off" or self._stop.is_set()):
                return
            is_browse = (row.get("source") or "inbox") == "browse"
            auto_allowed = (cfg["browse_mode"] == "auto") if is_browse else (cfg["mode"] == "auto")
            auto = not manual and auto_allowed and row["auto_epoch"] == cfg["revision"]
            conn.execute("UPDATE bot_inbox SET status='writing',revision=revision+1,auto_epoch=? WHERE id=?",
                         (cfg["revision"] if auto else 0, item_id))
        note, status, draft = "", "ready", ""
        candidates_json = row.get("candidates_json") or "[]"
        context_obj = util.json_loads(row.get("context_json"), {}) or {}
        if not isinstance(context_obj, dict):
            context_obj = {}
        memo_out: dict = {}
        try:
            dialogue = self._enrich_for_model(row, cfg) if cfg["engine"] == "model" else row
            draft = self._text(dialogue, cfg, auto=auto, memo_out=memo_out)
            if memo_out:
                context_obj["memo"] = memo_out
            if cfg["engine"] == "local" and draft:
                local_choices = repartee.write_choices(row, None)
                if local_choices:
                    candidates_json = util.json_dumps([
                        {"tone": t, "label": repartee.TONE_LABELS[t], "reply": local_choices[t]}
                        for t in repartee.TONE_ORDER if t in local_choices
                    ])
            elif draft:
                candidates_json = "[]"
            if not draft:
                status, note = "skipped", "语境不足或没有适合反驳的观点"
        except repartee.DraftError as exc:
            status, note = "failed", str(exc)
            self._log.warning("Bot 生成草稿失败（id=%s）：%s", item_id, note)
        except Exception as exc:
            status, note = "failed", "生成失败，请检查模型后重新生成"
            self._log.warning("Bot 生成草稿异常（id=%s，%s）", item_id, type(exc).__name__)
        with self.db.atomic() as conn:
            self._item(item_id, revision + 1, cfg, ("writing",))
            if not self._same_config(cfg):
                status, note, draft = "pending", "设置已变更，可重新生成", ""
                auto = False
            if status != "ready" and row["draft"]:
                draft = row["draft"]
                status, auto = "ready", False
                note += "，保留上次草稿"
            conn.execute("UPDATE bot_inbox SET draft=?,candidates_json=?,context_json=?,status=?,note=?,"
                         " revision=revision+1,auto_epoch=? WHERE id=?",
                         (draft, candidates_json, util.json_dumps(context_obj), status, note,
                          cfg["revision"] if auto and status == "ready" else 0, item_id))

    def _check_send(self, row: dict, cfg: dict, auto: bool) -> None:
        source = row.get("source") or "inbox"
        if source == "radar":
            raise Conflict("雷达普通帖子仅支持复制，不能公开发送")
        if not self._same_config(cfg) or not cfg["has_cred"] or (cfg["mode"] == "off" and cfg["browse_mode"] == "off"):
            raise Conflict("Bot 已暂停或设置已更新")
        if auto:
            allowed_auto = (cfg["browse_mode"] == "auto") if source == "browse" else (cfg["mode"] == "auto")
            if not self.app.enable_monitor or not allowed_auto or row["auto_epoch"] != cfg["revision"]:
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
            if _has_secret(reply, cfg):
                raise repartee.DraftError("回复含有 Bot 凭据，已拦截")
        client = self._client(cfg)
        if not client:
            raise Conflict("Bot 账号尚未配置完整")
        is_thread_comment = (row.get("target_kind") == "thread" and int(row.get("post_id") or 0) == 0)
        if not is_thread_comment:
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
            if is_thread_comment:
                receipt = client.send_thread_comment(row["tid"], reply)
            else:
                receipt = client.send(row, reply)
        except claw.ClawError as exc:
            note = str(exc)
            status = "unknown" if exc.uncertain else "failed"
            self._log.warning("Bot 发评失败（id=%s）：%s", item_id, note)
            if exc.retry_after:
                self._remember(cfg, note, retry=exc.retry_after)
        except Exception as exc:
            status, note = "unknown", "发送连接异常，需到原帖核对"
            self._log.warning("Bot 发评连接异常（id=%s，%s）", item_id, type(exc).__name__)
        self.db._exec("UPDATE bot_inbox SET status=?,receipt=?,note=?,revision=revision+1"
                      " WHERE id=? AND status='sending' AND revision=?",
                      (status, receipt, note, item_id, revision + 1))
        if status == "sent":
            try:
                _, clean_target = tieba.split_reply_prefix(row.get("content") or "")
                ctx_extra = util.json_loads(row.get("context_json"), {}) or {}
                memo = ctx_extra.get("memo") if isinstance(ctx_extra, dict) else None
                self.memory.record_reply(
                    cfg["account"],
                    tid=int(row["tid"]),
                    post_id=int(row["post_id"]),
                    title=row.get("title") or "",
                    op_content=row.get("op_content") or "",
                    author=row.get("author") or "",
                    target_text=clean_target or row.get("content") or "",
                    my_reply=reply,
                    tone=cfg.get("tone") or "",
                    source=row.get("source") or "inbox",
                    reason=row.get("reason") or "",
                    memo=memo if isinstance(memo, dict) else None,
                    embed_cfg=embed.effective_for_bot(self.db),
                )
            except Exception as exc:
                self._log.debug("写入 Bot 记忆失败（%s）", type(exc).__name__)

    # ------------------------------------------------------------ 自主刷吧
    def _radar_candidates(self, limit: int = 10) -> List[dict]:
        rows = self.db._all(
            "SELECT t.tid, t.title, t.author, t.reply_num, f.content AS op_content"
            " FROM threads t LEFT JOIN floors f ON f.tid=t.tid AND f.floor=1 AND f.sub_id=0 AND f.deleted=0"
            " ORDER BY t.last_seen DESC LIMIT ?",
            (limit,),
        )
        out: List[dict] = []
        for row in rows:
            tid = int(row.get("tid") or 0)
            if tid <= 0:
                continue
            out.append({
                "tid": tid,
                "title": str(row.get("title") or "")[:160],
                "abstract": str(row.get("op_content") or "")[:360],
                "author": str(row.get("author") or "")[:64],
                "reply_num": int(row.get("reply_num") or 0),
                "is_self": False,
                "images": [],
                "source": "radar",
            })
        return out

    def _load_radar_thread(self, tid: int) -> Optional[dict]:
        thread = self.db._one("SELECT tid, title, author FROM threads WHERE tid=?", (tid,))
        if not thread:
            return None
        floors = self.db._all(
            "SELECT floor, sub_id, pid, user_name, content, likes, is_op FROM floors"
            " WHERE tid=? AND deleted=0 ORDER BY floor ASC, sub_id ASC LIMIT 16",
            (tid,),
        )
        if not floors:
            return None
        media_rows = self.db._all(
            "SELECT floor, sub_id, analysis FROM media WHERE tid=? AND status='done' ORDER BY id ASC LIMIT 8",
            (tid,),
        )
        media_by_loc: Dict[tuple, List[str]] = {}
        for mrow in media_rows:
            analysis = util.json_loads(mrow.get("analysis"), {}) or {}
            snippet = vision.summarize_for_prompt(analysis, label="[图片]")
            if snippet:
                key = (int(mrow["floor"]), int(mrow["sub_id"]))
                media_by_loc.setdefault(key, []).append(snippet)

        op_content = ""
        op_author = str(thread.get("author") or "")[:64]
        op_images = media_by_loc.get((1, 0), [])[:2]
        posts = []
        for idx, row in enumerate(floors):
            fl = int(row["floor"] or 0)
            sid = int(row["sub_id"] or 0)
            if fl == 1 and sid == 0 and not op_content:
                op_content = str(row.get("content") or "")[:800]
                op_author = str(row.get("user_name") or op_author)[:64]
                continue
            pid = int(sid or row.get("pid") or (fl * 1000 + idx + 1))
            posts.append({
                "post_id": pid,
                "parent_id": int(row.get("pid") or 0) if sid else 0,
                "floor": fl,
                "author": str(row.get("user_name") or "")[:64],
                "content": str(row.get("content") or "")[:500],
                "images": media_by_loc.get((fl, sid), [])[:2],
                "likes": int(row.get("likes") or 0),
                "is_self": False,
            })
        return {
            "tid": tid,
            "title": str(thread.get("title") or "")[:160],
            "op_content": op_content,
            "op_author": op_author,
            "op_images": op_images,
            "op_is_self": False,
            "posts": posts,
            "source": "radar",
        }

    def _local_browse_pick(self, bundle: dict, tone: str) -> dict:
        for post in bundle.get("posts") or []:
            if post.get("is_self"):
                continue
            choices = repartee.write_choices({"content": post.get("content", ""), "quote": post.get("quote", "")}, None)
            if choices:
                return {
                    "action": "reply",
                    "target_kind": "post",
                    "post_id": int(post["post_id"]),
                    "parent_id": int(post.get("parent_id") or 0),
                    "author": post.get("author") or "",
                    "content": post.get("content") or "",
                    "quote": post.get("quote") or "",
                    "images": [],
                    "reply": choices.get(tone) or next(iter(choices.values())),
                    "choices": choices,
                    "reason": "命中本地锐评句式",
                }
        if not bundle.get("op_is_self"):
            op_text = bundle.get("op_content") or bundle.get("title") or ""
            choices = repartee.write_choices({"content": op_text}, None)
            if choices:
                return {
                    "action": "reply",
                    "target_kind": "thread",
                    "post_id": 0,
                    "parent_id": 0,
                    "author": bundle.get("op_author") or "",
                    "content": op_text,
                    "quote": "",
                    "images": [],
                    "reply": choices.get(tone) or next(iter(choices.values())),
                    "choices": choices,
                    "reason": "主楼命中本地锐评句式",
                }
        return {"action": "skip", "reason": "本地句库未命中槽点"}

    def browse_once(self, *, manual: bool = False) -> dict:
        """执行一轮自主刷吧：扫帖筛选 -> 读帖看图查记忆 -> 决定跳过/点赞/起草回复。"""
        if not self._browsing.acquire(blocking=False):
            raise Conflict("Bot 正在逛吧，请稍后刷新")
        try:
            cfg = self._settings()
            if cfg["browse_mode"] == "off":
                raise Conflict("请先在 Bot 设置中开启「自主刷吧」并保存")
            account = cfg["account"]
            state = self.db._one("SELECT * FROM bot_sync WHERE account=?", (account,)) or {}
            if state.get("retry_at", 0) > time.time():
                raise Throttled("贴吧限频中，请等待下次逛吧")

            model = self._model() if cfg["engine"] == "model" else None
            client = self._client(cfg)

            candidates: List[dict] = []
            source_mode = cfg["browse_source"]
            if source_mode in ("claw", "both"):
                if not client:
                    if source_mode == "claw":
                        raise Conflict("请先完成 Bot 账号与限定贴吧设置")
                else:
                    sort_type = 3 if cfg["browse_sort"] == "hot" else 0
                    try:
                        candidates.extend(client.forum_threads(pn=1, sort_type=sort_type))
                    except claw.ClawError as exc:
                        self._remember_browse(cfg, "逛吧拉帖失败：" + str(exc), retry=exc.retry_after)
                        if source_mode == "claw":
                            raise
            if source_mode in ("radar", "both"):
                candidates.extend(self._radar_candidates(limit=10))

            seen_tids = self.memory.seen_tids(account, ttl_sec=12 * 3600)
            existing_rows = self.db._all(
                "SELECT DISTINCT tid FROM bot_inbox WHERE account=? AND received>?",
                (account, time.time() - 86400),
            )
            recent_inbox_tids = {int(r["tid"]) for r in existing_rows if r.get("tid")}

            fresh: List[dict] = []
            by_tid: Dict[int, dict] = {}
            for cand in candidates:
                tid = int(cand.get("tid") or 0)
                if tid <= 0 or tid in by_tid or tid in seen_tids or tid in recent_inbox_tids or cand.get("is_self"):
                    continue
                if _has_secret(util.json_dumps(cand), cfg):
                    continue
                memo = self.memory.recall_thread(account, tid)
                entry = dict(cand, memory=memo)
                fresh.append(entry)
                by_tid[tid] = entry

            summary = {"scanned": len(fresh), "picked": 0, "drafted": 0, "liked": 0, "skipped": 0, "note": ""}
            if not fresh:
                note = "刚逛了一圈，没有新的未读帖子"
                self._remember_browse(cfg, note)
                summary["note"] = note
                return summary

            recent_replies = self.memory.recent_replies(account, limit=8)
            if model:
                try:
                    picks = repartee.triage_threads(
                        fresh, model, recent_replies=recent_replies, persona_note=cfg["persona_note"],
                    )
                except repartee.DraftError as exc:
                    self._log.warning("Bot 逛吧筛帖失败：%s", exc)
                    self._remember_browse(cfg, "逛吧筛帖失败：" + str(exc))
                    if manual:
                        raise
                    summary["note"] = "逛吧筛帖失败：" + str(exc)
                    return summary
                picked_tids = {p["tid"] for p in picks}
                for cand in fresh:
                    if cand["tid"] not in picked_tids:
                        self.memory.mark_seen(account, cand["tid"], 0, action="skip", reason="首页略过")
                        summary["skipped"] += 1
            else:
                picks = [{"tid": c["tid"], "reason": "本地扫描"} for c in fresh[:4]]

            summary["picked"] = len(picks)
            allow_auto = (not manual and self.app.enable_monitor and cfg["browse_mode"] == "auto")
            model_error = ""

            for pick in picks:
                if not self._same_config(cfg):
                    raise Conflict("Bot 设置已更新，本轮逛吧已停止")
                tid = pick["tid"]
                cand = by_tid.get(tid)
                if not cand:
                    continue
                item_source = cand.get("source") or "claw"
                try:
                    if item_source == "claw" and client:
                        bundle = client.thread_posts(tid, pn=1, order=0)
                        bundle["source"] = "claw"
                        # 为有图的帖子做识图（带缓存，每帖最多看 2 张图）
                        img_budget = 2
                        if bundle.get("op_images") and img_budget > 0:
                            descs = self._describe_images(
                                bundle["op_images"], context_text=bundle.get("title", ""), limit=img_budget,
                            )
                            bundle["op_images"] = descs
                            img_budget -= len(descs)
                        else:
                            bundle["op_images"] = []
                        for post in bundle.get("posts") or []:
                            if post.get("images") and img_budget > 0:
                                p_descs = self._describe_images(
                                    post["images"],
                                    context_text=bundle.get("title", "") + " " + post.get("content", ""),
                                    limit=min(1, img_budget),
                                )
                                post["images"] = p_descs
                                img_budget -= len(p_descs)
                            else:
                                post["images"] = []
                    else:
                        bundle = self._load_radar_thread(tid)
                        if not bundle:
                            continue
                except claw.ClawError as exc:
                    self._remember_browse(cfg, "读帖失败：" + str(exc), retry=exc.retry_after)
                    continue

                if _has_secret(util.json_dumps(bundle), cfg):
                    self.memory.mark_seen(account, tid, 0, action="skip", reason="含敏感凭据内容已跳过")
                    summary["skipped"] += 1
                    continue

                embed_cfg = embed.effective_for_bot(self.db)
                authors = [bundle.get("op_author", "")] + [p.get("author", "") for p in bundle.get("posts") or []]
                bundle["thread_memory"] = self.memory.recall_thread(account, tid)
                bundle["user_memories"] = self.memory.recall_users(account, authors)
                bundle["related_memories"] = self.memory.recall_related(
                    account,
                    "%s %s" % (bundle.get("title") or "", bundle.get("op_content") or ""),
                    exclude_tid=tid, limit=3, embed_cfg=embed_cfg,
                )
                bundle["recent_replies"] = recent_replies

                try:
                    if model:
                        decision = repartee.pick_browse_reply(
                            bundle, model, tone=cfg["tone"],
                            persona_note=cfg["persona_note"],
                            auto=(allow_auto and item_source == "claw"),
                        )
                    else:
                        decision = self._local_browse_pick(bundle, cfg["tone"])
                except repartee.ModelRequestError as exc:
                    model_error = str(exc)
                    self._log.warning("Bot 逛吧生成失败（tid=%s）：%s", tid, model_error)
                    if exc.fatal:
                        break
                    continue
                except repartee.DraftError as exc:
                    self._log.info("Bot 逛吧跳过帖子（tid=%s）：%s", tid, exc)
                    self.memory.mark_seen(account, tid, 0, action="skip", reason=str(exc)[:80])
                    summary["skipped"] += 1
                    continue

                action = decision.get("action") or "skip"
                reason = decision.get("reason") or pick.get("reason") or ""
                self.memory.record_thread_seen(
                    account, tid, title=bundle.get("title") or cand.get("title") or "",
                    summary=bundle.get("op_content") or cand.get("abstract") or "",
                    embed_cfg=embed_cfg,
                )
                if action == "skip":
                    self.memory.mark_seen(account, tid, 0, action="skip", reason=reason)
                    summary["skipped"] += 1
                    continue
                if action == "like":
                    like_pid = int(decision.get("post_id") or 0)
                    if cfg["browse_like"] and item_source == "claw" and client:
                        try:
                            client.agree(tid, post_id=like_pid, obj_type=1 if like_pid else 3)
                            summary["liked"] += 1
                        except claw.ClawError:
                            pass
                    self.memory.mark_seen(account, tid, like_pid, action="like", reason=reason)
                    continue

                # action == "reply"
                reply_text = decision["reply"]
                choices_map = decision.get("choices") or {}
                if _has_secret(reply_text, cfg) or any(_has_secret(v, cfg) for v in choices_map.values()):
                    self.memory.mark_seen(account, tid, 0, action="skip", reason="含敏感凭据已拦截")
                    continue
                choices_list = [
                    {"tone": t, "label": repartee.TONE_LABELS[t], "reply": choices_map[t]}
                    for t in repartee.TONE_ORDER if t in choices_map
                ]
                db_source = "browse" if item_source == "claw" else "radar"
                auto_epoch = cfg["revision"] if (allow_auto and db_source == "browse") else 0
                note = "自主刷吧挑中" if db_source == "browse" else "雷达刷帖草稿（仅支持复制）"
                ctx_json = util.json_dumps({"memo": decision["memo"]}) if decision.get("memo") else "{}"
                with self.db.atomic() as conn:
                    if not self._same_config(cfg):
                        raise Conflict("Bot 设置已更新，本轮逛吧已停止")
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO bot_inbox"
                        " (account,tid,post_id,parent_id,title,author,content,quote,received,status,"
                        " auto_epoch,draft,note,source,target_kind,op_content,images_json,context_json,candidates_json,reason)"
                        " VALUES(?,?,?,?,?,?,?,?,?,'ready',?,?,?,?,?,?,?,?,?,?)",
                        (account, tid, int(decision["post_id"]), int(decision["parent_id"]),
                         bundle.get("title") or cand.get("title") or "",
                         decision.get("author") or "",
                         decision.get("content") or "",
                         decision.get("quote") or "",
                         time.time(),
                         auto_epoch,
                         reply_text,
                         note,
                         db_source,
                         decision.get("target_kind") or "post",
                         (bundle.get("op_content") or "")[:600],
                         util.json_dumps(decision.get("images") or []),
                         ctx_json,
                         util.json_dumps(choices_list),
                         reason[:80]),
                    )
                if cur.rowcount > 0:
                    summary["drafted"] += 1
                self.memory.mark_seen(account, tid, int(decision["post_id"]), action="draft", reason=reason)

            parts = ["逛了 %d 帖" % summary["scanned"]]
            if summary["drafted"]:
                parts.append("写好 %d 条草稿" % summary["drafted"])
            if summary["liked"]:
                parts.append("点赞 %d 次" % summary["liked"])
            if model_error:
                parts.append(model_error)
            elif not summary["drafted"] and not summary["liked"]:
                parts.append("没遇到值得插嘴的")
            note = "，".join(parts)
            self._remember_browse(cfg, note)
            summary["note"] = note
            self._wake.set()
            return summary
        finally:
            self._browsing.release()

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
        if cfg["mode"] == "off" and cfg["browse_mode"] == "off":
            return 300
        account = cfg["account"]
        sync = self.db._one("SELECT * FROM bot_sync WHERE account=?", (account,)) or {}
        now = time.time()
        next_due = now + 10

        if cfg["mode"] != "off":
            poll_at = max(sync.get("last_poll", 0) + 90, sync.get("retry_at", 0))
            if now >= poll_at:
                self.sync()
                return 0.1
            next_due = min(next_due, poll_at)

        # 自动发送就绪草稿（收件箱或自主刷吧）
        if not sync.get("message"):
            auto_sources = []
            if cfg["mode"] == "auto" and sync.get("baseline"):
                auto_sources.append("inbox")
            if cfg["browse_mode"] == "auto":
                auto_sources.append("browse")
            if auto_sources:
                placeholders = ",".join("?" for _ in auto_sources)
                ready = self.db._one(
                    "SELECT id,revision FROM bot_inbox WHERE account=? AND status='ready'"
                    " AND auto_epoch=? AND source IN (" + placeholders + ") ORDER BY id LIMIT 1",
                    (account, cfg["revision"], *auto_sources),
                )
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

        if cfg["browse_mode"] != "off":
            browse_at = max(sync.get("last_browse", 0) + cfg["browse_interval"] * 60, sync.get("retry_at", 0))
            if now >= browse_at:
                self.browse_once(manual=False)
                return 0.25
            next_due = min(next_due, browse_at)

        return min(10, max(0.1, next_due - time.time()))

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
