# LLM 网关（单服务：业务面 + 管理面 + 独立管理控制台）

OpenAI 兼容的 LLM 网关。**一个进程、一个库、两个面**：业务面给业务系统用 API Key 调用，
管理面给控制台用管理员凭证调用。管理页面是**独立前端工程**，不由网关托管。

```
        ┌──────────────────────────────────────────────────────────┐
业务调用 │  网关进程（单服务）                                       │
(OpenAI │   业务监听 :8001（绑业务网卡）                            │
 SDK) ──►│     /v1/chat/completions   SSE 原样透传                  │
        │     /v1/models                                           │
        │     /health                                              │
        │   管理监听 :8101（默认只绑 127.0.0.1）                    │
        │     /admin/v1/*          管理员 token + 来源白名单        │
        │     /metrics  /health                                    │
        │   ──────────────────────────────────────────────────     │
        │   同一个库：gw_*（数据面）+ ctrl_*（管理面）              │
        └──────────────▲───────────────────────────────────────────┘
                       │ 控制台打管理端口（开发用 Vite 代理，生产用 Nginx 反代）
        ┌──────────────┴───────────────────────────────────────────┐
        │  管理控制台（独立前端工程 web/，Vue3 + TS）      5175       │
        └──────────────────────────────────────────────────────────┘
```

`GW_ADMIN_PORT=0` 时两个面共用一个监听端口（仅单机自测）；端口隔离的实现与验证
（含「业务端口不提供 `/admin/*`」「管理端口不提供 `/v1/*`」「端口冲突时启动直接失败」）
见 `python tools/verify_admin_port.py`。

> **部署前必读**：
> - [docs/checklists/部署上线.md](docs/checklists/部署上线.md) —— 上线待处理事项（含完成判据）
> - [docs/checklists/改动自检.md](docs/checklists/改动自检.md) —— 提交前八条（命令 + 打勾）
> - [docs/KNOWN-GAPS.md](docs/KNOWN-GAPS.md) —— 已知缺口：**哪些结论有证据、哪些没真跑过**
> - [docs/adr/](docs/adr/README.md) —— **为什么这么选**（SQLite/Redis/管理面端口/SSE 透传/错误体/密钥缓存）
>
> 先跑自检，它会指出阻塞项（白名单/密钥/驱动/Redis 持久化/MySQL 表结构）：
> ```bash
> python tools/check_deploy_ready.py               # 只读，不建表不改配置
> python tools/check_deploy_ready.py --try-mysql   # 额外连库核对 11 张表
> ```

## 为什么是一个进程、两个面

**网关必须是长连接服务，所以它的进程边界不能随便动**。一个网关进程里挂着成百上千条
SSE 长连接，每条持续几十秒到几分钟。因此：

- 管理端的**部署/暴露面**不能和它共命运 → 管理面用 `GW_ADMIN_PORT` 单独监听
  （默认只绑 `127.0.0.1`），业务端口**不提供** `/admin/v1/*` 与 `/metrics`，
  管理端口**不提供** `/v1/*`。这是网络层保证，不取决于反代规则有没有写对；
- 管理端的**慢查询/OOM**不能和它共命运 → 管理面**不跑报表全表扫描**
  （账单走 `ctrl_billing_daily` 按天聚合表）；
- 前端构建产物**不进这个进程** → 控制台是独立工程，网关不托管任何静态页面。

诚实的边界：两个监听器在**同一个进程**里，共享同一个 Store/网关/后台任务
（`lifespan="off"`，不会出现两套账本），所以它解决的是「管理面暴露在网络里」，
**不解决**「同进程 OOM」。要那层隔离就得拆成两个进程 + 两个库。

在此前提下，「管理功能是同一进程里的 API、同一库里的表」是**刻意选择**：

| 好处 | 代价 |
|---|---|
| 改一个字段只动一处（原来是 4~5 处：A 的 SQL、A 的 schema/路由、B 的镜像表、B 的 schema/路由、前端） | 管理凭据与数据面同库（**已确认可接受**） |
| 「下发」这个概念消失 —— 管理面写的就是网关读的那份数据，没有 `sync_state`、没有「本地改了但网关还是旧的」 | 管理面可用性跟着网关走：网关挂了控制台就打不开数据 |
| 少一层 HTTP 翻译（`gateway_client` 的 ~32 个方法、33 个内部端点全部删除） | 管理面与业务面共享一个进程的 CPU |

这条决策过程记录在 [KNOWN-GAPS.md](docs/KNOWN-GAPS.md) 的 G7（含删掉了什么、多少行）。

## 快速开始

### 1. 准备

```bash
# 后端依赖（版本已锁定在 requirements.txt，均为实测通过的组合）
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt       # Windows
.venv/bin/pip install -r requirements.txt           # Linux/macOS

# 用 MySQL 时还需要（运行时 aiomysql，自检脚本用 pymysql 同步核对）
pip install aiomysql pymysql

# 控制台依赖（独立工程，与后端分开装）
cd web && pnpm install        # 或 npm install
```

### 2. 配置

```bash
cp .env.example .env
```

**`.env` 会被网关进程真正读取**（`gateway/envfile.py`，纯标准库解析，不依赖 python-dotenv）。
优先级是：

```
进程环境变量  >  .env  >  内置默认值
```

进程环境优先是刻意的：部署侧常用 systemd `Environment=` / Docker `-e` 覆盖单个变量，
如果 `.env` 反过来盖掉它们，就会出现「在服务里改了却不生效」这种很费时间的排查。
`/health` 会回报**本次进程读了哪个文件、生效了几个键**，排查配置问题时先看它。

> 注意：「配置文件里写了什么」和「服务实际用了什么」是两件事。
> 后者由 `python tools/verify_config.py` 负责 —— 它在**干净环境**下按 `.env` 真起一次
> 服务，再从 `/health` 反查后端、账号、端口是否一致。（本项目踩过：工具写好了 `.env`、
> 自检报告「已使用专用账号」，而网关其实连的是 SQLite。）

必看的几个：

| 变量 | 说明 |
|---|---|
| `GW_DB_BACKEND` | `sqlite`（自测）或 `mysql`（生产） |
| `GW_MYSQL_USER` / `GW_MYSQL_PASSWORD` | **用专用账号，不要 root**：`python tools/mysql_app_user.py --write-env .env` |
| `GW_ADMIN_TOKEN_SECRET` | 管理员 token 的 HMAC 密钥；留空则每次启动随机生成 |
| `GW_ADMIN_ALLOW_CIDRS` | 管理面来源白名单。**留空 = 不限制**（仅 dev） |
| `GW_ADMIN_PORT` / `GW_ADMIN_HOST` | 管理面单独端口与绑定地址。`0` = 与业务同端口（仅单机自测） |
| `GW_LOG_RETENTION_DAYS` | 请求日志保留天数（默认 30）。**0 = 永久保留，单机上迟早写满磁盘** |

### 3. 启动

```bash
# 一条命令起网关 + 控制台（Windows）
scripts\start-all.cmd

# Linux / macOS（后台启动，日志在 var/log/）
scripts/start-all.sh

# 或分开前台启动
python -m uvicorn gateway.main:app --host 127.0.0.1 --port 8001   # 网关（含管理面）
cd web && node_modules/.bin/vite --host 127.0.0.1 --port 5175     # 控制台
```

控制台：<http://127.0.0.1:5175> · 接口文档：<http://127.0.0.1:8001/docs>

配了 `GW_ADMIN_PORT=8101` 后，控制台的请求要打到**管理端口**：开发时由 Vite 代理
（`web/vite.config.ts` 的 `target` 改成 8101），生产由 Nginx 反代。

> 首次启动会创建超级管理员，**初始密码只在启动日志里输出一次**，登录后请立即修改。
> 想自己定密码就设 `GW_BOOTSTRAP_ADMIN_PASSWORD`。

### 3.1 容器方式（Docker / 手册 01 §1.5.1）

```bash
docker compose config            # 先做语法与插值检查（不需要守护进程）
docker compose up -d --build     # 起网关（SQLite + 命名卷；端口默认 8001）
curl -s http://127.0.0.1:8001/health
```

- **基础镜像可换源**：`PYTHON_IMAGE` 构建参数（本机实测 `docker.m.daocloud.io/library/python:3.11-slim`；
  HTTPS 出口被拦的环境必须换，否则拉不到 Docker Hub）。
- **端口在回环上、可配**：`GW_PORT_HOST`（宿主侧）——8001 常被开发中的网关占着，别为起容器踢掉别人的进程。
- **数据落命名卷** `gateway-data`（容器重建不丢）；容器里默认 `GW_DB_BACKEND=sqlite`。
- **配置只从环境变量与挂载的 `.env` 来**：密钥不进镜像（`.dockerignore` 已排除 `.env`）。
- ⚠️ **compose 会拿同目录 `.env` 做变量插值**：所以容器专用的开关用 `GATEWAY_*` 前缀
  （`GATEWAY_DB_BACKEND` / `GATEWAY_ADMIN_PORT` / `GATEWAY_REDIS_ENABLED`），
  免得开发机 `.env` 里的 MySQL、Redis、管理端口被悄悄带进容器——那种错在配置里看不出来，
  只会表现为 `/health` 红。
- 容器日志与进程方式**同一套 JSON 格式**（`ts/level/service/logger/message/trace_id`），
  包括 uvicorn 自己的启动行（`configure_logging` 会接管它的 logger）。
  唯一例外：lifespan 之前的第一行 `Waiting for application startup.` 仍是纯文本。

### 4. 建库（生产 MySQL）

```bash
# 推荐：一条命令完成建库 + 建表 + 方言复核（库名可改）
set MYSQL_ROOT_PASSWORD=<管理员密码>
python tools/mysql_setup.py

# 再建一个只对本库有权限的专用账号（会自动写进 .env），别用 root 直连
python tools/mysql_app_user.py --write-env .env

# 或手工：
# CREATE DATABASE IF NOT EXISTS `llm_gateway` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
mysql -h <host> -u<user> -p llm_gateway < deploy/sql/01_gateway.sql   # 11 张表
```

开发环境用 SQLite 会自动建表，不需要手工执行。
**MySQL 后端已在 8.0.46 上实测通过**（11 张表 + 8 项方言复核 + 端到端 78 项，
含「用最小权限专用账号从空库自建 11 张表」这一项，详见 [KNOWN-GAPS.md](docs/KNOWN-GAPS.md) G1、G12）。

## 接一家上游有多简单

控制台「模型管理 → **快速接入（填密钥 + 选模型）**」，四步、只需要你输入一个密钥：

```
① 选一家（DeepSeek / OpenAI / 通义 / 智谱 / Moonshot / 硅基流动 / OpenRouter / Ollama / 自定义）
   → 上游地址自动带上（预设来自 /admin/v1/provider-presets，可改）
② 粘贴 API Key
③ 点「获取可用模型」→ 网关当场问上游「你有哪些模型」，把清单列出来给你勾
④ 点「接入并启用」→ 供应商 + 模型实例一次建好
```

不用记 `https://api.deepseek.com/v1` 这种字符串，也不用猜上游有哪些模型 ID。
想手写模型名也行（有些上游没有 `/models` 端点）；想配多实例/负载均衡/故障转移，
用工具栏的「高级：手动配供应商 / 手动加模型实例」。

「上游」不特指大厂：任何说 OpenAI `/v1/chat/completions` 的服务（vLLM、one-api、
new-api、自建服务）都能接；Ollama 走它自己的协议，由适配器翻译。
命令行下可以先探测再决定：

```bash
python tools/probe_upstream.py --base-url https://api.deepseek.com/v1 --api-key sk-xxx
```

## 接口一览（共 58 条：业务面 2 + 管理面 54 + 运维 2）

### 业务面 `/v1/*` —— API Key 鉴权

| 路径 | 说明 |
|---|---|
| `POST /v1/chat/completions` | OpenAI 兼容；`stream=true` 时 SSE **原样透传** |
| `GET /v1/models` | 模型清单（含自动路由入口 `auto`） |

### 管理面 `/admin/v1/*` —— 管理员 token + 来源白名单

| 分组 | 端点 | 说明 |
|---|---|---|
| 认证 | `/auth/login` `/auth/me` `/auth/password` `/auth/permissions` | 登录、当前账号、改密、RBAC 矩阵 |
| 账号 | `/admins`（增删改查） | 仅 `admin.write`；含「不能删自己」「必须留一个超管」的保护 |
| 供应商 | `/providers`（增删改查）`/providers/{id}/health` `/health-check` `/providers/probe` `/provider-presets` `/quick-add` `/plugins` | 上游连接与适配器插件；`/providers/probe` 探测候选地址并**拉回上游模型清单**；`/quick-add` 一次建好供应商+模型 |
| 模型 | `/models`（增删改查）`/models/import` `/route-table` `/models/{id}/tools-probe` `/models/tools-probe` `/models/{id}/capability-probe` `/models/capability-probe` | 对外模型名 × 供应商；`/models/import` 把探测到的模型**批量建实例**；`*-probe` 真实发最小请求探测「能否强制函数调用」与完整能力（对话/流式/工具/推理/JSON/视觉） |
| 密钥 | `/keys`（增删改查）`/keys/{id}/revoke` `/reset-quota` `/usage` | 明文**仅创建响应一次** |
| 大盘 | `/dashboard/overview` `/timeseries` `/models` `/config-version` `/breakers/reset` `/flush` | 落库事实 + 进程实时指标（标注 `scope: instance`） |
| 审计 | `/logs/requests` `/logs/requests/{traceId}` `/logs/admin` `/logs/conversations` `/logs/stats` | 请求审计、按 traceId 检索、管理操作审计、对话采样 |
| 账单 | `/billing/report` `/billing/monthly` `/billing/export` `/billing/rollup` | 实时口径 + 按天聚合口径，CSV 带 BOM |
| 告警 | `/alerts/rules`（增删改查）`/alerts/events` `/alerts/evaluate` | 阈值规则与事件 |

### 运维

| 路径 | 说明 |
|---|---|
| `GET /health` | 探活（数据库 + 限流后端） |
| `GET /metrics` | Prometheus 文本指标（受白名单约束） |

### 日志与请求标识（与调用方对齐）

日志是**一行一个 JSON**：`ts / level / service / logger / message / trace_id`（`extra=` 传的键原样进来）。
字段名与 erp-agent 侧刻意保持一致，两侧日志进同一套检索时不用写两套解析。

请求标识（`trace_id`）走 `ContextVar`，请求进来时绑一次，该请求内所有日志行自动带上。
**优先沿用调用方传来的 `X-Trace-Id`**（erp-agent 有它自己的标识），不合规才自己生成——
校验规则见 `gateway/core/logging_setup.py::normalize_incoming`：这个值会落盘，
允许任意字符串等于允许别人往日志里写换行和伪造行。最终值在响应头 `X-Trace-Id` 里回传。

```bash
# 拿一个标识，在两侧各查一次（同一次调用）
sqlite3 var/gateway.db "SELECT trace_id, model_name, status, latency_ms FROM gw_request_log WHERE trace_id='<id>'"
cd ../erp-agent && .venv/Scripts/python.exe tools/trace_chain.py --trace-id <id>
```

## 核心能力与约束

**SSE 原样透传**：下游拿到的字节永远是上游 `aiter_raw()` 的原始分片，适配器解析出的
文本只进旁路统计。唯一例外是可选追加的 `gateway_usage` 事件（末尾追加，不改已有字节）。
验证方式是**逐字节比对**，不是「看起来像」。

**旁路不阻塞**：审计与用量先入内存队列，后台按间隔批量落库；队列满时丢最旧并计数告警，
业务流永远不卡。

**断连即取消上游**：客户端断开时立刻退出上游响应上下文，httpx 关闭连接，
上游模型侧尽早收到取消、停止生成。

**限流**：默认走**进程内存滑动窗口**（`GW_REDIS_ENABLED=false`）——工程标准
《[AI Agent 单人全栈工程开发手册](../AI-Agent单人全栈工程开发手册/README.md)》01 §1.1.2 明确「不引入 Redis」，
本项目单机单实例用内存实现即可。需要**跨进程/跨重启的精确月度配额**时显式打开 Redis：
此时限流为 Redis ZSET 滑动窗口，`裁剪→判定→记账` 在一个 Lua 脚本里原子执行，
TPM 入口按预估预占、结束按实际结算；Redis 不可用则降级内存限流，大盘明确标注 `degraded`。
**月度配额存放在限流后端**：内存后端下重启会归零、且只对单实例成立；Redis 后端下需开持久化
（TTL 40 天）。决策与代价见 `erp-agent/docs/adr/0005-llm-gateway-的-redis-依赖降为可选.md`。

**故障转移与按档降级**：一次请求先落到它指定的**对外模型名（档位）**。
`model="auto"` 是网关侧的**自动路由入口**：平台只需配 `base_url` + API Key + `model=auto`，
网关按请求体规则判复杂度选起始档（简单/短消息/问候 → 便宜档；复杂/长文/代码/带 `tools` 或图片 → 高性能档）；
起始档默认取已启用模型中 `priority` 最小者、便宜档取下一档，可用 `GW_AUTO_STRONG_MODEL` /
`GW_AUTO_CHEAP_MODEL` 显式指定。`/v1/models` 与密钥绑定清单都会包含 `auto`。
同档跨供应商实例按 `priority` 升序尝试，同优先级内按 `weight` 平滑加权轮询
（有第二个供应商实例时先做「高性能↔高性能」同档切换）；同档全部失败后，按 `priority`
数值升序（更低一档，如强→便宜）继续尝试其它对外模型名，直到成功或耗尽
`GW_MAX_FAILOVER_ATTEMPTS` 个候选。
熔断打开或并发满的候选跳过（熔断候选统一沉底，不删除）；供应商 `health_state=down`
的候选统一排在健康供应商之后（仍保留兜底）。模型 ID 本身不可用（上游 404，或 400
`model not found / invalid` 等）按该候选故障处理：不重试同候选，直接降级下一候选并计入熔断；
普通 4xx 请求错误仍不切换、不熔断。
**「上游不可用」在还没向客户端写任何字节时判定**，因此可以安全换候选。
瞬态错误（429/5xx/连接超时）可先按 `GW_RETRY_LIMIT` 在原候选上重试（退避 `GW_RETRY_BACKOFF_MS`），
仍失败再降级到下一候选。

**配置热加载**：管理面每次写配置自增 `gw_config_version`，网关按
`GW_CONFIG_POLL_INTERVAL_SEC`（默认 3 秒）轮询，变化即清进程内缓存。
改配置不需要重启网关。

**密钥吊销立即生效**：两道措施 —— 本实例就地逐出缓存（不等 TTL），
外加 `bump_version` 让**其它实例**也通过轮询清缓存。
因此「吊销最长 3 秒生效」是**承诺的上限**，不是碰巧等到 TTL。

**模型能力探测**：每个模型实例可一键探测七项能力（chat / stream / tools / tools_auto /
reasoning / json / vision），结论分三态 `supported` / `unsupported` / `unknown` 并落库
`gw_model.capabilities_json`；结果不覆盖上游健康状态 ——「服务活着」不等于「模型具备某项能力」。
其中 `tools` 即「能否用于强制函数调用（`tool_choice`）」，与旧字段 `supportsTools` 同步。

**思考开关适配**：调用方按对外模型名注入的 `enable_thinking` / `thinking` 会按**上游真实模型族**
重新归一（Qwen3 系 → 布尔 `enable_thinking`，GLM 系 → `thinking.type`；GLM-5 不允许关闭思考时
丢弃关闭字段），避免对外别名映射到另一家上游后因参数不认识而 400。
响应头里的中文供应商名按 UTF-8 百分号编码（HTTP 头只允许 latin-1），否则 Starlette 会直接 500。

## 目录结构

```
llm-gateway/
├── gateway/                 网关（单服务：业务面 + 管理面）
│   ├── main.py              应用装配 + 后台任务（配置热加载/健康检查/告警/账单滚动）
│   ├── adapters/            插件化适配器：openai / deepseek / ollama
│   ├── core/                路由、SSE 透传、旁路账本、请求编排、告警评估
│   ├── ratelimit/           Redis 滑动窗口（自研 RESP 客户端 + 内存降级）
│   ├── store/               数据访问（数据面 + 管理面仓储，MySQL / SQLite 双后端）
│   ├── db/                  数据库契约与方言适配
│   └── api/
│       ├── routers/chat_router.py        业务面 /v1/*
│       ├── routers/admin_auth.py         管理面：登录与账号
│       ├── routers/admin_config.py       管理面：供应商与模型
│       ├── routers/admin_keys.py         管理面：密钥
│       ├── routers/admin_monitoring.py   管理面：大盘/审计/账单/告警
│       ├── admin_security.py             token 签发与校验、来源门禁、权限点
│       ├── admin_common.py               响应整形、分页、Governance（权限+审计）
│       └── admin_schemas.py              浏览器契约（camelCase）
├── web/                     管理控制台（独立前端工程，Vue3 + TS + Element Plus）
├── deploy/sql/01_gateway.sql  唯一建表脚本（MySQL 8，11 张表，纯表结构）
├── docs/                    部署待办清单 + 已知缺口
├── scripts/                 一键启动脚本
└── tools/                   验证与自检脚本（见下）
```

`tools/` 与 `scripts/` 一览：

| 脚本 | 用途 |
|---|---|
| **`scripts/check-all.cmd` / `.sh`** | **本地门禁**：语法编译 + 单测 + 占位符 + 编码 + 端口隔离 + 配置生效 + 前端类型检查（`--full` 再加双后端端到端）。CI 跑同一串命令 |
| `check_deploy_ready.py` | 部署就绪只读自检（依赖/表结构/密钥/白名单/端口/保留期/进程守护/前端产物） |
| `verify_config.py` | **配置是否真的生效**：干净环境下按 `.env` 起一次服务，从 `/health` 反查后端/账号/端口 |
| `verify_gateway.py` | 端到端 121 项（SQLite / MySQL 双后端，含模型能力探测） |
| `verify_admin_port.py` | 管理面独立端口 16 项（路径隔离 / 状态单份 / 信号 / 端口冲突） |
| `verify_console_render.py` | **真浏览器渲染控制台** 33 项：无头 Edge/Chrome + CDP 逐页渲染、断言特征内容、收集 JS 报错与失败请求、**存截图**（`var/shots`）。跑在隔离的临时库上，不碰真实数据 |
| `verify_console_actions.py` | **真浏览器点击控制台** 18 项：新增供应商（地址自动填充）→ 测试连通拉清单 → 从上游导入模型 → 用导入的模型发起真实调用 |
| `cdp.py` | 极简 CDP（WebSocket）客户端，纯标准库 —— 只为上面两个脚本存在，不引入 websocket 依赖 |
| `probe_upstream.py` | 命令行探测任意上游端点能不能接（`/models`、usage、SSE 形状、是否接受 `stream_options`） |
| `mysql_setup.py` | 建库 + 建表 + 8 项 MySQL 方言复核 |
| `mysql_schema_diff.py` | **库表列差异检查/补列**（建表脚本是 `IF NOT EXISTS`，旧库不会自动补新列） |
| `mysql_app_user.py` | 建最小权限专用账号并当场验证权限边界（**别用 root 直连**） |
| `mysql_cleanup.py` | 清理验证产生的临时库；旧管控库需 `--drop-legacy` |
| `reset_admin_password.py` | 忘了超管密码时的**离线**重置路径（密码只存哈希 + 旧 token 立即失效） |
| `check_placeholder_translation.py` | SQL 占位符翻译边界 14 项 |
| `check_encoding_health.py` | 中文文件编码体检（防 PowerShell 写坏） |

`deploy/` 下另有两份**进程守护**样例（跑在生产别只靠一个 cmd 窗口）：

| 文件 | 平台 |
|---|---|
| `deploy/systemd/llm-gateway.service` | Linux：`Restart=always`、`TimeoutStopSec=30`（留时间刷审计队列）、`LimitNOFILE` |
| `deploy/nssm/install-service.cmd` | Windows：用 NSSM 注册服务 + 崩溃自动重启 + 日志轮转 |

两份都刻意**不带 `--workers`**，原因见下面「生产部署要点」第 8 条。

## 验证

全部为可重跑的脚本，用真服务与真 Redis；临时库与测试 Redis 库隔离，不污染开发数据。

```bash
# 一次跑完所有不需要外部服务的检查（CI 就跑这个）
scripts/check-all.cmd            # Windows
scripts/check-all.sh             # Linux/macOS
scripts/check-all.sh --full      # 再加上双后端端到端（需要 Redis 与 MySQL）
```

也可以单独跑：

```bash
# 部署就绪自检（只读）：依赖、表结构、白名单、密钥、端口、保留期、Redis、前端产物
python tools/check_deploy_ready.py
python tools/check_deploy_ready.py --try-mysql       # 额外真实连库核对 11 张表

# 配置是否真的生效（干净环境 + 真起服务 + 读 /health 反查）——8 项
python tools/verify_config.py

# 端到端 121 项：管理面鉴权与 RBAC、供应商/模型/密钥、模型能力探测、SSE 逐字节一致、限流、
# 故障转移、审计与账单、响应契约、告警真能触发、数据保留清理、吊销立即生效
python tools/verify_gateway.py
python tools/verify_gateway.py --mysql              # 自动准备独立测试库，不碰正式库
# 想顺带验证「最小权限账号够不够用」，再加上应用账号：
#   set GW_MYSQL_APP_USER=llm_gw
#   set GW_MYSQL_APP_PASSWORD=<密码>       （管理员只用于建库/授权，建表交给应用账号）

# 管理面独立端口 16 项：端口间路径隔离、状态只有一份、SIGTERM 不被抢、端口冲突时启动失败
python tools/verify_admin_port.py

# 控制台真浏览器渲染 33 项（需要 Edge/Chrome）：逐页渲染 + 断言内容 + 收集 JS 报错 + 截图
python tools/verify_console_render.py --out var/shots
#   跑完直接看 var/shots/*.png —— 布局错位、配色难看这类问题只有人能判断

# MySQL 建库 + 建表 + 方言复核 8 项；专用账号；临时库清理
python tools/mysql_setup.py
python tools/mysql_app_user.py --write-env .env
python tools/mysql_cleanup.py --apply

# 单测：限流（真实 Redis 滑窗 + 内存降级 + 并发原子性）+ 旁路指标与告警取值契约
#       + 关键路径（鉴权 / 配额 / 故障转移 / SSE 原样透传，P13-20）
python -m pytest tests/ -q

# 关键路径想看覆盖率（本仓没有独立 venv，借 erp-agent 的）：
#   ..\erp-agent\.venv\Scripts\python.exe -m pytest tests/ -q --cov=gateway --cov-report=term
# 现状（2026-09-27，全仓 58%）：chat_router 65%｜core/gateway 80%｜core/router 78%｜core/sse 80%｜
#   memory_limiter 92%（管理面路由未覆盖，是把 TOTAL 拉低的主因）

# 控制台
cd web && node_modules/.bin/vue-tsc --noEmit && node_modules/.bin/vite build
```

**为什么两个后端都要跑**：SQLite 会静默容忍一些 MySQL 会报错的 SQL
（实测踩到「列被指定两次」——SQLite 忽略，MySQL 报 1110 导致审计全丢），
而 MySQL 返回的 `datetime` 类型又与 SQLite 的字符串不同。
只测一个后端，等于把这类缺陷留给生产去发现。

## 生产部署要点

1. **端口分离**：`GW_ADMIN_PORT=8101` + `GW_ADMIN_HOST=127.0.0.1`。业务端口绑
   `0.0.0.0`、管理端口只绑回环，管理面就**在网络层不可达**（业务端口不提供
   `/admin/*`，管理端口不提供 `/v1/*`）。验证：`python tools/verify_admin_port.py`。
2. **来源白名单**：`GW_ADMIN_ALLOW_CIDRS` 必须配，不要留空（留空 = 不限制，登录接口全开放）。
3. **密钥**：`GW_ADMIN_TOKEN_SECRET` 用足够长的随机串；多实例部署时要一致。
   忘了超管密码用 `python tools/reset_admin_password.py --username admin`（离线重置）。
   本地开发可临时开 `GW_ADMIN_AUTH_DISABLED=true`（仅在 `GW_ADMIN_HOST` 为回环地址时生效，
   控制台免登录），**生产必须保持 `false`**。
4. **数据库**：`GW_DB_BACKEND=mysql`；装 `aiomysql` **和 `cryptography`**（缺后者会在
   启动阶段报 `caching_sha2_password` 相关错误）；用专用账号
   （`python tools/mysql_app_user.py --write-env .env`），别用 root。
5. **Redis**：必须开 AOF 或 RDB —— 限流窗口与月度配额都只在 Redis 里。
6. **控制台**：`vite build` 产物用 Nginx 托管，`/admin` 反代到**管理端口**；
   生产不要依赖 Vite 代理（开发时它会自己从 `.env` 读 `GW_ADMIN_PORT` 跟着走）。
7. **采样合规**：`GW_CONVERSATION_SAMPLE_RATE` 默认 0，开启前先确认合规要求；
   开了就把 `GW_CONVERSATION_RETENTION_DAYS` 定短一点（默认 7 天）。
8. **进程守护**：用 `deploy/systemd` 或 `deploy/nssm` 的样例托管，带自动重启与日志轮转。
   前台 `scripts/start-all.*` 只适合开发（窗口一关就没了）。
   服务停止时间要给足（样例里是 30 秒）：退出路径要把旁路审计队列刷完盘。
9. **数据保留**：`GW_LOG_RETENTION_DAYS` 别设 0。请求日志是每请求一行，
   单机磁盘写满时的表现是「审计写不进去 + 业务变慢」，归因很费时间。
   大盘页有「清理过期日志」按钮（先演练报行数再确认），也可以 `POST /admin/v1/logs/purge`。
10. **不要用 `uvicorn --workers N`**（重要）：
    - 每个 worker 都会跑一遍 lifespan → 账单滚动、告警评估、数据保留各跑 N 份；
    - 第 2 个 worker 绑定 `GW_ADMIN_PORT` 会失败 → 启动失败 / 崩溃重启循环。
    要横向扩，先给后台任务加 Redis 锁（[KNOWN-GAPS.md](docs/KNOWN-GAPS.md) G8）。
11. **前端依赖已锁定**：`web/pnpm-lock.yaml` 已提交，部署用
    `pnpm install --frozen-lockfile`。

## 设计取舍（写在代码注释里，这里列要点）

- **不用 SQLAlchemy**：手写 SQL + 极简方言适配层，少一层依赖也少一层不确定性；
  两种库的差异（占位符、`INSERT OR IGNORE` vs `INSERT IGNORE`）集中在一处。
- **自研 RESP 客户端**：只需要 `EVAL/GET/SET/ZADD/...` 几条命令，
  避免「生产缺 redis 包导致限流整条链路不可用」。
- **不用 vue-router / echarts**：控制台 6 个平级页面，hash + ref 足够；
  图表用 60 行 SVG 组件，省掉 1MB 依赖。
- **不用 router 级 `Depends(...)`**：FastAPI 0.141 下会让同路由带注解的参数依赖
  被误判成请求体字段，产出难查的 422。权限用参数级依赖逐路由挂，
  来源门禁用中间件。
- **管理面出入统一 camelCase**：`admin_schemas.ApiModel` 用 `alias_generator=to_camel`，
  手写整形的 dict（`provider_to_view` 等都进 `admin_common.py`）也一律 camelCase ——
  所以浏览器看到的是**接口契约**，不是库表列名。这条被端到端第 7b 节钉住了。
- **没有 `syncState`**：同库同进程，「下发失败」这个中间态不可能存在；
  页面上那个位置换成上游**健康状态**（`healthState`），运维看的才是真问题。
- **管理面前缀固定 `/admin/v1`**：它是前端契约的一部分，不做环境变量覆盖，
  避免「配了前缀但前端没跟着改」这种两边不一致。
