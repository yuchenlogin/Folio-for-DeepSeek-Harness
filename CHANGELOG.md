# Changelog

## [1.0.0] - 2026-12-02 · Folio for DeepSeek Harness

- 正式发布 **Folio for DeepSeek Harness**（`folio-dsh-plugin` / `folio-harness`），接入 Folio 1.0 零依赖内核（`folio_harness`）。
- 统一 12 个高内聚工具面（`folio_brief`、`folio_canon`、`folio_review`、`folio_rebirth`、`folio_inject`、`folio_taste`、`folio_reconcile`、`folio_record`、`folio_search`、`folio_tidy`、`folio_map`、`folio_verify`），与 Claude Code / Codex / Antigravity / OpenCode 的 MCP 表面保持完全一致。
- 与其他 Harness 共享 `<workspace>/.folio/folio.db` 和跨项目全局 `~/.folio/vault.db` 个人品味金库。
- 新增 `folio:continuity-and-voice` 生成前提示段与 `.github/workflows/auto-sync-kernel.yml` 全自动内核同步流水线（`repository_dispatch` + 每日定时兜底）。
