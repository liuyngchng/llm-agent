#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) [2025] [liuyngchng@hotmail.com] - All rights reserved.

"""
向量库工具类
pip install python-docx chromadb
通过调用远程的 embedding API，将本地文档向量化，形成矢量数据库(Chroma)文件，用于进行向量检索
for OpenAI compatible remote API
通过将大文档分为多个批次，实时输出向量化进度，对于大批量文档的向量化比较友好
"""
import threading
import time
import os
import httpx
import chromadb
import logging.config
import numpy as np
import portalocker
from collections import OrderedDict
from typing import Any, Optional
from langchain_community.document_loaders import (
    TextLoader, UnstructuredPDFLoader, UnstructuredWordDocumentLoader
)
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.documents import Document
from openai import OpenAI
from common.sys_init import init_yml_cfg
from tqdm import tqdm
from chromadb import Documents, EmbeddingFunction, Embeddings
from chromadb.api.types import QueryResult

from common.const import MAX_EMBEDDING_TXT_LENGTH
from common.vdb_meta_util import VdbMeta
from common.statistic_util import add_embedding_token_by_uid
from common.cm_utils import estimate_tokens
from common.xmind_util import XMindLoader

# 配置日志
log_config_path = 'logging.conf'
if os.path.exists(log_config_path):
    logging.config.fileConfig(log_config_path, encoding="utf-8")
else:
    from common.const import LOG_FORMATTER
    logging.basicConfig(level=logging.INFO,format= LOG_FORMATTER, force=True)
logger = logging.getLogger(__name__)


# ============================================================
# 客户端缓存（P0 优化：复用 Chroma/HTTP 客户端，避免每次请求重建）
# ============================================================

# 按 (embedding_api_uri, embedding_model_name) 复用 httpx 客户端。
# 键为 (base_url, model_name)；值为 {"client": httpx.Client, "created": float}。
_http_client_cache = OrderedDict()
_http_client_cache_lock = threading.Lock()
_HTTP_CLIENT_CACHE_MAX = 64  # 配置不同的 embedding 端点数量通常很少，此上限足够防御泄漏

# 按 (vector_db_dir, embedding_api_uri, embedding_model_name) 复用 Chroma 客户端与 collection。
# collection 会持有 embedding_function 引用，因此键中必须包含 embedding 端点信息，否则换模型后拿到旧维度。
_chroma_client_cache = OrderedDict()
_chroma_client_cache_lock = threading.Lock()
_CHROMA_CLIENT_CACHE_MAX = 128

# 复用已加载的 collection（键同上）。collection 是查询的真正入口，缓存它可避免重复打开/加载 HNSW 段。
_collection_cache = OrderedDict()
_collection_cache_lock = threading.Lock()
_COLLECTION_CACHE_MAX = 128

# 确保 httpx 客户端在进程退出时关闭（Python 3.9+）
import atexit as _atexit


def _cleanup_http_clients():
    with _http_client_cache_lock:
        clients = list(_http_client_cache.values())
        _http_client_cache.clear()
    for entry in clients:
        try:
            entry["client"].close()
        except Exception:
            pass


_atexit.register(_cleanup_http_clients)


def get_http_client(base_url: str, model_name: str, timeout: float = 30.0) -> httpx.Client:
    """获取（并缓存）针对某个 embedding 端点的 httpx 客户端"""
    key = (base_url, model_name)
    with _http_client_cache_lock:
        entry = _http_client_cache.get(key)
        if entry is not None:
            # 命中：移到队尾（近似 LRU）
            _http_client_cache.move_to_end(key)
            return entry["client"]

        client = httpx.Client(
            verify=False,
            timeout=httpx.Timeout(timeout),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
        _http_client_cache[key] = {"client": client, "created": time.time()}

        # 淘汰最久未使用的客户端
        while len(_http_client_cache) > _HTTP_CLIENT_CACHE_MAX:
            _, evicted = _http_client_cache.popitem(last=False)
            try:
                evicted["client"].close()
            except Exception:
                pass

        return client


class RemoteChromaEmbedder(EmbeddingFunction):
    """Chroma兼容的远程嵌入适配器"""
    def __init__(self, client: OpenAI, model_name: str, max_input_length: int = MAX_EMBEDDING_TXT_LENGTH, *args: Any, **kwargs: Any):
        self.client = client
        self.model_name = model_name
        self.max_input_length = max_input_length  # 嵌入模型的最大输入长度
        # super().__init__(*args, **kwargs)

    def __call__(self, doc: Documents) -> Embeddings:
        """批量获取文本嵌入向量，支持超长文本自动分割"""
        batch_size = 32
        embeddings = []

        for i in range(0, len(doc), batch_size):
            batch = doc[i:i + batch_size]

            # 检查并处理超长文本
            processed_batch = []
            for text in batch:
                if len(text) > self.max_input_length:
                    # 如果文本超长，进一步分割
                    logger.warning(f"文本长度 {len(text)} 超过限制 {self.max_input_length}，进行二次分割")
                    chunks = self._split_long_text(text)
                    processed_batch.extend(chunks)
                else:
                    processed_batch.append(text)

            if not processed_batch:
                continue

            # 处理后的批次可能超过限制，需要分批发送
            for j in range(0, len(processed_batch), batch_size):
                sub_batch = processed_batch[j:j + batch_size]
                if not sub_batch:
                    continue

                try:
                    resp = self.client.embeddings.create(model=self.model_name, input=sub_batch)

                    if i == 0 and j == 0 and resp.data:
                        dimension = len(resp.data[0].embedding)
                        logger.info(f"{self.model_name}, embedding_model_dimension, {dimension}")

                    embeddings.extend([
                        np.array(item.embedding, dtype=np.float32)
                        for item in resp.data
                    ])
                except Exception as e:
                    logger.error(f"嵌入API调用失败: {str(e)}")
                    raise

        return embeddings

    def _split_long_text(self, text: str) -> list[str]:
        """将超长文本进一步分割为小于最大限制的块"""
        chunks = []
        start = 0

        while start < len(text):
            # 计算当前块的结束位置
            end = start + self.max_input_length

            # 如果剩余文本不足一个完整块，直接取剩余部分
            if end >= len(text):
                chunks.append(text[start:])
                break

            # 尝试在标点符号处分割，避免在单词中间分割
            split_positions = [
                text.rfind('。', start, end),
                text.rfind('！', start, end),
                text.rfind('？', start, end),
                text.rfind('.', start, end),
                text.rfind('!', start, end),
                text.rfind('?', start, end),
                text.rfind('\n', start, end),
                text.rfind(' ', start, end),
                text.rfind('，', start, end),
                text.rfind(',', start, end),
            ]

            # 选择最大的有效分割位置
            split_pos = -1
            for pos in split_positions:
                if pos > start and pos < end:
                    split_pos = max(split_pos, pos)

            # 如果找到了合适的分割点
            if split_pos > start and split_pos < end:
                end = split_pos + 1  # 包含标点符号
            else:
                # 没有找到合适的分割点，在最大限制处强制分割
                end = start + self.max_input_length

            chunks.append(text[start:end])
            start = end

        logger.info(f"超长文本已分割为 {len(chunks)} 个块")
        return chunks

    def name(self) -> str:  # 关键修改：去掉@property装饰器
        return f"RemoteChromaEmbedder({self.model_name})"

    @classmethod
    def build_from_config(cls, config: dict[str, Any]) -> "RemoteChromaEmbedder":
        return cls(
            client=config["client"],
            model_name=config["model_name"],
            max_input_length=config.get("max_input_length", MAX_EMBEDDING_TXT_LENGTH)
        )

    def get_config(self) -> dict[str, Any]:
        return {
            "client": self.client,
            "model_name": self.model_name,
            "max_input_length": self.max_input_length
        }

def get_chroma_client(vector_db_abs_path: str):
    """
    设置禁用 ChromaDB 遥测
    """
    return chromadb.PersistentClient(
        path=vector_db_abs_path,
        settings=chromadb.Settings(anonymized_telemetry=False)
    )


def vdb_write_lock(vector_db_dir: str, timeout: float = 0):
    """
    跨进程写锁（P2 优化：多进程 `-w N` 部署下，串行化对同一知识库的写入）。

    嵌入式 Chroma 的 SQLite 在并发 upsert/delete 时会抛出 SQLite 锁竞争，
    多 worker 时不同进程写入需通过文件锁串行化。读取无需此锁。

    用法：
        with vdb_write_lock(vdb_dir, timeout=600):
            ... upsert / delete ...

    :param timeout: 获取锁的超时（秒）。0 表示非阻塞（拿不到立即抛 LockException）；
                    索引等长任务建议给较大值（如 600），delete 等短操作可给 30。
    基于 portalocker（已在 requirements.txt 中，跨平台：Linux/macOS/Windows 均可用）。
    锁文件放在知识库目录内（.vdb_write.lock），不污染 Chroma 数据。
    """
    os.makedirs(vector_db_dir, exist_ok=True)
    lock_path = os.path.join(vector_db_dir, ".vdb_write.lock")
    return portalocker.Lock(lock_path, mode="a", timeout=timeout)


def get_cached_chroma_client(vector_db_abs_path: str, llm_cfg: dict) -> chromadb.PersistentClient:
    """获取（并缓存）Chroma 客户端。

    Chroma 的 PersistentClient 内部是惰性的（真正的 HNSW 加载发生在取 collection 时），
    缓存客户端本身避免重复的 SQLite 打开与遥测/配置初始化开销。
    缓存键包含 embedding 端点信息，避免换模型后复用旧配置。
    """
    key = (
        os.path.abspath(vector_db_abs_path),
        llm_cfg.get("embedding_api_uri", ""),
        llm_cfg.get("embedding_model_name", ""),
    )
    with _chroma_client_cache_lock:
        entry = _chroma_client_cache.get(key)
        if entry is not None:
            _chroma_client_cache.move_to_end(key)
            return entry["client"]

        client = get_chroma_client(vector_db_abs_path)
        _chroma_client_cache[key] = {"client": client, "created": time.time()}

        while len(_chroma_client_cache) > _CHROMA_CLIENT_CACHE_MAX:
            _chroma_client_cache.popitem(last=False)

        return client

def process_doc(file_id: int, documents: list[Document], vector_db: str,
                llm_cfg: dict, chunk_size=300, chunk_overlap=80, batch_size=10,
                separators=None, max_workers=4, uid: int = None) -> None:
    """多线程处理文档并构建向量数据库"""
    # 开始处理前检查任务是否被取消
    if check_task_cancelled(file_id):
        info = f"{uid}, 任务已被用户取消"
        VdbMeta.update_vdb_file_process_info(file_id, info)
        return
    if separators is None:
        separators = ['。', '！', '？', '；', '...', '、', '，']
    pbar = None
    lock = threading.Lock()
    write_lock = None
    try:
        doc_sources = [doc.metadata['source'] for doc in documents]
        logger.info(f"load_documents_size, {len(documents)}:\n" + "\n".join(f"- {src}" for src in doc_sources))
        VdbMeta.update_vdb_file_process_info(file_id, "开始切分文本")
        if not separators:
            separators = [
                # 中文标点
                '。', '！', '？', '；', '...', '、', '，', '：', '——', '……',
                # 英文标点
                '\n\n', '. ', '! ', '? ', '; ', ', ', ': ',
                # 其他常用分隔符
                '\n', '  ', '\t', '|', '•', '·',
                # 括号类
                '）', ')', '】', ']', '」', '》',
                # HTML/XML标签（简单处理）
                '</', '/>', '>',
                # Markdown分隔符
                '# ', '## ', '### ', '#### ',
                # 列表项
                '\n- ', '\n* ', '\n1. ', '\n• ',
                # 段落分隔
                '\r\n\r\n', '\r\r'
            ]
        logger.info(f"{uid}, splitting_documents_with_separators {separators}...")
        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            separators=separators,
            keep_separator=False
        )
        doc_list = text_splitter.split_documents(documents)
        openai_client = build_client(llm_cfg)
        embed_model = RemoteChromaEmbedder(
            openai_client,
            llm_cfg['embedding_model_name'],
            max_input_length=llm_cfg.get('embedding_max_input_length', MAX_EMBEDDING_TXT_LENGTH)
        )
        collection = get_cached_chroma_client(vector_db, llm_cfg).get_or_create_collection(
            name="knowledge_base",
            embedding_function=embed_model,
            metadata={"hnsw:space": "cosine"}  # 使用余弦相似度
        )

        # 准备文档数据
        all_doc_ids = []
        all_metadata = []
        all_documents = []
        source_list = set()
        for i, chunk in enumerate(doc_list):
            doc_id = f"{os.path.basename(chunk.metadata['source'])}_chunk_{i}"
            source_list.add(os.path.basename(chunk.metadata['source']))
            all_doc_ids.append(doc_id)
            all_metadata.append(chunk.metadata)
            all_documents.append(chunk.page_content)

        total_chunks = len(all_doc_ids)
        logger.info(f"{uid}, 开始向量化 {total_chunks} chunks (batch_size={batch_size}, max_workers={max_workers})")
        VdbMeta.update_vdb_file_process_info(file_id, f"开始处理文本块，共 {total_chunks} 个")
        source_desc = f"[{file_id}]_{source_list} 向量化进度"

        from concurrent.futures import ThreadPoolExecutor
        completed_count = 0
        count_lock = threading.Lock()

        def process_batch(start_idx: int, end_idx: int)-> int:
            """
            :param start_idx: 批处理开始索引 (inclusive)
            :param end_idx: 批处理结束索引 (exclusive)
            批量处理文本，返回处理的文本块数量
            """
            # 检查任务是否被取消
            if check_task_cancelled(file_id):
                info = f"任务已被用户取消"
                with lock:
                    VdbMeta.update_vdb_file_process_info(file_id, info)
                    logger.info(f"{uid}, {file_id}, {info}")
                return 0
            batch_ids = all_doc_ids[start_idx:end_idx]
            batch_metas = all_metadata[start_idx:end_idx]
            batch_texts = all_documents[start_idx:end_idx]
            try:
                collection.upsert(
                    ids=batch_ids,
                    documents=batch_texts,
                    metadatas=batch_metas
                )
                if uid:
                    batch_embedding_tokens = estimate_tokens(''.join(batch_texts))
                    add_embedding_token_by_uid(uid, batch_embedding_tokens)
                    logger.debug(f"uid_{uid}_batch_{start_idx}-{end_idx}_embedding_tokens_{batch_embedding_tokens}")
                return len(batch_ids)
            except Exception as e:
                info = f"处理批次 {start_idx}-{end_idx} 时出错: {str(e)}"
                with lock:
                    VdbMeta.update_vdb_file_process_info(file_id, info)
                    logger.error(info)
                return -1

        # 在提交任务和等待完成之间
        err_info =""

        # 获取跨进程写锁（多 worker 部署下串行化对同一知识库的写入）
        # 索引期间持锁，避免与其它进程的 upsert/delete 在 SQLite 上竞争。
        # 锁对象需手动 acquire/release 以便在 finally 中安全释放。
        write_lock = vdb_write_lock(vector_db, timeout=600)
        write_lock.acquire()
        logger.info(f"vdb_write_lock_acquired, {vector_db}")

        with tqdm(total=total_chunks, desc=source_desc, unit="chunk") as pbar:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = []
                batch_ranges = []
                for i in range(0, total_chunks, batch_size):
                    end_idx = min(i + batch_size, total_chunks)
                    future = executor.submit(process_batch, i, end_idx)
                    futures.append(future)
                    batch_ranges.append((i, end_idx))
                for i, future in enumerate(futures):
                    try:
                        processed_count = future.result()
                        with count_lock:
                            if processed_count > 0:
                                completed_count += processed_count
                            else:
                                batch_start_idx, batch_end_idx = batch_ranges[i]
                                err_info += f"处理批次 {batch_start_idx}-{batch_end_idx} 时有异常, "
                            current_completed = completed_count

                        percent = round(100 * current_completed / total_chunks, 1)
                        VdbMeta.update_vdb_file_process_info(
                            file_id,
                            f"已处理 {current_completed} 个文本块，共 {total_chunks} 个",
                            percent
                        )
                        pbar.update(processed_count)
                    except Exception as e:
                        start_idx, end_idx = batch_ranges[i]
                        info = f"处理批次 {start_idx}-{end_idx} 时有异常, "
                        err_info += info
                        logger.exception(f"{file_id}, {info}")
                        with lock:
                            VdbMeta.update_vdb_file_process_info(file_id, info)
                            logger.error(info)

        process_info = f"已完成文档处理， 共处理 {total_chunks} 个文本块"
        if err_info:
            process_info += f", {err_info}"
        logger.info(f"{uid}, 向量数据库构建完成，保存到 {vector_db}")
        VdbMeta.update_vdb_file_process_info(file_id, process_info, 100)

        # 数据已变更，主动使 BM25 与 collection 缓存失效（下次检索时重建/重载）
        invalidate_bm25(vector_db)
        invalidate_collection(vector_db)
    except Exception as e:
        info = f"{uid}, 处理文档时发生错误: {str(e)}"
        safe_info = info.replace("'", "''")
        VdbMeta.update_vdb_file_process_info(file_id, safe_info)
        logger.error(info, exc_info=True)
        raise
    finally:
        if write_lock is not None:
            try:
                write_lock.release()
                logger.info(f"vdb_write_lock_released, {vector_db}")
            except Exception:
                logger.warning(f"vdb_write_lock_release_err, {vector_db}", exc_info=True)
        if pbar and not pbar.disable:
            pbar.close()

def build_client(llm_cfg: dict) -> OpenAI:
    """创建OpenAI兼容客户端（复用缓存的 httpx 客户端）"""
    return OpenAI(
        base_url=llm_cfg['embedding_api_uri'],
        api_key=llm_cfg['embedding_api_key'],
        http_client=get_http_client(
            llm_cfg['embedding_api_uri'],
            llm_cfg.get('embedding_model_name', ''),
        ),
    )

def vector_file(file_id: int, file_name: str, vector_db: str, llm_cfg: dict, chunk_size=300, chunk_overlap=80,
                batch_size=10, separators = None, uid: int = None) -> None:
    """
    处理单个文档文件并添加到向量数据库
    :param file_id: 待处理文档在数据库中的唯一标识
    :param file_name: 文档的绝对路径
    :param vector_db: 向量数据库的绝对路径
    :param llm_cfg: 语言模型配置
    :param chunk_size: 文本分割的最大长度
    :param chunk_overlap: 文本分割的重叠长度
    :param batch_size: 批量处理的文档数量
    :param separators: 文本分割的分隔符
    """
    # 检查任务是否已被取消
    if check_task_cancelled(file_id):
        info = f"任务已被用户取消"
        logger.info(f"{file_id}, {info}")
        VdbMeta.update_vdb_file_process_info(file_id, info)
        return
    abs_path = os.path.abspath(file_name)
    if not os.path.exists(abs_path):
        info = f"文件在文件系统中不存在"
        VdbMeta.update_vdb_file_process_info(file_id, info)
        return
    try:
        logger.info(f"start_process_doc, {abs_path}")
        VdbMeta.update_vdb_file_process_info(file_id, "开始处理文档")
        file_type = os.path.splitext(abs_path)[-1].lower().lstrip('.')
        loader_mapping = {
            "txt": lambda f: TextLoader(f, encoding='utf8'),
            "pdf": lambda f: UnstructuredPDFLoader(f, encoding='utf8'),
            "docx": lambda f: UnstructuredWordDocumentLoader(f),
            "xmind": lambda f: XMindLoader(f),
        }
        if file_type not in loader_mapping:
            logger.error(f"Unsupported_file_type: {file_type}")
            VdbMeta.update_vdb_file_process_info(file_id, "该文档的文件类型暂不支持")
            return
        loader = loader_mapping[file_type](abs_path)
        logger.info(f"load_doc_with {type(loader)}")
        documents: list[Document] = loader.load()
        if not documents:
            logger.warning(f"no_txt_content_found_in_file: {abs_path}")
            VdbMeta.update_vdb_file_process_info(file_id, "该文档中未发现有效的文本内容")
            return
        logger.info(f"add_source_in_doc {len(documents)}")
        # 确保有source元数据
        for doc in documents:
            if 'source' not in doc.metadata:
                doc.metadata['source'] = abs_path
        logger.info(f"load_success_txt_snippet: {len(documents)}")
        VdbMeta.update_vdb_file_process_info(file_id, f"已经检测到 {len(documents)} 个文本片段")
        process_doc(file_id, documents, vector_db, llm_cfg, chunk_size, chunk_overlap,
            batch_size, separators, uid=uid)

    except Exception as e:
        logger.error(f"load_file_fail_err, {abs_path}, {e}", exc_info=True)

def check_task_cancelled(file_id: int) -> bool:
    """
    检查任务是否已被取消
    通过直接访问 bp_vdb 模块的函数，避免 HTTP 请求
    """
    try:
        from common.bp_vdb import is_task_cancelled
        return is_task_cancelled(file_id)
    except Exception as e:
        logger.debug(f"check_task_cancelled_failed, {e}")
        return False

def del_doc(file_path: str, vector_db: str) -> bool:
    """
    删除指定文档的所有向量片段
    :param file_path: 文档的绝对路径
    :param vector_db: 向量数据库的绝对路径
    """
    # 获取绝对路径用于匹配
    abs_path = os.path.abspath(file_path)
    write_lock = None
    try:
        # 跨进程写锁：串行化对同一知识库的删除写入
        write_lock = vdb_write_lock(vector_db, timeout=30)
        write_lock.acquire()

        collection = get_chroma_client(vector_db).get_collection("knowledge_base")
        # 先查询匹配文档
        results = collection.get(where={"source": abs_path})

        if not results['ids']:
            logger.warning(f"no_documents_found_for_source: {abs_path}")
            return False
        # 删除所有匹配项
        collection.delete(ids=results['ids'])
        invalidate_bm25(vector_db)
        invalidate_collection(vector_db)
        logger.info(f"deleted_chunks_for_document, {abs_path}, collection_size {len(results['ids'])}")
        return True
    except portalocker.exceptions.LockException as e:
        logger.warning(f"delete_doc_lock_busy: {abs_path}, {e}")
        return False
    except Exception as e:
        logger.error(f"delete_doc_err: {str(e)}, {abs_path}", exc_info=True)
        return False
    finally:
        if write_lock is not None:
            try:
                write_lock.release()
            except Exception:
                logger.warning(f"delete_doc_lock_release_err, {abs_path}", exc_info=True)

def update_doc(task_id: int, thread_lock, task_progress: dict, prev_file_path: str, cur_file_path: str,
               vector_db: str, llm_cfg: dict) -> None:
    """更新文档：先删除旧内容再添加新内容"""
    # 先删除旧内容
    with thread_lock:
        task_progress[task_id] = {"text": "开始删除旧版本文档", "timestamp": time.time()}
    if del_doc(prev_file_path, vector_db):
        with thread_lock:
            task_progress[task_id] = {"text": "已删除旧版本文档", "timestamp": time.time()}
    # 再重新添加文档
    vector_file(task_id, cur_file_path, vector_db, llm_cfg)


def _collection_cache_key(vector_db: str, llm_cfg: dict) -> tuple:
    return (
        os.path.abspath(vector_db),
        llm_cfg.get("embedding_api_uri", ""),
        llm_cfg.get("embedding_model_name", ""),
    )


def invalidate_collection(vector_db: str):
    """主动使某个知识库的 collection 缓存失效。

    Chroma 嵌入式客户端在 upsert/delete 后，读路径缓存的历史 collection 可能仍指向旧 HNSW 段，
    因此在写入后调用本函数，确保下次检索重新 get_collection 拿到最新数据。
    """
    abs_path = os.path.abspath(vector_db)
    with _collection_cache_lock:
        stale_keys = [k for k in _collection_cache if k[0] == abs_path]
        for k in stale_keys:
            del _collection_cache[k]
        if stale_keys:
            logger.info(f"collection_cache_invalidated, {abs_path}, entries={len(stale_keys)}")


def load_vdb(vector_db: str, llm_cfg: dict) -> Optional[chromadb.Collection]:
    """加载Chroma矢量数据库集合（带 collection 缓存，复用已打开的 collection）"""
    if not os.path.exists(vector_db):
        logger.info(f"vector_db_dir_not_exists_return_none, {vector_db}")
        return None

    cache_key = _collection_cache_key(vector_db, llm_cfg)
    with _collection_cache_lock:
        entry = _collection_cache.get(cache_key)
        if entry is not None:
            _collection_cache.move_to_end(cache_key)
            return entry

    try:
        openai_client = build_client(llm_cfg)
        embed_model = RemoteChromaEmbedder(
            openai_client,
            llm_cfg['embedding_model_name'],
            max_input_length=llm_cfg.get('embedding_max_input_length', MAX_EMBEDDING_TXT_LENGTH)
        )

        collection = get_cached_chroma_client(vector_db, llm_cfg).get_collection(
            name="knowledge_base",
            embedding_function=embed_model
        )

        with _collection_cache_lock:
            _collection_cache[cache_key] = collection
            _collection_cache.move_to_end(cache_key)
            while len(_collection_cache) > _COLLECTION_CACHE_MAX:
                _collection_cache.popitem(last=False)

        return collection
    except Exception as e:
        logger.error(f"加载向量数据库失败: {str(e)}", exc_info=True)
        return None


def _query_embedding(query: str, llm_cfg: dict) -> Optional[list]:
    """获取查询文本的 embedding 向量"""
    try:
        openai_client = build_client(llm_cfg)
        embedder = RemoteChromaEmbedder(
            openai_client,
            llm_cfg['embedding_model_name'],
            max_input_length=llm_cfg.get('embedding_max_input_length', MAX_EMBEDDING_TXT_LENGTH)
        )
        return embedder([query])[0]
    except Exception as e:
        logger.error(f"获取查询向量失败: {str(e)}", exc_info=True)
        return None


def search(query: str, score_threshold: float, vector_db: str,llm_cfg: dict, top_k=3) -> list[dict]:
    """
    相似度搜索并返回格式化结果
    """
    collection = load_vdb(vector_db, llm_cfg)
    if not collection:
        logger.info(f"vdb_collection_null_return_empty_list_for_q, {query}")
        return []

    # 使用远程embedding获取查询向量
    query_embedding = _query_embedding(query, llm_cfg)
    if query_embedding is None:
        return []

    # 执行查询
    results: QueryResult = collection.query(
        query_embeddings=[query_embedding],
        n_results=top_k,
        include=["documents", "metadatas", "distances"]
    )

    # 处理结果并计算相似度分数
    formatted_results = []
    for i in range(len(results['ids'][0])):
        doc_id = results['ids'][0][i]
        content = results['documents'][0][i]
        metadata = results['metadatas'][0][i]
        distance = results['distances'][0][i]

        # 将距离转换为相似度分数 (1-距离)
        similarity_score = max(0.0, min(1.0, 1.0 - distance))

        if similarity_score >= score_threshold:
            formatted_results.append({
                "id": doc_id,
                "content": content,
                "metadata": metadata,
                "score": similarity_score
            })
    # 按分数降序排序
    return sorted(formatted_results, key=lambda x: x["score"], reverse=True)


def search1(query: str, score_threshold: float, vector_db: str,llm_cfg: dict, top_k=3) -> list[dict]:
    """
    相似度搜索并返回格式化结果，这个本地提交的是用户输入的文本，
    而不是将文本转换为向量，再向远端发送,
    todo: 这个方法需要经过实践检验
    """
    collection = load_vdb(vector_db, llm_cfg)
    if not collection:
        logger.info(f"vdb_collection_null_return_empty_list_for_q, {query}")
        return []
    # 执行查询
    results: QueryResult = collection.query(
        query_texts=[query],
        n_results=top_k,
        include=["documents", "metadatas", "distances"]
    )

    # 处理结果并计算相似度分数
    formatted_results = []
    for i in range(len(results['ids'][0])):
        doc_id = results['ids'][0][i]
        content = results['documents'][0][i]
        metadata = results['metadatas'][0][i]
        distance = results['distances'][0][i]

        # 将距离转换为相似度分数 (1-距离)
        similarity_score = max(0.0, min(1.0, 1.0 - distance))

        if similarity_score >= score_threshold:
            formatted_results.append({
                "id": doc_id,
                "content": content,
                "metadata": metadata,
                "score": similarity_score
            })
    # 按分数降序排序
    return sorted(formatted_results, key=lambda x: x["score"], reverse=True)


# ============================================================
# BM25 关键词检索 + 混合检索（RRF）
# ============================================================

# BM25 索引缓存: {vector_db_dir: {"index": BM25Okapi, "documents": [...], "source_map": {...}}}
# 使用 OrderedDict + 容量上限实现近似 LRU（P1 优化：防止多知识库内存无上限增长）。
# 失效由写入路径显式调用 invalidate_bm25() 完成，不用 mtime（打开 Chroma 会使 mtime 变化导致自失效）。
_bm25_cache = OrderedDict()
_bm25_cache_lock = threading.Lock()
_BM25_CACHE_MAX = 16          # 最多常驻 16 个知识库的 BM25 索引
_BM25_CACHE_MAX_DOCS = 500_000  # 单库超过此 chunk 数时不缓存（避免超大库占用内存）

# RRF 常数
RRF_K = 60


def _tokenize(text: str) -> list[str]:
    """中文分词 + 英文按空格切，用于 BM25 索引和查询"""
    try:
        import jieba
    except ImportError:
        # fallback: 简单按字符 + 空格切分
        tokens = text.replace(" ", " ").split()
        return [t.strip() for t in tokens if t.strip()]

    tokens = list(jieba.cut(text))
    return [t.strip() for t in tokens if t.strip()]


def get_bm25_cache_info() -> dict:
    """返回 BM25 缓存统计信息（用于监控）"""
    with _bm25_cache_lock:
        return {
            "entries": len(_bm25_cache),
            "max": _BM25_CACHE_MAX,
            "keys": list(_bm25_cache.keys()),
        }


def _get_or_build_bm25(vector_db_dir: str) -> tuple:
    """
    获取或构建 BM25 索引（带 LRU 缓存）。

    失效策略：依赖写入路径显式调用 `invalidate_bm25()`（见 process_doc / del_doc），
    不再用 chroma.sqlite3 的 mtime 判定 —— 打开 Chroma 客户端本身会触发迁移/WAL
    落盘，导致 mtime 每次读都变化，造成缓存自失效。

    Returns: (BM25Okapi | None, list[str], dict)  — 索引、原始文档列表、id->source 映射
    """
    import os as _os
    chroma_db_path = _os.path.join(vector_db_dir, "chroma.sqlite3")
    if not _os.path.exists(chroma_db_path):
        logger.info(f"bm25_no_chroma_db, {vector_db_dir}")
        return None, [], {}

    # 统一用绝对路径作为缓存键，与 invalidate_bm25 保持一致
    cache_key = _os.path.abspath(vector_db_dir)

    with _bm25_cache_lock:
        if cache_key in _bm25_cache:
            entry = _bm25_cache[cache_key]
            _bm25_cache.move_to_end(cache_key)
            logger.debug(f"bm25_cache_hit, {vector_db_dir}")
            return entry["index"], entry["documents"], entry["source_map"]

    logger.info(f"bm25_building_index, {vector_db_dir}")
    try:
        collection = get_chroma_client(vector_db_dir).get_collection("knowledge_base")
        results = collection.get(include=["documents", "metadatas"])
        documents = results.get("documents", []) or []
        metadatas = results.get("metadatas", []) or []
    except Exception as e:
        logger.warning(f"bm25_load_chroma_err, {vector_db_dir}, {e}")
        return None, [], {}

    if not documents:
        logger.info(f"bm25_empty_collection, {vector_db_dir}")
        with _bm25_cache_lock:
            _bm25_cache[cache_key] = {
                "index": None, "documents": [], "source_map": {},
            }
            _bm25_cache.move_to_end(cache_key)
            _trim_bm25_cache_locked()
        return None, [], {}

    try:
        from rank_bm25 import BM25Okapi
    except ImportError:
        logger.warning("bm25_not_installed, fallback to empty")
        return None, documents, {}

    # 构建 id -> source 映射，用于按 source 过滤
    ids = results.get("ids", []) or []
    source_map = {}
    for i, doc_id in enumerate(ids):
        meta = metadatas[i] if i < len(metadatas) else None
        if meta:
            source_map[i] = meta.get("source")
        else:
            source_map[i] = None

    tokenized = [_tokenize(doc) for doc in documents]
    index = BM25Okapi(tokenized)

    # 超大库不缓存（构建一次已花费大量内存，常驻会挤爆），仅当次使用
    if len(documents) > _BM25_CACHE_MAX_DOCS:
        logger.warning(
            f"bm25_index_too_large_to_cache, {vector_db_dir}, docs={len(documents)}, "
            f"max={_BM25_CACHE_MAX_DOCS}"
        )
        return index, documents, source_map

    with _bm25_cache_lock:
        _bm25_cache[cache_key] = {
            "index": index, "documents": documents, "source_map": source_map,
        }
        _bm25_cache.move_to_end(cache_key)
        _trim_bm25_cache_locked()

    logger.info(f"bm25_index_built, {vector_db_dir}, docs={len(documents)}")
    return index, documents, source_map


def _trim_bm25_cache_locked():
    """淘汰最久未使用的 BM25 缓存条目（调用方需已持有 _bm25_cache_lock）"""
    while len(_bm25_cache) > _BM25_CACHE_MAX:
        key, _ = _bm25_cache.popitem(last=False)
        logger.info(f"bm25_cache_evicted, {key}")


def _bm25_score_docs(index, tokenized_query: list[str], allowed_indices: Optional[set] = None,
                     top_k: int = 3) -> list[tuple]:
    """对指定（可选）索引子集打分，返回 [(idx, score), ...]，按分数降序取 top_k"""
    try:
        scores = index.get_scores(tokenized_query)
    except Exception as e:
        logger.warning(f"bm25_score_err, {e}")
        return []

    if allowed_indices is not None:
        candidates = [(i, scores[i]) for i in allowed_indices if i < len(scores) and scores[i] > 0]
    else:
        candidates = [(i, s) for i, s in enumerate(scores) if s > 0]

    return sorted(candidates, key=lambda x: x[1], reverse=True)[:top_k]


def _keyword_search(query: str, vector_db_dir: str, top_k: int = 3) -> list[dict]:
    """BM25 关键词检索"""
    index, documents, _ = _get_or_build_bm25(vector_db_dir)
    if not index or not documents:
        return []

    tokenized_query = _tokenize(query)
    ranked = _bm25_score_docs(index, tokenized_query, top_k=top_k)

    results = []
    for idx, score in ranked:
        content = documents[idx]
        if "......................." in content:
            continue
        results.append({
            "content": content,
            "score": float(score),
            "source": "keyword"
        })
    return results


def _keyword_search_by_source(query: str, vector_db_dir: str, source: str, top_k: int = 3) -> list[dict]:
    """BM25 关键词检索，限定在某个 source（文档）内（P1 优化：避免全库打分）。

    注意：`source` 需与索引时写入元数据的 `source` 完全一致（当前为文件绝对路径）。
    """
    index, documents, source_map = _get_or_build_bm25(vector_db_dir)
    if not index or not documents:
        return []

    # 找到该 source 对应的所有 chunk 下标
    allowed = {i for i, src in source_map.items() if src == source}
    if not allowed:
        return []

    tokenized_query = _tokenize(query)
    ranked = _bm25_score_docs(index, tokenized_query, allowed_indices=allowed, top_k=top_k)

    results = []
    for idx, score in ranked:
        content = documents[idx]
        if "......................." in content:
            continue
        results.append({
            "content": content,
            "score": float(score),
            "source": "keyword"
        })
    return results


def prewarm_bm25(vector_db_dir: str) -> bool:
    """预热某个知识库的 BM25 索引（P1 优化：启动时/索引完成后调用，避免首个请求长尾）

    在后台线程中调用，构建结果写入缓存；返回是否已成功构建可用索引。
    """
    try:
        index, documents, _ = _get_or_build_bm25(vector_db_dir)
        return index is not None and len(documents) > 0
    except Exception as e:
        logger.warning(f"bm25_prewarm_err, {vector_db_dir}, {e}")
        return False


def invalidate_bm25(vector_db_dir: str):
    """主动使某个知识库的 BM25 缓存失效（P1 优化：索引写入完成后避免等 mtime 判定）"""
    key = os.path.abspath(vector_db_dir)
    with _bm25_cache_lock:
        if key in _bm25_cache:
            del _bm25_cache[key]
            logger.info(f"bm25_cache_invalidated, {key}")


def _rerank(query: str, documents: list[dict], llm_cfg: dict, top_k: int) -> list[dict]:
    """
    调用远端 rerank API 对候选文档重排序
    :param query: 查询文本
    :param documents: 候选文档列表，每项需包含 "content" 字段
    :param llm_cfg: 配置，需包含 rerank_api_uri / rerank_api_key / rerank_model_name
    :param top_k: 返回前 top_k 个结果
    :return: 按 rerank 相关度分数降序排列的文档列表（score 字段被替换为 rerank 分数）
    """
    rerank_api_uri = llm_cfg.get('rerank_api_uri', '')
    rerank_api_key = llm_cfg.get('rerank_api_key', '')
    rerank_model_name = llm_cfg.get('rerank_model_name', '')

    if not rerank_api_uri or not rerank_model_name or not documents:
        return documents[:top_k]

    payload = {
        "model": rerank_model_name,
        "query": query,
        "documents": [d.get("content", "") for d in documents],
        "top_n": top_k,
    }
    headers = {"Content-Type": "application/json"}
    if rerank_api_key:
        headers["Authorization"] = f"Bearer {rerank_api_key}"

    try:
        client = get_http_client(
            rerank_api_uri,
            llm_cfg.get('rerank_model_name', 'rerank'),
            timeout=30.0,
        )
        resp = client.post(rerank_api_uri, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.warning(f"rerank_api_err, fallback to original order: {e}")
        return documents[:top_k]

    # 兼容多种返回格式：Cohere 风格 {"results": [{"index", "relevance_score"}]}
    results = data.get("results") or data.get("data") or []
    ranked = []
    for r in results:
        idx = r.get("index", 0)
        score = r.get("relevance_score", r.get("score", 0.0))
        if isinstance(idx, int) and 0 <= idx < len(documents):
            doc = dict(documents[idx])
            doc["score"] = float(score)
            doc["rerank_score"] = float(score)
            ranked.append(doc)

    if not ranked:
        logger.warning("rerank_empty_result, fallback to original order")
        return documents[:top_k]

    ranked.sort(key=lambda x: x["score"], reverse=True)
    logger.info(f"rerank_done, candidates={len(documents)}, returned={len(ranked)}")
    return ranked[:top_k]


def hybrid_search(query: str, vector_db_dir: str, score_threshold: float,
                  llm_cfg: dict, top_k: int = 3, rerank_enabled: bool = False) -> list[dict]:
    """
    混合检索：向量 + BM25，RRF 合并排序，可选 rerank 重排序
    """
    # 启用 rerank 时，多召回一些候选，再用 rerank 精排
    retrieve_n = top_k * 3 if rerank_enabled else top_k

    # 向量检索
    vector_results = []
    try:
        vector_results = search(query, score_threshold, vector_db_dir, llm_cfg, retrieve_n)
    except Exception as e:
        logger.warning(f"hybrid_vector_err, {e}")

    # BM25 关键词检索
    keyword_results = []
    try:
        keyword_results = _keyword_search(query, vector_db_dir, retrieve_n)
    except Exception as e:
        logger.warning(f"hybrid_keyword_err, {e}")

    logger.info(f"hybrid_search, vector={len(vector_results)}, keyword={len(keyword_results)}, q={query[:50]}")

    # RRF 合并：按 content 去重，分数叠加
    rrf_scores = {}       # content -> RRF score
    doc_by_content = {}   # content -> doc dict

    for rank, doc in enumerate(vector_results):
        content = doc.get("content", "")
        rrf_scores[content] = rrf_scores.get(content, 0.0) + 1.0 / (RRF_K + rank)
        doc_by_content[content] = doc

    for rank, doc in enumerate(keyword_results):
        content = doc.get("content", "")
        rrf_scores[content] = rrf_scores.get(content, 0.0) + 1.0 / (RRF_K + rank)
        if content not in doc_by_content:
            doc_by_content[content] = doc

    # 按 RRF 分数降序，取 retrieve_n
    sorted_contents = sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)[:retrieve_n]

    merged = []
    for content, rrf_score in sorted_contents:
        doc = doc_by_content[content]
        doc["rrf_score"] = rrf_score
        merged.append(doc)

    logger.info(f"hybrid_merged, total={len(merged)}")

    # rerank 精排：对合并结果做重排序，取 top_k
    if rerank_enabled and len(merged) > 1:
        return _rerank(query, merged, llm_cfg, top_k)

    return merged[:top_k]


def search_txt(txt: str, vector_db_dir: str, score_threshold: float,
        llm_cfg: dict, txt_num: int, rerank_enabled: bool = False) -> str:
    """
    调用入口 — 混合检索（向量 + BM25），可选 rerank 重排序
    :param txt: the query text
    :param vector_db_dir: the directory to save the vector db
    :param score_threshold: the score threshold
    :param llm_cfg: llm configuration info in system config.
    :param txt_num: the number of txt to return
    :param rerank_enabled: 是否启用 rerank 重排序（需在 llm_cfg 中配置 rerank_api_* 信息）
    :return: the results
    """
    search_results = []
    try:
        search_results = hybrid_search(txt, vector_db_dir, score_threshold, llm_cfg, txt_num, rerank_enabled)
    except Exception as e:
        logger.exception(f"search_txt_err, embedding uri: {llm_cfg['embedding_api_uri']}, err={e}", exc_info=True)

    all_txt = ""
    if not search_results:
        logger.info(f"no_search_results_return_for: {txt}")
        return all_txt
    for s_r in search_results:
        s_r_txt = s_r.get("content", "").replace("\n", "")
        if "......................." in s_r_txt:
            continue
        all_txt += s_r_txt + "\n"
    return all_txt

def test_search_txt():
    keywords = '安检率怎么样？'
    vector_db_dir="./vdb/332987902_q_desc_vdb"
    score_threshold = 0.1
    sys_cfg = init_yml_cfg()
    txt_num = 1
    result = search_txt(keywords, vector_db_dir, score_threshold, sys_cfg['api'], txt_num)
    logger.info(f"search_result: {result}")

def test_vector_file():
    os.environ["NO_PROXY"] = "*"  # 禁用代理
    my_cfg = init_yml_cfg()
    thread_lock = threading.Lock()
    task_id =int(time.time())
    task_progress = {}
    # file = "./llm.txt"
    file = "./hack/332987902.txt"
    VdbMeta.save_vdb_file_info(file, file, 123, 223, task_id, 'balabalayidadui')
    vdb = "./vdb/332987902_q_desc_vdb"
    llm_cfg = my_cfg['api']
    logger.info(f"vector_file({task_id}, {thread_lock}, {task_progress}, {file}, {vdb}, {llm_cfg})")
    vector_file(task_id, file, vdb, llm_cfg, 80, 10, 10, ["\n"])

def test_del_doc():
    test_search_txt()
    file = "./1_pure.txt"
    vdb = "./vdb/test_db"
    logger.info(f"start del_doc {file}")
    del_doc(file, vdb)
    logger.info(f"finish del_doc {file}")
    test_search_txt()

def test_update_doc():
    thread_lock = threading.Lock()
    task_id = int(time.time())
    task_progress = {}
    # file = "./llm.txt"
    file = "./1 _pure.txt"
    vdb = "./vdb/test_db"
    my_cfg = init_yml_cfg()
    llm_cfg = my_cfg['api']
    update_doc(task_id, thread_lock, task_progress, file, vdb, llm_cfg)

if __name__ == "__main__":
    test_vector_file()
    test_search_txt()
    # test_del_doc()
    # # test_update_doc()
    # test_search_txt()