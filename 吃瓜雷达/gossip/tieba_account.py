"""使用贴吧登录态（BDUSS / Cookie）在指定单一贴吧内逛帖、收回复与回帖。

所有读写操作均硬校验目标贴吧归属；遇验证码/安全验证立即停止并提示人工处理。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Tuple

from . import claw, tieba, util


_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_STOKEN_RE = re.compile(r"(?:^|;\s*)STOKEN=([^;\r\n]+)", re.IGNORECASE)
_MAX_FORUM_CACHE = 128


def extract_stoken(cookie: str) -> str:
    """从 Cookie 字符串中提取 STOKEN 值（无则返回空串）。"""
    cleaned = util.normalize_cookie(cookie)
    if not cleaned:
        return ""
    match = _STOKEN_RE.search(cleaned)
    return match.group(1).strip() if match else ""


def normalize_forum(name: str) -> str:
    """规范化贴吧名（去掉首尾空白与末尾「吧」字）。"""
    text = str(name or "").strip()
    if len(text) > 1 and text.endswith("吧"):
        text = text[:-1].strip()
    if not text or len(text) > 40 or _CTRL_RE.search(text):
        return ""
    return text


def _extract_media_urls(content, limit: int = 4) -> List[str]:
    urls: List[str] = []
    seen = set()
    for item in tieba._content_media(content):
        url = str(item.get("origin_url") or item.get("url") or "").strip()
        if url.startswith("//"):
            url = "https:" + url
        if url.startswith(("https://", "http://")) and url not in seen:
            seen.add(url)
            urls.append(url)
        if len(urls) >= limit:
            break
    if urls:
        return urls
    return claw._extract_images(content, limit=limit)


class CookieTiebaClient:
    """基于 BDUSS / Cookie 的贴吧账号客户端，严格限定在 target_forum 单一贴吧活动。"""

    def __init__(self, cookie: str, target_forum: str, delay: float = 0.8) -> None:
        clean_cookie = util.normalize_cookie(cookie)
        bduss = tieba.extract_bduss(clean_cookie)
        if not bduss:
            raise ValueError("请先在系统设置「贴吧账号与令牌」填入包含 BDUSS 的登录态")
        forum = normalize_forum(target_forum)
        if not forum:
            raise ValueError("请填写要限定的贴吧名称（如：憨批）")
        self.target_forum = forum
        self._cookie = clean_cookie
        self._bduss = bduss
        stoken = extract_stoken(clean_cookie)
        self._secrets = [s for s in (bduss, stoken, clean_cookie) if s]
        self._tb = tieba.TiebaClient(cookie=clean_cookie, delay=delay)
        self._self_uid = 0
        self._self_names = set()
        self._identity_loaded = False
        self._tid_forum: Dict[int, Tuple[int, str]] = {}
        self._inbox_next_page = 1

    def _scrub(self, text: str) -> str:
        return util.scrub_secrets(str(text or ""), self._secrets)

    def _remember_tid_forum(self, tid: int, fid: int, fname: str) -> None:
        if len(self._tid_forum) >= _MAX_FORUM_CACHE:
            self._tid_forum.pop(next(iter(self._tid_forum)))
        self._tid_forum[tid] = (fid, fname)

    def _load_identity(self) -> None:
        if self._identity_loaded:
            return
        self._identity_loaded = True
        try:
            req = urllib.request.Request(tieba.build_pc_sync_url(), headers=self._tb.headers())
            data = self._tb._json(req)
            inner = data.get("data") if isinstance(data.get("data"), dict) else {}
            user = inner.get("user") if isinstance(inner.get("user"), dict) else {}
            if str(user.get("is_login")) == "1":
                self._self_uid = util.safe_int(user.get("id"), 0)
                for field in ("name", "name_show"):
                    val = str(user.get(field) or "").strip()
                    if val:
                        self._self_names.add(val)
            tbs = (inner.get("anti") or {}).get("tbs") if isinstance(inner.get("anti"), dict) else ""
            if tbs:
                with self._tb._tbs_lock:
                    self._tb._tbs_cache["cookie"] = self._tb.cookie
                    self._tb._tbs_cache["tbs"] = str(tbs)
                    self._tb._tbs_cache["ts"] = time.time()
        except Exception:
            pass

    def _is_self(self, author_id: int = 0, author_name: str = "") -> bool:
        self._load_identity()
        if author_id and self._self_uid and author_id == self._self_uid:
            return True
        clean = str(author_name or "").strip()
        return bool(clean and clean in self._self_names)

    def _web_tbs(self) -> str:
        try:
            req = urllib.request.Request("https://tieba.baidu.com/dc/common/tbs", headers=self._tb.headers())
            data = self._tb._json(req)
        except tieba.TiebaError as exc:
            raise claw.ClawError("获取贴吧登录校验令牌失败：%s" % self._scrub(str(exc))) from exc
        if str(data.get("is_login")) != "1" or not data.get("tbs"):
            raise claw.ClawError("贴吧登录态已失效，请在系统设置「贴吧账号与令牌」更新 BDUSS/Cookie")
        return str(data["tbs"])

    def _assert_forum(self, fname: str) -> str:
        norm = normalize_forum(fname)
        if norm != self.target_forum:
            raise claw.ClawError("目标帖子不在限定贴吧「%s吧」内，已拦截" % self.target_forum)
        return norm

    def _verify_thread_forum(self, tid: int) -> Tuple[int, str]:
        cached = self._tid_forum.get(tid)
        if cached and cached[0] > 0:
            self._assert_forum(cached[1])
            return cached
        try:
            pb = self._tb.page_pb(tid, pn=1, rn=5, r=0)
        except tieba.TiebaError as exc:
            raise claw.ClawError("核对帖子所属贴吧失败：%s" % self._scrub(str(exc))) from exc
        forum = pb.get("forum") if isinstance(pb.get("forum"), dict) else {}
        fid = util.safe_int(forum.get("id"), 0)
        fname = self._assert_forum(str(forum.get("name") or ""))
        if fid <= 0:
            raise claw.ClawError("无法确认帖子所属贴吧编号")
        self._remember_tid_forum(tid, fid, fname)
        return fid, fname

    # ------------------------------------------------------------ 收件箱（仅限定贴吧）
    def inbox(self, page: int = 1) -> dict:
        req_page = max(1, int(page))
        if req_page == 1:
            self._inbox_next_page = 1
        raw_page = max(req_page, self._inbox_next_page)

        out: List[dict] = []
        raw_has_more = False
        scanned = 0
        while scanned < 3 and raw_page <= 5:
            try:
                data = self._tb._client_post(
                    "/c/u/feed/replyme",
                    {"BDUSS": self._bduss, "pn": str(raw_page)},
                )
            except tieba.TiebaError as exc:
                raise claw.ClawError("拉取贴吧回复消息失败：%s" % self._scrub(str(exc))) from exc
            code = util.safe_int(data.get("error_code"), 0)
            if code != 0:
                msg = self._scrub(data.get("error_msg") or "未知错误")
                if code in (1, 110001) or "登录" in msg:
                    raise claw.ClawError("贴吧登录态已失效，请更新 BDUSS/Cookie")
                raise claw.ClawError("贴吧回复列表接口报错（%d）：%s" % (code, msg[:80]))

            raw_list = data.get("reply_list")
            if not isinstance(raw_list, list):
                raw_list = []

            for row in raw_list:
                if not isinstance(row, dict):
                    continue
                # 严格只保留限定贴吧（如「憨批」）的消息，其他贴吧一概忽略。
                if normalize_forum(row.get("fname") or "") != self.target_forum:
                    continue
                tid = claw.identifier(row.get("thread_id"))
                pid = claw.identifier(row.get("post_id"))
                if not tid or not pid:
                    continue
                replyer = row.get("replyer") if isinstance(row.get("replyer"), dict) else {}
                author_id = util.safe_int(replyer.get("id"), 0)
                author_name = str(replyer.get("name_show") or replyer.get("name") or "").strip()[:64]
                if self._is_self(author_id, author_name):
                    continue
                quote_pid = claw.identifier(row.get("quote_pid"))
                is_floor = str(row.get("is_floor") or "") == "1"
                mapped = {
                    "thread_id": tid,
                    "post_id": pid,
                    "title": claw._text(row.get("title"), 160),
                    "author": {"name_show": author_name},
                    "content": claw._text(row.get("content"), 1000),
                    "quote_content": claw._text(row.get("quote_content"), 1000),
                    "unread": "1" if str(row.get("unread") or "").lower() in ("1", "true") else "0",
                    "is_self": 0,
                }
                if is_floor and quote_pid and quote_pid != pid:
                    mapped["parent_post_id"] = quote_pid
                    mapped["sub_post_id"] = pid
                out.append(mapped)

            page_meta = data.get("page") if isinstance(data.get("page"), dict) else {}
            raw_has_more = str(page_meta.get("has_more") or data.get("has_more") or "").lower() in ("1", "true")
            raw_page += 1
            scanned += 1
            if out or not raw_has_more or not raw_list:
                break

        self._inbox_next_page = raw_page
        return {"reply_list": out, "has_more": bool(out and raw_has_more and raw_page <= 5)}

    # ------------------------------------------------------------ 逛限定贴吧
    def forum_threads(self, pn: int = 1, sort_type: int = 3) -> List[dict]:
        try:
            payload = self._tb._signed_post(
                "/c/f/frs/page",
                {
                    "kw": self.target_forum,
                    "pn": str(max(1, int(pn))),
                    "rn": "25",
                    "sort_type": "0" if int(sort_type) == 0 else "3",
                },
                tid=0,
                label="吧列表",
            )
        except tieba.TiebaError as exc:
            raise claw.ClawError("拉取「%s吧」帖子列表失败：%s" % (self.target_forum, self._scrub(str(exc)))) from exc

        forum = payload.get("forum") if isinstance(payload.get("forum"), dict) else {}
        fid = util.safe_int(forum.get("id"), 0)
        fname = normalize_forum(forum.get("name") or self.target_forum)
        if fname != self.target_forum:
            raise claw.ClawError("贴吧返回吧名「%s」与限定吧「%s」不符" % (fname, self.target_forum))

        users = tieba.parse_user_list(payload.get("user_list"))
        threads: List[dict] = []
        for row in payload.get("thread_list") or []:
            if not isinstance(row, dict):
                continue
            tid = claw.identifier(row.get("id") or row.get("tid"))
            if not tid:
                continue
            title = str(row.get("title") or "").strip()[:160]
            abstract = tieba._content_text(row.get("abstract"))[:400]
            if not title and not abstract:
                continue
            author_obj = row.get("author") if isinstance(row.get("author"), dict) else {}
            author_id = util.safe_int(row.get("author_id"), 0) or util.safe_int(author_obj.get("id"), 0)
            mapped = users.get(author_id) or {}
            author = str(
                mapped.get("name_show") or mapped.get("name")
                or author_obj.get("name_show") or author_obj.get("name")
                or row.get("author_name") or ""
            ).strip()[:64]
            if fid > 0:
                self._remember_tid_forum(tid, fid, fname)
            images = _extract_media_urls(row.get("media")) or _extract_media_urls(row.get("abstract"))
            threads.append({
                "tid": tid,
                "title": title,
                "abstract": abstract,
                "author": author,
                "reply_num": util.safe_int(row.get("reply_num"), 0),
                "is_self": self._is_self(author_id, author),
                "images": images,
                "source": "claw",
            })
        return threads

    def thread_posts(self, tid: int, pn: int = 1, order: int = 0) -> dict:
        thread_id = claw.identifier(tid)
        if not thread_id:
            raise claw.ClawError("帖子编号无效")
        try:
            pb = self._tb.page_pb(thread_id, pn=max(1, int(pn)), rn=25, r=1 if int(order) == 1 else 0)
        except tieba.TiebaError as exc:
            raise claw.ClawError("读取帖子内容失败：%s" % self._scrub(str(exc))) from exc

        forum = pb.get("forum") if isinstance(pb.get("forum"), dict) else {}
        fid = util.safe_int(forum.get("id"), 0)
        fname = self._assert_forum(str(forum.get("name") or ""))
        if fid > 0:
            self._remember_tid_forum(thread_id, fid, fname)

        users = tieba.parse_user_list(pb.get("user_list"))
        thread_meta = pb.get("thread") if isinstance(pb.get("thread"), dict) else {}
        title = str(thread_meta.get("title") or "").strip()[:160]

        op_content = ""
        op_author = ""
        op_images: List[str] = []
        op_is_self = False
        op_seen = False
        posts: List[dict] = []

        for row in pb.get("post_list") or []:
            if not isinstance(row, dict):
                continue
            pid = claw.identifier(row.get("id"))
            floor = util.safe_int(row.get("floor"), 0)
            author_id = util.safe_int(row.get("author_id"), 0)
            uinfo = users.get(author_id) or {}
            author = str(uinfo.get("name_show") or uinfo.get("name") or "").strip()[:64]
            content = tieba._content_text(row.get("content"))[:1000]
            images = _extract_media_urls(row.get("content"))
            is_self = self._is_self(author_id, author)
            if floor == 1 and not op_seen:
                op_seen = True
                op_content = content
                op_author = author
                op_images = images
                op_is_self = is_self
                continue
            if not pid:
                continue
            if len(posts) >= 24:
                break
            agree_obj = row.get("agree") if isinstance(row.get("agree"), dict) else {}
            posts.append({
                "post_id": pid,
                "parent_id": 0,
                "floor": floor,
                "author": author,
                "content": content,
                "images": images,
                "likes": util.safe_int(agree_obj.get("agree_num"), 0),
                "is_self": is_self,
            })
            sub_wrap = row.get("sub_post_list")
            sub_rows = sub_wrap.get("sub_post_list") if isinstance(sub_wrap, dict) else sub_wrap
            if isinstance(sub_rows, list):
                for srow in sub_rows[:4]:
                    if not isinstance(srow, dict) or len(posts) >= 24:
                        break
                    spid = claw.identifier(srow.get("id"))
                    if not spid or spid == pid:
                        continue
                    s_uid = util.safe_int(srow.get("author_id"), 0)
                    suinfo = users.get(s_uid) or {}
                    sauthor = str(suinfo.get("name_show") or suinfo.get("name") or "").strip()[:64]
                    posts.append({
                        "post_id": spid,
                        "parent_id": pid,
                        "floor": floor,
                        "author": sauthor,
                        "content": tieba._content_text(srow.get("content"))[:600],
                        "images": _extract_media_urls(srow.get("content")),
                        "quote": content[:260],
                        "likes": 0,
                        "is_self": self._is_self(s_uid, sauthor),
                    })
        return {
            "tid": thread_id,
            "title": title,
            "op_content": op_content,
            "op_author": op_author,
            "op_images": op_images,
            "op_is_self": op_is_self,
            "posts": posts,
        }

    # ------------------------------------------------------------ 核对与发评（严格限定目标吧 + 遇验证码即停）
    def check_nested(self, item: dict) -> None:
        self._verify_thread_forum(int(item["tid"]))
        if not item.get("parent_id"):
            return
        try:
            # parent_floor 必须为正整数，否则 TiebaClient._floor_from_post 会将 sub_id 置 0。
            subs = self._tb.floor_subs(int(item["tid"]), int(item["parent_id"]), parent_floor=1, max_pages=2)
        except tieba.TiebaError as exc:
            raise claw.ClawError("核对楼中楼失败：%s" % self._scrub(str(exc))) from exc
        _, expected = tieba.split_reply_prefix(item.get("content") or "")
        for sub in subs:
            if int(sub.get("sub_id") or 0) != int(item["post_id"]):
                continue
            _, actual = tieba.split_reply_prefix(sub.get("content") or "")
            if expected.strip() and actual.strip() and actual.strip() != expected.strip():
                raise claw.ClawError("父楼下的原评论内容已变化，请到原帖核对")
            return
        raise claw.ClawError("父楼下找不到原评论或内容已删除，请到原帖核对")

    def _commit_post(self, tid: int, fid: int, text: str, *,
                     quote_id: int = 0, repostid: int = 0) -> int:
        tbs = self._web_tbs()
        form = {
            "ie": "utf-8",
            "kw": self.target_forum,
            "fid": str(fid),
            "tid": str(tid),
            "tbs": tbs,
            "content": text,
            "rich_text": "1",
            "anonymous": "0",
            "tag": "11",
        }
        if quote_id:
            form["quote_id"] = str(quote_id)
            form["repostid"] = str(repostid or quote_id)
        headers = self._tb.headers(tid=tid)
        headers.update({
            "Origin": "https://tieba.baidu.com",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        })
        req = urllib.request.Request(
            "https://tieba.baidu.com/f/commit/post/add",
            data=urllib.parse.urlencode(form).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            status, _, raw = util.safe_urlopen(
                req,
                timeout=15,
                max_bytes=2 * 1024 * 1024,
                allowed_hosts=("tieba.baidu.com",),
                allow_private=False,
                allow_redirects=False,
            )
        except (util.UrlSafetyError,) + util.HTTP_EXCEPTIONS + (ValueError,) as exc:
            raise claw.ClawError("贴吧发评连接中断，结果未知", uncertain=True) from exc

        if status != 200:
            raise claw.ClawError("贴吧发评响应异常（HTTP %d）" % status, uncertain=(status >= 500 or status == 408))
        try:
            body = json.loads(tieba.maybe_gunzip(raw).decode("utf-8", "replace"))
        except ValueError as exc:
            raise claw.ClawError("贴吧发评返回非 JSON，结果未知", uncertain=True) from exc
        if not isinstance(body, dict):
            raise claw.ClawError("贴吧发评返回结构异常", uncertain=True)

        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        vcode = data.get("vcode") if isinstance(data.get("vcode"), dict) else {}
        if str(vcode.get("need_vcode") or "").lower() in ("1", "true"):
            raise claw.ClawError("触发贴吧验证码/安全验证，已停止发送，请人工处理")

        no_val = body.get("no", body.get("err_code", body.get("errno")))
        err_msg = self._scrub(str(body.get("error") or body.get("err_msg") or body.get("errmsg") or ""))[:100]
        if str(no_val) != "0":
            err_lower = err_msg.lower()
            if any(tok in err_lower for tok in ("验证", "captcha", "安全")) or str(no_val) == "40":
                raise claw.ClawError("触发贴吧安全验证，已停止发送，请人工处理")
            if str(no_val) in ("220034", "230308", "429") or any(tok in err_msg for tok in ("太快", "频繁")):
                raise claw.ClawError("贴吧发帖触发限频，请稍后再试", retry_after=120)
            if str(no_val) in ("1", "110001") or "登录" in err_msg:
                raise claw.ClawError("贴吧登录态已失效，请在系统设置更新 BDUSS/Cookie")
            raise claw.ClawError("贴吧拒绝发评（代码 %s）：%s" % (no_val, err_msg or "请核对帖子状态"))

        receipt = claw.identifier(data.get("pid") or data.get("post_id"))
        if receipt in (0, tid, quote_id, repostid):
            raise claw.ClawError("贴吧发评缺少有效回执编号，请到原帖核对", uncertain=True)
        return receipt

    def send(self, item: dict, text: str) -> int:
        tid = claw.identifier(item.get("tid"))
        target = claw.identifier(item.get("post_id"))
        if not tid or not target:
            raise claw.ClawError("无法确定要回复的帖子或楼层编号")
        fid, _ = self._verify_thread_forum(tid)
        quote_id = claw.identifier(item.get("parent_id")) or target
        return self._commit_post(tid, fid, text, quote_id=quote_id, repostid=target)

    def send_thread_comment(self, tid: int, text: str) -> int:
        thread_id = claw.identifier(tid)
        if not thread_id:
            raise claw.ClawError("无法确定要评论的帖子编号")
        fid, _ = self._verify_thread_forum(thread_id)
        return self._commit_post(thread_id, fid, text)

    def agree(self, tid: int, *, post_id: int = 0, obj_type: int = 3) -> bool:
        thread_id = claw.identifier(tid)
        if not thread_id or obj_type not in (1, 2, 3):
            raise claw.ClawError("点赞目标参数无效")
        fid, _ = self._verify_thread_forum(thread_id)
        tbs = self._web_tbs()
        try:
            res = self._tb._client_post(
                "/c/c/agree/opAgree",
                {
                    "BDUSS": self._bduss,
                    "tbs": tbs,
                    "forum_id": str(fid),
                    "thread_id": str(thread_id),
                    "post_id": str(claw.identifier(post_id) if post_id else 0),
                    "obj_type": str(int(obj_type)),
                    "op_type": "0",
                },
            )
        except tieba.TiebaError as exc:
            raise claw.ClawError("点赞失败：%s" % self._scrub(str(exc))) from exc
        if util.safe_int(res.get("error_code"), 0) != 0:
            raise claw.ClawError("点赞失败（代码 %s）" % res.get("error_code"))
        return True
