# rules/ —— 高频更新的对外规约文档

- 本目录只放**规则/约定类、更新频率高**的文档（如 `mcp-rules.md`，带独立 version）。
- 部署/更新规则时只同步本目录（或 PUT `/api/rules`），**不要再同步/覆盖 `config/`**。
- `config/` 放**敏感、低频变更的硬配置**：`nodes.json`（worker/节点清单）、`worker-signing-key.json`（发布签名密钥）、`mysql.json`、`nodes.example.json` 等；部署时严禁整目录覆盖。
