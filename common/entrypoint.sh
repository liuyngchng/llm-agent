#!/bin/bash
# for start application in dev box
source ./bin/activate
# 并发配置（可被部署环境覆盖）：worker 进程数 / 每 worker 线程数
GUNICORN_WORKERS="${GUNICORN_WORKERS:-1}"
GUNICORN_THREADS="${GUNICORN_THREADS:-8}"
gunicorn --timeout 240 -w ${GUNICORN_WORKERS} --threads ${GUNICORN_THREADS} -b 0.0.0.0:19000 http_docx:app