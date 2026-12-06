# VDB Hybrid Search API

对外暴露 `common/vdb_util` 的混合检索能力（dense 向量 + BM25 + RRF + 可选 rerank），
以 API Key 鉴权、独立部署，供其他系统通过 HTTP 调用。

## 能力

- 底层复用 `hybrid_search` / `search_txt`（见 `common/vdb_util.py`）
- API Key（Bearer）鉴权 + 每 key 知识库隔离
- 调用方只传逻辑 kb 名，服务端映射物理目录（防路径穿越）
- 结果 source 元数据脱敏（去掉服务器绝对路径）
- 简单进程内限流（per key，每分钟）

## 配置

```sh
cp cfg.yml.template cfg.yml
# 填写 embedding / rerank / auth.api_keys / vdb.kbs
```

关键配置：

```yaml
auth:
  api_keys:
    - key: sk-vdb-api-demo-key
      kbs: ["*"]                 # 允许访问的知识库；"*" 表示全部
api:
  embedding_api_uri: ...
  embedding_api_key: ...
  embedding_model_name: text-embedding-v3
  rerank_api_uri: ...            # 可选
  rerank_model_name: ...         # 可选
  default_top_k: 3
  default_score_threshold: 0.1
  max_top_k: 50
  sanitize_source: true
  rate_limit_per_minute: 0       # 0 不限流
vdb:
  root: ./vdb
  kbs:
    my_kb: vdb_idx_1_1           # 逻辑名 -> 相对 root 的目录
```

## 启动

```sh
# 本地开发
python -m apps.vdb_api.app          # 默认 19000

# gunicorn 多 worker（读并发线性扩展）
GUNICORN_WORKERS=4 APP_NAME=vdb_api /bin/bash common/boot.sh

# Docker（见 deploy/deploy_vdb_api.sh）
```

## API

鉴权：请求头 `Authorization: Bearer <api_key>`。

### POST /v1/search

结构化检索结果（含 score/metadata）。

```sh
curl -k -X POST https://127.0.0.1:19000/v1/search \
  -H "Authorization: Bearer sk-vdb-api-demo-key" \
  -H "Content-Type: application/json" \
  -d '{"query":"安检率怎么样？","kb":"my_kb","top_k":3,"score_threshold":0.1,"rerank":false}'
```

响应：

```json
{
  "query": "安检率怎么样？",
  "kb": "my_kb",
  "rerank": false,
  "results": [
    {"id": "xxx_chunk_0", "content": "...", "score": 0.016, "metadata": {"source": "xxx.docx"}}
  ]
}
```

### POST /v1/search/text

拼接后的上下文文本（用于直接喂给 LLM）。

```sh
curl -k -X POST https://127.0.0.1:19000/v1/search/text \
  -H "Authorization: Bearer sk-vdb-api-demo-key" \
  -H "Content-Type: application/json" \
  -d '{"query":"安检率怎么样？","kb":"my_kb","top_k":3}'
```

响应：

```json
{"query":"安检率怎么样？","kb":"my_kb","rerank":false,"content":"片段1\n片段2\n"}
```

### GET /health（无需鉴权）

```json
{"status":"healthy","service":"vdb-hybrid-search","kbs":["my_kb"],"embedding_model":"text-embedding-v3","rerank_enabled":false}
```

## 说明

- **限流**：`rate_limit_per_minute` 为进程内滑动窗口；`-w N` 多进程时各进程独立计数，如需严格全局限流，请在前面挂网关统一限流。
- **鉴权**：`auth.api_keys` 为静态列表，适合中小规模；大量租户建议接入数据库/网关统一鉴权。
- **嵌入维度**：换 embedding 模型（维度变化）需重建知识库（同现有 `common/vdb_util` 约束）。
