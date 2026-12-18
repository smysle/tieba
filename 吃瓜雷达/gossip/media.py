#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图片下载、缓存、缩略图。

贴吧图片 URL 带 `tbpicau` 时效 token，抓到就下载；按 sha1 去重，原图 + 缩略图各存一份。
"""
from __future__ import annotations

import hashlib
import io
import os
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from typing import Callable, List, Optional, Tuple

from . import util

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_BYTES = 20 * 1024 * 1024
THUMB_WIDTH = 520
ALLOWED_HOSTS = ("baidu.com", "bdstatic.com", "bcebos.com", "bdimg.com")


class MediaError(RuntimeError):
    pass


def _ext_from_mime(mime: str, fallback: str = ".jpg") -> str:
    mime = (mime or "").lower()
    if "png" in mime:
        return ".png"
    if "webp" in mime:
        return ".webp"
    if "gif" in mime:
        return ".gif"
    return fallback


def _has_pillow() -> bool:
    try:
        from PIL import Image  # noqa: F401
        return True
    except ImportError:
        return False


class MediaStore:
    def __init__(self, db, root: str) -> None:
        self.db = db
        self.root = os.path.abspath(root)
        util.ensure_dir(os.path.join(self.root, "thumb"))
        lock = getattr(db, "media_lock", None)
        self._media_lock = lock if hasattr(lock, "__enter__") else nullcontext()

    def _media_exists(self, media_id: int) -> bool:
        get_media = getattr(self.db, "get_media", None)
        return get_media is None or get_media(media_id) is not None

    # ------------------------------------------------------------ 元数据登记
    def register_thread(self, tid: int) -> int:
        """把 floors.media_json 展开进 media 表（只登记，不下载）。"""
        transaction = getattr(self.db, "atomic", nullcontext)()
        with transaction if hasattr(transaction, "__enter__") else nullcontext():
            get_thread = getattr(self.db, "get_thread", None)
            if get_thread is not None and get_thread(tid) is None:
                return 0
            rows = self._thread_media_rows(tid)
            return self.db.add_media(rows) if rows else 0

    def _thread_media_rows(self, tid: int) -> List[dict]:
        rows = []
        for floor in self.db.floors_with_media(tid):
            items = util.json_loads(floor.get("media_json"), []) or []
            for item in items:
                if not isinstance(item, dict) or not item.get("url"):
                    continue
                rows.append({
                    "tid": tid,
                    "floor": floor.get("floor") or 0,
                    "sub_id": floor.get("sub_id") or 0,
                    "pid": floor.get("pid") or 0,
                    "pic_id": item.get("pic_id") or "",
                    "url": item.get("url") or "",
                    "origin_url": item.get("origin_url") or "",
                    "width": item.get("width") or 0,
                    "height": item.get("height") or 0,
                })
        return rows

    # ---------------------------------------------------------------- 缩略图
    def _make_thumb(self, path: str, sha1: str) -> Tuple[str, int, int]:
        thumb_path = os.path.join(self.root, "thumb", sha1 + ".jpg")
        width = height = 0
        try:
            from PIL import Image
            with Image.open(path) as img:
                width, height = img.size
                if not os.path.isfile(thumb_path):
                    rgb = img.convert("RGB")
                    if rgb.width > THUMB_WIDTH:
                        ratio = THUMB_WIDTH / float(rgb.width)
                        rgb = rgb.resize((THUMB_WIDTH, max(1, int(rgb.height * ratio))))
                    buf = io.BytesIO()
                    rgb.save(buf, "JPEG", quality=82)
                    util.atomic_write(thumb_path, buf.getvalue())
            return thumb_path, width, height
        except Exception:
            return (thumb_path if os.path.isfile(thumb_path) else ""), width, height

    # ---------------------------------------------------------------- 下载
    def _fetch(self, url: str, referer: str = "https://tieba.baidu.com/") -> Tuple[bytes, str]:
        headers = {
            "User-Agent": UA,
            "Referer": util.sanitize_header(referer),
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            _, _, data = util.safe_urlopen(
                req,
                timeout=25,
                max_bytes=MAX_BYTES,
                allow_private=False,
                allowed_hosts=ALLOWED_HOSTS,
                allow_redirects=True,
                strip_auth_on_redirect=True,
            )
        except urllib.error.HTTPError as exc:
            try:
                raise MediaError("图片 HTTP %d" % exc.code) from exc
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except (util.UrlSafetyError,) + util.HTTP_EXCEPTIONS + (ValueError,) as exc:
            raise MediaError("图片下载失败：%s" % exc)
        if not data:
            raise MediaError("图片为空")
        detected = util.detect_image_mime(data)
        if not detected:
            raise MediaError("非有效图片内容")
        return data, detected

    def download(self, row: dict, force: bool = False) -> dict:
        media_id = int(row["id"])
        if (
            not force
            and row.get("status") in ("downloaded", "done")
            and row.get("path")
            and os.path.isfile(row["path"])
        ):
            return row
        urls = list(dict.fromkeys(u for u in (row.get("origin_url"), row.get("url")) if u))
        if not urls:
            raise MediaError("没有图片地址")
        last_error = ""
        data = b""
        mime = ""
        for url in urls:
            try:
                data, mime = self._fetch(url, referer="https://tieba.baidu.com/p/%s" % row["tid"])
                break
            except MediaError as exc:
                last_error = str(exc)
        if not data:
            self.db.update_media(media_id, status="error", error=last_error[:300])
            raise MediaError(last_error or "下载失败")

        sha1 = hashlib.sha1(data).hexdigest()
        ext = _ext_from_mime(mime)
        folder = os.path.join(self.root, sha1[:2])
        path = os.path.join(folder, sha1 + ext)
        # 网络请求在锁外执行。落盘和登记引用与删帖回收共用同一把锁。
        with self._media_lock:
            if not self._media_exists(media_id):
                raise MediaError("下载期间媒体记录已删除")
            util.ensure_dir(folder)
            if not os.path.isfile(path):
                util.atomic_write(path, data)
            thumb_path, pil_w, pil_h = self._make_thumb(path, sha1)
            width = pil_w or util.safe_int(row.get("width"), 0)
            height = pil_h or util.safe_int(row.get("height"), 0)
            self.db.update_media(
                media_id, path=path, thumb=thumb_path, sha1=sha1, mime=mime,
                width=width, height=height, bytes=len(data), status="downloaded", error="",
            )
        out = dict(row)
        out.update({
            "path": path,
            "thumb": thumb_path,
            "sha1": sha1,
            "mime": mime,
            "bytes": len(data),
            "status": "downloaded",
            "width": width,
            "height": height,
            "error": "",
        })
        return out

    def download_pending(self, tid: int, limit: int = 40,
                         log: Optional[Callable[[str], None]] = None) -> dict:
        rows = self.db.media_rows(tid, status="new", limit=limit)
        if rows:
            done = failed = 0
            for row in rows:
                try:
                    self.download(row)
                    done += 1
                    if log:
                        log("图片 %d/%d 下载完成" % (done, len(rows)))
                except MediaError as exc:
                    failed += 1
                    if log:
                        log("图片失败：%s" % exc)
                time.sleep(0.15)
            return {"downloaded": done, "failed": failed, "total": len(rows)}

        if not _has_pillow():
            return {"downloaded": 0, "failed": 0, "total": 0}

        # Pillow 可用时，仅从本地已有原图补生缩略图，绝不重走网络下载
        local_rows: List[dict] = [
            r for r in self.db.media_rows(tid, status="downloaded", limit=500)
            if not r.get("thumb") and r.get("path") and os.path.isfile(r["path"])
        ][:limit]
        done = failed = 0
        for row in local_rows:
            path = row["path"]
            sha1 = row.get("sha1") or ""
            if not sha1:
                try:
                    with open(path, "rb") as fh:
                        sha1 = hashlib.sha1(fh.read()).hexdigest()
                except OSError:
                    failed += 1
                    continue
            with self._media_lock:
                if not self._media_exists(int(row["id"])):
                    failed += 1
                    continue
                thumb_path, pil_w, pil_h = self._make_thumb(path, sha1)
                if thumb_path:
                    self.db.update_media(
                        int(row["id"]),
                        thumb=thumb_path,
                        sha1=sha1,
                        width=pil_w or util.safe_int(row.get("width"), 0),
                        height=pil_h or util.safe_int(row.get("height"), 0),
                    )
            if thumb_path:
                done += 1
                if log:
                    log("缩略图 %d/%d 生成完成" % (done, len(local_rows)))
            else:
                failed += 1
        return {"downloaded": done, "failed": failed, "total": len(local_rows)}
