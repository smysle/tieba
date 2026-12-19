"""记忆向量嵌入与可选重排适配层：支持火山方舟多模态嵌入、OpenAI 兼容嵌入、本地 fastembed 与可选 Rerank。"""

from __future__ import annotations

import array
import math
import operator
import sys
import threading
import time
import urllib.parse
from typing import List, Optional, Sequence, Tuple

from . import llm, util


PRESETS = {
    "volcengine": {
        "type": "volcengine",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-embedding-vision-251215",
    },
    "siliconflow": {
        "type": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "BAAI/bge-m3",
    },
    "openai": {
        "type": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "text-embedding-3-small",
    },
    "qwen": {
        "type": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "text-embedding-v3",
    },
    "local": {
        "type": "local",
        "base_url": "",
        "model": "BAAI/bge-small-zh-v1.5",
    },
}

_LOCAL_LOCK = threading.Lock()
_LOCAL_CACHE = {}
_MIN_DIM = 16
_MAX_DIM = 4096
_LITTLE_ENDIAN = sys.byteorder == "little"


class EmbedError(RuntimeError):
    pass


def config_of(db) -> dict:
    cfg = dict((db.get_config("embedding", {}) if db else None) or {})
    kind = str(cfg.get("type") or "volcengine").strip().lower()
    if kind not in ("volcengine", "openai", "local"):
        kind = "volcengine"
    preset = PRESETS.get(kind, PRESETS["volcengine"])
    cfg["type"] = kind
    cfg.setdefault("base_url", preset["base_url"])
    cfg.setdefault("model", preset["model"])
    cfg.setdefault("rerank_url", "")
    cfg.setdefault("rerank_model", "")
    if "enabled" not in cfg:
        cfg["enabled"] = False
    return cfg


def configured(cfg: Optional[dict]) -> bool:
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return False
    kind = str(cfg.get("type") or "").strip().lower()
    if kind == "local":
        return True
    if kind not in ("volcengine", "openai"):
        return False
    base_url = str(cfg.get("base_url") or "").strip()
    if not base_url:
        return False
    if kind == "openai" and util.is_loopback_url(base_url):
        return True
    return bool(str(cfg.get("api_key") or "").strip())


def effective_for_bot(db) -> Optional[dict]:
    cfg = config_of(db)
    return cfg if configured(cfg) else None


def label_of(cfg: Optional[dict]) -> str:
    if not configured(cfg):
        return ""
    model = str(cfg.get("model") or "").strip()
    return model or str(cfg.get("type") or "")


def normalize_vector(values: Sequence[float]) -> Optional[array.array]:
    if not isinstance(values, (list, tuple, array.array)) or not _MIN_DIM <= len(values) <= _MAX_DIM:
        return None
    buf = array.array("f")
    norm_sq = 0.0
    for val in values:
        try:
            fval = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fval):
            return None
        buf.append(fval)
        norm_sq += fval * fval
    if norm_sq <= 0.0:
        return None
    inv = 1.0 / math.sqrt(norm_sq)
    return array.array("f", (x * inv for x in buf))


def pack_vector(values: Sequence[float]) -> Optional[bytes]:
    vec = normalize_vector(values)
    if not vec:
        return None
    if not _LITTLE_ENDIAN:
        vec.byteswap()
    return vec.tobytes()


def unpack_vector(blob) -> Optional[array.array]:
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) < _MIN_DIM * 4 or len(blob) % 4 != 0:
        return None
    vec = array.array("f")
    vec.frombytes(bytes(blob))
    if not _LITTLE_ENDIAN:
        vec.byteswap()
    return vec if _MIN_DIM <= len(vec) <= _MAX_DIM else None


def cosine(a: array.array, b: array.array) -> float:
    """输入均为已 L2 归一化的单位向量，点积即余弦相似度。"""
    if len(a) != len(b):
        return 0.0
    return float(sum(map(operator.mul, a, b)))


def _is_ark_multimodal(cfg: dict, base_url: str, model: str) -> bool:
    if str(cfg.get("type") or "").strip().lower() == "volcengine":
        return True
    low = base_url.lower().rstrip("/")
    if low.endswith("/embeddings/multimodal"):
        return True
    return llm.is_ark_url(base_url) and "vision" in model.lower()


def _embed_local(text: str, model_name: str) -> array.array:
    try:
        from fastembed import TextEmbedding  # type: ignore
    except ImportError as exc:
        raise EmbedError("未安装 fastembed（Python 3.10+ 可执行 pip install fastembed）") from exc
    name = model_name or PRESETS["local"]["model"]
    with _LOCAL_LOCK:
        engine = _LOCAL_CACHE.get(name)
        if engine is None:
            # 仅常驻当前使用的单个本地 ONNX 模型，避免切换模型后常驻多份权重造成内存膨胀。
            _LOCAL_CACHE.clear()
            engine = TextEmbedding(model_name=name)
            _LOCAL_CACHE[name] = engine
    try:
        raw = next(iter(engine.embed([text])))
        vec = normalize_vector(list(raw))
    except Exception as exc:
        raise EmbedError("本地 fastembed 向量化失败：%s" % util.scrub_secrets(str(exc))) from exc
    if not vec:
        raise EmbedError("本地 fastembed 返回了无效向量")
    return vec


def embed_text(text: str, cfg: dict, *, timeout: float = 25.0) -> array.array:
    """将单段文本编码为 L2 归一化单位向量。"""
    clean = str(text or "").strip()[:1200]
    if not clean:
        raise EmbedError("嵌入文本不能为空")
    if not configured(cfg):
        raise EmbedError("未启用记忆嵌入模型")
    kind = str(cfg.get("type") or "volcengine").strip().lower()
    model = str(cfg.get("model") or PRESETS.get(kind, PRESETS["openai"])["model"]).strip()
    if kind == "local":
        return _embed_local(clean, model)

    base_url = str(cfg.get("base_url") or PRESETS.get(kind, PRESETS["openai"])["base_url"]).strip()
    api_key = util.sanitize_header(cfg.get("api_key") or "")
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = "Bearer %s" % api_key

    try:
        if _is_ark_multimodal(cfg, base_url, model):
            url = util.api_endpoint(base_url, "/embeddings/multimodal")
            payload = {
                "model": model,
                "input": [{"type": "text", "text": clean}],
                "encoding_format": "float",
            }
            data = llm._http_json(url, payload, headers, timeout, secrets=[api_key])
            body = data.get("data")
            raw_vec = body.get("embedding") if isinstance(body, dict) else (
                body[0].get("embedding") if isinstance(body, list) and body and isinstance(body[0], dict) else None
            )
        else:
            url = util.api_endpoint(base_url, "/embeddings")
            payload = {"model": model, "input": clean, "encoding_format": "float"}
            data = llm._http_json(url, payload, headers, timeout, secrets=[api_key])
            items = data.get("data")
            raw_vec = items[0].get("embedding") if isinstance(items, list) and items and isinstance(items[0], dict) else None
    except llm.LlmError as exc:
        raise EmbedError(str(exc)) from exc

    vec = normalize_vector(raw_vec) if raw_vec is not None else None
    if not vec:
        raise EmbedError("嵌入接口返回向量结构异常")
    return vec


def _same_origin(url_a: str, url_b: str) -> bool:
    try:
        a = urllib.parse.urlsplit(str(url_a or "").strip())
        b = urllib.parse.urlsplit(str(url_b or "").strip())
    except ValueError:
        return False
    if not a.scheme or not a.hostname or not b.scheme or not b.hostname:
        return False
    return (a.scheme.lower() == b.scheme.lower()
            and a.hostname.lower() == b.hostname.lower()
            and a.port == b.port)


def rerank(query: str, docs: List[str], cfg: Optional[dict], *,
           top_n: int = 4, timeout: float = 15.0) -> Optional[List[Tuple[int, float]]]:
    """可选调用外部 /rerank 接口（如 SiliconFlow BGE-Reranker / Jina / Cohere）；未配置则返回 None。"""
    if not isinstance(cfg, dict) or not docs:
        return None
    rerank_url = str(cfg.get("rerank_url") or "").strip()
    rerank_model = str(cfg.get("rerank_model") or "").strip()
    if not rerank_url or not rerank_model:
        return None
    raw_key = cfg.get("rerank_api_key") or ""
    if not raw_key and _same_origin(rerank_url, cfg.get("base_url") or ""):
        raw_key = cfg.get("api_key") or ""
    api_key = util.sanitize_header(raw_key)
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = "Bearer %s" % api_key
    url = util.api_endpoint(rerank_url, "/rerank")
    payload = {
        "model": rerank_model,
        "query": str(query or "")[:400],
        "documents": [str(d)[:500] for d in docs[:20]],
        "top_n": max(1, min(int(top_n), len(docs))),
    }
    try:
        data = llm._http_json(url, payload, headers, timeout, secrets=[api_key])
    except llm.LlmError:
        return None
    results = data.get("results")
    if not isinstance(results, list):
        return None
    scored: List[Tuple[int, float]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        idx = item.get("index")
        score = item.get("relevance_score", item.get("score"))
        if isinstance(idx, int) and 0 <= idx < len(docs) and isinstance(score, (int, float)):
            scored.append((idx, float(score)))
    return scored or None


def test(db) -> dict:
    cfg = config_of(db)
    if not configured(cfg):
        return {"ok": False, "error": "请先勾选启用并填写记忆嵌入模型配置（如火山方舟 doubao-embedding-vision-251215）"}
    t0 = time.monotonic()
    try:
        vec = embed_text("贴吧记忆语义检索连通性测试", cfg, timeout=30.0)
        return {
            "ok": True,
            "dim": len(vec),
            "model": label_of(cfg),
            "ms": int((time.monotonic() - t0) * 1000),
        }
    except EmbedError as exc:
        return {
            "ok": False,
            "error": util.scrub_secrets(str(exc), [cfg.get("api_key") or ""]),
            "model": label_of(cfg),
        }
