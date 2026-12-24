# 智能会议助手 (Meeting Copilot)

一个生产级的会议助手全栈应用：上传会议录音 → 外部 ASR 服务转写 → LLM 生成会议纪要 → 导出 Word 文档。

> **架构说明**：本项目**不内置 ASR 模型**。后端通过 HTTP 调用外部 ASR 服务（你已有的或第三方），具体接口见下方"ASR 服务契约"一节。

## 技术栈

- **后端**：FastAPI + SQLAlchemy 2.0 (async) + MySQL + MinIO
- **前端**：Vue 3 + Element Plus + Vite
- **ASR**：外部服务（HTTP），兼容 `/transcribe_upload/` 接口
- **LLM**：OpenAI 兼容协议（默认 Qwen3-32B）
- **导出**：pypandoc 转 Word

## 目录结构

```
meeting_copilot/
├── backend/          # FastAPI 后端
├── frontend/         # Vue 3 前端
├── docker/           # Docker 编排与镜像构建
└── meeting_summary_templates.json   # 会议纪要模板
```

## 快速开始

```bash
# 1. 进入 docker 目录
cd docker

# 2. 复制环境变量模板并填入实际值
cp .env.example .env
# 必须修改：DB_PASSWORD / OSS_ACCESS_KEY / OSS_SECRET_KEY / LLM_API_ENDPOINT / ASR_API_URL
# 生成凭据示例：
#   AUTH_SECRET=$(openssl rand -hex 32)
#   DEFAULT_ADMIN_PASSWORD=$(openssl rand -base64 12)

# 3. 启动整个栈（首次构建约 1-2 分钟）
docker compose -p meeting_copilot -f docker-compose-template.yml up -d --build
# （简写：可复制为 docker-compose.yml 后用 docker compose up -d --build）

# 4. 浏览器访问
# 前端：http://localhost:8888
# MinIO 控制台：http://localhost:9001
# API 文档：http://localhost:8000/docs
```

> **为什么固定用 `-p meeting_copilot`**：compose 默认用**目录名**当项目名，本项目目录恰好叫 `docker`，
> 会和同机器上 `/home/ubuntu/VoxAudit/docker` 的项目名撞车 —— 两者共用 `docker_mysql_data` /
> `docker_minio_data` 卷，导致 MySQL 数据目录被另一个项目占用、root 密码对不上而启动失败。
> 显式指定项目名后，卷名变成 `meeting_copilot_mysql_data` 等，与其它项目彻底隔离。
>
> 停栈：`docker compose -p meeting_copilot -f docker-compose-template.yml down`
> （加 `-v` 会连数据卷一起删掉，慎用）

## ASR 服务契约

后端只做 HTTP 客户端，调用外部 ASR 服务。约定的接口格式：

### `POST {ASR_API_URL}/transcribe_upload/`

请求：multipart/form-data，字段名 `upload_file`（与原 `asr_app.py` 完全一致）

响应 JSON：

```json
{
  "status": "success",
  "speaker_cnt": 2,
  "markdown": "# 对话记录\n\n**说话人0** `00:00 - 00:08`\n\n> 你好\n\n**说话人1** `00:08 - 00:15`\n\n> 你好呀",
  "segments": [
    {"speaker": 0, "text": "你好", "start": 0, "end": 8000},
    {"speaker": 1, "text": "你好呀", "start": 8000, "end": 15000}
  ]
}
```

### `GET {ASR_API_URL}/health`

健康检查，返回 `{"status": "ok", "model_loaded": true, ...}`。

### 配置方式

支持两种方式（前端"系统设置 → ASR 配置"在线修改实时生效，env 中只是默认值）：

```bash
# 方式 1：.env 中静态配置（部署期默认值）
ASR_API_URL=http://your-asr-host:6028
ASR_API_KEY=xxx          # 可选，会作为 Bearer Token 发送

# 方式 2：前端系统设置中在线改（写入数据库 system_settings，运行时覆盖 .env）
```

> **优先级**：数据库（前端在线改）优先于 `.env`（部署期默认值）。
> 在线修改后立即生效，无需重启。

### 关键配置项

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `LLM_TIMEOUT` | `900` | 单次 LLM 请求超时（秒）。长会议纪要要吐上万 token，超时太短必然失败 |
| `LLM_MAX_RETRIES` | `2` | 单次 LLM 请求内部的失败重试次数（外层任务队列另有 3 次任务重试） |
| `ALLOW_INTERNAL_SERVICE_URLS` | `true` | 是否允许 LLM / ASR 指向内网地址。`true` 允许回环与 RFC1918、fc00::/7（ASR/LLM 常与后端同机同网段）；`false` 完全禁止内网地址。**链路本地（169.254/16，含云元数据）、非 http(s) 协议任何情况下都拒绝** |

> `ALLOW_INTERNAL_SERVICE_URLS` 是环境变量（不是数据库配置），改完需要重启后端。

## 权限说明

| 功能 | 权限 |
| --- | --- |
| 会议上传 / 转写 / 生成纪要 / 导出 Word | 登录用户（**只能操作自己创建的会议**） |
| 查看系统设置、查看模板列表 | 登录用户 |
| **查看所有人的会议数据**、按归属人筛选 | **仅管理员** |
| **修改** LLM / ASR 配置、**修改**全局会议纪要模板、测试连接 | **仅管理员** |
| **用户与权限管理**（启停账号、授予/撤销管理员） | **仅管理员** |
| **存储与磁盘治理**（存储统计、批量清理原音频） | **仅管理员** |
| 审计日志查询 / 导出 | **仅管理员** |

### 会议数据隔离

每条会议记录带一个归属账号（`meetings.owner_loginid`，即创建人的 loginid）：

- **普通用户**：列表只返回自己的会议；查看 / 删除 / 转写 / 生成纪要 / 播放 / 导出 Word
  也只对自己的会议生效。访问别人的会议一律返回 **404「会议不存在」**（不返回 403，
  避免通过状态码探测他人数据是否存在）
- **管理员**：不受限制，可查看所有人的会议；会议列表页还会显示「归属人」列，
  并提供按归属人筛选的下拉框（后端 `GET /meetings/owners`）

其他细节：

- MD5 去重只在**同一归属账号内**生效 —— 不会把别人的会议记录复用给当前用户
- 升级到本版本时，老库里已有的会议没有归属信息，会统一回填给 `.env` 里配置的
  默认管理员账号（管理员可见，普通用户不会误看到历史数据）

默认管理员由 `DEFAULT_ADMIN_USER` / `DEFAULT_ADMIN_PASSWORD` 首次启动自动创建。
需要把**已有账号**（含 OA 账号）提升为管理员：

```sql
UPDATE users SET is_admin = 1 WHERE loginid = 'your_account';
```

## 登录方式

### 本地账号（兼底）

`docker/.env` 里 `DEFAULT_ADMIN_USER` / `DEFAULT_ADMIN_PASSWORD` / `DEFAULT_ADMIN_NAME`
指定的管理员账号，走本地密码登录。**OA 出问题时用这个账号进系统**。

这三项是管理员登录信息的**唯一来源**：

| 时机 | 行为 |
| --- | --- |
| 首次启动（users 表为空） | 自动创建管理员 |
| 之后每次启动 | 库里的密码与 `.env` 不一致时，**按 `.env` 重置**，并打一条 WARNING 日志 |

所以运维改密码的流程是：**改 `docker/.env` 的 `DEFAULT_ADMIN_PASSWORD` → 重启后端** → 立即生效。

> 系统不提供界面上的「修改密码」入口（本地账号密码由 `.env` 统一管理，OA 账号密码由 OA 侧维护），
> 这是「凭据统一由部署配置管理」的刻意设计（避免密码只存在于数据库、无法审计与轮换）。
> 如果希望用户自己掌握密码、且不被重启覆盖，请改用 OA 登录 —— OA 用户不走这条同步逻辑。

```sql
-- 把某个 OA 用户提权为管理员（OA 登录不会覆盖这个设置）
UPDATE users SET is_admin = 1 WHERE loginid = '工号';
```

### OA 账号

在 `docker/.env` 里配置 `OA_BASE_URL` 后启用：

```bash
OA_BASE_URL=http://oa.your-company.com:8000
OA_API_IDENTIFIER=meeting-copilot
OA_TIMEOUT=10
```

启用后的登录规则：

- **本地账号**（`auth_source='local'`）→ 本地 PBKDF2 密码校验
- **其余账号** → 密码转发到 OA `POST {OA_BASE_URL}/api/hrm/login/checkLogin` 校验，
  校验通过后从 `POST {OA_BASE_URL}/api/hrm/resful/getHrmUserInfoWithPage` 拉取员工信息
  （姓名 / 部门 / 岗位 / 分部 / 邮箱），**首次登录自动在本地 `users` 表建档**

设计要点：

- OA 只负责**认证 + 提供员工信息**，账号的本地建档与 `is_admin` 权限仍由本地 `users` 表管理，
  权限模型只有一处真相
- OA 用户**不存密码**（`password_hash` 为空），密码由 OA 侧维护
- OA 用户默认 `is_admin=0`；需要提权时由管理员在库里改（见上方 SQL），
  **OA 再次登录不会覆盖手动设置的 `is_admin`**
- `OA_BASE_URL` 留空 = 完全关闭 OA 登录，此时只有本地账号能登录

> 迁移已有账号：OA 首次登录会自动建档，但 `is_admin` 不会自动继承。若老系统里有管理员，
> 需要用上面的 SQL 逐个提权。

#### 与 VoxAudit 的对齐说明

本项目的 OA 登录（`backend/oa_auth.py`）是对齐 VoxAudit 同名模块移植的，两边的
接口地址、请求 payload、成功判定、员工字段映射完全一致，只把同步 `requests` 换成了
`httpx.AsyncClient`。

> VoxAudit 的 `.env` 里还有 `OA_SECRET_KEY` / `OA_API_IDENTIFIER` /
> `OA_TOKEN_EXPIRE_MINUTES` / `OA_TIME_OFFSET_SECONDS` 四个配置项，**本项目不需要**。
> 它们属于 VoxAudit 早期一套 OA 免登录(SSO)方案（`SHA1(secret_key + loginid + stamp)`
> 校验跳转链接 + `MD5(api_identifier + ts)` 生成 API token + RSA 加密工号密码）的残留：
> 那套代码的 `oa_sso_login` 从未挂到任何 API 路由，随后整个文件被删除又重写，
> 只剩配置骨架和几个未使用的 import。两边当前都**没有** SSO 登录入口，
> 所以 VoxAudit 那边填不填 `OA_SECRET_KEY` 对登录行为没有任何影响。



## 国内镜像加速（已默认开启）

`Dockerfile.backend` 和 `Dockerfile.frontend` 默认使用以下国内镜像源，无需额外配置：

| 类型 | 镜像 | 默认地址 |
| --- | --- | --- |
| apt | 腾讯云 Debian | `mirrors.cloud.tencent.com` |
| pip | 腾讯云 PyPI | `mirrors.cloud.tencent.com/pypi/simple` |
| HuggingFace | HF 镜像 | `hf-mirror.com` |
| npm | npmmirror | `registry.npmmirror.com` |

如需切换回默认源，在 `docker build` 时传入参数：

```bash
docker build \
  --build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn \
  --build-arg PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple \
  -f docker/Dockerfile.backend \
  -t meeting-copilot-backend:latest .
```

## 构建优化

后端 Dockerfile 做了以下分层缓存（轻量镜像，整体约 600MB）：

1. **apt 依赖**（gcc / libmariadb-dev / pandoc 等）
2. **pip 升级**（pip/setuptools/wheel）
3. **Python 依赖**（fastapi / sqlalchemy / minio / httpx / pypandoc 等）
4. **业务代码**（最频繁改动；位于最后，构建最快）

后续业务代码改动时，前 3 层全部命中缓存，仅重建最后一层（秒级）。

前端容器以**非 root 用户**（nginx，uid 101）运行。nginx 的 pid 文件与各类临时目录通过
`docker/nginx-main.conf` 放到 `/tmp`（官方镜像里这些路径是 root 属主的 `/run` 与
`/var/cache/nginx`，非 root 跑不起来）。为适配非 root 运行，容器内 Nginx 监听
非特权端口 **8080**；宿主机暴露端口由 `FRONTEND_EXTERNAL_PORT` 决定（默认 `8888`，
映射到容器 `8080`）。

## 功能模块

- **数据概览**：后端真实聚合统计（总会议数、已生成纪要、转写中、失败数、说话人次、音频文件数与占用）
- **上传转写**：支持 wav / mp3 / mp4 / m4a / flac / ogg / webm / amr
- **会议管理**：列表 / 详情 / 删除 / 下载 Word；转写与纪要可在线编辑
- **音频播放与清理**：支持 Range 流式播放与分段定位；转写/纪要生成后可清理原音频释放空间（保留文本与纪要）
- **用户管理**：管理员可搜索账号、切换管理员权限、启用/禁用账号（禁用后无法登录，防自我降权/禁用）
- **存储治理**：管理员查看磁盘与音频占用，按保留天数预览并批量清理旧音频
- **系统设置**：LLM 和 ASR 在线配置 + 测试连接

## 备份与恢复

备份/恢复脚本全部通过 Docker 执行，宿主机无需安装 mysql-client、tar、gzip：

```bash
# 备份 MySQL 逻辑库 + MinIO 数据卷 + 会议模板卷
./scripts/backup.sh
# 默认输出到 backups/meeting_copilot_<时间戳>/
# 也可指定目录：./scripts/backup.sh /path/to/backup-dir

# 恢复（默认取最新备份目录；恢复期间自动暂停后端，完成后重新拉起）
./scripts/restore.sh
# 指定备份目录并跳过交互确认：
./scripts/restore.sh --yes backups/meeting_copilot_20261224_120000
```

> 恢复会先删除并重建 `DB_NAME` 数据库，并清空覆盖 MinIO/模板卷，请确认备份完整后再执行。

## HTTPS 反向代理模板

`docker/nginx.https.conf.example` 提供了宿主机 Nginx 的 HTTPS 生产反代模板：
TLS 1.2/1.3、HSTS、500MB 上传上限、900s 长超时、`proxy_request_buffering off`，
以及 Range 头透传与关闭响应缓冲（保证音频流式播放和断点续传），上游为
`http://127.0.0.1:8901`（即本栈前端容器端口）。

```bash
sudo cp docker/nginx.https.conf.example /etc/nginx/conf.d/meeting-copilot.conf
# 修改 server_name 与 ssl_certificate / ssl_certificate_key 为实际域名和证书
sudo nginx -t && sudo systemctl reload nginx
```

## 开发

后端开发：
```bash
cd backend
pip install -r requirements.txt
# 中国大陆用户追加：-i https://mirrors.cloud.tencent.com/pypi/simple
python -m uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
```

前端开发：
```bash
cd frontend
npm install --registry=https://registry.npmmirror.com
npm run dev
```

## License

Internal use only.