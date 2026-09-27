# ADR-0001 · 数据层默认 SQLite，MySQL 作为可切换的生产后端（两个后端都要跑测试）

- 状态：已接受
- 日期：2026-09-24（归位记录：2026-09-27，P13-21）
- 相关：`gateway/db/`（`sqlite_backend.py` / `mysql_backend.py` / `build_database`）、
  `gateway/db/schema_sqlite.sql` 与 `deploy/sql/01_gateway.sql`、
  [KNOWN-GAPS G1 / G10 / G15](../KNOWN-GAPS.md)、[部署上线清单 §1](../checklists/部署上线.md)

## 背景

网关要落地一个库：它存的是"配置 + 旁路事实"（供应商、模型、密钥、请求日志、账单、告警），
不是业务主数据。两种现实约束同时存在：

1. **开发机上不一定有 MySQL**：如果只有 MySQL 一条路，那"clone 下来跑一遍"就变成
   "先装数据库、建库、建账号"，与"单人全栈、本地可复现"直接冲突；
2. **生产上要能上 MySQL**：客户环境里数据库是既有设施，不能要求他们接受一个新引入的 SQLite 文件。

## 决策

**双后端，默认 SQLite。** 具体边界：

- `GW_DB_BACKEND` 决定用哪个（默认 `sqlite`，路径 `GW_SQLITE_PATH`，默认 `var/gateway.db`）；
- 两份 schema 手工保持同步（`schema_sqlite.sql` / `deploy/sql/01_gateway.sql`），
  启动期做**表结构漂移检测**（`detect_schema_drift`），缺列会在启动日志里报出来，而不是等到某个 SQL 报错；
- SQL 一律写**两边都能跑**的子集；确实需要方言差异的地方集中在 `db/` 层，不散到业务代码里。

## 代价与风险

- **同一份 SQL 在两个后端行为不同**，这是真实踩过的坑：SQLite 会**静默忽略** MySQL 会报错的 SQL
  （实测"列被指定两次"：SQLite 忽略、MySQL 报 1110，导致审计全丢）；MySQL 返回的 `datetime`
  与 SQLite 的字符串类型也不同。
- 代价就是**必须两个后端都跑**：只测一个，等于把这类缺陷留给生产去发现。
- SQLite 的并发模型是"单写者"：不适合多实例共享（见 [ADR-0004](0004-单进程双监听器共享状态.md) 与
  [KNOWN-GAPS G3 / G8](../KNOWN-GAPS.md)）。

## 推翻条件

- 出现**多实例共享同一个库**的需求（SQLite 文件做不到）→ 生产直接改用 MySQL；
- 或者出现"单机数据量大到 SQLite 写放大成为瓶颈"的实测证据 → 同上。

## 证据

- `gateway/db/__init__.py::build_database` 按 `settings.is_sqlite` 分派；
- `gateway/db/__init__.py::detect_schema_drift` + `init_schema`：启动期建表与漂移检测；
- MySQL 路径在 MySQL 8.0.46 上实测通过（建库/建表/方言复核 8 项，[KNOWN-GAPS G1](../KNOWN-GAPS.md)）；
- 容器里默认 `GW_DB_BACKEND=sqlite` + 命名卷（`docker-compose.yml`），开发机零依赖即可起。
