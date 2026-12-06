import os
import json
import tempfile

import yaml

os.environ["NO_PROXY"] = "*"

# 使用临时配置文件，避免覆盖项目根目录的 cfg.yml
tmpdir = tempfile.mkdtemp()
cfg_path = os.path.join(tmpdir, "cfg.yml")
os.environ["VDB_API_CONFIG"] = cfg_path

cfg = {
    "sys": {"name": "VDB Hybrid Search API", "auth": True},
    "auth": {"api_keys": [{"key": "sk-test-key", "kbs": ["*"]}]},
    "api": {
        "embedding_api_uri": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "embedding_api_key": "sk-x",
        "embedding_model_name": "text-embedding-v3",
        "default_top_k": 3,
        "default_score_threshold": 0.1,
        "max_top_k": 50,
        "sanitize_source": True,
        "rate_limit_per_minute": 0,
    },
    "vdb": {"root": "./common/vdb", "kbs": {"my_kb": "332987902_q_desc_vdb"}},
}
with open(cfg_path, "w") as f:
    yaml.safe_dump(cfg, f, allow_unicode=True)

import common.vdb_util as vu


def fake_hybrid(q, vdb_dir, thr, llm_cfg, top_k=3, rerank_enabled=False):
    return [{"id": "c0", "content": "片段A", "score": 0.9,
             "metadata": {"source": "/srv/docs/a.docx"}}]


def fake_search_txt(q, vdb_dir, thr, llm_cfg, top_k=3, rerank_enabled=False):
    return "片段A\n片段B\n"


vu.hybrid_search = fake_hybrid
vu.search_txt = fake_search_txt

import apps.vdb_api.app as va
from fastapi.testclient import TestClient

client = TestClient(va.app)

r = client.get("/health")
print("health:", r.status_code, r.json())

r = client.post("/v1/search", json={"query": "测试", "kb": "my_kb", "top_k": 3},
                headers={"Authorization": "Bearer sk-test-key"})
print("search:", r.status_code, json.dumps(r.json(), ensure_ascii=False))

r = client.post("/v1/search/text", json={"query": "测试", "kb": "my_kb", "top_k": 3},
                headers={"Authorization": "Bearer sk-test-key"})
print("search_text:", r.status_code, json.dumps(r.json(), ensure_ascii=False))

r = client.post("/v1/search", json={"query": "测试", "kb": "my_kb"})
print("no-auth:", r.status_code)

r = client.post("/v1/search", json={"query": "测试", "kb": "other_kb"},
                headers={"Authorization": "Bearer sk-test-key"})
print("bad-kb:", r.status_code)
