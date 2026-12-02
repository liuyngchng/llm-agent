#!/bin/bash
# =============================================================================
# api-gate — Build
#
# Usage:
#   ./deploy/build.sh            # build both binaries + Docker image
#   ./deploy/build.sh bin        # build binaries only (Linux + Windows, no Docker)
#
# Outputs:
#   api-gate-linux-amd64        static ELF — run directly or via Docker
#   api-gate-windows-amd64.exe  standalone .exe — copy to Windows and run
#   api-gate:1.1                Docker image (ubuntu:24.04)
#   api-gate.1.1.<timestamp>.tar.gz  exported Docker image archive
#
# To deploy the Docker container, use:  ./deploy/deploy.sh
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

APP="api-gate"
VERSION="1.1"
IMAGE="${APP}:${VERSION}"
BIN_LINUX="api-gate-linux-amd64"
BIN_WIN="api-gate-windows-amd64.exe"

MODE="${1:-all}"

# Docker image export file naming (api-gate.1.1.<timestamp>.tar / .tar.gz)
TAR_BASENAME="${APP}.${VERSION}"

# ---- Helper ----
usage() {
    echo "Usage: $0 [all|bin]"
    echo "  all   Build Linux + Windows binaries + Docker image (default)"
    echo "  bin   Build both binaries only (no Docker)"
    exit 1
}

# ---- Step: clean ----
do_clean() {
    echo "=== [clean] Removing previous binaries ==="
    rm -f "${BIN_LINUX}" "${BIN_WIN}"
    echo "  Done."
}

# ---- Step: build both binaries ----
do_binaries() {
    go env -w GOPROXY=https://goproxy.cn,direct

    # --- Linux ---
    echo "=== [1/2] Building static Linux ELF ==="
    CGO_ENABLED=0 \
    GOOS=linux \
    GOARCH=amd64 \
      go build \
        -trimpath \
        -ldflags="-s -w -extldflags '-static'" \
        -o "${BIN_LINUX}" \
        .

    echo "  Binary: ${BIN_LINUX}"
    file "${BIN_LINUX}"
    readelf -d "${BIN_LINUX}" 2>/dev/null | grep NEEDED \
        && echo "  ⚠ WARNING: has dynamic deps" \
        || echo "  ✓ Fully static"
    ls -lh "${BIN_LINUX}"

    # --- Windows ---
    echo ""
    echo "=== [2/2] Building Windows .exe ==="
    CGO_ENABLED=0 \
    GOOS=windows \
    GOARCH=amd64 \
      go build \
        -trimpath \
        -ldflags="-s -w -extldflags '-static'" \
        -o "${BIN_WIN}" \
        .

    echo "  Binary: ${BIN_WIN}"
    file "${BIN_WIN}"
    ls -lh "${BIN_WIN}"

    echo ""
    echo "  Deploy (no Docker needed):"
    echo "    Linux  : ./${BIN_LINUX} [-p PORT]"
    echo "    Windows: ${BIN_WIN} [PORT]"
}

# ---- Step: Docker image ----
do_docker() {
    # 清理根目录历史导出产物（docker build 前，避免大 tar 进入 build context）。
    # 只删根目录一层（-maxdepth 1），不影响 Dockerfile 需要的其他文件。
    echo "=== [docker] 清理根目录历史导出产物 (*.tar / *.tar.gz) ==="
    find . -maxdepth 1 -type f \( -name '*.tar' -o -name '*.tar.gz' \) -delete -print || true
    echo ""

    echo "=== [docker] Building Docker image ==="
    docker build --rm -f Dockerfile . -t "${IMAGE}"
    echo "  Image: ${IMAGE}"
    docker images | grep "${IMAGE}" --color=always || true
}

# ---- Step: export Docker image to tar + tar.gz ----
do_export() {
    EXPORT_TS="$(date +%Y%m%d%H%M%S)"

    local TAR_FILE="${TAR_BASENAME}.${EXPORT_TS}.tar"
    local TAR_GZ_FILE="${TAR_FILE}.gz"

    echo "=== [export] 清理历史 docker image 导出文件 ==="
    # 删除历史保存的 tar.gz 与 tar（含旧 timestamp），避免残留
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
}

# ---- Step: 打包部署配置（server 部署必需，不含 build.sh/Dockerfile） ----
do_deploy_pkg() {
    local DEPLOY_BASENAME="${APP}-deploy-config.${VERSION}"
    local DEPLOY_FILE="${DEPLOY_BASENAME}.${EXPORT_TS}.tar.gz"

    echo "=== [build-pkg] 清理历史部署包 (${APP}-deploy-config.*.tar.gz) ==="
    find . -maxdepth 1 -type f -name "${APP}-deploy-config.*.tar.gz" -delete -print || true

    echo "=== [build-pkg] tar -czf -> ${DEPLOY_FILE} ==="
    tar -czf "${DEPLOY_FILE}" \
        deploy/deploy.sh \
        deploy/deploy-host.sh \
        deploy/test.sh \
        cfg.yml.template
    ls -lh "${DEPLOY_FILE}"
}

# ---- Main ----
echo "============================================"
echo "  ${APP} — Build"
echo "  Project : ${PROJECT_DIR}"
echo "============================================"
echo ""

case "${MODE}" in
    all)
        do_clean
        do_binaries
        do_docker
        do_export
        do_deploy_pkg
        echo ""
        echo "============================================"
        echo "  Done."
        echo "    ELF    : ./${BIN_LINUX}"
        echo "    EXE    : ./${BIN_WIN}"
        echo "    Image  : ${IMAGE}"
        echo "    Archive: ./${TAR_BASENAME}.<timestamp>.tar.gz"
        echo "    部署包 : ./${APP}-deploy-config.${VERSION}.<timestamp>.tar.gz"
        echo "  Run './deploy/deploy.sh' to deploy."
        echo "============================================"
        ;;
    bin)
        do_clean
        do_binaries
        echo ""
        echo "============================================"
        echo "  Binaries ready:"
        echo "    Linux  : ./${BIN_LINUX}"
        echo "    Windows: ./${BIN_WIN}"
        echo "============================================"
        ;;
    *)
        usage
        ;;
esac