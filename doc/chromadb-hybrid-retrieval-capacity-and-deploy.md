# ChromaDB 混合检索 容量评估与部署文档

> 适用范围：本项目 `common/vdb_util.py` 的混合检索链路（向量 + BM25 + RRF + 可选 rerank）
> 核心依赖：`chromadb`（嵌入式 PersistentClient）、`rank-bm25`、`jieba`、`portalocker`、远程 embedding API
> 部署形态：Flask 应用内嵌 Chroma，`gunicorn -w N --threads M`（默认 `-w 1 --threads 8`，支持多 worker）
> 数据基准：仓库内真实向量库样本 `common/vdb/332987902_q_desc_vdb`（130 chunks / 1024 维 / 3.7 MB）

---

## 1. 结论摘要

| 维度 | 结论 |
|------|------|
| **检索形态** | 嵌入式 Chroma（`PersistentClient` 直连本地 `chroma.sqlite3`），**无独立 Chroma 服务** |
| **混合检索组成** | dense 向量（Chroma cosine） + BM25 关键词（`rank_bm25` + `jieba`）→ RRF 融合 → 可选远端 rerank |
| **embedding 来源** | 当前为**远端 OpenAI 兼容 API**（`text-embedding-v3`，1024 维），非本地 |
| **单实例检索 QPS** | 保守 **5**，中性 **15**，乐观 **30**（无 rerank）；启用 rerank 大致减半 |
| **单实例并发检索** | **4~8**（`-w 1 --threads 8` 与 GIL 共同约束）；**多 worker 可线性扩展**（见 §6.1） |
| **舒适数据量** | **≤ 10 万 chunks**（磁盘 ~2.8 GB，查询内存 ~3~5 GB） |
| **单机上限（需调优）** | **~50 万 chunks**（磁盘 ~14 GB，内存 16~32 GB，BM25 重建分钟级） |
| **硬天花板** | **≥ 100 万 chunks**：嵌入式 Chroma + 内存级 BM25 不再适用，建议换 Chroma Server / Milvus |
| **主要瓶颈** | ① BM25 冷启动全量 `jieba` 分词 ② 多进程下 Chroma 写锁竞争（已用 `vdb_write_lock` 串行化） ③ `_bm25_cache` 常驻内存 |

> 一句话：当前实现是「**单机、嵌入式、读多写少**」的形态，适合**中小规模知识库（万~十万级 chunk）与中低并发检索**。读并发可通过 `gunicorn -w N` 多 worker 线性扩展（读路径无共享状态）；写入已用跨进程锁串行化，瓶颈在 BM25 常驻内存与 SQLite 单写者模型。

---

## 2. 现状架构

```
用户请求
   │
   ▼
Flask 应用（gunicorn -w 1 --threads 8）
   │
   ├─ search_txt() ──► hybrid_search()
   │                      ├─ ① search()   dense 向量检索（Chroma cosine）
   │                      ├─ ② _keyword_search()  BM25 关键词检索（rank_bm25 + jieba）
   │                      └─ ③ RRF 融合 ──► (可选) _rerank() 远端 rerank
   │
   ├─ 每次 search() 都新建：OpenAI/httpx 客户端 + chromadb.PersistentClient
   │
   ▼
本地磁盘 vdb 目录
   ├─ chroma.sqlite3        （向量 + 文本 + 元数据 + HNSW 索引）
   └─ <uuid>/               （HNSW segment 目录）
```

- **数据层**：每个知识库一个独立目录 `./vdb/vdb_idx_{uid}_{kb_id}/`，内含一个 collection `knowledge_base`（`hnsw:space=cosine`）。
- **索引层**：`process_vdb_file_task()` 后台线程每 5s 轮询，对新上传文件做解析 → 切分（`chunk_size=300 / overlap=80`）→ 远端 embedding → `collection.upsert`。
- **检索层**：`hybrid_search()` 同时走 dense + BM25，RRF 融合后取 `top_k`；配置了 rerank 时多召回 `top_k*3` 候选再精排。

### 2.1 关键实现位置

| 功能 | 位置 |
|------|------|
| 混合检索入口 | `common/vdb_util.py:726 hybrid_search` / `:783 search_txt` |
| BM25 构建/缓存 | `common/vdb_util.py:589 _get_or_build_bm25` |
| 中文分词 | `common/vdb_util.py:576 _tokenize`（`jieba`，缺失时降级为空白切分） |
| dense 检索 | `common/vdb_util.py:478 search` |
| rerank | `common/vdb_util.py:670 _rerank` |
| 索引构建 | `common/vdb_util.py:174 process_doc` / `:348 vector_file` |
| 检索调用方 | `common/bp_vdb.py:329`、`apps/chat2kb/app.py:212`、`apps/paper_review/paper_reviewer.py:954`、`common/docx_para_util.py:51` |

---

## 3. 容量评估

### 3.1 单次检索耗时构成（估算，未压测）

| 阶段 | 典型耗时 | 说明 |
|------|---------|------|
| 新建 Chroma/HTTP 客户端 + 取 collection | 50~200 ms | `search()` 每次都重建（`load_vdb`→`build_client`→`get_chroma_client`），大库时 HNSW 段可能重复加载 |
| 远端 embedding API | 100~300 ms | 当前 `text-embedding-v3` 远程调用，网络往返为主 |
| Chroma dense 查询 | 1~20 ms | 小库；大库/冷 HNSW 可达 100 ms+ |
| BM25 打分 | 数 ms（热） | 10 万 chunk 量级下 `get_scores` 为纯 Python O(N)，逐步增大 |
| **BM25 冷启动重建** | **秒~分钟级** | 首次检索或 `chroma.sqlite3` mtime 变化后，全量 `jieba` 分词 + 建索引，阻塞在请求线程 |
| rerank（可选） | 100~300 ms | 又一远端调用 |
| **合计（热）** | **~200~600 ms** | 无 rerank |
| **合计（热 + rerank）** | **~400~900 ms** | 启用 rerank |

### 3.2 吞吐 / 并发

```
单实例检索 QPS ≈ 并发线程数 ÷ 单次检索平均耗时
```

当前 `gunicorn -w 1 --threads 8`：检索链路中 embedding/rerank 是网络 I/O（可并发），但 `jieba` 分词、BM25 打分、Python 侧序列化受 GIL 串行。**有效并发 4~8**。

| 场景 | 保守 | 中性 | 乐观 |
|------|------|------|------|
| 无 rerank | 5 QPS | 15 QPS | 30 QPS |
| 有 rerank | 3 QPS | 8 QPS | 15 QPS |

> 口径说明：这里的「QPS」指**检索请求**（embedding + 检索 + 融合），不含下游 LLM 生成。对 `chat2kb` 这类问答应用，LLM 流式生成（数秒~数十秒）才是端到端大头，检索 20 QPS 已可支撑数十个同时在问的会话。

### 3.3 访问量规模建议（检索侧）

| 档位 | 检索并发 | 检索 QPS | 单实例是否够 | 说明 |
|------|---------|---------|------------|------|
| 入门 | ≤ 10 | ≤ 10 | ✅ | 默认 `-w 1 --threads 8` 即可 |
| 常规 | 10~30 | 10~20 | ✅（需调优） | 提升线程数/复用客户端 |
| 大 | 30+ | 20+ | ⚠️ 需多实例/换服务 | 见 §6 扩展方案 |

---

## 4. 数据量与磁盘 / 内存模型

### 4.1 磁盘

实测锚点：**130 chunks / 1024 维 → `chroma.sqlite3` 3.7 MB**，折合 **~28 KB/chunk**（含文本、元数据、1024 维 float32 向量、HNSW 图、SQLite 开销）。

```
磁盘 ≈ chunks × ~28 KB   （1024 维，chunk_size=300）
```

| chunks | 磁盘（估） |
|--------|-----------|
| 1 万 | ~0.3 GB |
| 10 万 | ~2.8 GB |
| 50 万 | ~14 GB |
| 100 万 | ~28 GB |

### 4.2 查询内存（常驻）

热查询时需要常驻两样东西：

1. **Chroma HNSW 向量/图**（约 8~16 KB/chunk）；
2. **BM25 全量文本 + `jieba` 分词 token**（Python 对象开销大，约 10~20 KB/chunk）。

```
查询常驻内存 ≈ chunks × (20~40) KB
```

| chunks | 查询内存（估） | 建议单机内存 |
|--------|--------------|------------|
| 1 万 | 0.5~1 GB | 4~8 GB |
| 10 万 | 3~5 GB | 16~32 GB |
| 50 万 | 15~25 GB | 32~64 GB |
| 100 万 | 30~50 GB | 不建议嵌入式 |

> 注意：`_bm25_cache`（`common/vdb_util.py:569`）是**进程级全局字典，永不主动淘汰**，每个知识库目录一份，会把该库全部文本 + 分词结果 + BM25 索引常驻内存。多知识库时内存按库线性叠加，需重点监控。

---

## 5. 瓶颈识别

| 环节 | 是否瓶颈 | 说明 |
|------|---------|------|
| Chroma HNSW dense 检索 | 否 | 小到中库毫秒级，本地 HNSW 是这套里最快的一环 |
| 远端 embedding API | **是（延迟大头）** | 每次查询一次网络往返，且是硬依赖；上游限流会直接穿透成空结果 |
| BM25 冷启动重建 | **是（长尾）** | 首次查询 / 库更新后，`jieba` 全量分词在请求线程内阻塞，大库秒~分钟级；已加预热缓解 |
| BM25 内存常驻 | **是（容量上限）** | `_bm25_cache` 已加 LRU 上限（默认 16 库、单库 50 万 chunk 不缓存） |
| 每次请求重建客户端 | 否（已优化） | 已改为 `get_http_client` / `get_cached_chroma_client` / collection 缓存复用 |
| 单进程 8 线程 | 可扩展 | 默认 `-w 1 --threads 8`；已支持 `-w N` 多 worker 线性扩展读并发 |
| SQLite 写入 | 需注意 | `upsert`/`delete` 已用 `vdb_write_lock` 跨进程串行化；仍是单写者模型，写极频繁慎用 |
| rerank API | 需注意 | 又一路远端调用，启用后延迟、QPS 约减半 |

### 5.1 代码级隐患（部署前需知）

1. ~~`rank-bm25` / `jieba` 不在根 `requirements.txt`~~ → **已修复**（连同 `portalocker` 一起纳入）。
2. ~~`_bm25_cache` 永不淘汰~~ → **已修复**（LRU + 单库 chunk 上限）。
3. ~~BM25 失效判定只看 `chroma.sqlite3` mtime~~ → **已修复**（改为写入路径显式 `invalidate_bm25`；原 mtime 方案会因打开 Chroma 触发 WAL 落盘而自失效）。
4. **embedding 维度写死在 collection 创建时**：换 embedding 模型（维度变化）会导致旧库查询报错，必须重建知识库。
5. **`os.system("unset ...proxy")` 只影响子进程**（`apps/chat2kb/app.py:39`），不影响当前进程的 `httpx`；内网 embedding 服务需通过 `NO_PROXY` 环境变量或 `httpx` 显式配置绕过代理。
6. ~~多进程部署时嵌入式 Chroma 有风险~~ → **已缓解**：写入用跨进程锁串行化（`vdb_write_lock`）+ 每文件 claim 锁防重复索引；读路径无共享状态，多 worker 安全。

---

## 6. 部署建议

### 6.1 部署形态选型

| 规模 | 推荐形态 | 内存 | 说明 |
|------|---------|------|------|
| ≤1 万 chunk / ≤10 并发检索 | 单实例 `-w 1 --threads 8` | 4~8 GB | 当前默认即可 |
| 1~10 万 chunk / 10~30 并发 | 单实例 `-w 2~4 --threads 8` | 16~32 GB | 多 worker 线性扩展读并发 |
| 10~50 万 chunk / 30+ 并发 | 多 worker + 分库，或 Chroma Server | 32~64 GB | 按库拆分；写串行化（`vdb_write_lock`） |
| >50 万 chunk / 高并发 | 迁移 Milvus（项目已有 `common/mls_util.py`） | 集群 | 内置 BM25/sparse + WeightedRanker，可水平扩展 |

> **多 worker 说明**：读路径（检索）无共享状态，`gunicorn -w N` 可近似线性提升并发。写路径（索引/删除）已用跨进程文件锁（`vdb_write_lock`）与每文件 claim 锁串行化，避免 SQLite 写锁竞争与重复索引。**读多写少场景安全**；写极频繁时仍建议独立索引进程。

### 6.2 单实例推荐配置（当前架构的舒适区）

| 项目 | 配置 |
|------|------|
| CPU | 4~8 核（检索 I/O 密集；BM25 冷启动时 CPU 密集） |
| 内存 | 16 GB（对应 ≤10 万 chunk；见 §4.2 换算） |
| 磁盘 | 数据盘 SSD，≥ 2× 库大小（预留备份/重建） |
| 进程 | `gunicorn -w 1 --threads 8`（起步）；并发上去用 `-w 2~4` |
| 依赖 | `rank-bm25`、`jieba`、`portalocker` 已纳入 `requirements.txt` |
| embedding | 远端 OpenAI 兼容 API（当前 `text-embedding-v3`，1024 维） |

### 6.3 启动命令

```sh
# 激活虚拟环境
source ~/workspace/llm_py_env/bin/activate

# 安装检索必需依赖（已纳入根 requirements.txt，正常 pip install -r requirements.txt 即可）

# 单 worker 起步（默认）
gunicorn --certfile ./common/cert/srv.crt --keyfile ./common/cert/srv.key \
  --timeout 240 -w 1 --threads 8 -b 0.0.0.0:19000 apps.chat2kb.app:app

# 多 worker 提升读并发（写路径已用 vdb_write_lock 串行化）
GUNICORN_WORKERS=4 GUNICORN_THREADS=8 APP_NAME=chat2kb /bin/bash common/boot.sh

# 或直接
gunicorn --certfile ./common/cert/srv.crt --keyfile ./common/cert/srv.key \
  --timeout 240 -w 4 --threads 8 -b 0.0.0.0:19000 apps.chat2kb.app:app
```

> `common/boot.sh` / `common/start.sh` / `common/entrypoint.sh` 均已支持 `GUNICORN_WORKERS`、`GUNICORN_THREADS`（`boot.sh` 额外支持 `GUNICORN_TIMEOUT`）环境变量，未设置时保持原默认值（`-w 1 --threads 8`）。

### 6.3.1 多 worker 注意事项

1. **读路径安全**：检索无共享写状态，多 worker 各自维护进程内缓存（BM25、collection、HTTP 客户端），互不影响。
2. **写路径已串行化**：`vdb_write_lock()`（`common/vdb_util.py`）用 `portalocker` 对同一知识库的 upsert/delete 加跨进程文件锁；`bp_vdb.process_doc()` 对每个待处理文件加 claim 锁，避免多 worker 重复索引同一文件。
3. **缓存失效是本地的**：`invalidate_bm25` / `invalidate_collection` 只清当前进程缓存。A worker 写入后，B worker 的缓存要等下次检索命中时按需重建（BM25 无 mtime 判定，见下）。**对于检索结果一致性要求严格的场景**，建议写后短暂延迟或重启 worker；当前默认依赖「每个 worker 首次检索该库时重建」。
4. **嵌入式 Chroma 的写锁本质仍是 SQLite 单写者**：写串行化后安全，但吞吐上限仍是「单写者」，写极频繁时用独立索引进程或迁移 Milvus。

### 6.4 `cfg.yml` 关键配置

```yaml
api:
  # embedding（dense 向量化，检索硬依赖）
  embedding_api_uri: https://dashscope.aliyuncs.com/compatible-mode/v1
  embedding_api_key: sk-xxxx
  embedding_model_name: text-embedding-v3     # 1024 维；换模型需重建知识库

  # rerank（可选；配置了 uri + model_name 即自动启用）
  # rerank_api_uri: http://127.0.0.1:19000/rerank
  # rerank_api_key: sk-xxxx
  # rerank_model_name: bge-reranker-v2-m3
```

- **不配置 rerank**：混合检索退化为「向量 + BM25 → RRF」，无第三路远端调用，QPS 更高。
- **配置 rerank**：`hybrid_search` 会多召回 `top_k*3` 候选再精排，精度↑、延迟↑、QPS↓。

### 6.5 数据目录

```
./vdb/
  └── vdb_idx_{uid}_{kb_id}/
        ├── chroma.sqlite3
        └── <segment-uuid>/
```

- 每个知识库一个目录，一个 `knowledge_base` collection。
- 备份：直接 `cp -a` 整个 `vdb_idx_*` 目录（离线或低写入窗口）。
- 恢复：停服后回拷目录即可（Chroma 为本地文件，无额外恢复流程）。

### 6.6 环境变量

```sh
# 内网 embedding/rerank 服务绕过代理
export NO_PROXY="127.0.0.1,localhost,<内网embedding主机>"
export no_proxy="$NO_PROXY"
```

---

## 7. 优化清单（✅ 已全部落地）

| 优先级 | 优化项 | 位置 | 状态 |
|--------|--------|------|------|
| P0 | 补装 `rank-bm25`、`jieba`、`portalocker` 并纳入 `requirements.txt` | `requirements.txt` | ✅ 已落地 |
| P0 | 复用 Chroma/HTTP 客户端（`get_http_client`/`get_cached_chroma_client`/collection 缓存） | `common/vdb_util.py` | ✅ 已落地 |
| P1 | BM25 预热（`prewarm_bm25`，索引完成后后台构建） | `common/vdb_util.py` / `common/bp_vdb.py` | ✅ 已落地 |
| P1 | `_bm25_cache` 加 LRU/容量上限（`_BM25_CACHE_MAX=16`、单库 chunk 上限） | `common/vdb_util.py` | ✅ 已落地 |
| P1 | BM25 按 source 过滤（`_keyword_search_by_source`） | `common/vdb_util.py` | ✅ 已落地 |
| P2 | 索引与检索分离（claim 锁防多 worker 重复索引） | `common/bp_vdb.py` | ✅ 已落地 |
| P2 | 多进程 `-w N`（`vdb_write_lock` 跨进程写锁 + `GUNICORN_WORKERS` 环境变量） | `common/vdb_util.py` / `common/boot.sh` 等 | ✅ 已落地 |

---

## 8. 监控与验证

| 指标 | 来源 | 用途 |
|------|------|------|
| 检索耗时 `hybrid_search` 日志 | 应用日志 | 校准单次检索延迟 |
| `bm25_building_index` 日志频次 | 应用日志 | 发现 BM25 频繁重建 |
| `bm25_cache_hit` vs `bm25_building_index` | debug 日志 | 确认缓存命中率 |
| 进程 RSS | 系统监控 | 校验 BM25/Chroma 常驻内存余量 |
| embedding/rerank 上游 429/超时 | 错误日志 | 发现上游限流 |
| `chroma.sqlite3` 大小 | 磁盘监控 | 数据量增长趋势 |

**冒烟验证**：

```sh
# 检索接口（chat2kb 侧）
curl -k -X POST https://127.0.0.1:19002/vdb/search \
  -H 'Content-Type: application/json' \
  -d '{"search_input":"安检率怎么样？","uid":1,"kb_id":1,"t":"<token>"}'

# 或直接调用底层函数
python -c "from common.vdb_util import test_search_txt; test_search_txt()"
```

---

## 9. 附录：关键假设

- 未做正式压测，QPS/延迟为**基于代码路径 + 130-chunk 实测样本的估算**，上生产前请按 §8 压测校准。
- 单次远程 embedding 往返 100~300 ms（网络 + 服务），rerank 另算一路。
- `jieba` 全量分词的吞吐按 CPU 与文本量波动，10 万 chunk 级冷启动预计**秒~分钟级**。
- embedding 维度 1024（`text-embedding-v3`），磁盘/内存系数随维度线性缩放。
- Chroma 为**嵌入式 PersistentClient**，无独立服务、无鉴权、无集群；水平扩展需自行解决共享/复制与写锁问题。
- 项目内已有 Milvus 版混合检索（`common/mls_util.py`，`pymilvus` 已入依赖），数据量/并发达到上限时是更平滑的升级路径。
