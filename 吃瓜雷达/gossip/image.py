#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""封面生图：接 OpenAI 兼容的 /images/generations。

不配置就退回本地 SVG 封面，报告页永远有图，不会白屏。
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import urllib.error
import urllib.request

from . import util

MAX_IMAGE_BYTES = 20 * 1024 * 1024


class ImageError(RuntimeError):
    pass


def config_of(db) -> dict:
    cfg = db.get_config("image", {}) or {}
    cfg.setdefault("enabled", bool(cfg.get("api_key")))
    cfg.setdefault("size", "1024x1024")
    cfg.setdefault("model", "gpt-image-1")
    return cfg


def configured(cfg: dict) -> bool:
    return bool(cfg.get("enabled") and cfg.get("api_key") and cfg.get("base_url"))


def generate_cover(cfg: dict, prompt: str, out_path: str) -> dict:
    if not configured(cfg):
        return {"ok": False, "error": "未配置生图 API"}
    api_key = str(cfg.get("api_key") or "").strip()
    secrets = [api_key] if api_key else ()
    url = util.api_endpoint(cfg["base_url"], "/images/generations")
    model = str(cfg.get("model") or "gpt-image-1").strip() or "gpt-image-1"
    payload = {
        "model": model,
        "prompt": prompt,
        "n": 1,
        "size": cfg.get("size") or "1024x1024",
    }
    if "response_format" in cfg:
        if cfg.get("response_format"):
            payload["response_format"] = cfg["response_format"]
    elif not model.startswith("gpt-image-"):
        payload["response_format"] = "b64_json"
    headers = {
        "content-type": "application/json",
        "authorization": util.sanitize_header("Bearer %s" % api_key),
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        _, _, raw_body = util.safe_urlopen(
            req,
            timeout=180,
            max_bytes=MAX_IMAGE_BYTES,
            allow_private=util.allow_private_base_urls(),
            allow_redirects=True,
            strip_auth_on_redirect=True,
        )
        data = json.loads(raw_body.decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = util.read_limited(exc, 4096).decode("utf-8", "replace")[:400]
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        raise ImageError(util.scrub_secrets("生图接口 HTTP %d：%s" % (exc.code, body), secrets))
    except (util.UrlSafetyError,) + util.HTTP_EXCEPTIONS + (ValueError,) as exc:
        raise ImageError(util.scrub_secrets("生图接口失败：%s" % exc, secrets))

    if not isinstance(data, dict):
        raise ImageError("生图接口返回格式异常")
    items = data.get("data")
    item = items[0] if isinstance(items, list) and items else None
    if not isinstance(item, dict):
        snippet = util.scrub_secrets(json.dumps(data, ensure_ascii=False)[:200], secrets)
        raise ImageError("生图接口没返回图片：%s" % snippet)

    blob = b""
    if item.get("b64_json"):
        raw_b64 = item["b64_json"]
        if not isinstance(raw_b64, str):
            raise ImageError("封面 base64 字段格式非法")
        cleaned_b64 = re.sub(r"\s+", "", raw_b64)
        try:
            blob = base64.b64decode(cleaned_b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ImageError("封面 base64 解码失败：%s" % exc)
    elif item.get("url"):
        img_url = str(item["url"]).strip()
        try:
            _, _, blob = util.safe_urlopen(
                img_url,
                timeout=90,
                max_bytes=MAX_IMAGE_BYTES,
                allow_private=False,
                allow_redirects=True,
                strip_auth_on_redirect=True,
            )
        except urllib.error.HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            raise ImageError("封面下载 HTTP %d" % exc.code)
        except (util.UrlSafetyError,) + util.HTTP_EXCEPTIONS + (ValueError,) as exc:
            raise ImageError(util.scrub_secrets("封面下载失败：%s" % exc, secrets))

    if not blob:
        snippet = util.scrub_secrets(json.dumps(data, ensure_ascii=False)[:200], secrets)
        raise ImageError("生图接口没返回图片：%s" % snippet)
    if not util.detect_image_mime(blob):
        raise ImageError("生图返回内容不是有效图片")

    util.atomic_write(out_path, blob)
    revised = item.get("revised_prompt", "")
    return {
        "ok": True,
        "path": out_path,
        "bytes": len(blob),
        "revised_prompt": revised if isinstance(revised, str) else "",
    }
