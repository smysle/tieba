"""贴吧 Claw 的回复收件箱、楼中楼核对与定向评论。"""

from __future__ import annotations

import http.client
import json
import re
import urllib.parse
from typing import Optional

from . import tieba, util


class ClawError(RuntimeError):
    """只带可公开的错误说明。写请求已交付但收不到有效回执时，结果未知。"""

    def __init__(self, message: str, *, uncertain: bool = False, retry_after: int = 0):
        super().__init__(message)
        self.uncertain = uncertain
        self.retry_after = retry_after


def identifier(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return 0
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(value)):
        return 0
    return util.safe_sqlite_int(value)


def _text(value, limit: int = 1000) -> str:
    if not isinstance(value, (str, list, dict)):
        return ""
    return tieba.flatten_content(value).strip()[:limit]


def _extract_images(content, limit: int = 4) -> list:
    """从贴吧结构化内容或 media 列表中提取 HTTPS 图片链接。"""
    items = content if isinstance(content, list) else ([content] if isinstance(content, dict) else [])
    urls = []
    seen = set()
    for block in items:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type", ""))
        if btype not in ("3", "image", "pic", ""):
            continue
        raw = (
            block.get("origin_src")
            or block.get("big_cdn_src")
            or block.get("cdn_src")
            or block.get("origin_pic")
            or block.get("big_pic")
            or block.get("src_pic")
            or block.get("src")
            or ""
        )
        url = str(raw or "").strip()
        if url.startswith("//"):
            url = "https:" + url
        if not (url.startswith("https://") or url.startswith("http://")):
            continue
        if url not in seen:
            seen.add(url)
            urls.append(url)
        if len(urls) >= limit:
            break
    return urls


def _user_map(rows) -> dict:
    out = {}
    if not isinstance(rows, list):
        return out
    for user in rows:
        if not isinstance(user, dict):
            continue
        uid = identifier(user.get("id") or user.get("user_id"))
        if not uid:
            continue
        name = _text(user.get("name_show") or user.get("name") or user.get("user_name"), 64)
        if name:
            out[uid] = name
    return out


def _author_name(row: dict, users: dict) -> str:
    author = row.get("author") if isinstance(row.get("author"), dict) else {}
    name = _text(author.get("name_show") or author.get("name") or row.get("user_name"), 64)
    if name:
        return name
    uid = identifier(row.get("author_id") or author.get("id"))
    return users.get(uid, "") if uid else ""


def _consistent_id(row: dict, fields: tuple) -> int:
    values = set()
    for key in fields:
        if row.get(key) in (None, "", 0, "0"):
            continue
        value = identifier(row[key])
        if not value:
            raise ClawError("收到无效的贴吧评论编号")
        values.add(value)
    if len(values) > 1:
        raise ClawError("评论编号互相矛盾，已暂停处理这条消息")
    return next(iter(values), 0)


def incoming(row: dict, *, include_read: bool = False) -> Optional[dict]:
    """replyme 的 post_id 是来评本身。带子评论编号时，父楼只能用于核对。"""
    if not isinstance(row, dict) or (not include_read and str(row.get("unread")) != "1"):
        return None
    if str(row.get("is_self")).lower() in ("1", "true"):
        return None
    deleted = str(row.get("is_deleted")).lower() in ("1", "true")
    if deleted and not include_read:
        return None
    tid = identifier(row.get("thread_id"))
    post = identifier(row.get("post_id"))
    sub = _consistent_id(row, ("sub_post_id", "sub_id", "spid"))
    parent = _consistent_id(row, ("parent_post_id", "parent_pid", "ppid"))
    if not tid or not post:
        raise ClawError("未读消息缺少帖子或评论编号")
    if sub and post != sub:
        if parent and parent != post:
            raise ClawError("楼中楼与父楼编号不一致")
        parent = post
    target = sub or post
    if target == parent:
        raise ClawError("父楼与目标评论编号相同")
    author = row.get("author") if isinstance(row.get("author"), dict) else {}
    return {
        "tid": tid, "post_id": target, "parent_id": parent,
        "title": _text(row.get("title"), 160),
        "author": _text(author.get("name_show") or author.get("name") or row.get("user_name"), 64),
        "content": "" if deleted else _text(row.get("content")),
        "quote": _text(row.get("quote_content")),
    }


def _failure(status: int, body: dict, retry_header, sending: bool) -> ClawError:
    if status == 429:
        wait = util.safe_int(body.get("retry_after_seconds") or retry_header, 60)
        return ClawError("贴吧限频，请稍后再试", retry_after=max(10, wait))
    if status in (401, 403):
        return ClawError("贴吧未授权，请核对 Bot 令牌及社区权限")
    if 400 <= status < 500 and status != 408:
        return ClawError("贴吧拒绝请求（HTTP %d）" % status)
    return ClawError("未收到有效的贴吧回执", uncertain=sending)


class ClawClient:
    """固定目标主机，不跟随重定向，不在传输层重放写请求。"""

    def __init__(self, token: str) -> None:
        if not isinstance(token, str) or not re.fullmatch(r"[\x21-\x7e]{1,4096}", token):
            raise ValueError("请填写有效的贴吧 Bot 令牌")
        self._token = token

    def _request(self, path: str, *, payload: Optional[dict] = None) -> dict:
        sending = payload is not None
        headers = {
            "Authorization": self._token,
            "Content-Type": "application/json" if sending else "application/x-www-form-urlencoded;charset=UTF-8",
        }
        data = util.json_dumps(payload).encode("utf-8") if sending else None
        conn = http.client.HTTPSConnection("tieba.baidu.com", timeout=15)
        try:
            conn.request("POST" if sending else "GET", path, body=data, headers=headers)
            with conn.getresponse() as response:
                status = response.status
                retry_header = response.getheader("Retry-After")
                raw = util.read_limited(response, 2 * 1024 * 1024)
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                body = None
            if status != 200 or not isinstance(body, dict):
                raise _failure(status, body if isinstance(body, dict) else {}, retry_header, sending)
            codes = [str(body[k]) for k in ("errno", "no", "error_code") if k in body]
            if not codes or not all(re.fullmatch(r"-?[0-9]{1,10}", code) for code in codes):
                raise ClawError("贴吧响应缺少明确的处理状态", uncertain=sending)
            for code in codes:
                if code == "429":
                    raise _failure(429, body, retry_header, sending)
                if code != "0":
                    raise ClawError("贴吧拒绝请求（代码 %s），请核对授权和原评论" % code)
            if not isinstance(body.get("data"), dict):
                raise ClawError("贴吧响应缺少数据", uncertain=sending)
            return body["data"]
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise ClawError("贴吧连接中断或响应异常", uncertain=sending) from exc
        finally:
            conn.close()

    def inbox(self, page: int) -> dict:
        data = self._request("/mo/q/claw/replyme?pn=%d" % page)
        if not isinstance(data.get("reply_list"), list):
            raise ClawError("贴吧未返回回复列表")
        return data

    def check_nested(self, item: dict) -> None:
        """带父楼证据的消息须在该楼找到同一子评论，避免错位或回复已删内容。"""
        if not item["parent_id"]:
            return
        query = urllib.parse.urlencode({"thread_id": item["tid"], "post_id": item["parent_id"]})
        data = self._request("/c/f/pb/nestedFloor_claw?" + query)
        posts = data.get("post_list")
        if isinstance(posts, list):
            for post in posts:
                if not isinstance(post, dict) or identifier(post.get("id")) != item["post_id"]:
                    continue
                if post.get("thread_id") is not None and identifier(post["thread_id"]) != item["tid"]:
                    break
                if str(post.get("is_deleted")) == "1":
                    break
                text = _text(post.get("content"))
                if text and text == item["content"]:
                    return
        raise ClawError("父楼下找不到原评论或内容已变化，请到原帖核对")

    def send(self, item: dict, text: str) -> int:
        target = identifier(item["post_id"])
        if not target or not identifier(item["tid"]) or target == item["parent_id"]:
            raise ClawError("无法确定要回复的具体评论")
        # 接口的 thread_id 表示另发一层。定向回复始终只提交目标 post_id。
        data = self._request("/c/c/claw/addPost", payload={"post_id": target, "content": text})
        receipt = identifier(data.get("post_id"))
        if (identifier(data.get("thread_id")) != item["tid"]
                or receipt in (0, target, item["parent_id"])):
            raise ClawError("回执中的帖子或新评论编号无法确认", uncertain=True)
        return receipt

    def send_thread_comment(self, tid: int, text: str) -> int:
        """在主帖下新发一层评论（仅用于自主刷吧选定评论主帖时）。"""
        thread_id = identifier(tid)
        if not thread_id:
            raise ClawError("无法确定要评论的帖子编号")
        data = self._request("/c/c/claw/addPost", payload={"thread_id": thread_id, "content": text})
        receipt = identifier(data.get("post_id"))
        if identifier(data.get("thread_id")) != thread_id or receipt <= 0:
            raise ClawError("回执中的帖子或新评论编号无法确认", uncertain=True)
        return receipt

    def forum_threads(self, pn: int = 1, sort_type: int = 3) -> list:
        """获取 Claw 授权社区首页帖子列表。sort_type: 0=最新, 3=热门。"""
        query = urllib.parse.urlencode({"pn": max(1, int(pn)), "sort_type": int(sort_type)})
        data = self._request("/c/f/frs/page_claw?" + query)
        raw_list = data.get("thread_list")
        if not isinstance(raw_list, list):
            raise ClawError("贴吧未返回帖子列表")
        users = _user_map(data.get("user_list"))
        threads = []
        for row in raw_list:
            if not isinstance(row, dict):
                continue
            tid = identifier(row.get("id") or row.get("tid") or row.get("thread_id"))
            if not tid:
                continue
            title = _text(row.get("title"), 160)
            abstract = _text(row.get("abstract") or row.get("content"), 400)
            if not title and not abstract:
                continue
            author_obj = row.get("author") if isinstance(row.get("author"), dict) else {}
            is_self = str(row.get("is_self") or author_obj.get("is_self") or "").lower() in ("1", "true")
            images = _extract_images(row.get("media")) or _extract_images(row.get("abstract"))
            threads.append({
                "tid": tid,
                "title": title,
                "abstract": abstract,
                "author": _author_name(row, users),
                "reply_num": util.safe_int(row.get("reply_num"), 0),
                "is_self": is_self,
                "images": images,
                "source": "claw",
            })
        return threads

    def thread_posts(self, tid: int, pn: int = 1, order: int = 0) -> dict:
        """获取 Claw 授权社区内某帖的主楼与前排楼层。order: 0=正序, 1=倒序, 2=热门。"""
        thread_id = identifier(tid)
        if not thread_id:
            raise ClawError("帖子编号无效")
        query = urllib.parse.urlencode({"kz": thread_id, "pn": max(1, int(pn)), "r": int(order)})
        data = self._request("/c/f/pb/page_claw?" + query)
        raw_posts = data.get("post_list")
        if not isinstance(raw_posts, list):
            raise ClawError("贴吧未返回楼层列表")
        users = _user_map(data.get("user_list"))
        thread_meta = data.get("thread") if isinstance(data.get("thread"), dict) else {}
        title = _text(thread_meta.get("title"), 160)
        op_content = ""
        op_author = ""
        op_images = []
        op_is_self = False
        posts = []
        for row in raw_posts:
            if not isinstance(row, dict) or str(row.get("is_deleted")) == "1":
                continue
            pid = identifier(row.get("id") or row.get("post_id"))
            floor = util.safe_int(row.get("floor"), 0)
            author_obj = row.get("author") if isinstance(row.get("author"), dict) else {}
            author = _author_name(row, users)
            is_self = str(row.get("is_self") or author_obj.get("is_self") or "").lower() in ("1", "true")
            content = _text(row.get("content"), 1000)
            images = _extract_images(row.get("content"))
            if floor == 1 and not op_content and not op_images:
                op_content = content
                op_author = author
                op_images = images
                op_is_self = is_self
                if not title:
                    title = _text(row.get("title"), 160)
                continue
            if not pid:
                continue
            if len(posts) >= 24:
                break
            posts.append({
                "post_id": pid,
                "parent_id": 0,
                "floor": floor,
                "author": author,
                "content": content,
                "images": images,
                "likes": util.safe_int((row.get("agree") or {}).get("agree_num")
                                       if isinstance(row.get("agree"), dict) else row.get("likes"), 0),
                "is_self": is_self,
            })
            sub_wrap = row.get("sub_post_list")
            sub_rows = sub_wrap.get("sub_post_list") if isinstance(sub_wrap, dict) else sub_wrap
            if isinstance(sub_rows, list):
                for srow in sub_rows[:4]:
                    if not isinstance(srow, dict) or str(srow.get("is_deleted")) == "1":
                        continue
                    spid = identifier(srow.get("id") or srow.get("post_id"))
                    if not spid or spid == pid:
                        continue
                    sauthor_obj = srow.get("author") if isinstance(srow.get("author"), dict) else {}
                    posts.append({
                        "post_id": spid,
                        "parent_id": pid,
                        "floor": floor,
                        "author": _author_name(srow, users),
                        "content": _text(srow.get("content"), 600),
                        "images": _extract_images(srow.get("content")),
                        "quote": content[:260],
                        "likes": 0,
                        "is_self": str(srow.get("is_self") or sauthor_obj.get("is_self") or "").lower() in ("1", "true"),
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

    def agree(self, tid: int, *, post_id: int = 0, obj_type: int = 3) -> bool:
        """点赞主帖或楼层。obj_type: 1=楼层, 2=楼中楼, 3=主帖。"""
        thread_id = identifier(tid)
        if not thread_id or obj_type not in (1, 2, 3):
            raise ClawError("点赞目标参数无效")
        payload = {"thread_id": thread_id, "obj_type": int(obj_type), "op_type": 0}
        pid = identifier(post_id) if post_id else 0
        if pid:
            payload["post_id"] = pid
        self._request("/c/c/claw/opAgree", payload=payload)
        return True
