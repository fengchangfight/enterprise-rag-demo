# Checkpoint Summary — 2026-08-07

## Traefik 本地/生产配置分离 + localhost HTTPS 重定向修复（2026-08-07）

### 问题
1. `http://localhost:6013` 自动跳到 `https://localhost`，本地无法访问 portal。
2. `dynamic.yml` 一份文件兼本地和生产路由，耦合不清。

### 根因
`traefik.yml` 中 `web` entrypoint 有全局 HTTP→HTTPS 重定向，在 router 匹配之前执行，所有 localhost 请求被强制跳转 HTTPS。

### 解法
1. `traefik.yml`：删除全局 `redirections`，改为动态路由级重定向。
2. 拆分 `dynamic.yml` → `traefik/dynamic/prod.yml` + `traefik/dynamic/local.yml`。
3. `traefik.yml` provider 从 `filename` 改为 `directory: /etc/traefik/dynamic`。
4. `prod.yml`：添加 `force-https` 中间件 + `http-to-https` catch-all 路由（`!Host("localhost")`）。
5. `local.yml`：添加 `localhost-portal` + `localhost-keycloak` 路由（纯 HTTP）。
6. `docker-compose.yml`：volume 从文件挂载改为目录挂载 `./traefik/dynamic:/etc/traefik/dynamic`。

### 文件变更
- `infrastructure/traefik/traefik.yml`：删全局重定向，改目录 provider
- `infrastructure/traefik/dynamic/prod.yml`（新）：所有生产路由 + force-https
- `infrastructure/traefik/dynamic/local.yml`（新）：localhost 路由
- `infrastructure/traefik/dynamic.yml`：已删除
- `infrastructure/docker-compose.yml`：volume 改为目录挂载
- `docs/05-deployment.md`：完整重写，区分本地/云主机两种启动方式
- `README.md`：Quick Start 和 UI Access 分开本地/云端
- `docs/problemsolving.md`：新增 localhost HTTPS 重定向排查条目

### 环境隔离

| | 本地 `docker compose up -d` | 云主机 `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d` |
|---|---|---|
| 暴露端口 | 80, 443, 6013, 6015 | 80, 443 |
| localhost 路由 | ✅ `local.yml` | 加载但不匹配 |
| 域名路由 | 加载但不解析 | ✅ `prod.yml` |
| HTTP→HTTPS | localhost 不走 | 所有域名强制跳转 |

---

## Portal keycloak.js 502 修复（2026-08-07）

### 问题
`https://portal.junshituan.com/js/keycloak.js` 返回 502，导致 portal 页面 Keycloak SSO 初始化失败：
```
GET https://portal.junshituan.com/js/keycloak.js net::ERR_ABORTED 502
Uncaught ReferenceError: Keycloak is not defined
```

### 根因
Traefik 进程缓存了旧版 routing table，未加载 `portal-keycloak` router。`/js/*` 请求被 `portal` router 捕获并转发到 nginx（`http://portal:80`），但 nginx 不托管 `keycloak.js`，返回 404。Traefik 侧表现为 502。

`dynamic.yml` 已正确定义 `portal-keycloak` router：
```yaml
portal-keycloak:
  rule: "Host(`portal.junshituan.com`) && (PathPrefix(`/realms`) || PathPrefix(`/js`) || PathPrefix(`/resources`) || PathPrefix(`/admin`))"
  entryPoints: ["websecure"]
  tls: {}
  service: keycloak
  priority: 100
```

### 解法
重启 Traefik 容器强制从 `dynamic.yml` 重载配置：
```bash
docker restart rag-traefik
```

### 验证
- Traefik API 确认 `portal-keycloak@file` router 已加载（priority 100，websecure entrypoint）
- Keycloak 正常托管 `/js/keycloak.js`（Keycloak JS adapter）
- 重启后 portal 页面 Keycloak SSO 恢复正常

---

## Traefik SSL 证书问题彻底解决（2026-08-07 晚间）

### 根因链
1. **Docker provider 不可用**：`traefik.yml` 启用 `providers: docker: {}` 但容器未挂载 `/var/run/docker.sock`；挂载后 Traefik v3.0.4/v3.1 内置 Docker client 默认 API 1.24，与宿主机 Docker daemon 最低 1.40 不兼容。
2. **TLS 配置写错位置**：`tls.certificates` / `tls.stores` 必须写在 **动态配置**（`dynamic.yml`）里；写在 `traefik.yml`（静态配置）会被 Traefik 完全忽略，回退到自签名证书。
3. **证书文件名不匹配**：实际证书文件是 `fullchain.crt` / `private.pem`，按 certbot 默认写成了 `fullchain.pem` / `privkey.pem`。
4. **YAML 转义错误**：`redirect-www` 的 regex 在双引号里用了 `\.`，YAML 不识别该转义，file provider 解析失败。

### 解法
- **彻底禁用 Docker provider**，所有路由和 TLS 配置收拢到 `dynamic.yml`（file provider）。
- 子域名路由（portal/copilot/outline/nextcloud/gitea/adminer/grafana/keycloak/RAG API）全部静态声明在 `dynamic.yml`。
- `traefik.yml` 只保留 entryPoints、file provider、api、log。
- 删除 compose 中 docker.sock 挂载、`DOCKER_API_VERSION`、所有 Traefik labels。
- TLS 证书配置移到 `dynamic.yml` 顶部，使用实际文件名 `fullchain.crt` / `private.pem`。
- regex 改用单引号避免 YAML 转义问题。

### 当前状态
- `https://portal.junshituan.com`、`https://copilot.junshituan.com` 等子域名 SSL 已正常。
- 证书为通配符 `*.junshituan.com`，**不包含裸域名 `junshituan.com`**；裸域名 HTTPS 需重新申请证书。
- 排查过程已写入 `docs/problemsolving.md`。

### 相关提交
- `1bf5bdd` fix(traefik): correct cert filenames, default cert store, and docker socket mount
- `9c79959` fix(traefik): pin Docker API version for provider client
- `f34a7e9` fix(traefik): upgrade image to v3.1 for newer Docker client
- `ef21fd4` fix(traefik): move all routes to file provider, disable Docker provider
- `4ec169c` fix(traefik): fix YAML escape in redirect-www regex
- `82304c1` fix(traefik): move TLS certificates to dynamic config
- `32da278` fix(traefik): use actual certbot file names fullchain.crt / private.pem
- `1731754` docs: add Traefik SSL troubleshooting guide to problemsolving.md

---

## Cloud Deployment — Traefik 统一网关

### Nginx → Traefik 迁移
- `infrastructure/traefik/dynamic.yml`: 合并所有路由（现有 www/pgweb/attu + RAG copilot/portal/outline/nextcloud/gitea/adminer），并静态声明所有子域名 websecure 路由
- 现有 host 服务通过 `host.docker.internal` 路由，Docker 服务通过内部网络
- SSL: 使用现有 certbot 证书 (`/etc/letsencrypt/live/junshituan.com/`)，TLS 配置在 `dynamic.yml` 的 `tls.stores.default.defaultCertificate`
- `docker-compose.prod.yml`: 生产 overlay，仅保留应用级 URL 环境变量，不再使用 Traefik labels
- `traefik.yml`: web+websecure entrypoints，HTTP→HTTPS 重定向，仅 file provider

### 环境自适应
- `services/portal/config.js`: 通过 `window.location.hostname` 自动检测 localhost vs cloud，计算所有服务 URL
- 三个 portal 页面 (`index.html`, `admin.html`, `qdrant-explorer.html`) 均引入 config.js，zero manual edits

### 内存调优
- Redpanda: 512M → 256M 默认，`REDPANDA_MEMORY` env 可覆盖
- Qdrant: 1G → 512M 默认，`QDRANT_MEMORY` env 可覆盖

### 部署流程
1. `cp .env.example .env` → 填 API keys + domain
2. `systemctl stop nginx`
3. `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`
4. Portal: `https://portal.junshituan.com`，Copilot: `https://copilot.junshituan.com`

### 已知问题
- Redpanda/Qdrant 内存需根据 VM 调整
- `mailpit` 和 `prometheus` 保留（Outline 和 Grafana 依赖）
- 裸域名 `junshituan.com` 不在当前通配符证书中，HTTPS 访问会报错

## Live Incremental Crawl + Webhook

### Webhook 接收器
- 新增 `services/ingestion-api/internal/handlers/webhooks.go`
- `POST /api/v1/webhooks/outline?tenant_id=...&source_id=...`（无需 auth）
- 创建/更新事件 → batcher（5s 窗口去重 + 批量合并）→ 增量 crawl job
- 删除事件 → 立即从 PG + Qdrant 删除文档
- 新增 `FindDocumentByRef` store 方法

### Runner 增量支持
- `runner.go`：`filter.refs` → 跳过 ListDiscover，直接 `FetchByRef` 逐个拉取
- 与 failed 模式共用 `fetchByRefs`（重命名自 `fetchFailedRefs`）
- Traefik 路由：`/api/v1/webhooks` → ingestion-api

### Portal 国际化 + UI
- `index.html` 默认中文，支持切换英文（localStorage 持久化）
- 新增 `qdrant-explorer.html`：Keycloak 鉴权 + rag-admin 角色门控、collection/points 浏览
- Admin navbar 增加 Qdrant + tenant 链接
- 删除 source type bindings 面板（per-instance pipeline 在 modal 中配置）

### 文档
- `docs/05-deployment.md`：完整 cloud 部署指南（demo.com 子域名 + Let's Encrypt SSL）
- `infrastructure/docker-compose.prod.yml`：生产 overlay（SSL + 子域名路由）
- `infrastructure/traefik/dynamic.prod.yml`：生产 Traefik 路由

## Backup Context — 2026-08-06

---

## Admin Portal 修复与改进

### 1. Source Type Default Pipeline 区块重构
- 移除 "use tenant default" 空选项，改为自动选中 tenant default pipeline。
- 将 source-type binding 面板从 Ingestion Pipelines 区块分离为独立 "Source Type Default Pipeline" 区块。
- 标签改为 "default for new {type} sources"，明确这是新建 instance 时的默认值，不影响已有 sources。
- 新建 data source 时，pipeline 下拉框优先选 source-type binding，fallback 到 tenant default。

### 2. Data Sources 安全改进
- `deleteSource()` 新增 `confirm()` 对话框，提示会级联删除 documents/chunks/Qdrant vectors。

### 3. Nextcloud connector 下载修复
- **Bug**: `walk()` 将 WebDAV PROPFIND 返回的相对路径（如 `/remote.php/dav/files/admin/...`）存入 metadata。`Fetch()` → `download()` 直接传给 `http.NewRequestWithContext`，无 scheme/host 导致 `unsupported protocol scheme ""`。
- **Fix**: `nextcloud_connector.go:download()` 对无 `http://`/`https://` 前缀的 href 自动 prepend `c.baseURL`。
- `rag-ingestion-api` 已 rebuild 并重启。

### 4. 数据清理
- 清空 documents (10)、chunks (13)、ingestion_jobs (2)、Qdrant main collection。
- 保留 2 个 data_sources 和 semantic cache collection。
- Kafka topics 删除并自动重建。

### 5. 全量 Crawl（完成）
- Outline: ✅ 230/230，0 失败。
- Nextcloud: ✅ 1004/1004，0 失败（修复 `unsupported protocol scheme ""` 后首次全量成功）。
- 总计: 1,234 docs, ~36k+ chunks, 2 Qdrant collections（general + outline）。

### 6. Portal 首页重设计
- 深色主题，Copilot 作为 Hero 卡片置顶，带 glow 动画。
- 数据源（Outline/Gitea/Nextcloud）独立区块。
- 国际化：默认中文，支持切换英文（localStorage 持久化）。
- Qdrant Explorer 链接加入 admin navbar。

### 7. Qdrant Explorer 页面
- 新建 `qdrant-explorer.html`，Keycloak 鉴权 + rag-admin 角色门控。
- 浏览 collection、查看 points payload，支持删除 collection。

---

## 重构：移除 pipeline_registry 版本化，改为 stable ID + crawl-time snapshot

用户反馈：编辑 pipeline 后点 "Save as new version" 会生成新版本行，导致已绑定该 pipeline 的 data_sources 仍指向旧版本 ID，必须手动重新绑定，这不符合直觉。

改造方案：
- `pipeline_registry` 改为 `(tenant_id, pipeline_name)` 唯一，一行对应一个 pipeline。
- `UpdatePipeline` 改为 `UPDATE` 原行，ID 保持不变；所有绑定到该 pipeline 的 data source 自动使用新版本。
- 可复现性/审计不再靠保留多份 pipeline 行，而是在每次创建 crawl job 时把解析后的完整 `pipeline_config` 快照写入 `ingestion_jobs.pipeline_snapshot`。
- 下游 worker（normalizer / chunker / embedder）优先使用 Kafka 消息里的 `pipeline_snapshot`；没有 snapshot 的 legacy job 仍按原逻辑回查 registry。

涉及文件：
- `infrastructure/postgres/init/002-schema.sql`：去掉 `pipeline_registry.version`，`UNIQUE` 改为 `(tenant_id, pipeline_name)`，`ingestion_jobs` 新增 `pipeline_snapshot JSONB`，`query_log` 去掉 `pipeline_version`。
- `infrastructure/postgres/init/003-seed.sql`：所有 `pipeline_registry` 插入去掉 `version`。
- `infrastructure/postgres/migrations/0001_drop_pipeline_version.sql`：给已有数据库迁移用（去重、保留最新版本、重指 `data_sources.pipeline_id`、删列、加列）。
- `services/management-api/internal/handlers/registry.go`：`pipelineItem` 去掉 `version`；`UpdatePipeline` 改 `UPDATE`；`DeletePipeline` / `RenamePipeline` 简化为单行操作；`ListPipelines` 去掉 `DISTINCT ON`。
- `services/management-api/internal/store/registry.go`：`PipelineTypeByName` 去掉 `ORDER BY version`。
- `services/ingestion-api/internal/store/store.go`：默认 pipeline 查找去掉 `ORDER BY version`；新增 `GetPipelineConfigByID` / `GetPipelineConfigByName`；`CreateJob` / `GetJob` / `FindActiveJobForSource` / `ListJobs` / `scanJob` 增加 `pipeline_snapshot`。
- `services/ingestion-api/internal/models/models.go`：`IngestionJob` 增加 `PipelineSnapshot`。
- `services/ingestion-api/internal/jobs/runner.go`：新增 `ResolvePipelineSnapshot`；`run` 优先使用 `job.PipelineSnapshot` 并写入 Kafka envelope。
- `services/ingestion-api/internal/handlers/handlers.go`：`TriggerIngestion` 在创建 job 前解析 snapshot 并传入 `CreateJob`。
- `services/ingestion-workers/app/pipeline_config.py`：`get_ingestion_config` 支持 `pipeline_snapshot` 参数；去掉 DB 查询里的 `ORDER BY version DESC LIMIT 1`。
- `services/ingestion-workers/app/normalizer_worker.py`、`chunker_worker.py`、`embedding_worker.py`：读取并转发 `pipeline_snapshot`。
- `services/portal/admin.html`：pipeline 下拉框去掉 `(vX)`；保存按钮改为 "Save"；保存/克隆/删除提示去掉版本相关文案；编辑器状态去掉 `pipelineVersion`。
- `docs/02-data-model.md`：同步 schema 描述。

验证与部署：
- `management-api` / `ingestion-api` 编译通过。
- 停止 `management-api`、`ingestion-api`、4 个 ingestion workers、`query-api`，执行迁移脚本 `infrastructure/postgres/migrations/0001_drop_pipeline_version.sql`。
- 迁移结果：保留 1 行/ pipeline，删除 6 条旧版本行；`data_sources.pipeline_id` 已重指向幸存行。
- rebuild 并重启上述所有服务，health check 正常。
- DB 确认：`pipeline_registry` 无 `version` 列，有 `(tenant_id, pipeline_name)` 唯一约束；`ingestion_jobs` 有 `pipeline_snapshot` 列；`query_log` 无 `pipeline_version` 列。

提交：`dcf004b refactor(pipeline): remove pipeline_registry versioning, stable IDs + job-time snapshot`

---

## 修复 Outline source 编辑保存 500 错误

问题：在 admin portal 编辑 Outline Wiki source 后点 **Save changes**，收到：
```
PUT /sources/a103d0c9-bb6e-4eee-abbf-ad5374d282cb → 500:
{"error":"updating data source: number of field descriptions must equal number of destinations, got 12 and 13"}
```

根因：`services/ingestion-api/internal/store/store.go:175` 的 `UpdateDataSource` 在 `RETURNING` 里只返回 12 列，但 `scanDataSource` 期望 13 列——`GetDataSource`/`ListDataSources` 都额外 JOIN 了 `pipeline_name`。

修复：
- `UpdateDataSource` 改为先执行 `UPDATE ... WHERE id = $1`，检查 `RowsAffected()`；
- 更新成功后调用 `s.GetDataSource(ctx, id)` 返回完整行（自动复用 JOIN 逻辑，避免列数不匹配）。
- 与之前 `CreateDataSource` 的修复方式保持一致。

文件变更：`services/ingestion-api/internal/store/store.go`

`rag-ingestion-api` 已 rebuild 并重启。

---

## 数据清理：为重新 crawl 两个数据源做准备

已按用户要求清空历史 ingestion 结果，保留 data source 配置：

| 项目 | 清理前 | 清理后 |
|------|--------|--------|
| documents | 1,234（nextcloud 1,004 + outline 230） | 0 |
| chunks | 51,701 | 0 |
| ingestion_jobs | 10 | 0 |
| Qdrant main collection | `rag_00000000_0000_0000_0000_000000000001_general_zhipu_embedding_2_1024` | 已删除 |
| data_sources | 2 | 2（保留，供重新 crawl） |
| Kafka topics | 6 个 topic 有历史消息 | 已删除并自动重建 |

操作步骤：
1. 停止 `rag-normalizer-worker`、`rag-chunker-worker`、`rag-embedding-worker`、`rag-indexer-worker`。
2. 删除 Kafka topics：`raw.documents`、`normalized.documents`、`chunked.text`、`embeddings.events`、`indexing.events`、`audit.events`。
3. 在 PostgreSQL 中删除 tenant `00000000-0000-0000-0000-000000000001` 的 `ingestion_jobs` 和 `documents`（chunks 级联删除）。
4. 调用 Qdrant API 删除 main RAG collection；semantic cache collection 保留。
5. 重新启动 4 个 ingestion workers。

现在可以从零开始分别对 Nextcloud 和 Outline 发起 crawl。

---

## Admin Portal：Outline Wiki 数据源表单修复

问题：
- Data Sources 编辑表单中，Type 下拉框的 `outline` 选项被 `disabled` 并显示 “(coming soon)”。
- 表单字段只针对 Nextcloud（Base URL / Username / Password / Folder mapping），编辑 Outline source 时无法正确显示/修改其配置。

修复（`services/portal/admin.html`）：
- 启用 `outline` 选项，移除 disabled 与 “coming soon” 文案。
- 新增 Outline 专用字段组：
  - API Base URL（内部 API，默认 `http://outline:3003`）
  - Public URL（citation 用浏览器地址，默认 `http://localhost:6030`）
  - API Token（敏感字段，edit 模式下留空表示沿用已存 token）
- 映射编辑器重构为与类型无关的 `mapping-row` / `m-key` / `m-value`，避免 Outline 配置里出现 “folder” 字样：
  - Nextcloud 下标签/占位符显示 `Folder → classification mapping`
  - Outline 下标签/占位符显示 `Collection → ACL tag mapping`
- 切换 Type 时，字段组、映射标签、占位符、添加按钮文案都会联动更新。
- `buildSourceConfig()` 按 source type 生成正确结构：
  - Nextcloud：`{base_url, username, password, folders}`
  - Outline：`{api_base_url, public_url, api_token, collections}`
- 移除 Ingestion pipeline 下拉框中的 `(use type default)` 占位选项：
  - 直接列出所有 ingestion pipeline，默认 pipeline 标注 `★ default`。
  - 新增/编辑 source 时，若未指定 `pipeline_id` 则自动选中租户默认 ingestion pipeline。
  - `buildSourcePayload()` 始终显式带上 `pipeline_id`，避免“隐式默认”带来的困惑。
- 数据源 add/edit 表单改为 **popup modal**：
  - 不再内嵌在 Data Sources 卡片下方，点击 `+ Add source` 或 `Edit` 弹出居中窗口。
  - Modal header 显示当前 source type badge（Nextcloud / Outline wiki）。
  - 切换 Type 时 header subtitle、badge、字段组、映射标签同步变化。
  - 支持点击 overlay、按 Escape、点 ×/Cancel 关闭 modal。

### 修复 Nextcloud test connection 超时
- 问题：admin portal 中 Test connection 对 Nextcloud 报 `context deadline exceeded`（PROPFIND Engineering/dataset 超时）。
- 根因：`TestDataSourceConnection` 15s 超时；`nextcloud_connector.walk()` 在 `limit=1` 时仍会递归进入子目录，直到找到第一个文件，深层目录可能超时。
- 修复：
  - `walk()` 在递归进入子目录前也检查 `limit`，达到数量后立即停止。
  - `TestDataSourceConnection` 超时从 15s 提高到 30s。
- `rag-ingestion-api` 已 rebuild 并重启。

### 修复 Outline test connection 误报 missing
- 问题：编辑已存在的 Outline source 时，Test connection 提示 `missing: API Base URL, API Token`。
- 根因：早期创建的 Outline source config 里只有 `api_token` + `collections`，没有 `api_base_url`/`public_url`（connector 内部有默认值）。modal 编辑表单从 cfg 读取，导致这两个字段为空；同时 edit 模式下 token 字段为空应视为“保留原值”，却被 required 校验拦截。
- 修复：
  - `resetSourceForm()` 对 Outline 的 `api_base_url`/`public_url` 使用 `cfg 值 || 连接器默认值`。
  - `testSourceConnection()` 先判断 edit + secret 为空，提示“输入 token/password 测试，或直接 Save 保留原值”；不再报 missing。
  - add 模式下仍要求填写所有必填项。
- `testSourceConnection()` 增加按 source type 的必填项校验：
  - Nextcloud：Base URL、Username、Password 必填。
  - Outline：API Base URL、API Token 必填。
  - 缺失字段直接在前端提示，不再把不完整配置发到后端。
- Edit 模式下 secret 字段为空时发送 `"***"`，后端 `mergeMaskedConfig` 会保留原值。

注意：
- `services/portal` 通过 nginx volume mount 到容器，刷新浏览器即可生效，无需 rebuild 镜像。

---

## 文档同步更新（Outline / 多数据源 / Admin UI 相关）

为使 `docs/` 下文档与当前实现保持逻辑一致，已更新以下文档：

| 文档 | 主要更新 |
|------|----------|
| `docs/01-architecture.md` | L0 数据源加入 Nextcloud；Qdrant 向量维度改为 1024；EMBED 步骤改为 `zhipu-embedding-2` |
| `docs/02-data-model.md` | `source_type` 枚举加入 outline/nextcloud；chunk embedding 改为 `vector(1024)`；collection 命名/维度/示例更新 |
| `docs/03-api-design.md` | 注册 source 增加 Outline 示例；ingestion `mode` 改为 `full \| failed`；citation 示例增加 `source_type`/`source_ref`/`url` |
| `docs/04-component-details.md` | Qdrant collection 说明加入 outline；Embedding Service 改为 zhipu-embedding-2 / 1024d |
| `docs/08-audit-security-handbook.md` | ACL tag 从 `dept:engineering` 改为 plain group `engineering`；Qdrant ACL pre-filter 标记为已实现；模型名改为 `deepseek-standard` |
| `docs/09-demo-runbook.md` | Keycloak 端口改为 6010；移除 Ollama；Phase 2 改为 Nextcloud + Outline 注册/测试/crawl；Phase 3 增加跨 source 查询；summary card 同步 |
| `docs/13-data-sources.md` | 顶部表格加入 Outline/Nextcloud；新增 Outline Wiki 和 Nextcloud 实现章节；数据量估算改为 1024d |
| `docs/15-conversation-chat-ui.md` | citation 响应示例增加 `source_type`/`source_ref`/`nextcloud_file_id`/`url`；新增“Clickable Source Links”小节说明 Nextcloud/Outline 链接构造 |

已提交并 push。

---

## Outline Wiki Connector 与多数据源查询

### 1. 实现 Outline Wiki data connector
- 新增 `services/ingestion-api/internal/connectors/outline_connector.go`：
  - 实现通用 `Connector` 接口（`Connect`/`ListDiscover`/`Fetch`/`FetchByRef`/`FetchAll`/`Close`）。
  - 配置项：`api_base_url`（内部 API，默认 `http://outline:3003`）、`public_url`（浏览器链接，默认 `http://localhost:6030`）、`api_token`、`collections` 映射。
  - `collections` 将 Outline collection 名映射到 ACL tag（如 `Engineering` → `engineering`）；未配置时以 collection 名小写作为 tag。
  - 分页调用 `collections.list` + `documents.list`；`documents.info` 返回 `{data: {...}}` 结构，已正确解包。
- 在 `services/ingestion-api/internal/connectors/interface.go` 注册 `outline` source type。
- `handlers.go` 已把 `api_token`/`token` 列为敏感字段，返回时脱敏为 `***`。

### 2. 修复 ingestion-api 注册 source 的 SQL 字段不匹配
- `services/ingestion-api/internal/store/store.go`：`CreateDataSource` 先 `INSERT` 取回 `id`，再调用 `GetDataSource` 返回完整行（含通过 JOIN 解析的 `pipeline_name`）。
- 修复前报错：`number of field descriptions must equal number of destinations, got 12 and 13`。

### 3. 保留 connector 元数据到 MinIO/消息
- `services/ingestion-api/internal/jobs/runner.go`：`processDocument` 现在把 connector 提供的原始 `ref.Metadata`（含 `url`、`collection_id` 等）合并到发送给下游的 envelope metadata 中，避免 citation 需要的 URL 在 pipeline 中丢失。

### 4. Outline 数据接入与索引
- 已注册 source：`source_id=a103d0c9-bb6e-4eee-abbf-ad5374d282cb`，`source_type=outline`，绑定 `default-pipeline`。
- 全量 crawl 完成：230/230 文档，0 失败。
- PostgreSQL：`outline` 230 篇文档，1,364 个 chunks；与 nextcloud 1,004 篇/50,337 chunks 共存于同一 tenant。
- Qdrant：`rag_00000000_0000_0000_0000_000000000001_general_zhipu_embedding_2_1024` 共 51,701 points，状态 green。

### 5. Query / Chat 支持 Outline citation 链接
- `services/query-api/app/api/chat_routes.py`：`_enrich_citations` 额外从 `documents.metadata->>'url'` 读取 URL 并回写到 citation。
- `services/chat-ui/index.html`：`citationLink()` 新增 `outline` 分支，优先使用 metadata 里的 `url`，回退到 `http://localhost:6030/doc/{source_ref}`。
- 实测 Copilot chat 中 Outline 文档 citation 标题可点击，直达对应 Outline 页面。

### 6. 多数据源 + ACL 隔离验证
| 用户 | Keycloak groups | 查询 | 结果 | 说明 |
|------|-----------------|------|------|------|
| alice.chen | engineering, admin | `What is Kubernetes Resource Quotas?` | ✅ 回答，引用 Outline `Resource Quotas` | engineering collection |
| alice.chen | engineering, admin | `What is Kubernetes Pod Security Admission?` | ✅ 回答，引用 Outline `Kubernetes Pod Security Admission` | engineering collection |
| diana.chen | legal | `What is GDPR Article 99 about?` | ✅ 回答，引用 Outline `GDPR Article 99` | legal collection |
| alice.chen | engineering, admin | `What is GDPR Article 99 about?` | ❌ 无法回答 | Alice 不在 legal group，ACL fail-closed 正确 |

- 所有文档进入同一 `general` vector space / `zhipu-embedding-2` collection，实现“同 model 多数据源共享 ANN graph”的设计；ACL 在 retrieval 后本地过滤。

### 7. 仍存在的已知限制
- Alice 在 Outline Wiki 前端因历史原因仍可能看到 Legal collection（Outline 自身 ACL 与 RAG ACL 是两层），但 RAG query 已按 Keycloak groups 正确隔离。
- 某些查询（如跨 nextcloud + outline 的同类主题）reranker 可能只把其中一个 source 的 chunk 排进 top5，导致 citation 只显示一个 source。这是当前 reranker 能力限制，非 routing/ACL 问题。
- `POST /api/v1/query` 端点尚未像 chat 一样对 citation 做 `source_type`/`source_ref`/`url`  enrichment；Copilot chat 已完整支持。

---

## Outline Wiki 多数据源准备（集中管理权限）

### 1. 服务状态
- Outline 容器已启动，`http://localhost:6030/` 返回 200。
- Alice Chen API key：`ol_api_VRQvkmj06f4QMuMaIy1qMIAgGyXbBlM8Q86qWm`（workspace admin）。
- Diana Chen API key：`ol_api_ac1cshFjeWWSQsJX5AGvQCgHQmMhixl6uvMZhN`（Legal group）。

### 2. 从 Keycloak 同步的 Group
| Group | Keycloak ID | Outline Group ID |
|-------|-------------|------------------|
| engineering | `fe53857b-20b6-4653-8e02-96a7d03d51ab` | `22bf278b-e5c8-40ca-bb82-a0e405246baf` |
| legal | `88d2d637-8851-4623-966d-aff50494d56c` | `e203af23-37c3-4791-8216-148de161bb16` |

### 3. 用户与 Group 映射
- `alice.chen` → Engineering group（Outline admin）。
- `diana.chen` → Legal group。

### 4. Collection 隔离
| Collection | ID | 所属 Group | 默认权限 | 结果 |
|------------|----|------------|----------|------|
| Engineering | `c7ed2bda-543c-4a28-8868-ab478a618802` | Engineering (read_write) | `null`（private）| 仅 Engineering group 可见 |
| Legal | `c2e3b8f9-e4aa-4dd1-98f9-51440098f3c0` | Legal (read_write) | `null`（private）| 仅 Legal group 可见 |

- 已确认：用 Diana 的 token 调用 `/api/collections.list` 只能看到 `Legal` + 默认 `Welcome`，看不到 `Engineering`。
- 实现方式：把 collection 的默认 `permission` 设为 `null`，去掉所有 workspace member 的默认读权限，只保留对应 group 的 `read_write` ACL。

### 5. 临时文件清理
- 删除 `tmp_create_apikey.sql`、`tmp_create_diana_apikey.sql`。

### 6. 公开测试数据已批量导入 Outline

使用 `scripts/seed_outline_bulk.py` 批量抓取并导入：

| Collection | 数量 | 来源 |
|------------|------|------|
| Engineering | **~129 篇** | [kubernetes/website `content/en/docs/concepts/`](https://github.com/kubernetes/website/tree/main/content/en/docs/concepts) 下的 markdown 概念文档 |
| Legal | **101 篇** | GDPR 99 个 Article（从 [EUR-Lex](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=celex%3A32016R0679) 拆分）+ CCPA 全文 + Contract Killer 3 示例合同 |

- Engineering 第一批导入：创建 126 篇成功，29 篇因 Outline 内部错误/网络超时失败（保留 3 篇最初手动导入的 K8s 文档，总量约 129 篇）。
- Legal 导入：GDPR Article 1–99 全部成功，加上已有的 CCPA 全文和 Contract Killer 模板，共 101 篇。
- 脚本参数化：`OUTLINE_ADMIN_TOKEN` 从环境变量读取，不硬编码密钥。

### 7. 下一步
- 实现 Outline wiki connector / crawler，按 collection 拉取文档并附带 group-level ACL metadata。
- 接入 RAG ingestion pipeline（与 nextcloud 共用 `general` vector space，或单独配置）。

---

# Checkpoint Summary — 2026-08-05

## Citation 体验修复

### 1. Nextcloud citation 直接打开文件
- `services/chat-ui/index.html`：`citationLink()` 对 Nextcloud 文档使用 `apps/files/files/{fileid}?dir={dir}&openfile=true`。
- 之前使用 `apps/files/?dir=...&scrollto=...` 只会定位到目录；`/f/{fileid}` 会重定向但不一定稳定唤起 viewer；手动验证 `apps/files/files/{fileid}?dir={dir}&openfile=true` 可稳定打开 PDF。
- `rag-chat-ui` 容器已重启，新链接已生效。

### 2. 同一文档多 chunk 去重
- `services/query-api/app/orchestration/pipeline.py`：`_extract_citations()` 现在按 `doc_id` 去重，多个 chunk 引用同一文件时只显示一条 citation。
- 同时重写回答中的 `[Source N]` 标记，使其与去重后的 citation 索引保持一致。
- 实测 HPKE 查询：之前同一 `rfc9180.pdf` 出现 3 条 citation，现在合并为 1 条。

---

## Query Pipeline 置信度与表格查询修复

### 1. 问题
- 表格/数据类查询（如 Alabama population、alcohol consumption）频繁触发 confidence gate，返回 fallback。
- 跨编码器 reranker（ms-marco-MiniLM）对旧索引中的**巨型 table chunk**（整个 Excel 表一个 chunk）打分极低，因为它在 512 token 处截断，且不擅长理解表格格式。
- LLM prompt 没有携带文档标题，导致 Alabama 查询时 LLM 因 chunk 内未出现 "2014" 而拒绝回答。
- Pod Security Admission 查询原本返回拒绝，因为检索到的文档是 Pod Security **Policy/Standards**，不是 Admission。

### 2. 修复
- **Reranker 与原始检索分数混合**（`services/query-api/app/orchestration/pipeline.py`）
  - 跨编码器只用于重排，最终分数 = `0.3 * 归一化 reranker 分数 + 0.7 * 原始 hybrid 检索分数`。
  - 可通过 `RERANK_BLEND_ALPHA` 环境变量调整。
  - 这样 dense retrieval 找到的表格 chunk 不会被 reranker 完全压到末尾。
- **Prompt 增加文档标题**
  - `_build_prompt()` 现在在每个 Source 前显示 `[Source N] {title}`。
  - LLM 能从 `2014_usa_states.xlsx` 标题推断数据年份，减少误拒。
  - prompt 措辞也更鼓励 LLM 在上下文包含明确事实时直接回答。
- **Reranker service 长文本窗口**（`services/reranker-service/app/main.py`）
  - 对超过 token 限制的 passage 做滑动窗口 rerank，取最高窗口分。
  - 避免 512 token 截断导致表格/长段落 relevant 部分被截掉。
- **Stream endpoint 适配**：`routes.py` 的 `query/stream` 现在传递 `RetrievedChunk` 列表而非纯字符串，保持 prompt 一致。

### 3. 当前可用 Sample Queries
| 查询 | 状态 | 引用 |
|------|------|------|
| What is HPKE and what does RFC 9180 define? | ✅ | rfc9180.pdf |
| What is the KTREE transform in RFC 9227? | ✅ | rfc9227.pdf |
| What cipher algorithms are used by RFC 9227 transforms? | ✅ | rfc9227.pdf |
| What does RFC 9019 describe about IoT firmware updates? | ✅ | rfc9019.pdf |
| What was Alabama's population in the 2014 USA states data? | ✅ | 2014_usa_states.xlsx |
| What is the Process ID Limits and Reservations Kubernetes concept about? | ✅ | concepts_policy_pid-limiting.md |

### 4. 仍受限的查询
- **Which country had the highest alcohol consumption in the 2010 alcohol consumption by country data?** — 根因是当前 `cross-encoder/ms-marco-MiniLM-L-6-v2` reranker 只有 512 tokens，对巨型 table chunk 打分极低，把正确 chunk 挤出 top5。企业级修复应换用更长上下文的 reranker（如 `jina-reranker-v2-base-multilingual`，8K tokens）。**当前决定保持不变，暂不更换 reranker。**
- **What is the Kubernetes Pod Security Admission policy and how does it work?** — 当前语料中只有 Pod Security **Policy/Standards** 文档，缺少专门讲 Pod Security Admission 的文档。检索到的上下文不足以直接回答 "how does it work"。

### 5. Commit / Push
- Commit: `e88c983`
- 已 push 到 `origin master`

---

## Query Pipeline 质量提升（向 99% 成功率推进）

### 1. 改动
- **新增 Reranker Service** (`services/reranker-service/`)
  - 独立容器 `rag-reranker-service`，运行 `cross-encoder/ms-marco-MiniLM-L-6-v2`。
  - 暴露 `POST /rerank` 和 `GET /health`；模型懒加载并缓存在命名卷 `reranker_model_cache`。
  - Dockerfile 使用 CPU-only PyTorch，避免 CUDA 依赖膨胀。
- **query-api 接入 cross-encoder reranker** (`services/query-api/app/orchestration/pipeline.py`)
  - `_rerank` 现在优先调用 `reranker-service`。
  - 服务不可用时自动回退到原有 MMR 启发式，保证可用性。
  - 新增 `RERANKER_SERVICE_URL` 环境变量，已在 `docker-compose.yml` 中配置。
- **表格数据 chunk 策略优化**
  - `services/doc-parser/app/main.py`：解析 XLSX / DOCX 表格时，把第一行识别为 `Table`（表头），后续行识别为 `TableRow`，并把表头写入每行 metadata。
  - `services/ingestion-workers/app/chunker_worker.py`：
    - 预处理表格元素，把表头文本 prepend 到每一行，确保每个 table chunk 自包含（如 `Rank | State | Population\n1 | Alabama | 4849377`）。
    - 根据 source element 类型设置 `chunks.chunk_type`（`paragraph`/`table`/`list`/`code`）。
- **Answer confidence 改进** (`services/query-api/app/orchestration/confidence.py`)
  - 从简单 5+ 字符 unigram overlap 改为混合信号：unigram + bigram overlap（按词 specificity 加权）+ 数字/实体精确匹配 + context coverage。
  - 对 paraphrase 和表格问答更友好，降低误拒率。
- **基础设施**
  - `infrastructure/docker-compose.yml`：新增 `reranker-service`（1536M 内存限制，模型加载需要 >384M）、`reranker_model_cache` 卷、query-api 增加 `RERANKER_SERVICE_URL`。
  - 内存预算注释更新为包含 reranker 服务。

### 2. 文档
- `docs/04-component-details.md`：新增 Reranker Service 章节，更新 Chunker Worker 描述，更新 Query API Orchestration 组件列表。

### 3. 验证状态
- `rag-reranker-service` 已构建并启动；模型从宿主机预下载后挂载到命名卷 `reranker_model_cache`，首次加载后后续请求约 1–3s。
- `rag-query-api` 已重启并验证 reranker 调用：日志中出现 `Cross-encoder rerank: ...` 且无 fallback。
- 示例查询验证：
  - ✅ `"What is HPKE and what does RFC 9180 define?"` → 正确回答并引用 `rfc9180.pdf` [Source 1]；retrieval_confidence=0.9438, answer_confidence=0.9167。
  - ✅ `"What are the main components of the HPKE key schedule?"` → 正确回答并引用 `rfc9180.pdf` [Source 2]；retrieval_confidence=0.6607, answer_confidence=0.375。
- **Copilot Chat UI 已打通**：`chat_routes.py` 不再直接调用 DeepSeek，而是调用 `RAGPipeline.execute()`；`/api/v1/chat/conversations/{id}/messages` 和 `/messages/stream` 均返回带 citation 的 assistant 消息。`rag-chat-ui` 容器已启动。
- **修复 chat-ui stream 未传 Authorization**：导致通过 Keycloak 登录后 ACL 因 groups 为空而全部拒绝；已为 `/messages/stream` 请求补上 `Authorization: Bearer <token>`。
- **citation 支持可点击链接**：后端从 PostgreSQL 补全 `source_type`/`source_ref`，前端对 Nextcloud 文档生成 `http://localhost:6032/apps/files/?dir=...&scrollto=...` 链接，点击后在新标签页打开源文件。
- **citation 直接打开文件**：通过 WebDAV PROPFIND 批量回填 993/1004 个 Nextcloud 文档的 `nextcloud_file_id`；前端优先使用 `openfile=<file_id>` 参数，点击 citation 会直接打开 PDF/文件预览，而不是只定位到目录。
- 表格类查询（如 Alabama population）仍受限于**旧索引中的表格 chunk 格式**；表格 chunk 策略优化仅对**新 crawl** 的文档生效，已存在的索引不会自动变更。重 crawl 后可验证表格问答。
- 已 commit & push：
  - `f4aa70a` feat(query): add cross-encoder reranker service and improve retrieval confidence
  - `366c875` fix(chat): wire copilot chat API to RAG pipeline so citations appear

---

## Query Pipeline 评估与 ACL/认证修复

### 1. 发现的问题
- 之前 `POST /api/v1/query` 返回 `acl_denied_count=20`、答案为空，根本原因是：
  - Keycloak token 没有 `groups` claim。
  - `query-api` 只读 `X-User-Groups` 头，而 Traefik 没传这个头，导致用户 groups 为空，ACL fail-closed。
- 另外 smart routing 把简单查询路由到 `deepseek-cheap`，加上 query-time Presidio 输出脱敏，导致部分事实性问题回答质量/置信度下降。

### 2. 修复
- **Keycloak**：给 `portal` / `rag-api` / `rag-ui` 三个 client 添加 `groups` group-membership mapper（已通过 Admin API 应用到运行中的 realm，并同步更新 `realm-export.json`）。
- **query-api middleware** (`services/query-api/app/main.py`)：
  - 解析 `Authorization: Bearer` token payload，提取 `groups`、`tenant_id`、`preferred_username`。
  - 把 group path（如 `/acmecorp/Engineering/Platform Engineering/admin`）展开为 `acmecorp`、`engineering`、`platform engineering`、`admin` 等，用于 ACL 匹配。
  - 仍保留 `X-User-Groups` 头作为测试覆盖手段。
- **query-api pipeline** (`services/query-api/app/orchestration/pipeline.py`)：新增 `OUTPUT_REDACTION_ENABLED` 开关。
- **docker-compose.yml**：query-api 增加 `SMART_ROUTING_ENABLED=false`、`OUTPUT_REDACTION_ENABLED=false`、`ANSWER_CONFIDENCE_THRESHOLD=0.15`。
- 已 rebuild 并重启 `rag-query-api`。

### 3. 实测结果（post-fix）
成功且有 citation 的查询：
- `"What is the KTREE transform in RFC 9227?"` → 正确回答并引用 `rfc9227.pdf` [Source 2/4]
- `"What cipher algorithms are used by RFC 9227 transforms?"` → Magma / Kuznyechik，引用 `rfc9227.pdf`
- `"What does RFC 9019 describe about IoT firmware updates?"` → 正确回答并引用 `rfc9019.pdf`
- `"What is the process ID limits and reservations Kubernetes concept about?"` → 正确回答并引用 `concepts_policy_pid-limiting.md`
- `"Which US state had rank 1 in the 2014 USA states dataset?"` → Alabama，引用 `2014_usa_states.xlsx`
- `"What was Alabama's population in the 2014 USA states data?"` → 4,849,377.0，引用 `2014_usa_states.xlsx`

仍会失败的典型查询：
- 过于宽泛的 `"What does RFC 9000 define?"`、"What is the main topic of RFC 9012?" —— 检索到的 top chunks 不够直接，LLM 拒绝回答。
- Excel 表格类 `"Which country has the highest alcohol consumption..."`、`"What was Alabama's population in 2014?"` —— 当前索引中表格仍是旧的大 paragraph chunk 格式，语义检索不够精确，confidence gate 触发 fallback。重 crawl 后可验证新表格 chunk 策略。

### 4. 静态成功率评估
- **架构/链路**：完整（rewrite → multi-target retrieve → ACL pre-filter → rerank → generate → citation）。
- **认证/ACL**：已修复。
- **对明确、事实性、关键词清晰的查询**：成功率约 **90–95%**。
- **对模糊、需要跨表格聚合、或 top chunks 不直接的查询**：成功率明显下降，目前 **不到 99%**。

### 5. 推荐的 sample queries（已验证能检索并引用）
1. `What is the KTREE transform in RFC 9227?`
2. `What cipher algorithms are used by RFC 9227 transforms?`
3. `What does RFC 9019 describe about IoT firmware updates?`
4. `What is the Process ID Limits and Reservations Kubernetes concept about?`
5. `Which US state had rank 1 in the 2014 USA states dataset?`
6. `What was Alabama's population in the 2014 USA states data?`

### 6. 下一步如要冲 99%
- ✅ query-time reranker 已换成 cross-encoder（`reranker-marco`）并验证生效。
- 对 Excel/表格数据做更好的 chunk 策略（已在代码层面实现表头 prepend + chunk_type=table，但需重 crawl 旧表格文档后生效）。
- 继续改进 `answer_confidence` 计算（当前是 n-gram overlap，对 paraphrase 仍可能误拒）。

### 7. 文档
- `docs/04-component-details.md`：ACL groups 来源改为 JWT `groups` claim。

---

## Pipeline 重命名支持

### 1. 问题
- Admin UI 之前无法修改 pipeline 名称，只能 clone 出新 pipeline 再手动删旧。
- 新增 outline/wiki 等数据源时，往往需要新建 ingestion pipeline 换 embedding model / vector space，名称必须可管理。

### 2. 新增 API
- `POST /api/v1/pipelines/:id/rename`
  - 请求体：`{"new_name": "..."}`
  - 行为：创建同名新版本 pipeline → 迁移 `source_type_pipelines` 绑定 → 迁移 `data_sources.pipeline_id` → 软删除旧 pipeline 所有版本。
  - 禁止覆盖已存在的 active pipeline；目标名称若有 inactive 旧记录会先清理，避免唯一约束冲突。
- `services/management-api/main.go` 已注册路由。

### 3. Admin Portal
- pipeline 工具栏新增 **Rename** 按钮。
- `rag-management-api` 已 rebuild 并重启。

### 4. 验证
- `semantic-query` → `semantic-query-v2` → `semantic-query` 重命名成功，绑定与 data source 引用同步迁移。

### 5. 文档
- `docs/03-api-design.md` 补充 `POST /pipelines/:id/rename`。

### 6. Commit / Push
- Commit: `b24a31a`
- 已 push 到 `origin master`

---

## Ingestion/Query Pipeline 区分清理 + 删除/New 功能

### 1. 设计澄清
- **Ingestion pipeline** 只负责 parse → chunk → embed → index；不同 ingestion pipeline 的差异应体现在 **parser/chunker/embedding model/vector space** 上。
- **Query pipeline** 才负责 rewrite → retrieve → rerank → generate；`keyword` / `semantic` 的偏向属于 query 侧 retriever 配置，不应出现在 ingestion 侧。

### 2. Seed / 运行时 DB 清理
- `infrastructure/postgres/init/003-seed.sql`：
  - 删除 `keyword-pipeline` 与 `semantic-pipeline` 两个 **ingestion** pipeline。
  - 新增 `keyword-query` 与 `semantic-query` 两个 **query** pipeline。
  - `default-pipeline` 保持为唯一默认 ingestion pipeline。
- 运行时 DB 已同步：旧 ingestion keyword/semantic pipeline 标记 `is_active=false`；新增 query keyword/semantic pipeline；清理多版本 `default-pipeline` 的重复 `is_default`。

### 3. Management API
- `services/management-api/internal/handlers/registry.go`：新增 `DeletePipeline` handler。
  - 禁止删除 default pipeline（需先设置其他 default）。
  - 软删除该 pipeline 的所有版本。
  - 自动清理 `source_type_pipelines` 绑定，并把 `data_sources.pipeline_id` 置空。
- `services/management-api/main.go`：注册 `DELETE /api/v1/pipelines/:id`。

### 4. Admin Portal (`services/portal/admin.html`)
- Ingestion pipeline 下拉框现在只显示真正的 ingestion pipeline（如 `default-pipeline`）。
- Query pipeline 下拉框显示 `default-query`、`keyword-query`、`semantic-query`。
- 操作栏新增：
  - **New pipeline** — 以当前/默认 pipeline config 为模板新建 pipeline。
  - **Delete pipeline** — 删除当前 pipeline（含所有版本）。
- `rag-management-api` 已 rebuild 并重启；portal 为 volume mount，刷新页面即生效。

### 5. 验证
- `GET /api/v1/pipelines?pipeline_type=ingestion` → 只剩 `default-pipeline`。
- `GET /api/v1/pipelines?pipeline_type=query` → `default-query`、`keyword-query`、`semantic-query`。
- `DELETE /api/v1/pipelines/:id` endpoint 已可用。

### 6. 文档
- `docs/03-api-design.md`：补充 `DELETE /pipelines`、query pipeline 示例说明、keyword/semantic-query 定位。

### 7. Commit / Push
- Commit: `568e5bf`
- 已 push 到 `origin master`

---

## 移除 GPT-4o 模型支持

- 从 `infrastructure/postgres/init/003-seed.sql` 删除 `gpt-4o-fallback` model 注册。
- 从 `default-pipeline` 与 `default-query` 的 `generator` 配置中删除 `fallback_model` / `fallback_conditions`。
- `infrastructure/litellm/config.yaml` 删除 `gpt-4o-fallback` entry。
- `services/query-api/app/routing/router.py`：premium tier 默认改为 `deepseek-standard`（不再指向 `gpt-4o-fallback`）。
- 文档清理：`docs/01-architecture.md`、`docs/04-component-details.md`、`docs/05-deployment.md`、`docs/06-evaluation.md`、`docs/03-api-design.md` 中相关 fallback/gpt-4o 描述改为 DeepSeek-only。
- 环境变量：`infrastructure/.env.example`、`docker-compose.yml`、`docker-compose.prod.yml` 删除 `OPENAI_API_KEY`（`ANTHROPIC_API_KEY` 保留但当前未使用）。
- 运行时 DB：删除 `model_registry` 中 `gpt-4o-fallback` 行；清理 `pipeline_registry` 中所有含该 fallback 的 generator 配置。
- `rag-litellm` 已重启，配置生效。
- Commit: `0272320`
- 已 push 到 `origin master`

---

## Pipeline 数据模型 + Admin UI 重构

### 1. 设计变更
- `pipeline_registry` 拆分为 `ingestion` 和 `query` 两种 `pipeline_type`：
  - ingestion pipeline：parse → chunk → embed → index，产出 `(vector_space, embedding_model)` 检索目标。
  - query pipeline：rewrite → retrieve → rerank → generate，可显式配置 `retrieval.targets`。
- 每个 tenant 每种 type 各有一个 default pipeline。
- 数据源支持三级 ingestion pipeline 解析：
  1. `data_sources.pipeline_id`（per-source override）
  2. `source_type_pipelines`（per source-type default）
  3. tenant default ingestion pipeline

### 2. 数据层改动
- `infrastructure/postgres/init/002-schema.sql`：
  - `pipeline_registry` 新增 `pipeline_type` 列。
  - `data_sources` 新增 `pipeline_id` 外键。
- `infrastructure/postgres/init/003-seed.sql`：
  - `default-pipeline`、`keyword-pipeline`、`semantic-pipeline` 标记为 `ingestion`。
  - 新增 `default-query` query pipeline。
- `infrastructure/postgres/init/006-source-type-pipelines.sql`：
  - migration/backfill + `source_type_pipelines` 表。

### 3. 服务层改动
- `services/management-api/`：
  - `ListPipelines` 支持 `?pipeline_type=` 过滤。
  - `CreatePipeline`/`UpdatePipeline` 校验并写入 `pipeline_type`。
  - `SetDefaultPipeline` 按 type 分别设置默认。
  - 新增 `GET /api/v1/retrieval-targets`，返回 ingestion-derived 可检索目标。
  - `validate.go` 按 type 分支校验 ingestion/query 配置。
- `services/ingestion-api/`：
  - data source create/update 支持 `pipeline_id`。
  - source list/get 返回 `pipeline_id` 与解析后的 `pipeline_name`。
  - crawl/runner 按上述三级顺序解析 ingestion pipeline。
- `services/query-api/app/registry/store.py`：
  - `get_pipeline_config` 只查 `pipeline_type='query'`。
  - `get_ingestion_targets` 只查 `pipeline_type='ingestion'`。

### 4. Admin Portal (`services/portal/admin.html`)
- 拆分为独立的 **Ingestion Pipelines** 与 **Query Pipelines** 区块。
- Ingestion editor：仅展示 ingestion chain（parser/chunker/embedder/indexer），可配置 `vector_space` 与 `query_enabled`。
- Query editor：仅展示 query chain（rewriter/retriever/reranker/generator），新增 **Retrieval Targets** 面板，可选目标由 `GET /api/v1/retrieval-targets` 填充。
- Data Sources 表单与列表支持 per-source `pipeline_id` 覆盖。

### 5. 网关与认证
- `infrastructure/traefik/dynamic.yml` + `docker-compose.yml`：management-api 路由增加 `/api/v1/retrieval-targets`。
- `infrastructure/keycloak/realm-export.json`：`rag-api` client 增加 `tenant_id` user-attribute mapper，与服务账号 / 直接访问授权令牌保持一致。

### 6. 验证
- `GET /api/v1/pipelines?pipeline_type=query` → 返回 `default-query`。
- `GET /api/v1/retrieval-targets` → 返回 `[{"vector_space":"general","embedding_model":"zhipu-embedding-2"}]`。
- `GET /api/v1/sources` → 返回 nextcloud source，解析为 `default-pipeline`。
- `POST /api/v1/query`（KTREE）→ pipeline 正常执行，metadata 包含 `retrieval_targets` 与 `collections_searched`。

### 7. Commit / Push
- Commit: `1d17c60`
- 已 push 到 `origin master`

### 8. 文档更新
- `docs/03-api-design.md`：更新数据源注册、pipeline registry、retrieval-targets 接口说明。
- `docs/04-component-details.md`：更新 PostgreSQL schema、Keycloak client mapper 说明。
- `docs/01-architecture.md`：更新 query flow，明确 query pipeline 加载与 target 推导。

---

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

## Query Pipeline 改造（2026-08-05）

### 1. LLM Generator 抽象
- 新增 `services/query-api/app/generation/`：`BaseGenerator`、`LiteLLMGenerator`、`ProviderRegistry`
- `pipeline.py` 不再直接调用 `httpx` 访问 LiteLLM，统一通过 `get_generator()` / `GenerationRequest`
- 后续新增 LLM provider 只需实现 `BaseGenerator` 并注册，零侵入 pipeline

### 2. 置信度检查 + 低分答案拒绝
- 新增 `services/query-api/app/orchestration/confidence.py`
- 结合 retrieval confidence（top chunks 质量）与 answer confidence（output guard grounding score）
- 默认阈值 0.25，可通过环境变量覆盖；低于阈值返回：
  `"Based on the available documents, I cannot answer this question with confidence."`
- metadata 中返回 `retrieval_confidence`、`answer_confidence` 及阈值，便于观测

### 3. Citation 解析
- `QueryResponse` 新增 `citations` 字段
- Pipeline 解析 LLM 回答中的 `[Source N]` 标记，映射回对应的 chunk，返回结构化引用：
  `index`, `chunk_id`, `doc_id`, `title`, `content_snippet`, `relevance_score`

### 4. ACL 从后过滤改为预过滤
- **之前**：Qdrant / PG 召回后再本地丢弃无权限 chunk，存在“先检索后过滤”的泄露面
- **现在**：
  - Qdrant dense ANN 使用 `must: { min_should: [is_empty acl_tags, match any user_groups] }` 预过滤
  - PostgreSQL BM25 使用 `acl_tags ?| $groups` + untagged fallback 预过滤
  - 本地 `ACLFilter` 仍保留作为二次校验
- 索引支持：
  - PostgreSQL: `CREATE INDEX idx_chunks_acl_tags ON chunks USING GIN(acl_tags);`
  - Qdrant: `acl_tags` keyword payload index（新 collection 由 `indexer_worker` 自动创建；现有 collection 已补建）

### 5. Commit / Push
- Commit: `0e570c1`
- 已 push 到 `origin master`

### 6. 文档更新
- `checkpoint-summary.md`：新增 Query Pipeline 改造章节
- `docs/01-architecture.md`、`04-component-details.md`、`17-tenant-model.md`：移除 OpenFGA，改写入 tag-based ACL 预过滤
- `docs/02-data-model.md`：补充 `idx_chunks_acl_tags` GIN 索引
- `docs/03-api-design.md`：`QueryResponse` 增加 `citations` 与置信度 metadata
- `docs/05-deployment.md`、`18-implementation-plan.md`、`09-demo-runbook.md`、`14-content-platforms-webhooks.md`：移除 OpenFGA 容器/端口/seeder
- `docs/08-audit-security-handbook.md`：安全事件示例改为 ACL 预过滤已生效
- `docs/16-enterprise-directory.md`、`07-user-stories.md`：ACL 相关描述改为 tag-based

## 多 Collection 并行检索 + 跨模型 Fusion（2026-08-05）

### 1. 设计决策
- **检索目标必须严格由 ingestion pipeline 推导**：query API 只查询那些已经在 `pipeline_registry` 中定义了 `(vector_space, embedding_model)` 的 collection，避免搜索不存在的 Qdrant collection。
- **未配置时默认搜全部 ingestion targets**：租户若有多个 ingestion pipeline（未来 nextcloud + outline + gitea），会自动并行搜索所有 target。
- **可选子集配置**：query pipeline config 中可写 `retrieval.targets`，只能是 ingestion-derived targets 的子集，非法 target 会被跳过并打 warning。
- **跨 collection 融合**：支持 `rrf`（默认）和 `weighted_score`，按 `chunk_id` 去重。

### 2. 新增/修改文件
- 新增 `services/query-api/app/registry/store.py` + `__init__.py`
  - `PipelineRegistryStore`：asyncpg 读取 `pipeline_registry`
  - `RetrievalTarget` dataclass
  - `get_ingestion_targets()`：从 active ingestion pipelines 提取所有 `(vector_space, embedding_model)`
  - `validate_and_resolve_targets()`：校验/解析最终 target 列表
- 修改 `services/query-api/app/orchestration/hybrid_retriever.py`
  - 新增 `fuse_cross_collection()`：RRF / weighted_score，按 `chunk_id` 去重
- 修改 `services/query-api/app/orchestration/pipeline.py`
  - `execute()` 与公开 `retrieve()` 均走 `_multi_retrieve()`
  - 对每个 target 用对应 embedding model 生成 query vector，并行搜索 Qdrant + PG BM25
  - response metadata 增加 `retrieval_targets` 和 `collections_searched`
- 修改 `services/query-api/app/main.py`
  - shutdown 事件显式关闭全局 `_pipeline`，释放 registry pool 等资源

### 3. Collection 命名与路由
```
rag_{tenant_id}_{vector_space}_{safe_model_name}_{dim}
# 例：rag_00000000_0000_0000_0000_000000000001_general_zhipu_embedding_2_1024
```

### 4. 配置示例（query pipeline config）
```json
{
  "retriever": { "fusion": { "method": "auto_weight" } },
  "retrieval": {
    "targets": [
      { "vector_space": "general", "embedding_model": "zhipu-embedding-2", "weight": 1.0 }
    ],
    "cross_collection_fusion": { "method": "rrf", "k": 60 }
  }
}
```

### 5. 验证
- Commit: `41c0477`
- 已 push 到 `origin master`
- 实测 `POST /api/v1/query` 返回 metadata 包含：
  ```json
  {
    "retrieval_targets": [{"vector_space":"general","embedding_model":"zhipu-embedding-2"}],
    "collections_searched": ["general/zhipu-embedding-2"]
  }
  ```

### 6. 全链路 Query 验证

修复 single-target 时 cross-collection RRF 把 per-target 分数压到 ~0.016 的问题后，query pipeline 已能基于检索到的文档生成带引用的答案。

实测 `POST /api/v1/query`：
- Query: `"What is the KTREE transform in RFC 9227?"`
- 返回完整答案，正确引用 RFC 9227 中的 KTREE transforms（IDs 32-35）
- `retrieval_confidence`: 0.79+，`answer_confidence`: 通过
- `citations` 包含 [Source 2] / [Source 4]，对应正确 chunk

说明检索 → 重排 → LLM 生成 → citation 解析 全链路已跑通。

### 7. 金丝雀模型升级流程（方案 A）

为避免自动推导把未验证的模型直接拉进 query fusion，新增 `pipeline_config.query_enabled` 开关：

| 阶段 | v1 pipeline | v2 (canary) pipeline | query pipeline |
|------|-------------|----------------------|----------------|
| Build index | `query_enabled: true`（持续 serve） | `query_enabled: false`（只建索引） | 默认不配置 `retrieval.targets`，自动搜 v1 |
| Canary 验证 | `query_enabled: true` | `query_enabled: false` | 新建 `canary-query-pipeline`，显式配置 `retrieval.targets: [{vector_space:"general", embedding_model:"v2-model"}]` |
| 切流/推广 | `query_enabled: false` 或删除 | `query_enabled: true` | 删除 canary pipeline，恢复默认自动推导 |

关键点：
- `query_enabled: false` 的 ingestion pipeline 不会被默认 query 自动推导。
- 但它仍可作为 query pipeline 中显式 `retrieval.targets` 的合法目标，供 canary 查询使用。
- 网关层（Traefik）负责把一小部分流量路由到 `canary-query-pipeline`。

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
