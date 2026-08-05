# Checkpoint Summary — 2026-08-03

## 已完成改造

### 1. Docker 存储清理
- `docker system prune -a -f` → 回收 12.47 GB
- `wsl --shutdown` + diskpart compact → `docker_data.vhdx` 从 88 GB → 25 GB
- 注意：压缩 VHDX 前必须停 Docker Desktop + `wsl --terminate docker-desktop`

### 2. Slim Doc-Parser（替换 15 GB unstructured-api）
- 新建 `services/doc-parser/`
- 410 MB（原版 15 GB 解压），缩减 97%
- 支持 PDF (PyMuPDF)、DOCX (python-docx)、PPTX (python-pptx)、XLSX (openpyxl)
- 暴露 `POST /general/v0/general`，API 兼容，worker 零改动
- `docker-compose.yml` unstructured 服务改为 `build: ../services/doc-parser`

### 3. Element-Aware Chunking
- **normalizer_worker**: `parse_content()` 返回 `(text, elements)` tuple
  - 二进制文件保留 doc-parser 的元素数组
  - 纯文本文件包装为 `[{"type":"NarrativeText","text":"..."}]`
- **DB**: `documents` 表新增 `content_elements JSONB` 列
- **chunker_worker**: 新增 `chunk_elements()` 函数
  - 元素为原子单位，不跨元素切分
  - 只有超长元素才内部滑动窗口
  - overlap 为整元素粒度（非字符截断）
- **兼容**: `content_elements` 为空 → 自动 fallback 旧 `chunk_text()`

### 4. Content-Hash Incremental Embedding
- **DB**: `chunks` 表新增 `content_hash VARCHAR(64)` + 索引 `idx_chunks_doc_hash`
- **chunker_worker**: `SHA256(content)` → 匹配旧 chunk 同 hash → 复用 ID → `INSERT ON CONFLICT` → diff DELETE 孤儿
- **embedding_worker**: 新增 `embedding` 列检查 → 分 `new_chunks`/`reused_chunks` → 只对新 chunk 调 embedding service
- **Kafka 消息格式不变**，下游通过 PG `embedding` 列判断是否需要重做

### 5. 插件化 Embedding Provider
- `embedding-service/app/main.py` 完全重写：
  - `BaseEmbeddingProvider` 抽象基类
  - `OpenAICompatibleProvider`（ZhipuAI/OpenAI/Jina/任何 /v1/embeddings 端点）
  - `SentenceTransformerProvider`（MiniLM/BGE 本地推理，需 build arg）
  - `ProviderRegistry`：`model_name → provider` 路由
  - `/embed/batch` 接受可选 `model` 参数
- `embedding_worker.py`：请求中带 `model` 字段（来自 `pipeline_config.embedding.model`）
- Dockerfile 新增 `INSTALL_LOCAL_EMBEDDING` build arg 控制 sentence-transformers

### 6. 启动的核心服务（19 容器）
postgres, redpanda, minio, qdrant, keycloak, redis, litellm,
presidio-analyzer, presidio-anonymizer, traefik, unstructured(slim),
ingestion-api, query-api, management-api, embedding-service,
normalizer/embedding/chunker/indexer workers

## 当前 Pipeline 数据流

```
raw.documents (Kafka)
  → normalizer: MinIO下载 → parse_content (wiki/UTF8 或 nextcloud/doc-parser)
     → PII redaction (Presidio, 按 classification 过滤)
     → INSERT documents (content_text + content_elements)
  → normalized.documents (Kafka)
  → chunker: 读 content_elements → chunk_elements() (元素感知)
     → content-hash dedup → INSERT ON CONFLICT → diff DELETE 孤儿
  → chunked.text (Kafka)
  → embedding-worker: 读 chunks + embedding → 跳过有向量的
     → 调 embedding-service (传 model 名) → UPDATE chunks.embedding
  → embeddings.events (Kafka)
  → indexer: Qdrant delete(doc_id) + upsert (chunk ID 稳定)
```

## 7. Vector Space 设计（Qdrant 子集划分方案）

**决策**：采用 **collection per (tenant, vector_space, embedding_model, dim)** 方案，而不是单一 tenant collection。

**原因**：
- 同一个 embedding model 的多个数据源（nextcloud/wiki/gitea）可以共享向量空间，天然跨源检索
- 不同 embedding model 的向量维度/语义空间不同，必须物理隔离（如 email、Teams 未来可能用专用模型）
- 为模型升级金丝雀/双写留有余地：双写阶段同时维护两个 collection

**Collection 命名规则**：
```
rag_{tenant_id}_{vector_space}_{safe_model_name}_{dim}
# 例：rag_00000000_0000_0000_0000_000000000001_general_zhipu_embedding_2_1024
```

**实现改动**：
- `pipeline_registry.pipeline_config` 新增 `vector_space` 字段（默认 `"general"`）
- `chunks` 表新增 `vector_space`、`embedding_model`、`qdrant_collection` 三列
- `indexer_worker.py`：根据 `(tenant, vector_space, model, dim)` 创建/选择 collection；写入 `qdrant_collection`
- `embedding_worker.py`：从 pipeline config 读 `vector_space`，随事件传给 indexer，并写入 PG
- `query-api`：检索时根据 `pipeline_params.vector_space` + `pipeline_params.embedding.model` 构造 collection name，并用同名 model 生成 query vector
- `ingestion-api deleteFromQdrant`：查询 chunks 的 `qdrant_collection`，从所有相关 collection 删除 point

**当前 seeded pipelines**：
- `default-pipeline`、`keyword-pipeline`、`semantic-pipeline` 均使用 `vector_space: "general"` + `embedding.model: "zhipu-embedding-2"`

## 启动与运维备注
- 关键服务启动命令：`docker compose -f infrastructure/docker-compose.yml up -d`
- `redpanda-console` 因 docker.io 拉取问题暂未启动，不影响核心链路
- **2026-08-04 修复 litellm healthcheck**：`/metrics` 返回 404 → 改为 `/health/readiness`，现状态 healthy
- 机器重启后已重新拉起全部 19 个核心容器，各服务状态正常

## 全量 Crawl 结果（2026-08-05）
- Job ID: `b0311f3f-f43c-4c21-8b93-106cf6c1287a`
- Status: `completed`
- Total docs: **1004**
- Successfully indexed docs: **859**
- Failed docs: **145**
- Qdrant collection: `rag_00000000_0000_0000_0000_000000000001_general_zhipu_embedding_2_1024`
- Qdrant points: **35,795**，indexed: **35,795**（HNSW 已完整构建）

### 中途发现并修复的问题
1. **NUL 字节导致 PG 写入失败**：37 个 docs 在 normalizer 阶段失败；已修复 `normalizer_worker.py`，对所有写入 PG 的 JSON/text 字段做 `\x00` 清理
2. **Qdrant OOM**：256M 内存在 HNSW 建图时不够，Qdrant 被 kill，导致 indexer `Connection refused` 失败；内存调整为 **1G**
3. **Indexer worker OOM**：单个 doc 产生 2145 chunks，256M 内存不足导致 indexer 被 kill；内存调整为 **512M**

### 失败原因分布（约）
- NUL 字节：37
- Qdrant 挂掉导致 indexer 失败：~98
- Chunker 失败：2
- 其他：~8

### 下一步
再 trigger 一次全量 crawl 即可自动 retry 所有失败的 docs（doc_id deterministic，会覆盖旧记录；chunk embedding 会因 content-hash/embedding 缓存跳过大量重复计算）。

## 待做 / 已知问题
- Chunker overlap 当两元素合起来超过 chunk_size 时退化为无 overlap（每个元素独立成 chunk），可接受
- 老文档 content_elements=NULL → 自动走 chunk_text fallback
- 本地 embedding (MiniLM) 已删除，不再支持
- 新增 OpenAI 兼容 provider → 只需 docker-compose 加 env var，零代码
- 未来 email/Teams 等高更新频率数据源可新建 `vector_space: "email"` / `vector_space: "teams"` 及对应 embedding model
- **Admin portal 重构 pending**：图形化 pipeline 编辑器、标准模块配置页、数据源合并编辑/tab 化

## PII Redaction 配置
- 默认脱敏 `public`, `internal` 级文档（9 种实体：PERSON/EMAIL/PHONE/CREDIT_CARD/US_SSN/US_PASSPORT/IBAN_CODE/IP_ADDRESS/DATE_OF_BIRTH）
- `confidential` 默认不脱敏（靠 ACL 控制访问）
- 可通过 `pipeline_registry.ingestion.redaction` 按 tenant 定制
- 查询端额外两层：Presidio 全实体 + 正则 guard
