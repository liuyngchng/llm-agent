#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) [2025] [liuyngchng@hotmail.com] - All rights reserved.
"""
向量混合检索 API 服务（对外）

基于 common/vdb_util 的 hybrid_search（dense 向量 + BM25 + RRF + 可选 rerank），
以 API Key 鉴权的方式将检索能力暴露给其他系统。

安全设计：
- 静态 API Key（Bearer）鉴权，多个 key 各自限定可访问的知识库集合。
- 调用方只传逻辑知识库名（kb），由服务端映射到物理目录，禁止传路径（防路径穿越）。
- 结果中的 source 元数据做脱敏（只保留文件名，去掉服务器绝对路径）。
- 简单的进程内限流（per API Key，每分钟请求数）。

依赖：fastapi / uvicorn / pydantic / openai / httpx / chromadb / jieba / rank-bm25 / portalocker
启动：见 apps/vdb_api/deploy/deploy_vdb_api.sh 或 common/boot.sh（APP_NAME=vdb_api）
"""
import logging.config
import os
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from common.sys_init import init_yml_cfg
from common.vdb_util import hybrid_search, search_txt

log_config_path = 'logging.conf'
if os.path.exists(log_config_path):
    logging.config.fileConfig(log_config_path, encoding="utf-8")
else:
    from common.const import LOG_FORMATTER
    logging.basicConfig(level=logging.INFO, format=LOG_FORMATTER, force=True)
logger = logging.getLogger(__name__)

app = FastAPI(title="VDB Hybrid Search API", version="1.0.0")

security = HTTPBearer(auto_error=False)

# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------
my_cfg: Dict[str, Any] = init_yml_cfg(os.environ.get("VDB_API_CONFIG", "cfg.yml"))

_api_cfg = my_cfg.get("api", {})
_vdb_cfg = my_cfg.get("vdb", {})
_auth_cfg = my_cfg.get("auth", {})

EMBEDDING_CFG: Dict[str, Any] = {
    "embedding_api_uri": _api_cfg.get("embedding_api_uri", ""),
    "embedding_api_key": _api_cfg.get("embedding_api_key", ""),
    "embedding_model_name": _api_cfg.get("embedding_model_name", ""),
    "rerank_api_uri": _api_cfg.get("rerank_api_uri", ""),
    "rerank_api_key": _api_cfg.get("rerank_api_key", ""),
    "rerank_model_name": _api_cfg.get("rerank_model_name", ""),
}
# 仅当显式配置时才传，避免把 None 传给 RemoteChromaEmbedder（会在 len(text) > None 时报错）
if _api_cfg.get("embedding_max_input_length"):
    EMBEDDING_CFG["embedding_max_input_length"] = _api_cfg["embedding_max_input_length"]

DEFAULT_TOP_K: int = int(_api_cfg.get("default_top_k", 3))
DEFAULT_SCORE_THRESHOLD: float = float(_api_cfg.get("default_score_threshold", 0.1))
MAX_TOP_K: int = int(_api_cfg.get("max_top_k", 50))
RATE_LIMIT_PER_MINUTE: int = int(_api_cfg.get("rate_limit_per_minute", 0))

VDB_ROOT: str = _vdb_cfg.get("root", "./vdb")
VDB_ROOT_ABS: str = os.path.realpath(VDB_ROOT)
KB_MAP: Dict[str, str] = {str(k): str(v) for k, v in (_vdb_cfg.get("kbs", {}) or {}).items()}
SANITIZE_SOURCE: bool = bool(_api_cfg.get("sanitize_source", True))


def _build_key_to_kbs() -> Dict[str, set]:
    """构建 API Key -> 允许访问的知识库集合；"*" 表示全部。"""
    mapping: Dict[str, set] = {}
    keys_cfg = _auth_cfg.get("api_keys", []) or []
    for entry in keys_cfg:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key")
        kbs = entry.get("kbs", [])
        if not key:
            continue
        if kbs == "*" or kbs == ["*"]:
            mapping[str(key)] = set(KB_MAP.keys())
        else:
            mapping[str(key)] = {str(k) for k in (kbs or [])}
    return mapping


KEY_TO_KBS: Dict[str, set] = _build_key_to_kbs()
VALID_KEYS = set(KEY_TO_KBS.keys())


# ---------------------------------------------------------------------------
# 简单进程内限流（per API Key，滑动窗口）
# 注意：单进程内有效；-w N 多进程部署时各进程独立计数。
# ---------------------------------------------------------------------------
_rate_lock = threading.Lock()
_rate_buckets: Dict[str, deque] = {}


def _check_rate_limit(api_key: str) -> bool:
    if RATE_LIMIT_PER_MINUTE <= 0:
        return True
    now = time.time()
    window = 60.0
    with _rate_lock:
        bucket = _rate_buckets.setdefault(api_key, deque())
        while bucket and now - bucket[0] > window:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_PER_MINUTE:
            return False
        bucket.append(now)
        return True


# ---------------------------------------------------------------------------
# 请求/响应模型
# ---------------------------------------------------------------------------
class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=8192, description="检索查询文本")
    kb: str = Field(..., description="知识库逻辑名（服务端映射，非路径）")
    top_k: int = Field(DEFAULT_TOP_K, ge=1, le=MAX_TOP_K, description="返回结果数量")
    score_threshold: float = Field(DEFAULT_SCORE_THRESHOLD, ge=0.0, le=1.0,
                                   description="向量相似度阈值")
    rerank: bool = Field(False, description="是否启用 rerank 精排（需服务端已配置 rerank API）")


class SearchItem(BaseModel):
    id: str = ""
    content: str = ""
    score: float = 0.0
    metadata: Dict[str, Any] = {}


class SearchResponse(BaseModel):
    query: str
    kb: str
    rerank: bool = False
    results: List[SearchItem]


class SearchTextRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=8192)
    kb: str = Field(..., description="知识库逻辑名（服务端映射，非路径）")
    top_k: int = Field(DEFAULT_TOP_K, ge=1, le=MAX_TOP_K)
    score_threshold: float = Field(DEFAULT_SCORE_THRESHOLD, ge=0.0, le=1.0)
    rerank: bool = Field(False)


class SearchTextResponse(BaseModel):
    query: str
    kb: str
    rerank: bool = False
    content: str = ""


# ---------------------------------------------------------------------------
# 鉴权 / 限流 / 知识库解析
# ---------------------------------------------------------------------------
def _authenticate(credentials: Optional[HTTPAuthorizationCredentials]) -> str:
    if credentials is None:
        raise HTTPException(status_code=401, detail="missing API key",
                            headers={"WWW-Authenticate": "Bearer"})
    api_key = credentials.credentials
    if api_key not in VALID_KEYS:
        raise HTTPException(status_code=401, detail="invalid API key",
                            headers={"WWW-Authenticate": "Bearer"})
    return api_key


def _resolve_vdb_dir(kb: str, api_key: str) -> str:
    """逻辑 kb 名 -> 物理目录，并校验该 key 有权限访问。"""
    allowed = KEY_TO_KBS.get(api_key, set())
    if kb not in allowed:
        raise HTTPException(status_code=403, detail=f"access denied to kb '{kb}'")

    rel = KB_MAP.get(kb)
    if not rel:
        raise HTTPException(status_code=404, detail=f"unknown kb '{kb}'")

    vdb_dir = os.path.realpath(os.path.join(VDB_ROOT_ABS, rel))
    # 防御：确保解析后的路径仍在 vdb.root 之下（即便配置被误改也不会越界）
    if not (vdb_dir == VDB_ROOT_ABS or vdb_dir.startswith(VDB_ROOT_ABS + os.sep)):
        raise HTTPException(status_code=500, detail=f"kb '{kb}' maps outside vdb root")

    if not os.path.exists(os.path.join(vdb_dir, "chroma.sqlite3")):
        raise HTTPException(status_code=404, detail=f"kb '{kb}' has no index")
    return vdb_dir


def _rerank_enabled(requested: bool) -> bool:
    return requested and bool(EMBEDDING_CFG.get("rerank_api_uri")) and bool(
        EMBEDDING_CFG.get("rerank_model_name"))


def _sanitize_source(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not meta:
        return {}
    out = dict(meta)
    if SANITIZE_SOURCE and out.get("source"):
        out["source"] = os.path.basename(str(out["source"]))
    return out


def _normalize_result(doc: Dict[str, Any]) -> SearchItem:
    # hybrid_search 返回的合并文档：向量结果含 id/metadata/score，关键词结果含 content/score/source
    meta = doc.get("metadata")
    if meta is None and doc.get("source") == "keyword":
        meta = {}
    score = doc.get("rrf_score", doc.get("score", 0.0))
    return SearchItem(
        id=str(doc.get("id", "")),
        content=doc.get("content", ""),
        score=round(float(score), 6),
        metadata=_sanitize_source(meta),
    )


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------
@app.post("/v1/search", response_model=SearchResponse)
def v1_search(
        req: SearchRequest,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
):
    api_key = _authenticate(credentials)
    if not _check_rate_limit(api_key):
        raise HTTPException(status_code=429, detail="rate limit exceeded")

    vdb_dir = _resolve_vdb_dir(req.kb, api_key)
    rerank = _rerank_enabled(req.rerank)

    try:
        results = hybrid_search(
            req.query, vdb_dir, req.score_threshold, EMBEDDING_CFG, req.top_k,
            rerank_enabled=rerank,
        )
    except Exception as e:
        logger.exception(f"hybrid_search_err, kb={req.kb}, q={req.query[:50]}")
        raise HTTPException(status_code=500, detail=f"search failed: {e}")

    items = [_normalize_result(r) for r in results]
    logger.info(f"v1_search, kb={req.kb}, top_k={req.top_k}, rerank={rerank}, "
                f"hits={len(items)}, q={req.query[:50]}")
    return SearchResponse(query=req.query, kb=req.kb, rerank=rerank, results=items)


@app.post("/v1/search/text", response_model=SearchTextResponse)
def v1_search_text(
        req: SearchTextRequest,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
):
    api_key = _authenticate(credentials)
    if not _check_rate_limit(api_key):
        raise HTTPException(status_code=429, detail="rate limit exceeded")

    vdb_dir = _resolve_vdb_dir(req.kb, api_key)
    rerank = _rerank_enabled(req.rerank)

    try:
        content = search_txt(
            req.query, vdb_dir, req.score_threshold, EMBEDDING_CFG, req.top_k,
            rerank_enabled=rerank,
        )
    except Exception as e:
        logger.exception(f"search_txt_err, kb={req.kb}, q={req.query[:50]}")
        raise HTTPException(status_code=500, detail=f"search failed: {e}")

    logger.info(f"v1_search_text, kb={req.kb}, top_k={req.top_k}, rerank={rerank}, "
                f"chars={len(content)}, q={req.query[:50]}")
    return SearchTextResponse(query=req.query, kb=req.kb, rerank=rerank, content=content)


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "service": "vdb-hybrid-search",
        "kbs": sorted(KB_MAP.keys()),
        "embedding_model": EMBEDDING_CFG.get("embedding_model_name", ""),
        "rerank_enabled": bool(EMBEDDING_CFG.get("rerank_api_uri")),
    }


@app.get("/")
async def root():
    return {
        "message": "VDB Hybrid Search API",
        "version": "1.0.0",
        "endpoints": {
            "search": "/v1/search",
            "search_text": "/v1/search/text",
            "health": "/health",
        },
        "auth": "Bearer <api_key>",
    }


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("VDB_API_PORT", 19000))
    uvicorn.run(app, host="0.0.0.0", port=port)
