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
