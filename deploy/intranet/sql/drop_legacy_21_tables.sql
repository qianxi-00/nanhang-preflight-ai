-- ============================================================================
-- 南航航前协作 AI 平台 — v2.0.2 旧版 21 张算法表安全清理脚本（OceanBase / MySQL 8.0）
-- ============================================================================
-- 适用场景：
--   1. 内网生产库（如 ccpwicc，与业务后端共享库、无需迁移旧算法数据）升级至 v2.1.0 前清理旧表；
--   2. 开发/测试库已完成 `python -m tools.migrate_tables_to_icc_ai` 数据迁移与 21 表对账后清理旧表。
--
-- 安全前提（执行前必读）：
--   1. 请先停止旧版算法服务容器（`bash deploy.sh --no-mkdir down`），避免旧进程并发写入或重建旧表；
--   2. 本脚本仅针对 21 张无前缀旧算法表（sop_v07_* / sop_v08_* / qa_* / risk_interpretation_runs），
--      绝不触碰 Java 业务后端任何 `icc_*` 表，也绝不触碰新版 21 张 `icc_ai_*` 规范表；
--   3. 如需保留历史数据，切勿在未完成数据迁移与对账前执行第 2 步 `DROP TABLE`！
--   4. 清理完成后启动 v2.1.0 算法容器，服务将自动幂等创建全部 21 张 `icc_ai_*` 规范表。
-- ============================================================================

-- ============================================================================
-- 第 1 步：删前只读核对（列出当前库 DATABASE() 中实际命中的旧版 21 张算法表）
-- ============================================================================
SELECT
    table_schema,
    table_name,
    table_rows,
    create_time
FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name IN (
    'sop_v07_meetings',
    'sop_v07_segments',
    'sop_v07_batches',
    'sop_v07_tasks',
    'sop_v07_artifacts',
    'sop_v07_attempts',
    'sop_v08_outbox',
    'qa_index_documents',
    'qa_index_versions',
    'qa_index_chunks',
    'qa_index_postings',
    'qa_index_outbox',
    'qa_faq_snapshots',
    'qa_faq_head',
    'qa_faq_current',
    'qa_sessions',
    'qa_index_snapshots',
    'qa_turns',
    'qa_sync_heads',
    'qa_sync_receipts',
    'risk_interpretation_runs'
  )
ORDER BY table_name;

-- ============================================================================
-- 第 2 步：按外键依赖顺序（子表 -> 父表）安全删除 21 张旧算法表
-- ============================================================================

-- 2.1 SOP 审查与纪要模块（7 张：子表 -> 中间表 -> 会议主表）
DROP TABLE IF EXISTS `sop_v08_outbox`;
DROP TABLE IF EXISTS `sop_v07_attempts`;
DROP TABLE IF EXISTS `sop_v07_artifacts`;
DROP TABLE IF EXISTS `sop_v07_tasks`;
DROP TABLE IF EXISTS `sop_v07_batches`;
DROP TABLE IF EXISTS `sop_v07_segments`;
DROP TABLE IF EXISTS `sop_v07_meetings`;

-- 2.2 智能问答与知识库模块（13 张：子表 -> 版本表 -> 文档/会话/FAQ 父表 & 同步台账）
DROP TABLE IF EXISTS `qa_index_postings`;
DROP TABLE IF EXISTS `qa_index_chunks`;
DROP TABLE IF EXISTS `qa_index_outbox`;
DROP TABLE IF EXISTS `qa_index_versions`;
DROP TABLE IF EXISTS `qa_index_documents`;
DROP TABLE IF EXISTS `qa_turns`;
DROP TABLE IF EXISTS `qa_faq_head`;
DROP TABLE IF EXISTS `qa_sessions`;
DROP TABLE IF EXISTS `qa_faq_snapshots`;
DROP TABLE IF EXISTS `qa_faq_current`;
DROP TABLE IF EXISTS `qa_index_snapshots`;
DROP TABLE IF EXISTS `qa_sync_receipts`;
DROP TABLE IF EXISTS `qa_sync_heads`;

-- 2.3 AI 风险解读模块（1 张）
DROP TABLE IF EXISTS `risk_interpretation_runs`;

-- ============================================================================
-- 第 3 步：删后复核（旧表预期 0 行）与新版 21 张 icc_ai_* 规范表核验
-- ============================================================================

-- 3.1 复核旧 21 张算法表已全部清除（预期返回 0 行）
SELECT
    table_schema,
    table_name
FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name IN (
    'sop_v07_meetings',
    'sop_v07_segments',
    'sop_v07_batches',
    'sop_v07_tasks',
    'sop_v07_artifacts',
    'sop_v07_attempts',
    'sop_v08_outbox',
    'qa_index_documents',
    'qa_index_versions',
    'qa_index_chunks',
    'qa_index_postings',
    'qa_index_outbox',
    'qa_faq_snapshots',
    'qa_faq_head',
    'qa_faq_current',
    'qa_sessions',
    'qa_index_snapshots',
    'qa_turns',
    'qa_sync_heads',
    'qa_sync_receipts',
    'risk_interpretation_runs'
  )
ORDER BY table_name;

-- 3.2 启动 v2.1.0 算法容器后执行：核验新版 21 张 icc_ai_* 规范表已建齐（预期 icc_ai_table_count = 21）
SELECT
    COUNT(*) AS icc_ai_table_count
FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name LIKE 'icc_ai_%';

SELECT
    table_name,
    table_comment
FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name LIKE 'icc_ai_%'
ORDER BY table_name;
