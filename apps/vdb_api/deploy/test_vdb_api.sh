#!/bin/bash
# Copyright (c) [2025] [liuyngchng@hotmail.com] - All rights reserved.
# 冒烟测试 vdb_api 端点
HOST=${1:-127.0.0.1}
PORT=${2:-19000}
API_KEY=${3:-sk-vdb-api-demo-key}
KB=${4:-my_kb}
BASE="http://${HOST}:${PORT}"

echo "== GET /health =="
curl -s "${BASE}/health"
echo
echo "== POST /v1/search =="
curl -s -X POST "${BASE}/v1/search" \
  -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" \
  -d "{\"query\":\"测试检索\",\"kb\":\"${KB}\",\"top_k\":3}"
echo
echo "== POST /v1/search/text =="
curl -s -X POST "${BASE}/v1/search/text" \
  -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" \
  -d "{\"query\":\"测试检索\",\"kb\":\"${KB}\",\"top_k\":3}"
echo
echo "== 无鉴权应返回 401 =="
curl -s -o /dev/null -w "HTTP %{http_code}\n" -X POST "${BASE}/v1/search" \
  -H "Content-Type: application/json" \
  -d "{\"query\":\"测试\",\"kb\":\"${KB}\"}"
