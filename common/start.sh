#!/bin/bash
# for start application in local bare metal
# default module name is http_rag, user can customized the argument
MODULE=${1:-http_docx}
# delete de suffix '.py'
MODULE=${MODULE%.py}
# 并发配置（可被部署环境覆盖）：
#   GUNICORN_WORKERS：worker 进程数，默认 1（嵌入式 Chroma 多进程写入需配合 vdb_write_lock）
#   GUNICORN_THREADS：每 worker 线程数，默认 8
GUNICORN_WORKERS="${GUNICORN_WORKERS:-1}"
GUNICORN_THREADS="${GUNICORN_THREADS:-8}"
# you can go to module dir here
#cd 'module_dir'
echo 'starting module '${MODULE}
# active the virtual env for python, or you can hardcode your env python location
source ../llm_py_env/bin/activate
# start your module with gunicorn WSGI
#gunicorn --timeout 240 -w 1 --threads 8 -b 0.0.0.0:19000 ${MODULE}:app

gunicorn --certfile ./cert/srv.crt --keyfile ./cert/srv.key --timeout 240 \
  -w ${GUNICORN_WORKERS} --threads ${GUNICORN_THREADS} -b 0.0.0.0:19000 ${MODULE}:app
