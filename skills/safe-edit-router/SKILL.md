---
name: safe-edit-router
description: >-
  Optional for every file operation when automatic MCP-to-CLI fallback is required.
  Routes to safe_edit MCP tools when callable and to the safe-edit CLI skill otherwise.
---

# Safe-edit router

- Do not use ad-hoc writers, inline scripts, or shell-redirection edits.
- If `safe_edit_stat` and `safe_edit_transaction` are callable, follow their
  schemas and structured recovery fields. Do not load CLI references.
- Otherwise, load the `safe-edit` skill and follow its CLI workflow before any
  file operation.
- Create only requested artifacts. Delete only when explicitly requested.
