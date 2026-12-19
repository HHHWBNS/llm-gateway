-- =============================================================================
--  LLM 网关数据库 · 表结构（MySQL 8.0+）
--
--  这个脚本**只建表，不建库、不切换库**（幂等，可重复执行）。
--  建库与授权交给部署方或工具（`python tools/mysql_setup.py`）：
--
--    CREATE DATABASE IF NOT EXISTS `llm_gateway`
--      DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
--    GRANT ALL PRIVILEGES ON `llm_gateway`.* TO 'llm_gw'@'%';
--    mysql -h <host> -u<llm_gw> -p llm_gateway < deploy/sql/01_gateway.sql
--
--  表的命名分两组：
--    gw_*    数据面：转发一个请求需要读的东西，以及旁路产出的原始事实
--    ctrl_*  管理面：管理员与 RBAC、操作审计、密钥元数据、账单聚合、告警
--
--  **为什么放在同一个库里**（这是一个经过论证的决定，别随手改回去）：
--  本项目的部署形态是单机中小规模，网关与管理面同库换来的是
--  「改一个字段只动一处」。代价是管理凭据与数据面同库 —— 已确认可接受。
--  如果将来要多实例或需要「管理凭据与数据面物理隔离」，再拆库，
--  拆分点就是 ctrl_* 这一组表（它们与 gw_* 之间只有弱引用，没有跨表外键）。
-- =============================================================================

-- =============================================================================
--  一、数据面（gw_*）
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. 供应商（上游服务）── 模型适配器的连接信息与插件类型
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `gw_provider` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT,
  `name`          VARCHAR(64)  NOT NULL                COMMENT '供应商唯一标识，如 deepseek-main',
  `plugin`        VARCHAR(32)  NOT NULL                COMMENT '适配器插件 key：deepseek / openai / ollama',
  `base_url`      VARCHAR(255) NOT NULL                COMMENT '上游基址，不含 /chat/completions',
  `api_key_enc`   VARCHAR(512) NULL                    COMMENT '上游密钥，接口永不回显',
  `extra_json`    JSON         NULL                    COMMENT '插件扩展配置，如 ollama.keep_alive',
  `timeout_ms`    INT          NOT NULL DEFAULT 60000  COMMENT '单请求总超时',
  `connect_ms`    INT          NOT NULL DEFAULT 10000  COMMENT '建连超时',
  `max_conns`     INT          NOT NULL DEFAULT 64     COMMENT '该供应商并发上限，0 不限',
  `enabled`       TINYINT(1)   NOT NULL DEFAULT 1,
  `health_state`  VARCHAR(16)  NOT NULL DEFAULT 'unknown' COMMENT 'unknown/healthy/degraded/down',
  `health_at`     DATETIME     NULL                    COMMENT '最近一次健康检查时间',
  `health_error`  VARCHAR(255) NULL                    COMMENT '最近一次健康检查失败原因',
  `remark`        VARCHAR(255) NULL,
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_provider_name` (`name`),
  KEY `idx_provider_enabled` (`enabled`, `plugin`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='上游供应商（模型适配器连接）';

-- -----------------------------------------------------------------------------
-- 2. 模型实例 ── 同名模型可挂多供应商做负载均衡与故障转移
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `gw_model` (
  `id`              BIGINT       NOT NULL AUTO_INCREMENT,
  `provider_id`     BIGINT       NOT NULL,
  `model_name`      VARCHAR(128) NOT NULL              COMMENT '对外暴露的模型名（OpenAI 兼容）',
  `upstream_model`  VARCHAR(128) NOT NULL              COMMENT '实际发给上游的模型名',
  `weight`          INT          NOT NULL DEFAULT 100  COMMENT '负载均衡权重，0 表示不参与调度',
  `priority`        INT          NOT NULL DEFAULT 100  COMMENT '故障转移优先级，越小越先尝试',
  `enabled`         TINYINT(1)   NOT NULL DEFAULT 1,
  `supports_stream` TINYINT(1)   NOT NULL DEFAULT 1,
  `max_tokens_cap`  INT          NULL                  COMMENT '单次请求 max_tokens 上限，NULL 不限制',
  `context_window`  INT          NULL                  COMMENT '上下文窗口，审计展示用',
  `unit`            VARCHAR(16)  NOT NULL DEFAULT 'token' COMMENT '计量单位：token / request',
  `price_in`        DECIMAL(12,6) NOT NULL DEFAULT 0   COMMENT '输入单价（元/千 token）',
  `price_out`       DECIMAL(12,6) NOT NULL DEFAULT 0   COMMENT '输出单价（元/千 token）',
  `price_currency`  VARCHAR(8)   NOT NULL DEFAULT 'CNY',
  `health_state`    VARCHAR(16)  NOT NULL DEFAULT 'unknown',
  `health_at`       DATETIME     NULL,
  `p95_ttft_ms`     INT          NULL                  COMMENT '最近统计的 P95 首字延迟，路由用',
  `last_error`      VARCHAR(255) NULL,
  `supports_tools`    TINYINT(1)   NULL                COMMENT '能否用于强制函数调用(tool_choice)：1 能 / 0 不能 / NULL 未探测',
  `tools_probe_at`    DATETIME     NULL                COMMENT '能力探测时间',
  `tools_probe_error` VARCHAR(255) NULL                COMMENT '能力探测结论说明（不支持或无法判定时给人看的原因）',
  `capabilities_json` JSON         NULL                COMMENT '完整能力探测结果：chat/stream/tools/tools_auto/reasoning/json/vision',
  `created_at`      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_model_provider` (`provider_id`, `model_name`),
  KEY `idx_model_route` (`model_name`, `enabled`, `weight`),
  KEY `idx_model_provider` (`provider_id`),
  CONSTRAINT `fk_model_provider` FOREIGN KEY (`provider_id`)
    REFERENCES `gw_provider` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='模型实例（可多实例负载均衡）';

-- -----------------------------------------------------------------------------
-- 3. API 密钥 ── 只存哈希；明文由管理面创建时一次性返回
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `gw_api_key` (
  `id`                  BIGINT       NOT NULL AUTO_INCREMENT,
  `name`                VARCHAR(64)  NOT NULL            COMMENT '密钥用途名',
  `key_prefix`          VARCHAR(24)  NOT NULL            COMMENT '明文前缀（gw-xxxxxxxx），列表展示用',
  `key_hash`            CHAR(64)     NOT NULL            COMMENT 'sha256(secret) 十六进制',
  `key_last4`           CHAR(4)      NOT NULL            COMMENT '明文末 4 位，人工核对用',
  `rpm_limit`           INT          NOT NULL DEFAULT 60 COMMENT '每分钟请求数，0=不限',
  `tpm_limit`           INT          NOT NULL DEFAULT 0  COMMENT '每分钟 token 数，0=不限',
  `monthly_token_quota` BIGINT       NOT NULL DEFAULT 0  COMMENT '月度 token 配额，0=不限',
  `concurrency_limit`   INT          NOT NULL DEFAULT 0  COMMENT '并发流上限，0=不限',
  `allowed_models`      JSON         NULL                COMMENT '可用模型名数组，NULL=全部已启用模型',
  `enabled`             TINYINT(1)   NOT NULL DEFAULT 1,
  `expires_at`          DATETIME     NULL                COMMENT '过期时间，NULL=永不过期',
  `revoked_at`          DATETIME     NULL                COMMENT '吊销时间（软删，保留审计链）',
  `last_used_at`        DATETIME     NULL,
  `remark`              VARCHAR(255) NULL,
  `owner_id`            BIGINT       NULL                COMMENT '创建该密钥的管理员（弱引用 adm_admin.id）',
  `created_at`          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_key_hash` (`key_hash`),
  KEY `idx_key_prefix` (`key_prefix`),
  KEY `idx_key_enabled` (`enabled`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='API 密钥（哈希存储，明文不落库）';

-- -----------------------------------------------------------------------------
-- 4. 请求审计事实表 ── 每请求一行，网关旁路写入
--    这是唯一的事实来源：报表、账单、告警都由它派生
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `gw_request_log` (
  `id`             BIGINT       NOT NULL AUTO_INCREMENT,
  `trace_id`       CHAR(32)     NOT NULL               COMMENT '链路追踪 id',
  `key_id`         BIGINT       NULL,
  `key_prefix`     VARCHAR(24)  NULL                   COMMENT '冗余，便于密钥删除后仍可审计',
  `model_name`     VARCHAR(128) NULL                   COMMENT '对外模型名',
  `provider_id`    BIGINT       NULL,
  `provider_name`  VARCHAR(64)  NULL,
  `upstream_model` VARCHAR(128) NULL,
  `is_stream`      TINYINT(1)   NOT NULL DEFAULT 0,
  `status`         VARCHAR(16)  NOT NULL               COMMENT 'ok/upstream_error/rate_limited/auth_error/rejected/client_abort',
  `http_status`    INT          NOT NULL DEFAULT 200,
  `error_code`     VARCHAR(64)  NULL,
  `error_message`  VARCHAR(512) NULL,
  `prompt_tokens`  INT          NOT NULL DEFAULT 0,
  `completion_tokens` INT       NOT NULL DEFAULT 0,
  `total_tokens`   INT          NOT NULL DEFAULT 0,
  `usage_source`   VARCHAR(16)  NOT NULL DEFAULT 'none' COMMENT 'upstream/estimated/none',
  `ttft_ms`        INT          NULL                   COMMENT '首字延迟',
  `duration_ms`    INT          NOT NULL DEFAULT 0,
  `retry_count`    INT          NOT NULL DEFAULT 0     COMMENT '故障转移次数',
  `candidate_index` INT         NOT NULL DEFAULT 0     COMMENT '最终命中的候选序号',
  `cost`           DECIMAL(14,6) NOT NULL DEFAULT 0    COMMENT '估算费用（元）',
  `client_ip`      VARCHAR(64)  NULL,
  `user_agent`     VARCHAR(255) NULL,
  `request_id`     VARCHAR(64)  NULL                   COMMENT '客户端传入的 X-Request-Id',
  `client_aborted` TINYINT(1)   NOT NULL DEFAULT 0     COMMENT '客户端是否中途断开',
  `created_at`     DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_trace` (`trace_id`),
  KEY `idx_log_created` (`created_at`),
  KEY `idx_log_key_created` (`key_id`, `created_at`),
  KEY `idx_log_model_created` (`model_name`, `created_at`),
  KEY `idx_log_status` (`status`, `created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='请求审计事实表（网关旁路写入）';

-- -----------------------------------------------------------------------------
-- 5. 对话内容采样 ── 按采样率写入，避免全量落敏感内容
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `gw_conversation_log` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT,
  `trace_id`      CHAR(32)     NOT NULL,
  `key_id`        BIGINT       NULL,
  `model_name`    VARCHAR(128) NULL,
  `messages`      MEDIUMTEXT   NULL                    COMMENT '脱敏后的请求 messages（JSON）',
  `response_text` MEDIUMTEXT   NULL                    COMMENT '响应正文（流式为聚合文本）',
  `created_at`    DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_conv_trace` (`trace_id`),
  KEY `idx_conv_created` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='对话日志采样（默认 0%）';

-- -----------------------------------------------------------------------------
-- 6. 配置版本 ── 任何配置写入后自增，网关各实例据此热加载
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `gw_config_version` (
  `id`          INT          NOT NULL,
  `version`     BIGINT       NOT NULL DEFAULT 1,
  `updated_by`  VARCHAR(64)  NULL,
  `updated_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='配置版本（热加载广播）';

INSERT INTO `gw_config_version` (`id`, `version`, `updated_by`)
VALUES (1, 1, 'bootstrap')
ON DUPLICATE KEY UPDATE `id` = `id`;

-- =============================================================================
--  二、管理面（ctrl_*）
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 7. 管理员账号与 RBAC ── 角色：super_admin / admin / viewer
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ctrl_admin_user` (
  `id`             BIGINT       NOT NULL AUTO_INCREMENT,
  `username`       VARCHAR(64)  NOT NULL,
  `display_name`   VARCHAR(64)  NULL,
  `password_hash`  VARCHAR(255) NOT NULL               COMMENT 'pbkdf2_sha256$iter$salt$hash',
  `role`           VARCHAR(16)  NOT NULL DEFAULT 'viewer' COMMENT 'super_admin/admin/viewer',
  `enabled`        TINYINT(1)   NOT NULL DEFAULT 1,
  `token_version`  INT          NOT NULL DEFAULT 0     COMMENT '改密/禁用时自增，使旧 token 立即失效',
  `last_login_at`  DATETIME     NULL,
  `last_login_ip`  VARCHAR(64)  NULL,
  `created_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_ctrl_admin_username` (`username`),
  KEY `idx_ctrl_admin_role` (`role`, `enabled`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理员账号';

-- -----------------------------------------------------------------------------
-- 8. 管理端操作审计 ── 谁在什么时间改了什么，含前后值
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ctrl_admin_audit` (
  `id`          BIGINT       NOT NULL AUTO_INCREMENT,
  `actor_id`    BIGINT       NULL,
  `actor_name`  VARCHAR(64)  NULL,
  `action`      VARCHAR(64)  NOT NULL                  COMMENT '如 model.create / key.revoke / login',
  `target_type` VARCHAR(32)  NULL                      COMMENT 'model/provider/key/admin/alert/gateway',
  `target_id`   VARCHAR(64)  NULL,
  `before_json` JSON         NULL,
  `after_json`  JSON         NULL,
  `result`      VARCHAR(16)  NOT NULL DEFAULT 'ok'     COMMENT 'ok/denied/error',
  `message`     VARCHAR(512) NULL,
  `client_ip`   VARCHAR(64)  NULL,
  `created_at`  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`id`),
  KEY `idx_ctrl_audit_created` (`created_at`),
  KEY `idx_ctrl_audit_actor` (`actor_id`, `created_at`),
  KEY `idx_ctrl_audit_action` (`action`, `created_at`),
  KEY `idx_ctrl_audit_target` (`target_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理员操作审计';

-- -----------------------------------------------------------------------------
-- 9. 账单按天聚合 ── 由 gw_request_log 滚动生成，导出不复扫明细
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ctrl_billing_daily` (
  `id`                BIGINT       NOT NULL AUTO_INCREMENT,
  `stat_date`         DATE         NOT NULL,
  `key_id`            BIGINT       NOT NULL DEFAULT 0   COMMENT '0 表示已删除/未知密钥',
  `key_prefix`        VARCHAR(24)  NULL,
  `key_name`          VARCHAR(64)  NULL,
  `model_name`        VARCHAR(128) NOT NULL DEFAULT '',
  `request_count`     BIGINT       NOT NULL DEFAULT 0,
  `success_count`     BIGINT       NOT NULL DEFAULT 0,
  `error_count`       BIGINT       NOT NULL DEFAULT 0,
  `prompt_tokens`     BIGINT       NOT NULL DEFAULT 0,
  `completion_tokens` BIGINT       NOT NULL DEFAULT 0,
  `total_tokens`      BIGINT       NOT NULL DEFAULT 0,
  `cost`              DECIMAL(16,6) NOT NULL DEFAULT 0,
  `updated_at`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_ctrl_billing_dim` (`stat_date`, `key_id`, `model_name`),
  KEY `idx_ctrl_billing_date` (`stat_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='按密钥×模型×天的账单聚合';

-- -----------------------------------------------------------------------------
-- 10. 告警规则与事件
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ctrl_alert_rule` (
  `id`          BIGINT       NOT NULL AUTO_INCREMENT,
  `name`        VARCHAR(64)  NOT NULL,
  `metric`      VARCHAR(32)  NOT NULL                  COMMENT 'ttft_p95_ms/error_rate/qps/tokens_per_min/active_streams/requests',
  `scope_type`  VARCHAR(16)  NOT NULL DEFAULT 'global' COMMENT 'global/model/key',
  `scope_value` VARCHAR(128) NULL,
  `comparator`  VARCHAR(8)   NOT NULL DEFAULT 'gt'     COMMENT 'gt/gte/lt/lte',
  `threshold`   DECIMAL(14,4) NOT NULL,
  `window_sec`  INT          NOT NULL DEFAULT 300,
  `min_samples` INT          NOT NULL DEFAULT 5,
  `severity`    VARCHAR(16)  NOT NULL DEFAULT 'warning' COMMENT 'info/warning/critical',
  `enabled`     TINYINT(1)   NOT NULL DEFAULT 1,
  `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_ctrl_alert_enabled` (`enabled`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='告警规则';

CREATE TABLE IF NOT EXISTS `ctrl_alert_event` (
  `id`          BIGINT       NOT NULL AUTO_INCREMENT,
  `rule_id`     BIGINT       NOT NULL,
  `rule_name`   VARCHAR(64)  NOT NULL,
  `metric`      VARCHAR(32)  NOT NULL,
  `scope_type`  VARCHAR(16)  NOT NULL,
  `scope_value` VARCHAR(128) NULL,
  `value`       DECIMAL(14,4) NOT NULL,
  `threshold`   DECIMAL(14,4) NOT NULL,
  `severity`    VARCHAR(16)  NOT NULL,
  `message`     VARCHAR(255) NULL,
  `created_at`  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`id`),
  KEY `idx_ctrl_event_created` (`created_at`),
  KEY `idx_ctrl_event_rule` (`rule_id`, `created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='告警事件';

-- =============================================================================
--  初始数据：默认告警规则；管理员由启动时 bootstrap（见 CP_/GW_ 环境变量）
-- =============================================================================
INSERT INTO `ctrl_alert_rule` (`name`, `metric`, `scope_type`, `comparator`, `threshold`, `window_sec`, `min_samples`, `severity`)
SELECT '首字延迟 P95 过高', 'ttft_p95_ms', 'global', 'gt', 3000, 300, 5, 'warning'
WHERE NOT EXISTS (SELECT 1 FROM `ctrl_alert_rule` WHERE `name` = '首字延迟 P95 过高');

INSERT INTO `ctrl_alert_rule` (`name`, `metric`, `scope_type`, `comparator`, `threshold`, `window_sec`, `min_samples`, `severity`)
SELECT '错误率超过 5%', 'error_rate', 'global', 'gt', 0.05, 300, 10, 'critical'
WHERE NOT EXISTS (SELECT 1 FROM `ctrl_alert_rule` WHERE `name` = '错误率超过 5%');
