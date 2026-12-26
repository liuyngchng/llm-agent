#!/bin/bash
# =============================================================================
# api-gate — Deploy (docker run only, no build)
#
# Usage:
#   ./deploy/deploy.sh
#
# Prerequisites:
#   Docker image api-gate:1.1 must already exist (built via ./deploy/build.sh)
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

APP="api-gate"
IMAGE="${APP}:1.1"
CONTAINER="${APP}"

HOST_CFG_DIR="${PROJECT_DIR}"
HOST_LOGS_DIR="${PROJECT_DIR}/logs"

# 自定义 llm_net 子网（可选）。
#   默认不指定 IP 段，由 Docker 自动分配（172.*）。
#   可通过环境变量 LLM_NET_SUBNET / LLM_NET_GATEWAY，或命令行参数 --subnet= / --gateway= 覆盖。
#   例：./deploy/deploy.sh --subnet=11.234.0.0/16 --gateway=11.234.0.1
LLM_NET_SUBNET="${LLM_NET_SUBNET:-}"
LLM_NET_GATEWAY="${LLM_NET_GATEWAY:-}"

usage() {
  cat <<'EOF'
用法: ./deploy/deploy.sh [--subnet=<网段>] [--gateway=<网关>]

说明:
  部署 api-gate 容器到 llm_net 网桥。
  网段默认由 Docker 自动分配（172.*）；如需固定网段，用 --subnet 指定。

参数（均可选）:
  --subnet=<网段>      llm_net 网桥子网，如 11.234.0.0/16
  --gateway=<网关>     llm_net 网桥网关，配合 --subnet 使用
  -h | --help          显示本帮助并退出

也支持环境变量:
  LLM_NET_SUBNET=11.234.0.0/16 LLM_NET_GATEWAY=11.234.0.1 ./deploy/deploy.sh

示例:
  ./deploy/deploy.sh
  ./deploy/deploy.sh --subnet=11.234.0.0/16 --gateway=11.234.0.1
EOF
}

# 从命令行参数中抽取 --subnet / --gateway，其余参数忽略（本脚本原本不接受位置参数）。
PARSED_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --subnet=*)  LLM_NET_SUBNET="${1#*=}" ;;
    --gateway=*) LLM_NET_GATEWAY="${1#*=}" ;;
    --subnet)    LLM_NET_SUBNET="${2:-}"; shift ;;
    --gateway)   LLM_NET_GATEWAY="${2:-}"; shift ;;
    -h|--help|help) usage; exit 0 ;;
    *)           PARSED_ARGS+=("$1") ;;
  esac
  shift
done
set -- "${PARSED_ARGS[@]}"

# gateway 依赖 subnet；只传 gateway 不传 subnet 时 Docker 会报错，这里提前拦截。
if [[ -z "$LLM_NET_SUBNET" && -n "$LLM_NET_GATEWAY" ]]; then
  echo "错误：指定了 --gateway 但未指定 --subnet，请同时提供 --subnet=..."
  exit 1
fi

echo "============================================"
echo "  ${APP} — Deploy"
echo "  Project : ${PROJECT_DIR}"
echo "============================================"
echo ""

# 检查 Docker 镜像是否存在
if ! docker images --format '{{.Repository}}:{{.Tag}}' | grep -q "^${IMAGE}$"; then
    echo "错误：Docker 镜像 ${IMAGE} 不存在"
    echo "请先执行 ./deploy/build.sh 构建镜像"
    exit 1
fi

echo "=== [deploy] Preparing host directories ==="
mkdir -p "${HOST_LOGS_DIR}"

# 检测配置文件，缺少则报错退出，不自动拷贝
if [ ! -f "${HOST_CFG_DIR}/cfg.yml" ]; then
    echo "错误：配置文件 ${HOST_CFG_DIR}/cfg.yml 不存在"
    echo "请参考 cfg.yml.template 手动创建该文件并填写 API 密钥后重新部署"
    exit 1
fi
# 从 cfg.yml 读取端口（默认 16001）
PORT=$(grep -E '^\s*port:' "${HOST_CFG_DIR}/cfg.yml" | head -1 | sed 's/.*:\s*//' | xargs)
PORT="${PORT:-16001}"
echo "  端口: ${PORT}"

echo "=== [deploy] 停止并删除旧容器 ==="
docker stop  "${CONTAINER}" 2>/dev/null || true
docker rm -f "${CONTAINER}" 2>/dev/null || true

echo "=== [deploy] 创建 docker 网络 ==="
CREATE_ARGS=(--driver bridge)
if [[ -n "$LLM_NET_SUBNET" ]]; then
  CREATE_ARGS+=(--subnet="$LLM_NET_SUBNET")
  [[ -n "$LLM_NET_GATEWAY" ]] && CREATE_ARGS+=(--gateway="$LLM_NET_GATEWAY")
fi

if docker network inspect llm_net >/dev/null 2>&1; then
    # 仅当显式指定 subnet 时才校验既有网段是否一致；未指定时直接复用既有网桥。
    if [[ -n "$LLM_NET_SUBNET" ]]; then
        current_subnet=$(docker network inspect llm_net --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}' 2>/dev/null)
        if [ "$current_subnet" != "$LLM_NET_SUBNET" ]; then
            echo "错误：检测到 llm_net 网桥 subnet 为 $current_subnet，需要重建为 $LLM_NET_SUBNET"
            echo "请先 docker rm -f 相关容器，然后 docker network rm llm_net，再重新部署"
            exit 1
        fi
    fi
else
    if [[ -n "$LLM_NET_SUBNET" ]]; then
        echo "创建 llm_net 网桥 (driver=bridge, subnet=$LLM_NET_SUBNET)"
    else
        echo "创建 llm_net 网桥 (driver=bridge, 使用 Docker 默认网段)"
    fi
    docker network create "${CREATE_ARGS[@]}" llm_net
fi

echo "=== [deploy] 启动容器 ==="
docker run -dit --name "${CONTAINER}" \
  --security-opt seccomp=unconfined \
  --network llm_net \
  -v "${HOST_CFG_DIR}/cfg.yml:/opt/app/cfg.yml" \
  -v "${HOST_LOGS_DIR}:/opt/app/logs" \
  -p ${PORT}:${PORT} \
  -e TZ=Asia/Shanghai \
  -e API_GATE_CONFIG=/opt/app/cfg.yml \
  "${IMAGE}"

echo "容器 ${CONTAINER} 已启动"
echo ""
echo "=== [deploy] llm_net 容器间互访地址 ==="
echo -e "  同网络其他容器可通过以下地址访问本容器：\033[31mhttp://${CONTAINER}:${PORT}\033[0m"
echo ""
docker ps -a | grep "${CONTAINER}" --color=always
echo ""
echo "部署完成"
docker logs -f "${CONTAINER}"