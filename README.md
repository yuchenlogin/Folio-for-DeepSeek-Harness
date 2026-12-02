# Folio for DeepSeek Harness

> **让下一次对话，接得上这一次的判断——并与 Claude Code、Codex、Antigravity、OpenCode 共享同一本手札。**

Folio 插件将 [Folio](https://github.com/yuchenlogin/NoNameAgentHarness) 的零依赖 Python 内核接入 DeepSeek Harness：每个工作区共用 `<workspace>/.folio/folio.db`（自动无损迁移旧 `.noname/harness.db`），个人品味与直接写作声音沉淀在全局 `~/.folio/vault.db`，跨所有项目与五大主流 Harness 持续复利。

## 快速开始

```sh
git clone --recursive https://github.com/yuchenlogin/noname-dsh-plugin.git
cd noname-dsh-plugin
npm install
npm run build
dsh plugin --profile web add /absolute/path/to/noname-dsh-plugin
```

## 核心体验

1. **开场即有在场感**：通过 `ctx.systemPrompt.section("folio:continuity-and-voice")` 注入共享直接写作声音（可通过 `writingStyle: "off"` 关闭）和 3 行连续性引导，会话开始即读取 `folio_brief` 并给出克制的 **Folio Pulse**。
2. **12 个高内聚工具（与 MCP 端完全一致）**：
   - `folio_brief` · `folio_canon`（含 `paths`/`consequences`，法典必须说明 `rationale`）· `folio_review`（同时支持 `ent_*` 提案与 `inj_*` 冲突裁决）· `folio_rebirth`
   - `folio_inject`（只拼不改，自动标冲突）· `folio_taste`（支持 `add` 与 `propose_adopted`）· `folio_reconcile`（规范与真实代码对账）
   - `folio_record` · `folio_search`（中文子串 + 冷归档检索）· `folio_tidy`（冷归档 + 去重压缩 + VACUUM）
   - `folio_map`（127.0.0.1 令牌保护交互式地图 + 离线 HTML）· `folio_verify`（端到端 SHA-256 链校验）
3. **随本体自动同步更新**：
   - 本仓 `.github/workflows/auto-sync-kernel.yml` 监听 Folio 本仓推送触发的 `repository_dispatch`（`folio-kernel-updated`），并配有每日定时检查兜底。
   - 自动拉取最新内核、清理构建 `dist/`、跑完 `npm test` 与 `npm run check:kernel`（CI 下严格禁止 `+local` 开发快照），验证全绿后在滚动分支 `chore/sync-folio-kernel` 创建或更新同步 PR。
   - 本地联调：`npm run sync:kernel -- --local ../NoNameAgentHarness && npm run build && npm test`。

## 配置项

| 字段 | 默认 | 说明 |
|---|---|---|
| `writingStyle` | `direct` | `direct` 或 `off`，控制生成前直接写作声音 |
| `pythonPath` | `python3` | Python 3.10+ 解释器路径 |
| `dbDir` | 空 | 默认按工作区使用 `<workspace>/.folio`；指定后固定为该目录 |
| `autoIngest` | `true` | 自动记录非 `folio_*` / `mcp__folio__*` 工具结果（防回声、UTF-16 安全截断） |
| `timeoutMs` | `30000` | sidecar 调用超时（毫秒） |

---

<sub>前身为 <em>noname-dsh-plugin</em>（包名现为 <code>folio-dsh-plugin</code>，Cordis ID <code>folio-harness</code>）；若在 GitHub 同步更名，建议仓库名为 <code>yuchenlogin/folio-dsh-plugin</code>。</sub>
