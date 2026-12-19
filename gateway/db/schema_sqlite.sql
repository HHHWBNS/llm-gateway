-- =============================================================================
--  LLM 网关 · SQLite 表结构（本地自测 / 单机小流量）
--
--  与 deploy/sql/01_gateway.sql（MySQL）语义一致，仅方言不同：
--    · AUTO_INCREMENT     → AUTOINCREMENT
--    · JSON               → TEXT
--    · DATETIME ON UPDATE → 由应用层写 updated_at
--    · DECIMAL            → NUMERIC
--    · DATE               → TEXT（'YYYY-MM-DD'）
--
--  表的命名分两组：
--    gw_*    数据面：转发一个请求需要读的东西，以及旁路产出的原始事实
--    ctrl_*  管理面：管理员与 RBAC、操作审计、密钥元数据、账单聚合、告警
--  两者同库是刻意的（单机中小规模：改一个字段只动一处）。
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 一、数据面（gw_*）
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gw_provider (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT    NOT NULL UNIQUE,
  plugin        TEXT    NOT NULL,
  base_url      TEXT    NOT NULL,
  api_key_enc   TEXT,
  extra_json    TEXT,
  timeout_ms    INTEGER NOT NULL DEFAULT 60000,
  connect_ms    INTEGER NOT NULL DEFAULT 10000,
  max_conns     INTEGER NOT NULL DEFAULT 64,
  enabled       INTEGER NOT NULL DEFAULT 1,
  health_state  TEXT    NOT NULL DEFAULT 'unknown',
  health_at     TEXT,
  health_error  TEXT,
  remark        TEXT,
  created_at    TEXT    NOT NULL DEFAULT (datetime('now')),
  updated_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS gw_model (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  provider_id     INTEGER NOT NULL REFERENCES gw_provider(id) ON DELETE CASCADE,
  model_name      TEXT    NOT NULL,
  upstream_model  TEXT    NOT NULL,
  weight          INTEGER NOT NULL DEFAULT 100,
  priority        INTEGER NOT NULL DEFAULT 100,
  enabled         INTEGER NOT NULL DEFAULT 1,
  supports_stream INTEGER NOT NULL DEFAULT 1,
  max_tokens_cap  INTEGER,
  context_window  INTEGER,
  unit            TEXT    NOT NULL DEFAULT 'token',
  price_in        NUMERIC NOT NULL DEFAULT 0,
  price_out       NUMERIC NOT NULL DEFAULT 0,
  price_currency  TEXT    NOT NULL DEFAULT 'CNY',
  health_state    TEXT    NOT NULL DEFAULT 'unknown',
  health_at       TEXT,
  p95_ttft_ms     INTEGER,
  last_error      TEXT,
  supports_tools    INTEGER,
  tools_probe_at    TEXT,
  tools_probe_error TEXT,
  capabilities_json TEXT,
  created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
  updated_at      TEXT    NOT NULL DEFAULT (datetime('now')),
  UNIQUE (provider_id, model_name)
);
CREATE INDEX IF NOT EXISTS idx_model_route ON gw_model (model_name, enabled, weight);

CREATE TABLE IF NOT EXISTS gw_api_key (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  name                TEXT    NOT NULL,
  key_prefix          TEXT    NOT NULL,
  key_hash            TEXT    NOT NULL UNIQUE,
  key_last4           TEXT    NOT NULL,
  rpm_limit           INTEGER NOT NULL DEFAULT 60,
  tpm_limit           INTEGER NOT NULL DEFAULT 0,
  monthly_token_quota INTEGER NOT NULL DEFAULT 0,
  concurrency_limit   INTEGER NOT NULL DEFAULT 0,
  allowed_models      TEXT,
  enabled             INTEGER NOT NULL DEFAULT 1,
  expires_at          TEXT,
  revoked_at          TEXT,
  last_used_at        TEXT,
  remark              TEXT,
  owner_id            INTEGER,
  created_at          TEXT    NOT NULL DEFAULT (datetime('now')),
  updated_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_key_prefix ON gw_api_key (key_prefix);

CREATE TABLE IF NOT EXISTS gw_request_log (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id          TEXT    NOT NULL UNIQUE,
  key_id            INTEGER,
  key_prefix        TEXT,
  model_name        TEXT,
  provider_id       INTEGER,
  provider_name     TEXT,
  upstream_model    TEXT,
  is_stream         INTEGER NOT NULL DEFAULT 0,
  status            TEXT    NOT NULL,
  http_status       INTEGER NOT NULL DEFAULT 200,
  error_code        TEXT,
  error_message     TEXT,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens      INTEGER NOT NULL DEFAULT 0,
  usage_source      TEXT    NOT NULL DEFAULT 'none',
  ttft_ms           INTEGER,
  duration_ms       INTEGER NOT NULL DEFAULT 0,
  retry_count       INTEGER NOT NULL DEFAULT 0,
  candidate_index   INTEGER NOT NULL DEFAULT 0,
  cost              NUMERIC NOT NULL DEFAULT 0,
  client_ip         TEXT,
  user_agent        TEXT,
  request_id        TEXT,
  client_aborted    INTEGER NOT NULL DEFAULT 0,
  created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now'))
);
CREATE INDEX IF NOT EXISTS idx_log_created ON gw_request_log (created_at);
CREATE INDEX IF NOT EXISTS idx_log_key_created ON gw_request_log (key_id, created_at);
CREATE INDEX IF NOT EXISTS idx_log_model_created ON gw_request_log (model_name, created_at);
CREATE INDEX IF NOT EXISTS idx_log_status ON gw_request_log (status, created_at);

CREATE TABLE IF NOT EXISTS gw_conversation_log (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id      TEXT    NOT NULL UNIQUE,
  key_id        INTEGER,
  model_name    TEXT,
  messages      TEXT,
  response_text TEXT,
  created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now'))
);

CREATE TABLE IF NOT EXISTS gw_config_version (
  id         INTEGER PRIMARY KEY,
  version    INTEGER NOT NULL DEFAULT 1,
  updated_by TEXT,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

INSERT INTO gw_config_version (id, version, updated_by)
VALUES (1, 1, 'bootstrap')
ON CONFLICT (id) DO NOTHING;

-- -----------------------------------------------------------------------------
-- 二、管理面（ctrl_*）
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ctrl_admin_user (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  username       TEXT    NOT NULL UNIQUE,
  display_name   TEXT,
  password_hash  TEXT    NOT NULL,
  role           TEXT    NOT NULL DEFAULT 'viewer',
  enabled        INTEGER NOT NULL DEFAULT 1,
  token_version  INTEGER NOT NULL DEFAULT 0,
  last_login_at  TEXT,
  last_login_ip  TEXT,
  created_at     TEXT    NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS ctrl_admin_audit (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  actor_id    INTEGER,
  actor_name  TEXT,
  action      TEXT    NOT NULL,
  target_type TEXT,
  target_id   TEXT,
  before_json TEXT,
  after_json  TEXT,
  result      TEXT    NOT NULL DEFAULT 'ok',
  message     TEXT,
  client_ip   TEXT,
  created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now'))
);
CREATE INDEX IF NOT EXISTS idx_ctrl_audit_created ON ctrl_admin_audit (created_at);
CREATE INDEX IF NOT EXISTS idx_ctrl_audit_action ON ctrl_admin_audit (action, created_at);
CREATE INDEX IF NOT EXISTS idx_ctrl_audit_actor ON ctrl_admin_audit (actor_id, created_at);
CREATE INDEX IF NOT EXISTS idx_ctrl_audit_target ON ctrl_admin_audit (target_id);

CREATE TABLE IF NOT EXISTS ctrl_billing_daily (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  stat_date         TEXT    NOT NULL,
  key_id            INTEGER NOT NULL DEFAULT 0,
  key_prefix        TEXT,
  key_name          TEXT,
  model_name        TEXT    NOT NULL DEFAULT '',
  request_count     INTEGER NOT NULL DEFAULT 0,
  success_count     INTEGER NOT NULL DEFAULT 0,
  error_count       INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens      INTEGER NOT NULL DEFAULT 0,
  cost              NUMERIC NOT NULL DEFAULT 0,
  updated_at        TEXT    NOT NULL DEFAULT (datetime('now')),
  UNIQUE (stat_date, key_id, model_name)
);
CREATE INDEX IF NOT EXISTS idx_ctrl_billing_date ON ctrl_billing_daily (stat_date);

CREATE TABLE IF NOT EXISTS ctrl_alert_rule (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT    NOT NULL,
  metric      TEXT    NOT NULL,
  scope_type  TEXT    NOT NULL DEFAULT 'global',
  scope_value TEXT,
  comparator  TEXT    NOT NULL DEFAULT 'gt',
  threshold   NUMERIC NOT NULL,
  window_sec  INTEGER NOT NULL DEFAULT 300,
  min_samples INTEGER NOT NULL DEFAULT 5,
  severity    TEXT    NOT NULL DEFAULT 'warning',
  enabled     INTEGER NOT NULL DEFAULT 1,
  created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
  updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS ctrl_alert_event (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  rule_id     INTEGER NOT NULL,
  rule_name   TEXT    NOT NULL,
  metric      TEXT    NOT NULL,
  scope_type  TEXT    NOT NULL,
  scope_value TEXT,
  value       NUMERIC NOT NULL,
  threshold   NUMERIC NOT NULL,
  severity    TEXT    NOT NULL,
  message     TEXT,
  created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now'))
);
CREATE INDEX IF NOT EXISTS idx_ctrl_event_created ON ctrl_alert_event (created_at);

INSERT INTO ctrl_alert_rule (name, metric, scope_type, comparator, threshold, window_sec, min_samples, severity)
SELECT '首字延迟 P95 过高', 'ttft_p95_ms', 'global', 'gt', 3000, 300, 5, 'warning'
WHERE NOT EXISTS (SELECT 1 FROM ctrl_alert_rule WHERE name = '首字延迟 P95 过高');

INSERT INTO ctrl_alert_rule (name, metric, scope_type, comparator, threshold, window_sec, min_samples, severity)
SELECT '错误率超过 5%', 'error_rate', 'global', 'gt', 0.05, 300, 10, 'critical'
WHERE NOT EXISTS (SELECT 1 FROM ctrl_alert_rule WHERE name = '错误率超过 5%');
