#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""大模型适配层：OpenAI 兼容 / Anthropic / 本地 CLI。

三种都能跑，配置在网页「设置」里填，也可以走环境变量。
没有配置时 summarize 会自动退回本地规则引擎，不会把页面卡死。
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Iterable, Optional, Tuple

from . import util

PRESETS = {
    "openai": {"type": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "deepseek": {"type": "openai", "base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    "volcengine": {"type": "openai", "base_url": "https://ark.cn-beijing.volces.com/api/v3",
                   "model": "deepseek-v4-1-flash-261214"},
    "moonshot": {"type": "openai", "base_url": "https://api.moonshot.cn/v1", "model": "moonshot-v1-32k"},
    "qwen": {"type": "openai",
             "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    "zhipu": {"type": "openai", "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash"},
    "siliconflow": {"type": "openai", "base_url": "https://api.siliconflow.cn/v1",
                    "model": "Qwen/Qwen2.5-72B-Instruct"},
    "anthropic": {"type": "anthropic", "base_url": "https://api.anthropic.com",
                  "model": "claude-3-5-sonnet-latest"},
    "cli": {"type": "cli", "base_url": "", "model": "claude-cli"},
}

ENV_KEYS = [
    ("OPENAI_API_KEY", "openai", "OPENAI_BASE_URL", "gpt-4o-mini"),
    ("DEEPSEEK_API_KEY", "deepseek", "DEEPSEEK_BASE_URL", "deepseek-chat"),
    ("ARK_API_KEY", "volcengine", "ARK_BASE_URL", "deepseek-v4-1-flash-261214"),
    ("MOONSHOT_API_KEY", "moonshot", None, "moonshot-v1-32k"),
    ("DASHSCOPE_API_KEY", "qwen", None, "qwen-plus"),
    ("ZHIPUAI_API_KEY", "zhipu", None, "glm-4-flash"),
    ("SILICONFLOW_API_KEY", "siliconflow", "SILICONFLOW_BASE_URL", "Qwen/Qwen2.5-72B-Instruct"),
    ("ANTHROPIC_API_KEY", "anthropic", "ANTHROPIC_BASE_URL", "claude-3-5-sonnet-latest"),
]

_HTTP_KINDS = frozenset({"openai", "anthropic"})
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 529})
_RETRY_BACKOFFS = (0.5, 1.5)
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_TRANSIENT_EXC_TYPES = (
    TimeoutError,
    socket.timeout,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    http.client.RemoteDisconnected,
    http.client.IncompleteRead,
)


class LlmError(RuntimeError):
    pass


def _sanitize_public_url(raw: str) -> str:
    """移除 URL 中的内嵌凭据、查询参数与片段，安全用于状态展示。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.netloc:
        return text.split("?", 1)[0].split("#", 1)[0]
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    netloc = host
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is not None:
        netloc = "%s:%d" % (host, port)
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _is_http_configured(kind: str, cfg: dict) -> bool:
    if kind not in _HTTP_KINDS:
        return False
    if str(cfg.get("api_key") or "").strip():
        return True
    if kind == "openai" and util.is_loopback_url(cfg.get("base_url") or ""):
        return True
    return False


def _resolve_temperature(cfg: dict, default: float = 0.8) -> float:
    raw = cfg.get("temperature")
    if raw is None or raw == "" or isinstance(raw, bool):
        return default
    return util.safe_float(raw, default)


def _anthropic_url(base_url: str) -> str:
    base = (base_url or PRESETS["anthropic"]["base_url"]).strip()
    path = urllib.parse.urlsplit(base).path.rstrip("/")
    return util.api_endpoint(base, "/messages" if path.endswith("/v1") else "/v1/messages")


def _openai_url(base_url: str) -> str:
    return util.api_endpoint(base_url or PRESETS["openai"]["base_url"], "/chat/completions")


def is_ark_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return False
    return host == "volces.com" or host.endswith(".volces.com")


def supports_ark_thinking(url: str, model: str) -> bool:
    if not is_ark_url(url):
        return False
    low = str(model or "").strip().lower()
    return any(tok in low for tok in ("deepseek", "doubao-seed", "glm-5", "kimi-k3", "qwen3", "coze"))


def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, _TRANSIENT_EXC_TYPES):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, _TRANSIENT_EXC_TYPES):
            return True
        low = str(reason or exc).lower()
        if any(tok in low for tok in ("timed out", "timeout", "connection reset", "temporarily unavailable")):
            return True
    return False


def from_env() -> Optional[dict]:
    for env_name, preset, base_env, model in ENV_KEYS:
        key = os.environ.get(env_name, "").strip()
        if not key:
            continue
        cfg = dict(PRESETS[preset])
        cfg["api_key"] = key
        if base_env and os.environ.get(base_env, "").strip():
            cfg["base_url"] = os.environ[base_env].strip()
        cfg["model"] = os.environ.get("GUA_MODEL", "").strip() or model
        cfg["source"] = "env:" + env_name
        return cfg
    return None


def resolve(db) -> dict:
    """配置优先级：网页设置 > 环境变量。"""
    cfg = db.get_config("llm") if db else None
    if isinstance(cfg, dict):
        kind = str(cfg.get("type") or "").strip().lower()
        if not cfg.get("enabled", True):
            return {"type": "none", "model": "", "source": "文本模型已停用"}
        if kind == "cli" and not cfg.get("command") and not util.cli_config_allowed():
            return {"type": "none", "model": "", "source": "本地 CLI 未启用"}
        if kind == "cli" or _is_http_configured(kind, cfg):
            out = dict(cfg)
            out["type"] = kind
            out.setdefault("source", "设置页")
            if kind == "cli" and not out.get("command"):
                out["command"] = ["claude", "-p"]
            if kind in _HTTP_KINDS:
                for field in ("base_url", "model"):
                    out[field] = out.get(field) or PRESETS[kind][field]
            return out
    env_cfg = from_env()
    if env_cfg:
        return env_cfg
    return {"type": "none", "model": "", "source": "未配置"}


def public_status(cfg: dict, cli_available: bool = False) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    kind = str(cfg.get("type") or "none").strip().lower()
    if not cfg.get("enabled", True):
        configured = False
    elif kind == "cli":
        configured = bool(cfg.get("enabled", True) and cli_available
                          and (cfg.get("command") or util.cli_config_allowed()))
    elif kind in _HTTP_KINDS:
        configured = _is_http_configured(kind, cfg)
    else:
        configured = False
    return {
        "configured": configured,
        "type": kind,
        "model": cfg.get("model") or "",
        "base_url": _sanitize_public_url(cfg.get("base_url") or ""),
        "key_hint": util.mask_secret(cfg.get("api_key") or ""),
        "source": cfg.get("source") or "",
        "presets": sorted(PRESETS.keys()),
    }


def cli_available(command) -> bool:
    if command is None or command == [] or (isinstance(command, str) and not command.strip()):
        if not util.cli_config_allowed():
            return False
        cmd = ["claude", "-p"]
    else:
        cmd = command
    try:
        tokens = util.validate_cli_command(cmd)
    except ValueError:
        return False
    exe = tokens[0]
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        return os.path.isfile(exe) and os.access(exe, os.X_OK)
    return bool(shutil.which(exe))


def _http_json(url: str, payload: dict, headers: Dict[str, str],
               timeout: float, secrets: Iterable[str] = ()) -> dict:
    secret_list = util.collect_header_secrets(headers, secrets)
    secret_list.extend(value for _, value in urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    clean_headers: Dict[str, str] = {"User-Agent": "GuatanRadar/1.0"}
    for key, value in (headers or {}).items():
        ck = util.sanitize_header(key)
        if ck:
            clean_headers[ck] = util.sanitize_header(value)

    data = json.dumps(payload).encode("utf-8")
    max_attempts = len(_RETRY_BACKOFFS) + 1
    body = ""
    for attempt in range(max_attempts):
        req = urllib.request.Request(url, data=data, headers=clean_headers, method="POST")
        try:
            status, _resp_headers, raw = util.safe_urlopen(
                req,
                timeout=timeout,
                max_bytes=_MAX_RESPONSE_BYTES,
                allow_private=util.allow_private_base_urls(),
                strip_auth_on_redirect=True,
            )
            if status >= 400:
                err_body = util.scrub_secrets(raw.decode("utf-8", "replace")[:600], secret_list)
                if status in _RETRYABLE_STATUSES and attempt < len(_RETRY_BACKOFFS):
                    time.sleep(_RETRY_BACKOFFS[attempt])
                    continue
                raise LlmError("模型接口 HTTP %d：%s" % (status, err_body))
            body = raw.decode("utf-8", "replace")
            break
        except util.UrlSafetyError as exc:
            raise LlmError("模型接口地址不安全：%s" % util.scrub_secrets(str(exc), secret_list))
        except urllib.error.HTTPError as exc:
            try:
                err_bytes = exc.read(4096) if hasattr(exc, "read") else b""
            except Exception:
                err_bytes = b""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            err_body = util.scrub_secrets(err_bytes.decode("utf-8", "replace")[:600], secret_list)
            if exc.code in _RETRYABLE_STATUSES and attempt < len(_RETRY_BACKOFFS):
                time.sleep(_RETRY_BACKOFFS[attempt])
                continue
            raise LlmError("模型接口 HTTP %d：%s" % (exc.code, err_body))
        except util.HTTP_EXCEPTIONS as exc:
            if _is_transient_error(exc) and attempt < len(_RETRY_BACKOFFS):
                time.sleep(_RETRY_BACKOFFS[attempt])
                continue
            reason = getattr(exc, "reason", None) if isinstance(exc, urllib.error.URLError) else exc
            raise LlmError("模型接口连不上：%s" % util.scrub_secrets(str(reason), secret_list))
        except ValueError as exc:
            raise LlmError("模型接口响应异常：%s" % util.scrub_secrets(str(exc), secret_list))

    try:
        parsed = json.loads(body)
    except ValueError:
        raise LlmError("模型接口返回非 JSON：%s" % util.scrub_secrets(body[:200], secret_list))
    if not isinstance(parsed, dict):
        raise LlmError("模型接口返回结构异常：%s" % util.scrub_secrets(body[:200], secret_list))
    return parsed


def chat(cfg: dict, system: str, user: str, max_tokens: int = 4000,
         timeout: float = 240.0, *, disable_thinking: bool = False,
         temperature: Optional[float] = None) -> Tuple[str, dict]:
    kind = str((cfg or {}).get("type") or "").strip().lower()
    model = (cfg or {}).get("model") or ""
    started = time.monotonic()

    if cfg and not cfg.get("enabled", True):
        raise LlmError("文本模型已停用")
    if kind == "cli":
        if not cfg.get("command") and not util.cli_config_allowed():
            raise LlmError("本地 CLI 未启用，请先在本机配置可信命令")
        raw_cmd = cfg.get("command") or ["claude", "-p"]
        try:
            command = util.validate_cli_command(raw_cmd)
        except ValueError as exc:
            raise LlmError("本地 CLI 配置非法：%s" % exc)
        exe = command[0]
        if os.path.sep not in exe and not (os.path.altsep and os.path.altsep in exe):
            resolved = shutil.which(exe)
            if not resolved:
                raise LlmError("未找到本地 CLI 可执行文件：%s" % exe)
            command = [resolved] + command[1:]
        elif not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
            raise LlmError("本地 CLI 不可执行：%s" % exe)
        prompt = "%s\n\n%s" % (system, user)
        try:
            proc = subprocess.run(
                command,
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={key: value for key, value in os.environ.items() if key != "TB_TOKEN"},
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise LlmError("本地 CLI 调用失败：%s" % util.scrub_secrets(str(exc)))
        text = (proc.stdout or "").strip()
        if proc.returncode != 0:
            err = (proc.stderr or "").strip() or text
            raise LlmError("本地 CLI 退出码 %d：%s" % (
                proc.returncode, util.scrub_secrets(err[:300])))
        if not text:
            raise LlmError("本地 CLI 没有返回内容")
        elapsed = time.monotonic() - started
        return text, {
            "provider": "cli",
            "model": model or "cli",
            "seconds": round(elapsed, 1),
            "ms": int(elapsed * 1000),
        }

    if kind == "anthropic":
        api_key = util.sanitize_header(cfg.get("api_key") or "")
        url = _anthropic_url(cfg.get("base_url") or "")
        headers = {
            "content-type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        temp = max(0.0, min(1.0, float(temperature))) if temperature is not None else _resolve_temperature(cfg, 0.8)
        payload = {
            "model": model or PRESETS["anthropic"]["model"],
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "temperature": temp,
        }
        data = _http_json(url, payload, headers, timeout, secrets=[api_key])
        parts = data.get("content")
        if not isinstance(parts, list):
            parts = []
        text = "".join(
            p.get("text", "") for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        ).strip()
        if not text:
            raise LlmError("Anthropic 返回为空：%s" % util.scrub_secrets(
                json.dumps(data, ensure_ascii=False)[:200], [api_key]))
        elapsed = time.monotonic() - started
        return text, {
            "provider": "anthropic",
            "model": payload["model"],
            "seconds": round(elapsed, 1),
            "ms": int(elapsed * 1000),
            "usage": data.get("usage") or {},
        }

    if kind == "openai":
        api_key = util.sanitize_header(cfg.get("api_key") or "")
        url = _openai_url(cfg.get("base_url") or "")
        headers = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = "Bearer %s" % api_key
        temp = max(0.0, min(1.5, float(temperature))) if temperature is not None else _resolve_temperature(cfg, 0.8)
        payload = {
            "model": model or PRESETS["openai"]["model"],
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": temp,
            "max_tokens": max_tokens,
        }
        if supports_ark_thinking(url, payload["model"]) and (disable_thinking or max_tokens <= 800):
            payload["thinking"] = {"type": "disabled"}
        data = _http_json(url, payload, headers, timeout, secrets=[api_key])
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmError("模型返回结构异常：%s" % util.scrub_secrets(
                json.dumps(data, ensure_ascii=False)[:300], [api_key]))
        first = choices[0]
        msg = first.get("message") if isinstance(first, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            text = "".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            ).strip()
        else:
            text = ""
        if not text:
            raise LlmError("模型返回内容为空：%s" % util.scrub_secrets(
                json.dumps(data, ensure_ascii=False)[:300], [api_key]))
        elapsed = time.monotonic() - started
        return text, {
            "provider": "openai",
            "model": payload["model"],
            "seconds": round(elapsed, 1),
            "ms": int(elapsed * 1000),
            "usage": data.get("usage") or {},
        }

    raise LlmError("没有可用的模型配置")


def test(db) -> dict:
    cfg = resolve(db)
    status = public_status(cfg, cli_available(cfg.get("command")))
    if not status["configured"]:
        return {"ok": False, "error": "还没配置模型：填 API Key，或把 type 设成 cli", "status": status}
    t0 = time.monotonic()
    try:
        text, meta = chat(cfg, "你是连通性测试助手。", "只回复四个字：瓜田就绪",
                          max_tokens=128, timeout=90)
        meta = dict(meta)
        meta["ms"] = int((time.monotonic() - t0) * 1000)
        return {"ok": True, "reply": text[:60], "meta": meta, "status": status}
    except LlmError as exc:
        return {
            "ok": False,
            "error": util.scrub_secrets(str(exc), [cfg.get("api_key") or ""]),
            "status": status,
        }
