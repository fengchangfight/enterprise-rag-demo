# 问题排查手册

本文档记录本项目在部署过程中遇到的关键问题及解法。

---

## localhost:6013 自动跳转 HTTPS（2026-08-07）

### 现象

- `http://localhost:6013` 自动 307 重定向到 `https://localhost`
- 本地开发无法通过 HTTP 访问 portal/chat-ui

### 根因

`traefik.yml` 静态配置中 `web` entrypoint 有**全局** HTTP→HTTPS 重定向：

```yaml
web:
  address: ":80"
  http:
    redirections:
      entryPoint:
        to: websecure
        scheme: https
```

`localhost:6013` 映射到 Traefik 容器 `:80` → 全局重定向在 router 匹配**之前**执行 → 所有请求无论 Host 都被踢到 HTTPS。

同时 `dynamic.yml` 中没有 `Host("localhost")` 路由，HTTPS 请求无法匹配任何 router。

### 解法

1. **删除全局重定向**（`traefik.yml`），改为动态路由级重定向。
2. **拆分配置文件**（`dynamic.yml` → `dynamic/prod.yml` + `dynamic/local.yml`）：
   - `prod.yml`：生产路由 + `force-https` 中间件 + catch-all 重定向路由（排除 localhost）
   - `local.yml`：localhost 路由（纯 HTTP，不走 TLS）
3. **目录 provider** 代替单文件 provider，两个文件同时加载。

### 配置对比

**`traefik.yml`（before / after）**：
```yaml
# Before — 全局重定向
web:
  address: ":80"
  http:
    redirections:
      entryPoint:
        to: websecure
        scheme: https

# After — 无全局重定向
web:
  address: ":80"
```

**`traefik.yml` provider（before / after）**：
```yaml
# Before
providers:
  file:
    filename: /etc/traefik/dynamic.yml

# After
providers:
  file:
    directory: /etc/traefik/dynamic
    watch: true
```

**路由重定向（`dynamic/prod.yml`）**：
```yaml
http-to-https:
  rule: "!Host(`localhost`)"   # ← 排除 localhost
  entryPoints: ["web"]
  middlewares: ["force-https"]
  service: noop
  priority: 1
```

**本地路由（`dynamic/local.yml`）**：
```yaml
localhost-portal:
  rule: "Host(`localhost`)"
  entryPoints: ["web"]          # ← 走 web，不跳转
  service: portal
```

### 当前文件结构

```
infrastructure/traefik/
├── traefik.yml           # 静态配置：两个 entrypoint + 目录 provider
├── dynamic/
│   ├── prod.yml          # 生产路由（junshituan.com + TLS）
│   └── local.yml         # 本地路由（localhost，无 TLS）
```

### 验证

```bash
# 本地
curl -v http://localhost:6013/ 2>&1 | head -5
# 应返回 200（不跳转）

# 云主机
curl -v http://portal.junshituan.com/ 2>&1 | head -5
# 应返回 301 → https://portal.junshituan.com/
```

---

## Traefik 统一网关 SSL 证书配置（2026-08-07）

### 现象

- 浏览器访问 `https://portal.junshituan.com` 等子域名报证书错误
- `curl -v https://portal.junshituan.com/` 先报 `self-signed certificate`，后报 `unrecognized name`
- Traefik 日志反复报 `Cannot connect to the Docker daemon` / `client version 1.24 is too old`

### 根因链

1. **Docker provider 依赖 Docker socket**
   - `traefik.yml` 启用了 `providers: docker: {}`，但容器未挂载 `/var/run/docker.sock`。
   - 挂载后，Traefik v3.0.4/v3.1 内置 Docker client 默认 API 1.24，与宿主机 Docker daemon 最低要求 1.40 不兼容，导致 provider 初始化失败。
   - 结果是所有通过 Docker labels 定义的路由（子域名）都无法注册。

2. **`tls.certificates` / `tls.stores` 写在了静态配置里**
   - 最初把 TLS 证书配置写进了 `traefik.yml`（静态配置）。
   - **Traefik 只从动态配置（`dynamic.yml`）读取 `tls.certificates` 和 `tls.stores`**；静态配置中的 `tls:` 会被完全忽略。
   - 因此 Traefik 一直使用内置自签名证书。

3. **证书文件名不匹配**
   - 实际证书文件为 `/etc/letsencrypt/live/junshituan.com/fullchain.crt` 和 `private.pem`。
   - 按 certbot 默认命名写成了 `fullchain.pem` / `privkey.pem`，导致证书文件不存在，加载失败。

4. **YAML 转义错误**
   - `redirect-www` 的 regex 使用双引号包裹 `^https?://junshituan\.com(.*)$`，YAML 双引号不识别 `\.` 转义，导致 file provider 解析失败。

### 关键解法

**方案：完全禁用 Docker provider，所有路由和 TLS 配置都收拢到 `dynamic.yml`（file provider）。**

#### 1. 禁用 Docker provider，改用 file provider

`traefik.yml` 只保留入口点和 file provider：

```yaml
entryPoints:
  web:
    address: ":80"
    http:
      redirections:
        entryPoint:
          to: websecure
          scheme: https
  websecure:
    address: ":443"

providers:
  file:
    filename: /etc/traefik/dynamic.yml

api:
  insecure: true
  dashboard: true

log:
  level: INFO
```

同时从 `docker-compose.yml` / `docker-compose.prod.yml` 中删除：

- `/var/run/docker.sock:/var/run/docker.sock:ro` 挂载
- `DOCKER_API_VERSION` 环境变量
- 所有 `traefik.enable=true` 等 Docker labels

#### 2. 所有子域名路由静态声明在 `dynamic.yml`

把原来散落在 docker-compose labels 里的路由全部收拢：

```yaml
http:
  routers:
    portal:
      rule: "Host(`portal.junshituan.com`) || Host(`rag.junshituan.com`)"
      entryPoints: ["websecure"]
      tls: {}
      service: portal

    chat-ui:
      rule: "Host(`copilot.junshituan.com`)"
      entryPoints: ["websecure"]
      tls: {}
      service: chat-ui

    # outline / nextcloud / gitea / adminer / grafana / keycloak / RAG APIs ...
```

对应 services 直接指向容器名和内部端口：

```yaml
http:
  services:
    portal:
      loadBalancer:
        servers:
          - url: "http://portal:80"
    chat-ui:
      loadBalancer:
        servers:
          - url: "http://chat-ui:80"
```

#### 3. TLS 证书必须写在 `dynamic.yml` 顶部

```yaml
tls:
  certificates:
    - certFile: /etc/letsencrypt/live/junshituan.com/fullchain.crt
      keyFile: /etc/letsencrypt/live/junshituan.com/private.pem

  stores:
    default:
      defaultCertificate:
        certFile: /etc/letsencrypt/live/junshituan.com/fullchain.crt
        keyFile: /etc/letsencrypt/live/junshituan.com/private.pem
```

#### 4. 修复 YAML 转义

regex 字符串使用单引号，避免 `\.` 被 YAML 当作未知转义：

```yaml
redirect-www:
  redirectRegex:
    regex: '^https?://junshituan\.com(.*)$'
    replacement: "https://www.junshituan.com${1}"
    permanent: true
```

### 验证步骤

```bash
# 1. 启动/重建 Traefik
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate traefik

# 2. 确认无 Docker provider / TLS 错误
docker logs rag-traefik --tail 80

# 3. 确认证书覆盖范围
openssl x509 -in /etc/letsencrypt/live/junshituan.com/fullchain.crt -noout -text | grep -A2 "Subject Alternative Name"

# 4. 从服务器本地测试 TLS
openssl s_client -connect localhost:443 -servername portal.junshituan.com </dev/null 2>/dev/null | openssl x509 -noout -text | grep -A2 "Subject Alternative Name"

# 5. curl 测试子域名
curl -v https://portal.junshituan.com/ 2>&1 | head -30
```

### 注意事项

- 当前证书只覆盖 `*.junshituan.com`，**不包含裸域名 `junshituan.com`**。如需裸域名 HTTPS，需重新申请证书：
  ```bash
  certbot certonly --dns-<provider> -d junshituan.com -d '*.junshituan.com'
  ```
- certbot 续期后文件会更新，但 Traefik 启动时才加载证书。建议在 `/etc/letsencrypt/renewal-hooks/deploy/` 添加 hook：
  ```bash
  #!/bin/bash
  docker restart rag-traefik
  ```

### 相关提交

- `1bf5bdd` fix(traefik): correct cert filenames, default cert store, and docker socket mount
- `9c79959` fix(traefik): pin Docker API version for provider client
- `f34a7e9` fix(traefik): upgrade image to v3.1 for newer Docker client
- `ef21fd4` fix(traefik): move all routes to file provider, disable Docker provider
- `4ec169c` fix(traefik): fix YAML escape in redirect-www regex
- `82304c1` fix(traefik): move TLS certificates to dynamic config
- `32da278` fix(traefik): use actual certbot file names fullchain.crt / private.pem
