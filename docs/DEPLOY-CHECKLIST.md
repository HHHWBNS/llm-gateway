# 部署环境待处理事项

> 用途：本项目在**开发机（Windows + SQLite + MySQL 8.0.46）**上已完成功能验证，
> 但「开发机能跑」不等于「生产能上」。这份清单列出上线前**必须**在有真实环境的地方完成的动作。
>
> 每项都给了**完成判据**（可执行的命令或可观察的结果），不写「注意检查」这类废话。
>
> 勾选状态：`[ ]` 未做 · `[x]` 已做（做完请在括号里写日期与环境）。

---

## 0. 先跑自检

```bash
# 本地/CI 门禁：一次跑完不需要外部服务的检查（含前端类型检查）
scripts/check-all.cmd            # Windows
scripts/check-all.sh             # Linux/macOS

# 只读的部署自检：依赖、表结构、白名单、密钥、端口、保留期、Redis、前端产物
python tools/check_deploy_ready.py
python tools/check_deploy_ready.py --try-mysql       # 额外真连 MySQL 核对 11 张表

# ★ 配置是否真的生效（本清单里最容易漏、也最容易出事的一步）
python tools/verify_config.py
```

**关于最后一条**：前两个脚本读的是**文件与进程环境**，它们回答「配了什么」，
不回答「服务真的用了什么」。这两者是两件事，本项目真踩过 ——
工具把 `.env` 写好了、自检报「已使用专用账号 `llm_gw` ✅」，而网关进程其实连的是 SQLite
（当时没有任何代码读 `.env`，见 [KNOWN-GAPS.md](./KNOWN-GAPS.md) G14）。
`verify_config.py` 用一个**干净到没有任何 `GW_*` 变量**的环境起一次服务，
再从 `/health` 反查后端 / 账号 / 库名 / 管理面端口是否与 `.env` 一致。

**退出码 0 = 可以进入下面的人工步骤；非 0 = 先解决它列出的阻塞项。**

---

## 1. 数据库：MySQL 路径

**状态：2026-09-24 已在 MySQL 8.0.46 上实测通过**（详见 [KNOWN-GAPS.md](./KNOWN-GAPS.md) G1）。
下面保留完整步骤，供**换环境/换版本时**复跑 —— 换一个 MySQL 版本或换机器时，
这几步仍然必须重来一遍。

```bash
# 一次搞定：装驱动（运行时要 aiomysql + cryptography，自检脚本用 pymysql 同步核对）
pip install aiomysql pymysql cryptography

# 建库 + 建表 + 方言复核（库名可改；脚本会 CREATE DATABASE，不会 USE 别的库）
set MYSQL_ROOT_PASSWORD=<管理员密码>
python tools/mysql_setup.py
python tools/mysql_setup.py --gateway-db llm_gateway_dev

# 再建一个只对本库有权限的专用账号（会自动写进 .env），别用 root 直连
python tools/mysql_app_user.py --write-env .env
python tools/mysql_app_user.py --check              # 只读复核现状

# 核对表结构（不自建，只检查）
python tools/check_deploy_ready.py --try-mysql

# 清掉验证产生的临时库
python tools/mysql_cleanup.py            # 先看会删什么
python tools/mysql_cleanup.py --apply
```

**只有一个库、一份表结构脚本**（`deploy/sql/01_gateway.sql`）：

| 分组 | 表 | 用途 |
|---|---|---|
| 数据面 | `gw_provider` `gw_model` `gw_api_key` `gw_request_log` `gw_conversation_log` `gw_config_version` | 转发请求要读的东西 + 旁路产出的原始事实 |
| 管理面 | `ctrl_admin_user` `ctrl_admin_audit` `ctrl_billing_daily` `ctrl_alert_rule` `ctrl_alert_event` | 管理员与 RBAC、操作审计、账单聚合、告警 |

- [x] 驱动可导入（`aiomysql 0.3.2` / `pymysql 1.2.3`）
- [x] 建表脚本执行成功：**一个库 11 张表**，表名逐个核对
- [x] 方言复核 **8 项**全过：`INSERT IGNORE`、占位符 `?`→`%s` 翻译、
      重复列名被拒（1110）、`DATETIME(3)` 毫秒、时间列返回 `datetime`（`as_text` 归一）、
      `JSON` 列返回类型、`trace_id` 唯一键大小写、库字符集与排序规则
- [x] 端到端在 MySQL 上重跑：`verify_gateway.py --mysql` **78/78**
- [x] **最小权限专用账号从空库自建 11 张表**：测试库的表全部删掉，交给 `llm_gw`
      在启动时自己建 —— 这一步同时验证了 `CREATE` 与外键需要的 `REFERENCES`
- [x] **库表「列」差异已核对并修复**：建表脚本是 `IF NOT EXISTS`，
      **不会给已有表补列**。正式库原本缺 `gw_api_key.remark` / `owner_id`
      （合并架构时加的），表现为三个管理接口同时 500
      （`Unknown column 'remark' in 'field list'`）。已用
      `python tools/mysql_schema_diff.py --apply` 补齐。
      自检现在把「缺列」列为阻塞项，网关启动时也会打 ERROR。**换环境时请复跑一次**：
      ```bash
      python tools/mysql_schema_diff.py --print-alter   # 只看差异（只读）
      python tools/mysql_schema_diff.py --apply         # 需要管理员账号（应用账号无 ALTER 权限）
      ```
- [x] 换专用账号时暴露出的第 4 个 MySQL 缺陷已修复（缺 `cryptography` 导致
      `caching_sha2_password` 完整认证失败，见 KNOWN-GAPS G12）
- [x] 首次跑出的 3 个 MySQL 专属缺陷已修复（datetime 未归一 / 列被指定两次 / 占位符误替换，
      见 KNOWN-GAPS G10）

**验证时请注意四点**（都是踩过的坑）：

1. **必须两个后端各跑一遍**。SQLite 会静默容忍一些 MySQL 会报错的 SQL
   （例如列被指定两次），所以「SQLite 全绿」不等于「MySQL 能用」。
   验证命令本身会准备**独立测试库**（`<库名>_test`），不会碰正式库；
   跑完用 `python tools/mysql_cleanup.py --apply` 清理。
2. **表结构脚本是增量幂等的**（全部 `CREATE TABLE IF NOT EXISTS`）。
   在**旧版库**上重跑 `mysql_setup.py` 会补齐缺的表而不清数据 —— 实测本机
   `llm_gateway` 库里原本只有 6 张数据面表（合并架构前的残留），重跑后补齐到 11 张。
   真要清空必须显式加 `--recreate`。
3. **`llm_gateway_control` 是合并架构前的遗留库**（`control_plane/` 已删除，
   `ctrl_*` 表现在与数据面同在 `llm_gateway`）。里面可能有历史审计与账单数据，
   所以清理脚本默认只报告不删除；确认不要了再加 `--drop-legacy`。
4. **`cryptography` 不是可选项**。MySQL 8 默认 `caching_sha2_password`，非 TLS 连接
   做完整认证时客户端要用 RSA 加密密码。它的症状有欺骗性：服务端有 fast-path 缓存，
   命中时不需要它，于是同一个配置「有时连得上有时连不上」（本机实测：root 一直正常，
   换成新建的专用账号立刻失败）。装上就行，别去猜什么时候需要。

- [ ] 上线前确认该库的**备份与恢复**演练
- [ ] 决定是否保留 SQLite 后端
      单机、QPS 几十的场景 SQLite（WAL）够用，且少一个运维组件。
      代价：**不能多实例部署**（文件锁），备份策略要另做。
- [x] **生产不要用 root 直连**：已提供 `tools/mysql_app_user.py` 建最小权限账号
      （只授 `SELECT/INSERT/UPDATE/DELETE/CREATE/REFERENCES`，且只对一个库），
      并当场验证「读不到 `mysql` 库、建不了库、建不了账号」三条边界。
      本机已创建 `llm_gw` 并写入 `.env`。
      ```sql
      -- 脚本做的事（等价 SQL，密码请自己生成，别照抄）
      CREATE USER IF NOT EXISTS 'llm_gw'@'127.0.0.1' IDENTIFIED BY '<强密码>';
      REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'llm_gw'@'127.0.0.1';
      GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, REFERENCES
        ON `llm_gateway`.* TO 'llm_gw'@'127.0.0.1';
      ```
      **跑列变更迁移（`ALTER TABLE`）时**才需要临时加 `--with-alter` 重跑一次。
- [ ] 把 `GW_MYSQL_PASSWORD` 同时存进密码管理器（`.env` 是明文，且是本机唯一副本）

---

## 2. 依赖与版本锁定

- [x] `.gitignore` 已补齐（挡 `web/node_modules`（185MB）、`web/dist`、`var/`、`__pycache__`、真实 `.env`）
      判据：`git status --short` 里不应出现 `node_modules` / `var/` / `dist/`。
      **如果这个目录还没纳入版本控制**：`git init` 之前先确认 `.gitignore` 已在，否则
      `git add -A` 会把 185MB 依赖树一起提交。

- [x] `requirements.txt` 已补齐，版本为**开发机实测通过的精确版本**（非范围值）
      判据：`pip install -r requirements.txt` 能装出与验证环境一致的组合。
      注意注释是 ASCII-only —— pip 用系统 locale 解码该文件，含中文注释在 GBK 下会解析失败。

- [x] **生成前端 lockfile**（原 G9，已解决）
      `web/pnpm-lock.yaml` 已生成并校验（1077 行；`pnpm install --frozen-lockfile` 通过）。
      ```bash
      cd web && pnpm install --frozen-lockfile     # 部署/CI 用这个
      ```
      判据：`web/pnpm-lock.yaml` 存在且被提交。

- [x] **最小 CI 门禁**（已提供可执行脚本，接任意 CI 都行）
      `scripts/check-all.sh`（或 `.cmd`）依次跑：Python 语法编译 → 单测 →
      占位符边界 → 编码体检 → 管理面端口隔离 → **配置生效核对** → 前端类型检查。
      加上 `--full` 再跑 SQLite 与 MySQL 两套端到端（需要 Redis 与 MySQL）。
      判据：CI 里调这一个脚本，退出码即门禁结论。
      单独跑端到端时注意先起 Redis，MySQL 那套会在 `<库名>_test` 上做，不碰正式库。

### 可选的依赖替代品（刻意未引入，确认取舍即可）

| 包 | 现状 | 建议 |
|---|---|---|
| `redis` | 自研 RESP2 客户端（`gateway/ratelimit/redis_client.py`） | **不换**：只需 7 条命令，已通过真实 Redis 验证 |
| `vue-router` | hash + `ref` 自研（`web/src/store.ts`） | 暂不换：6 个平级页面够用 |
| `echarts` | 自研 SVG 组件（`web/src/components/BarChart.vue`） | 暂不换：缺缩放/多轴，可用时再加 |
| `aiomysql` | 已写好分支，缺包时报明确错误 | **若用 MySQL 必须装**，见第 1 节 |
| `cryptography` | MySQL 8 默认 `caching_sha2_password` 在非 TLS 连接上需要它 | **若用 MySQL 必须装**（症状有欺骗性，见 G12） |

---

## 3. 安全：下面每一项漏了都会真出事

- [ ] `GW_ADMIN_TOKEN_SECRET` 换成足够长的随机串（**不要用 `.env.example` 里的示例值**）
      ```bash
      python -c "import secrets; print(secrets.token_urlsafe(32))"
      ```
      判据：多实例部署时**所有实例用同一个值**，否则各实例签发的 token 互不认。
      留空则每次启动随机生成（单实例可接受，代价是重启后旧 token 全失效）。

- [ ] 配 `GW_ADMIN_ALLOW_CIDRS`（**留空 = 不限制来源**，登录接口对可达网络全开放）
      判据：填成运维网段，例如 `10.0.0.0/24`；然后从白名单外的机器
      `curl http://<网关>:8001/admin/v1/plugins` 应返回 **403**。

- [ ] 端口分离：`GW_ADMIN_PORT=8101` + `GW_ADMIN_HOST=127.0.0.1`，业务端口绑 `0.0.0.0`
      判据：`python tools/verify_admin_port.py` 全过（16 项），且从别的机器访问
      `http://<网关>:8101/admin/v1/plugins` **连不上**（端口没绑对外网卡）。
      **已实现并验证**：配了非 0 端口后，网关在同一进程内多开一个监听器，
      业务端口不提供 `/admin/*` 与 `/metrics`、管理端口不提供 `/v1/*`，
      管理面是否对外因此是网络层保证，不取决于反代规则有没有写对。
      （它**不**解决「同进程 OOM」—— 那是拆两个进程 + 两个库的事。）

- [ ] 首登后立即改掉初始超管密码（初始密码只在网关启动日志出现一次）
      判据：`GW_BOOTSTRAP_ADMIN_PASSWORD` 留空时启动日志里有一次性密码；改密后旧 token 立即失效。

- [ ] 确认 `GW_ADMIN_ALLOW_CIDRS` 与 `GW_ADMIN_HOST` 的组合符合预期
      `GW_ADMIN_HOST` 默认 `127.0.0.1`（只绑回环）—— 要跨机器访问管理面必须显式改成
      内网地址，同时白名单跟着配；两者是**互补**的：绑定地址管「谁能连到这个端口」，
      白名单管「连上来之后看来源 IP 放不放行」。

- [ ] 确认 `GW_CONVERSATION_SAMPLE_RATE` 的合规结论
      默认 `0`（不落对话内容）。开启前确认是否属于敏感数据、存储期限、能否被检索。

- [ ] 明白**网关的 CORS 是全开的**，别把它当防线
      `allow_origins=["*"]` + `allow_credentials=False`：管理员凭证是 Authorization 头里的
      bearer token、不是 cookie，所以不存在「浏览器自动带凭证」的 CSRF 面。
      代价是**只要管理面网络可达，任意网页都能去试登录**。真正的边界是
      `GW_ADMIN_ALLOW_CIDRS` + `GW_ADMIN_PORT` + 反代，三者都要有。

---

## 4. Redis：限流是硬依赖

- [ ] 开持久化（AOF 优先，至少 RDB），并配主从
      判据：`redis-cli CONFIG GET appendonly` 返回 `yes`。
      **为什么必须**：限流窗口计数与**月度 token 配额**都只存在 Redis 里
      （月度计数器 TTL 40 天，不落库）。Redis 不带持久化重启一次，
      本月配额用量就归零 —— 也就是说「已经用超配额的密钥」会重新获得全量额度。
      自检脚本会检查这一项（`check_deploy_ready.py` 的「Redis 持久化」）。

- [ ] 确认 `GW_RATE_LIMIT_MEMORY_FALLBACK` 的取舍
      `true`（默认）：Redis 挂了降级为进程内存限流，**单实例语义等价，
      多实例会放大配额**，大盘会标注 `degraded`；
      `false`：Redis 挂了限流失效（但不会 500）。
      判据：选一个并在本文档记录；若多实例部署，**必须监控**
      `/admin/v1/dashboard/overview` 的 `gatewayRuntime.limiter.degraded` 或
      `/metrics` 的 `gw_limiter_degraded`。

- [ ] 验证降级路径确实生效
      判据：临时把 `GW_REDIS_URL` 指向不存在的端口起服务，大盘「限流后端」
      显示 `memory` 且有降级提示；恢复后重启即回到 `redis`。

---

## 5. 控制台：渲染已验证，交互仍需人点

- [x] **真浏览器渲染已自动化验证**（`tools/verify_console_render.py`，33 项）
      用 Edge/Chrome 无头 + CDP 真起网关与 Vite，登录后逐个渲染 6 个视图：
      断言每页出现特征内容、收集 JS 报错与 ≥400 响应、并把截图写到 `var/shots/`。
      **它证明的是「渲染出来了、没报错、接口都通」，不证明「点得动」。**
      这一步已经抓出过一处只有看图才能发现的排版问题（权限矩阵里 `key.reveal` 显示成
      「key.reveal（key.reveal）」）。
- [ ] 打开 `var/shots/*.png` 对照一眼（人判断布局与对比度）
- [ ] **用真实浏览器点一遍交互**：弹窗打开/关闭与表单校验、密钥创建后的明文弹窗与复制、
      导出 CSV 后用 Excel 打开（中文不乱码）、日志页翻页与 traceId 详情弹层、
      账单页日期改成非法范围时的表现、深浅色下的对比度。
      判据：登录 → 大盘（图表有数据）→ 模型管理（新增/编辑弹窗能开、批量健康检查有结果）→
      密钥（创建后明文弹窗、复制按钮、吊销立即生效）→ 审计（按 traceId 查到刚发起的请求，
      管理审计的「变更内容」弹层能展开）→ 账单（导出 CSV 能用 Excel 打开且中文不乱码）→
      账号（改密后强制重登）。

- [ ] Nginx 托管 `web/dist` 并把 `/admin`（与管理面同源）反代到网关
      判据：刷新任意 `#/xxx` 页面不白屏；`/admin/v1/auth/login` 可通。
      开发时由 Vite 代理（`web/vite.config.ts`：`/admin`、`/health` → `http://127.0.0.1:8001`）；
      **生产不要依赖 Vite 代理**，用 Nginx 承接同样的转发并加 TLS。

- [ ] 确认 `vite build` 产物的告警可接受
      当前 `index-*.js` 约 1.1MB（gzip 358KB），Vite 会提示超过 500KB。
      中小项目可接受；要优化就按路由拆分 + 动态 `import()`。

---

## 6. 运维面

- [x] **进程守护样例已提供**（`deploy/systemd/llm-gateway.service`、`deploy/nssm/install-service.cmd`）
      之前只有 `scripts/start-all.*`：开个 cmd 窗口跑 uvicorn，窗口一关就没了、进程崩了没人拉。
      样例里带了 `Restart=always` / 崩溃自动重启、日志轮转、`LimitNOFILE=65535`（SSE 长连接 + 连接池），
      以及 **`TimeoutStopSec=30`** —— 退出路径要把旁路审计队列刷完盘，直接 SIGKILL 会丢最后几秒审计。
      判据：`systemctl status llm-gateway` 是 active，且 `kill -9 $(pidof python)` 之后能被拉起来。
      **两份样例都刻意不带 `--workers`**，原因见第 8 节。
- [ ] **数据保留策略**（默认已开：请求日志 30 天 / 对话采样 7 天）
      `gw_request_log` 是**每请求一行**。不清的话单机磁盘迟早写满，
      而写满时的表现是「审计写不进去 + 业务变慢」，不是一句「磁盘满了」那么直观。
      判据：大盘「数据与运维」卡片能看到保留天数与「累计清理」行数；
      也可以 `POST /admin/v1/logs/purge?dryRun=true` 先看会删多少行。
      ```bash
      # 忘了超管密码时的离线重置路径（密码只存哈希，旧 token 立即失效）
      python tools/reset_admin_password.py --list
      python tools/reset_admin_password.py --username admin
      ```
- [ ] 该库的备份与恢复演练（数据面与审计/账单在同一库里，备份是**一份**，
      但恢复时会一起回滚 —— 想只回滚数据面就得分表导出）
- [ ] `var/log/` 日志轮转（服务宿主通常自带；用样例时注意 NSSM 的 `AppRotateBytes`）
- [ ] 监控接入：`/metrics` + 告警规则至少配两条
      「`gw_limiter_degraded == 1`」与「错误率 > 5%」（后者可直接用内置告警规则，见大盘页）
- [ ] 演练一次「Redis 挂掉」与「网关挂掉」：确认
      - 网关挂掉时控制台**打不开**（它不再有独立的管控后端，前端要的数据全来自网关）；
      - Redis 挂掉时业务不中断（降级为内存限流）且大盘有明确标注。
- [ ] 确认审计日志保留期限与磁盘容量（请求日志是每请求一行，量大）

---

## 7. 上线后第一次巡检

- [ ] `/health` 全绿（`database.ok` 与 `limiter.backend` 都要对）
- [ ] `/health` 的 `database.user` 就是那个专用账号（不是 root），
      且 `envFile.path` 指向你预期的 `.env`
- [ ] 大盘「库存与后台任务」里配置版本在动、五个后台任务水位在涨
      （`configReloads` / `healthChecks` / `alertsFired` / `lastRollup` / `lastPurge`）
- [ ] 发一次真实对话请求（流式 + 非流式），确认：
      - 客户端拿到完整 SSE（含 `[DONE]`）
      - 审计里能按 traceId 查到，`usageSource` 是 `upstream`（不是 `estimated`）
        —— 若是 `estimated`，说明上游没回 usage，账单口径会偏，需要处理
- [ ] 主动 `kill` 一个上游候选，确认故障转移生效（响应头 `X-Gateway-Attempts > 1`）

---

## 8. 如果将来要扩多实例

**前提**：单机版默认用 SQLite，**多实例不能共用 SQLite**（文件锁）。
所以扩多实例的第一步是切 MySQL（见第 1 节），再加 Nginx 做负载均衡。

**数据面可以多实例**（这三件事已经验证过）：

| 能力 | 靠什么在多实例下正确 | 验证 |
|---|---|---|
| 配置热加载 | 共享库的 `gw_config_version` + 各实例轮询 | `verify_gateway.py` 断言版本随写操作递增 |
| 限流计数 | Redis（本来就是共享的） | `pytest tests/` 16 项 |
| **密钥吊销/限额变更** | 本地逐出 + **版本号传播**（`bump_version` → 各实例 `_config_watcher` 清缓存） | e2e 第 8 节断言吊销后立即 401；传播逻辑由 `_config_watcher` 的 docstring 与单测覆盖 |

- [ ] 若要多实例：确认 `GW_CONFIG_POLL_INTERVAL_SEC`（默认 3 秒）就是你能接受的
      **吊销传播延迟上限**。调小会增加数据库空查询，调大等于放宽承诺。
- [ ] 多实例部署后确认：改一次配置 / 吊销一个密钥，**所有实例**都生效
      判据：对每个实例单独发请求（绕过负载均衡）验证；别只测一台就以为都生效了。
- [ ] 运行时指标按实例聚合（`/admin/v1/dashboard/*` 与 `/metrics` 都标注了 `scope: instance`，
      活跃连接数、熔断器状态都是单实例视角）

**后台任务没有选主**（见 [KNOWN-GAPS.md](./KNOWN-GAPS.md) G8）：
`gateway/main.py::BackgroundJobs` 里的配置轮询、健康检查、账单滚动、告警评估、数据保留
都是进程内循环，没有分布式锁。

- [ ] **不要用 `uvicorn --workers N`**（这条是硬约束，不是建议）
      1. 每个 worker 都会跑一遍应用 lifespan → 上面五件事各跑 N 份；
      2. 第 2 个 worker 绑定 `GW_ADMIN_PORT` 会失败 → 启动失败或崩溃重启循环。
      要横向扩，先给「账单滚动 / 告警评估 / 数据保留」加 Redis 锁（按任务分锁，不要一把大锁）。
      三者都幂等，所以这是**开销问题而不是正确性问题** —— 单实例或 2~3 实例可以接受。

---

## 变更记录

| 日期 | 环境 | 做了什么 | 结论 |
|---|---|---|---|
| 2026-09-24 | 开发机 | 补 `.gitignore`、`requirements.txt`（精确版本）、密钥吊销版本号传播 | 见 [KNOWN-GAPS.md](./KNOWN-GAPS.md) 变更记录 |
| 2026-09-24 | 开发机 MySQL 8.0.46 | 合并为单服务单库；`llm_gateway` 从 6 张表增量补齐到 11 张 | 全部通过 |
| 2026-09-24 | 开发机 | 换最小权限专用账号、实现管理面独立端口、修「配置写了没生效」一类问题、补数据保留与进程守护样例、生成 lockfile | 见 G12 / G13 / G14 |
| （模板）2026-01-01 | 预发 MySQL 8.0.35 | 执行建表 SQL | 例：全通过，11 张表 |
