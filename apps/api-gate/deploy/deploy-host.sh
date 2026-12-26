#!/bin/bash
# =============================================================================
# api-gate — Deploy (docker run only, no build) — host 网络模式
#
# 与 deploy.sh 的区别：
#   deploy.sh      使用自定义网桥 llm_net（容器间通过容器名互访）
#   deploy-host.sh 使用宿主机网络 --network host（容器直接监听宿主机端口）
#
# 说明：
#   - host 模式仅在 Linux 上生效，Docker Desktop (Windows/macOS) 不支持。
#   - host 模式下端口无需 -p 映射，容器内监听的端口即宿主机端口。
#   - 其他容器/进程直接通过 http://<宿主机IP>:<PORT> 访问本服务。
#
# Usage:
#   ./deploy/deploy-host.sh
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

echo "============================================"
echo "  ${APP} — Deploy (host network)"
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
echo "  端口: ${PORT}（host 模式直接监听宿主机该端口）"

echo "=== [deploy] 停止并删除旧容器 ==="
docker stop  "${CONTAINER}" 2>/dev/null || true
docker rm -f "${CONTAINER}" 2>/dev/null || true

echo "=== [deploy] 启动容器（--network host） ==="
docker run -dit --name "${CONTAINER}" \
  --security-opt seccomp=unconfined \
  --network host \
  -v "${HOST_CFG_DIR}/cfg.yml:/opt/app/cfg.yml" \
  -v "${HOST_LOGS_DIR}:/opt/app/logs" \
  -e TZ=Asia/Shanghai \
  -e API_GATE_CONFIG=/opt/app/cfg.yml \
  "${IMAGE}"

echo "容器 ${CONTAINER} 已启动"
echo ""
echo "=== [deploy] host 模式访问地址 ==="
echo -e "  本机及其他主机可通过以下地址访问：\033[31mhttp://<宿主机IP>:${PORT}\033[0m"
echo "  （host 模式下容器与宿主机共用网络，无需端口映射）"
echo ""
docker ps -a | grep "${CONTAINER}" --color=always
echo ""
echo "部署完成"
docker logs -f "${CONTAINER}"
