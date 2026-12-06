/bin/bash -c 'source ../llm_py_env/bin/activate'
# for start application in docker container
APP="${APP_NAME:-http_chat}"
# 并发配置（可被部署环境覆盖）：
#   GUNICORN_WORKERS：worker 进程数，默认 1（嵌入式 Chroma 多进程写入需配合 vdb_write_lock）
#   GUNICORN_THREADS：每 worker 线程数，默认 8
#   GUNICORN_TIMEOUT：请求超时（秒），默认 240
GUNICORN_WORKERS="${GUNICORN_WORKERS:-1}"
GUNICORN_THREADS="${GUNICORN_THREADS:-8}"
GUNICORN_TIMEOUT="${GUNICORN_TIMEOUT:-240}"
echo "start app: ${APP}"
echo "current dir $(pwd)"
echo "Python dir: $(which python)"
echo "ENV PYTHONPATH=${PYTHONPATH}"
echo "ENV DM_HOME=${DM_HOME}"
echo "ENV LD_LIBRARY_PATH=${LD_LIBRARY_PATH}"
echo "gunicorn: workers=${GUNICORN_WORKERS} threads=${GUNICORN_THREADS} timeout=${GUNICORN_TIMEOUT}"
#nohup /opt/llm_py_env/bin/gunicorn --timeout 240 --preload -w 4 -b 0.0.0.0:19000 http_service:app > server.log &2>&1 &
# for HTTP
#/opt/llm_py_env/bin/gunicorn --timeout 240 -w 1 --threads 8 -b 0.0.0.0:19000 apps.${APP}.app:app
# for HTTPS
# 根据 APP 名称选择不同的启动方式
if [ "${APP}" = "mcp_server" ]; then
    echo "直接运行 mcp_server.py 文件..."
    CMD="/opt/llm_py_env/bin/python -m apps.mcp_server.app"
elif [ "${APP}" = "api_adapter" ]; then
    echo "检测到 ${APP} 应用，使用 gunicorn HTTP 启动..."
    CMD="/opt/llm_py_env/bin/gunicorn \
        --timeout ${GUNICORN_TIMEOUT} \
        -w ${GUNICORN_WORKERS} \
        --threads ${GUNICORN_THREADS} \
        -b 0.0.0.0:19000 \
        apps.${APP}.app:app"
elif [ "${APP}" = "embedding" ] || [ "${APP}" = "auth_service" ] || [ "${APP}" = "statistics_service" ] || [ "${APP}" = "vdb_api" ]; then
    echo "检测到 ${APP} 应用，使用 uvicorn 启动..."
    # 使用 Uvicorn 启动 FastAPI 应用
    # vdb_api 是 FastAPI 应用，检索为阻塞同步调用，用多 worker 提升读并发
    CMD="/opt/llm_py_env/bin/uvicorn \
        --host 0.0.0.0 \
        --port 19000 \
        --workers ${GUNICORN_WORKERS} \
        --ssl-certfile ./common/cert/srv.crt \
        --ssl-keyfile ./common/cert/srv.key \
        apps.${APP}.app:app"
else
    echo "使用 gunicorn 启动 ${APP} 应用..."
    # 其他应用使用 Gunicorn
    CMD="/opt/llm_py_env/bin/gunicorn \
        --certfile ./common/cert/srv.crt \
        --keyfile ./common/cert/srv.key \
        --timeout ${GUNICORN_TIMEOUT} \
        -w ${GUNICORN_WORKERS} \
        --threads ${GUNICORN_THREADS} \
        -b 0.0.0.0:19000 \
        apps.${APP}.app:app"
fi

echo "exec_cmd: ${CMD}"
eval "${CMD}"
