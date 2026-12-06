#!/bin/bash
# =============================================================================
# api-gate — Delivery: 导出 Docker 镜像 + 打包部署配置
#
# Usage:
#   ./deploy/delivery.sh
#
# 前置条件：已执行 ./deploy/build.sh all 构建出 api-gate:1.1 镜像。
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

APP="api-gate"
VERSION="1.1"
IMAGE="${APP}:${VERSION}"
TAR_BASENAME="${APP}.${VERSION}"

# 校验镜像存在
if ! docker image inspect "${IMAGE}" >/dev/null 2>&1; then
    echo "错误：Docker 镜像 ${IMAGE} 不存在"
    echo "请先执行 ./deploy/build.sh all 构建镜像"
    exit 1
fi

EXPORT_TS="$(date +%Y%m%d%H%M%S)"
TAR_FILE="${TAR_BASENAME}.${EXPORT_TS}.tar"
TAR_GZ_FILE="${TAR_FILE}.gz"

echo "=== [export] 清理历史 docker image 导出文件 ==="
find . -maxdepth 1 -type f -name "${TAR_BASENAME}.*.tar.gz" -delete -print || true
find . -maxdepth 1 -type f -name "${TAR_BASENAME}.*.tar" -delete -print || true

echo ""
echo "=== [export] docker save ${IMAGE} -> ${TAR_FILE} ==="
docker save "${IMAGE}" -o "${TAR_FILE}"
echo "  Exported: ${TAR_FILE}"
ls -lh "${TAR_FILE}"

echo ""
echo "=== [export] 生成 tar.gz ==="
gzip -f "${TAR_FILE}"
echo "  Compressed: ${TAR_GZ_FILE}"
ls -lh "${TAR_GZ_FILE}"

# ---- 打包部署配置（server 部署必需，不含 build.sh/Dockerfile） ----
DEPLOY_BASENAME="${APP}-deploy-config.${VERSION}"
DEPLOY_FILE="${DEPLOY_BASENAME}.${EXPORT_TS}.tar.gz"

echo ""
echo "=== [build-pkg] 清理历史部署包 (${APP}-deploy-config.*.tar.gz) ==="
find . -maxdepth 1 -type f -name "${APP}-deploy-config.*.tar.gz" -delete -print || true

echo "=== [build-pkg] tar -czf -> ${DEPLOY_FILE} ==="
tar -czf "${DEPLOY_FILE}" \
    deploy/deploy.sh \
    deploy/deploy-host.sh \
    deploy/test.sh \
    cfg.yml.template
ls -lh "${DEPLOY_FILE}"

echo ""
echo "============================================"
echo "  交付完成: ${IMAGE}"
echo "  镜像归档: ${TAR_GZ_FILE}"
echo "  部署包:   ${DEPLOY_FILE}"
echo "============================================"
